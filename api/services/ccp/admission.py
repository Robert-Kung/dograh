"""Shared-validator admission for ccp version routes (g2-single-source-console D6).

Every path that puts content into a draft, a published version or the tools
table *through the ccp version routes* (rollback, import, publish with an
attached tool config, export, snapshots) is checked here with the **same**
``deploy/bin/feature_scope_check.py`` the editor gateway, preflight and
bootstrap use. Nothing in this module restates a rule.

- Loading: the platform repo bind-mounts the validator and ``sip_uri.py``
  read-only (``deploy/overrides/dograh.override.yml``). They are loaded by
  absolute path the way the gateway's ``load_validator`` does: ``sip_uri`` is
  registered in ``sys.modules`` before ``feature_scope_check`` executes (that
  module does ``from sip_uri import …`` at import time), and ``sys.path`` is
  never touched. Anything missing → :class:`ValidatorUnavailable` → the route
  answers 503. Calls are unaffected: nothing on the call path imports this.
- Database-shape content (bare tool UUIDs, no top-level ``tools``) **always**
  goes through ``check_write_fragment``; ``check_definition`` reads the
  version-controlled file shape and MUST NOT be used here (design r2 G1).
- Tool categories are resolved here from the database, organization-scoped,
  with the gateway ``_resolve_categories`` semantics (design r3 H5): every
  reference must resolve; malformed, foreign, unknown or more than 32 → reject.
  This resolver is the only logic ccp writes itself; shared vectors
  (``tests/support/ccp_tool_category_vectors.json``) pin it to the gateway.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from pydantic import ValidationError
from sqlalchemy import bindparam, text

from api.db import db_client
from api.schemas.tool import TransferCallConfig
from api.services.pipecat.transfer_call_config import _DEPLOYMENT_ENV_KEYS

VALIDATOR_ENV = "PLATFORM_FEATURE_SCOPE_CHECK"
SIP_URI_ENV = "PLATFORM_SIP_URI"
SCOPE_ENV = "PLATFORM_FEATURE_SCOPE"
DEFAULT_VALIDATOR = "/opt/platform/feature_scope_check.py"
DEFAULT_SIP_URI = "/opt/platform/sip_uri.py"
DEFAULT_SCOPE = "/opt/platform/feature-scope.json"

#: Same cap as the gateway (``MAX_TOOL_REFS``), counted after de-duplication.
MAX_TOOL_REFS = 32

#: The six deployment-layer keys of the transfer tool (W3a D1). They never
#: belong in a snapshot, an export or an attached draft config.
DEPLOYMENT_KEYS: tuple[str, ...] = tuple(key for key, _env in _DEPLOYMENT_ENV_KEYS)

#: Top-level keys a stored ``workflow_json`` may carry: the graph, the editor
#: viewport, and the template anchor bootstrap writes (``template_version``).
WORKFLOW_JSON_TOP_KEYS = frozenset({"nodes", "edges", "viewport", "template_version"})

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_SOURCE = "ccp 版本"
_FSC_MODULE = "ccp_feature_scope_check"


class ValidatorUnavailable(RuntimeError):
    """The shared validator or its canon is not loadable → 503."""


class AdmissionRejected(ValueError):
    """Content fails the shared validator → 422. ``problems`` name fields only."""

    def __init__(self, problems: list[str]):
        super().__init__("；".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Validator:
    checker: ModuleType
    scope: Any


_loaded: dict[tuple[str, str, str], Validator] = {}


def reset_cache() -> None:
    """Tests only."""
    _loaded.clear()


def _paths() -> tuple[str, str, str]:
    return (
        os.environ.get(VALIDATOR_ENV) or DEFAULT_VALIDATOR,
        os.environ.get(SIP_URI_ENV) or DEFAULT_SIP_URI,
        os.environ.get(SCOPE_ENV) or DEFAULT_SCOPE,
    )


def _exec(name: str, path: str) -> ModuleType:
    if not Path(path).is_file():
        raise ValidatorUnavailable(f"找不到共用驗證器：{path}（唯讀掛載遺漏）")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValidatorUnavailable(f"共用驗證器不可載入：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        if sys.modules.get(name) is module:
            del sys.modules[name]
        raise ValidatorUnavailable(
            f"共用驗證器不可載入：{path}（{type(exc).__name__}）"
        ) from exc
    return module


def load() -> Validator:
    """The validator and the enabled-set canon, or ``ValidatorUnavailable``."""
    key = _paths()
    if key in _loaded:
        return _loaded[key]
    validator_path, sip_uri_path, scope_path = key
    _exec("sip_uri", sip_uri_path)
    checker = _exec(_FSC_MODULE, validator_path)
    try:
        scope = checker.load_scope(Path(scope_path))
    except Exception as exc:
        raise ValidatorUnavailable(
            f"啟用集合正本不可用：{scope_path}（{type(exc).__name__}）"
        ) from exc
    _loaded[key] = Validator(checker, scope)
    return _loaded[key]


# ── tool categories (design D6〈工具類別〉) ──────────────────────────────────


async def resolve_tool_categories(
    organization_id: int, refs: list[str], *, session=None
) -> dict[str, str]:
    """UUID → category for **every** reference, organization-scoped.

    Same verdicts as the gateway's ``_resolve_categories``: over the cap, a
    non-UUID value, or any reference that does not resolve in this
    organization (unknown and foreign are the same answer) rejects the whole
    body. Status is not filtered — the gateway's lookup includes archived tools.
    """
    if not refs:
        return {}
    if len(refs) > MAX_TOOL_REFS:
        raise AdmissionRejected(
            [f"單次請求的工具引用數超過上限（{len(refs)} > {MAX_TOOL_REFS}）"]
        )
    for value in refs:
        if not isinstance(value, str) or not _UUID_RE.match(value):
            raise AdmissionRejected(
                ["工具引用不是 UUID 形狀，一律拒絕（引用值不輸出）"]
            )
    stmt = text(
        "SELECT tool_uuid, category::text AS category FROM tools "
        "WHERE organization_id = :org AND tool_uuid IN :uuids"
    ).bindparams(bindparam("uuids", expanding=True))
    params = {"org": organization_id, "uuids": list(refs)}
    if session is None:
        async with db_client.async_session() as own:
            rows = (await own.execute(stmt, params)).all()
    else:
        rows = (await session.execute(stmt, params)).all()
    resolved = {
        row.tool_uuid: row.category.casefold()
        for row in rows
        if isinstance(row.category, str)
    }
    if any(value not in resolved for value in refs):
        raise AdmissionRejected(["工具引用在本組織內不存在，一律拒絕"])
    return resolved


# ── workflow content ────────────────────────────────────────────────────────


def tool_refs(workflow_json: Any) -> list[str]:
    """Every tool UUID the graph references through ``tool_uuids`` (sorted, unique).

    Raises AdmissionRejected for shapes the extractor does not recognise.
    """
    refs, problems = load().checker.iter_tool_uuid_refs(
        {"workflow_definition": workflow_json}
    )
    if problems:
        raise AdmissionRejected(sorted(set(problems)))
    return refs


async def check_workflow(
    organization_id: int,
    workflow_json: Any,
    *,
    session=None,
    top_level_whitelist: bool = False,
) -> dict[str, str]:
    """Validate stored-shape ``workflow_json``; returns the resolved categories.

    ``top_level_whitelist`` (rollback, import) additionally refuses top-level
    keys outside :data:`WORKFLOW_JSON_TOP_KEYS` so a restored or imported
    version cannot carry keys the drift check would flag forever (r3 S8).
    """
    v = load()
    if not isinstance(workflow_json, dict):
        raise AdmissionRejected([f"{_SOURCE}：workflow_json 不是物件"])
    if top_level_whitelist:
        extra = sorted(k for k in workflow_json if k not in WORKFLOW_JSON_TOP_KEYS)
        if extra:
            raise AdmissionRejected(
                [
                    f"{_SOURCE}：workflow_json 含不允許的頂層鍵："
                    + "、".join(v.checker.safe_ident(k) for k in extra)
                ]
            )
    body = {"workflow_definition": workflow_json}
    refs = tool_refs(workflow_json)
    resolved = await resolve_tool_categories(organization_id, refs, session=session)
    problems = v.checker.check_write_fragment(
        v.scope,
        "workflow",
        body,
        _SOURCE,
        mode="post-substitution",
        resolved_tool_categories=[resolved[u] for u in refs] if refs else None,
    )
    if problems:
        raise AdmissionRejected(problems)
    return resolved


# ── transfer tool config (design D6〈工具 body〉) ─────────────────────────────


def check_tool_body(body: Any) -> None:
    """``shape="tool"`` check of ``{"definition": {"type": "transfer_call", "config": …}}``.

    A bare config (no ``definition`` envelope) skips the validator's type and
    required-key layers, so it is refused outright (r3 H1).
    """
    v = load()
    definition = body.get("definition") if isinstance(body, dict) else None
    if not isinstance(definition, dict) or not isinstance(
        definition.get("config"), dict
    ):
        raise AdmissionRejected(
            [f"{_SOURCE}：工具設定須包在 definition.config 內（裸設定一律拒絕）"]
        )
    problems = v.checker.check_write_fragment(
        v.scope, "tool", body, _SOURCE, mode="post-substitution"
    )
    if problems:
        raise AdmissionRejected(problems)


def transfer_speech_layer(config: Any, *, strip_deployment: bool) -> dict:
    """The validated speech layer of a transfer tool config.

    ``strip_deployment``: the tools-table value carries the six deployment keys
    (normally null); snapshots and exports drop them first. Attached configs
    from an import keep them so the validator names them as forbidden keys.

    Upstream ``TransferCallConfig`` is the whitelist; the result is its dump
    minus the deployment keys, checked again as ``shape="tool"``.
    """
    if not isinstance(config, dict):
        raise AdmissionRejected([f"{_SOURCE}：轉接工具設定不是物件"])
    raw = dict(config)
    if strip_deployment:
        for key in DEPLOYMENT_KEYS:
            raw.pop(key, None)
    check_tool_body({"definition": {"type": "transfer_call", "config": raw}})
    try:
        model = TransferCallConfig.model_validate(raw)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
        raise AdmissionRejected(
            [f"{_SOURCE}：轉接工具設定不符上游格式：" + "、".join(fields)]
        ) from None
    clean = model.model_dump(mode="json", exclude=set(DEPLOYMENT_KEYS))
    check_tool_body({"definition": {"type": "transfer_call", "config": clean}})
    return clean

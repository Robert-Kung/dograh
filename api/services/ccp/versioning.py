"""Single-version lifecycle of a workflow (g2-single-source-console D1–D5, D9, D10).

Every operation that changes which version is published, or what the shared
managed transfer tool holds, runs here in **one session, one transaction, with
hand-written SQL** — never through upstream ``db_client`` methods that commit
on their own (design D1). Lock order is fixed everywhere:

1. the ``workflows`` row (``SELECT … FOR UPDATE``, organization-filtered);
2. the draft row of that workflow;
3. the transfer tool row(s) of the organization.

The managed transfer tool is a per-organization singleton shared by every
workflow, so two workflows writing it serialise on step 3 (r3 S6). A deadlock
(40P01), a lost race on the one-published / one-draft unique indexes (23505)
and the guard trigger (``CCP09``) all surface as :class:`Conflict` → 409.

Content checks are the shared validator's (``admission``); this module adds no
rule of its own beyond the lifecycle preconditions in the design.
"""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import hmac
import json
import re
import socket
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.db import db_client
from api.schemas.tool import TransferCallConfig
from api.services.ccp import admission as adm

ACTOR_HEADER = "X-CCP-Actor"
CHANNEL_EDITOR = "editor"
CHANNEL_CLI = "cli"
CHANNEL_DEPLOY = "deploy"
ACTOR_MAX_LENGTH = 64

#: Guard trigger SQLSTATE (migration c7f3a9d2e1b4).
GUARD_SQLSTATE = "CCP09"
_CONFLICT_SQLSTATES = {
    "40P01": "並行操作衝突，請重試",
    "40001": "並行操作衝突，請重試",
    "23505": "同時有其他版本操作，請重新載入",
    GUARD_SQLSTATE: "草稿已被發布或同時有人存檔，請重新載入",
}

#: Upstream draft save (``PUT /workflow/{id}``, ``create-draft``) racing a
#: publish hits the guard trigger; two first saves racing hit the one-draft
#: index (r3 H2); a deadlock or serialization failure is a retry (G5). The
#: answer is a fixed text — never the database error string.
SAVE_CONFLICT_MESSAGE = "草稿已被發布或同時有人存檔，請重新載入"
_SAVE_CONFLICTS = {
    GUARD_SQLSTATE: SAVE_CONFLICT_MESSAGE,
    "23505": SAVE_CONFLICT_MESSAGE,
    "40P01": _CONFLICT_SQLSTATES["40P01"],
    "40001": _CONFLICT_SQLSTATES["40001"],
}
#: Fixed ``detail`` of an upstream draft save that failed otherwise; the
#: database error goes to the log only.
SAVE_FAILED_MESSAGE = "Failed to save workflow"


def save_conflict_message(exc: BaseException) -> str | None:
    """The 409 text a draft-save database error stands for, or None."""
    return _SAVE_CONFLICTS.get(sqlstate(exc) or "")


# ── errors ──────────────────────────────────────────────────────────────────


class VersionError(Exception):
    """Base of every lifecycle refusal. ``status`` is the HTTP answer."""

    status = 409

    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.message = message
        self.problems = problems or []


class NotFound(VersionError):
    status = 404


class NoDraft(VersionError):
    """Publish with nothing to publish: upstream answers 400, kept as is."""

    status = 400


class Conflict(VersionError):
    status = 409


class Invalid(VersionError):
    status = 422


def error_detail(exc: VersionError) -> str | dict:
    """Response ``detail``: the message, plus field-level problems when any."""
    if exc.problems:
        return {"message": exc.message, "problems": exc.problems}
    return exc.message


class PublishValidationFailed(Exception):
    """Upstream's publish validation failed; ``errors`` keep upstream's shape."""

    def __init__(self, errors: list):
        super().__init__("publish validation failed")
        self.errors = errors


#: Upstream publish validation, injected by the route (routes/workflow.py
#: ``_validate_workflow_definition``) so this module never imports routes.
DefinitionValidator = Callable[[dict, int], Awaitable[list]]


def sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def conflict_from_db_error(exc: DBAPIError) -> Conflict | None:
    """The 409 a database error stands for, or None (then it is a real error).

    The message is fixed text: a database error string can quote row values.
    """
    message = _CONFLICT_SQLSTATES.get(sqlstate(exc) or "")
    return Conflict(message) if message else None


# ── actor ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Actor:
    actor: str
    channel: str


#: A publish without ``X-CCP-Actor`` (bootstrap, smoke calling upstream
#: publish directly) is the deployment, not an editor (r3 S10).
SERVICE_ACTOR = Actor("service", CHANNEL_DEPLOY)


def editor_actor(raw: str | None) -> Actor:
    """``X-CCP-Actor`` (the gateway's queue account id) → the recorded actor."""
    if raw is None:
        return SERVICE_ACTOR
    ident = adm.load().checker.safe_ident(raw.strip())
    return Actor(f"editor:{ident}"[:ACTOR_MAX_LENGTH], CHANNEL_EDITOR)


def cli_actor(raw: str | None) -> Actor:
    """Actor sent by ``workflow-version.sh`` (``cli:<user>@<host>``), filtered.

    No header (a hand-run container) records ``cli:unknown``.
    """
    value = (raw or "").strip().removeprefix("cli:")
    if not value:
        return Actor("cli:unknown", CHANNEL_CLI)
    user, _, host = value.partition("@")
    checker = adm.load().checker
    parts = [checker.safe_ident(user)] + ([checker.safe_ident(host)] if host else [])
    return Actor(("cli:" + "@".join(parts))[:ACTOR_MAX_LENGTH], CHANNEL_CLI)


def deploy_actor() -> Actor:
    return SERVICE_ACTOR


# ── small SQL helpers ───────────────────────────────────────────────────────


def _json(value: Any) -> Any:
    """``json`` columns read through ``text()`` may come back as a string."""
    return json.loads(value) if isinstance(value, str) else value


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


async def _lock_workflow(session, workflow_id: int, organization_id: int):
    row = (
        await session.execute(
            text(
                "SELECT id, name, released_definition_id FROM workflows "
                "WHERE id = :w AND organization_id = :o FOR UPDATE"
            ),
            {"w": workflow_id, "o": organization_id},
        )
    ).one_or_none()
    if row is None:
        raise NotFound("工作流不存在")
    return row


async def _lock_draft(session, workflow_id: int):
    row = (
        await session.execute(
            text(
                "SELECT id, version_number, workflow_json FROM workflow_definitions "
                "WHERE workflow_id = :w AND status = 'draft' FOR UPDATE"
            ),
            {"w": workflow_id},
        )
    ).one_or_none()
    return row


async def _definition(session, definition_id: int | None, workflow_id: int):
    if definition_id is None:
        return None
    return (
        await session.execute(
            text(
                "SELECT id, workflow_id, status, version_number, published_at, "
                "workflow_json FROM workflow_definitions "
                "WHERE id = :d AND workflow_id = :w"
            ),
            {"d": definition_id, "w": workflow_id},
        )
    ).one_or_none()


async def _transfer_tools(
    session, organization_id: int, uuids: list[str] | None = None
) -> list:
    """Active ``transfer_call`` tools of the organization, row-locked.

    ``uuids`` narrows to the ones a version references.
    """
    sql = (
        "SELECT id, tool_uuid, definition FROM tools WHERE organization_id = :o "
        "AND category = 'transfer_call' AND status = 'active'"
    )
    params: dict[str, Any] = {"o": organization_id}
    if uuids is not None:
        if not uuids:
            return []
        sql += " AND tool_uuid = ANY(:u)"
        params["u"] = list(uuids)
    sql += " ORDER BY id FOR UPDATE"
    return list((await session.execute(text(sql), params)).all())


async def _managed_transfer_tool(session, organization_id: int):
    """The organization's single active managed transfer tool, row-locked (r2 S12)."""
    rows = await _transfer_tools(session, organization_id)
    if len(rows) != 1:
        raise Invalid(
            "受管轉接工具不唯一",
            [f"本組織須恰有一支啟用中的受管轉接工具（目前 {len(rows)} 支）"],
        )
    return rows[0]


def _tool_config(row) -> dict:
    definition = _json(row.definition) or {}
    config = definition.get("config") if isinstance(definition, dict) else None
    return dict(config) if isinstance(config, dict) else {}


def _speech_layer_lenient(config: dict) -> dict:
    """Speech layer for *comparison* only (overwritten fields, version-meta)."""
    raw = {k: v for k, v in config.items() if k not in adm.DEPLOYMENT_KEYS}
    try:
        return TransferCallConfig.model_validate(raw).model_dump(
            mode="json", exclude=set(adm.DEPLOYMENT_KEYS)
        )
    except ValidationError:
        return raw


def changed_fields(old: dict, new: dict) -> list[str]:
    old_s, new_s = _speech_layer_lenient(old), _speech_layer_lenient(new)
    return sorted(k for k in set(old_s) | set(new_s) if old_s.get(k) != new_s.get(k))


async def _write_tool_config(session, row, speech_layer: dict) -> list[str]:
    """Write a validated speech layer into the tool; deployment keys → null (r3 H1).

    Returns the speech-layer fields whose value changed.
    """
    before = _tool_config(row)
    config = {**speech_layer, **{key: None for key in adm.DEPLOYMENT_KEYS}}
    definition = _json(row.definition)
    definition = dict(definition) if isinstance(definition, dict) else {}
    definition["config"] = config
    await session.execute(
        text(
            "UPDATE tools SET definition = CAST(:d AS json), updated_at = now() "
            "WHERE id = :id"
        ),
        {"d": _dumps(definition), "id": row.id},
    )
    return changed_fields(before, config)


async def _insert_snapshot(
    session, definition_id: int, tool_uuid: str, config: dict, origin: str
) -> None:
    await session.execute(
        text(
            "INSERT INTO ccp_version_tool_snapshots "
            "(definition_id, tool_uuid, config, origin) "
            "VALUES (:d, :t, CAST(:c AS jsonb), :o)"
        ),
        {"d": definition_id, "t": tool_uuid, "c": _dumps(config), "o": origin},
    )


async def _insert_event(
    session,
    *,
    workflow_id: int,
    action: str,
    actor: Actor,
    from_definition_id: int | None = None,
    to_definition_id: int | None = None,
    overwritten: list[str] | None = None,
    source_sha256: str | None = None,
) -> None:
    await session.execute(
        text(
            "INSERT INTO ccp_version_events (workflow_id, action, from_definition_id,"
            " to_definition_id, actor, actor_channel, overwritten_tool_fields,"
            " source_sha256) VALUES (:w, :a, :f, :t, :actor, :ch,"
            " CAST(:o AS jsonb), :sha)"
        ),
        {
            "w": workflow_id,
            "a": action,
            "f": from_definition_id,
            "t": to_definition_id,
            "actor": actor.actor[:ACTOR_MAX_LENGTH],
            "ch": actor.channel,
            "o": _dumps(sorted(overwritten or [])),
            "sha": source_sha256,
        },
    )


async def _snapshot_referenced_tool(
    session,
    organization_id: int,
    definition_id: int,
    resolved: dict[str, str],
    origin: str,
    *,
    config_override: tuple[str, dict] | None = None,
) -> str | None:
    """Snapshot the managed transfer tool the new version references.

    Only the speech layer, validated (``TransferCallConfig`` + ``shape="tool"``).
    ``config_override`` = (tool_uuid, value just written in this transaction).
    A version referencing no active transfer tool, or two, gets no snapshot —
    the drift check reports both; the publish itself is not refused for it.
    """
    referenced = sorted(u for u, c in resolved.items() if c == "transfer_call")
    rows = await _transfer_tools(session, organization_id, referenced)
    if len(rows) != 1:
        if referenced:
            logger.warning(
                "ccp versioning: version {} references {} active transfer tools; "
                "no tool snapshot written",
                definition_id,
                len(rows),
            )
        return None
    row = rows[0]
    if config_override is not None and config_override[0] == row.tool_uuid:
        config = config_override[1]
    else:
        config = _tool_config(row)
    clean = adm.transfer_speech_layer(config, strip_deployment=True)
    await _insert_snapshot(session, definition_id, row.tool_uuid, clean, origin)
    return row.tool_uuid


async def _sync_workflow_columns(session, workflow_id: int, definition_id: int):
    """workflows' three legacy columns ← the definition (upstream
    ``workflow_client.py:189-196``; the call pipeline and capacity gate read
    them, r2 G3)."""
    await session.execute(
        text(
            "UPDATE workflows AS w SET workflow_definition = d.workflow_json,"
            " workflow_configurations = d.workflow_configurations,"
            " template_context_variables = d.template_context_variables "
            "FROM workflow_definitions AS d WHERE d.id = :d AND w.id = :w"
        ),
        {"d": definition_id, "w": workflow_id},
    )


async def _promote(session, workflow_id: int, definition_id: int) -> None:
    """Upstream ``publish_workflow_draft``'s state transition, on locked rows."""
    await session.execute(
        text(
            "UPDATE workflow_definitions SET status = 'archived', is_current = false "
            "WHERE workflow_id = :w AND status = 'published'"
        ),
        {"w": workflow_id},
    )
    await session.execute(
        text(
            "UPDATE workflow_definitions SET status = 'published',"
            " published_at = now(), is_current = true WHERE id = :d"
        ),
        {"d": definition_id},
    )
    await session.execute(
        text("UPDATE workflows SET released_definition_id = :d WHERE id = :w"),
        {"d": definition_id, "w": workflow_id},
    )
    await _sync_workflow_columns(session, workflow_id, definition_id)


async def _check_content(
    session,
    organization_id: int,
    workflow_id: int,
    workflow_json: Any,
    validate_definition: DefinitionValidator,
    *,
    top_level_whitelist: bool,
) -> dict[str, str]:
    """Upstream publish validation, then the shared validator (D6)."""
    errors = await validate_definition(_json(workflow_json), workflow_id)
    if errors:
        raise PublishValidationFailed(errors)
    try:
        return await adm.check_workflow(
            organization_id,
            _json(workflow_json),
            session=session,
            top_level_whitelist=top_level_whitelist,
        )
    except adm.AdmissionRejected as exc:
        raise Invalid("內容不過現行驗證", exc.problems) from None


def _attached_speech_layer(config: Any) -> dict:
    try:
        return adm.transfer_speech_layer(_json(config), strip_deployment=False)
    except adm.AdmissionRejected as exc:
        raise Invalid("附帶的轉接工具設定不過驗證", exc.problems) from None


class _Transaction:
    """``async with`` one session; commit on success, roll back otherwise, and
    turn lock / race / guard errors into :class:`Conflict`."""

    def __init__(self):
        self._cm = db_client.async_session()
        self.session = None

    async def __aenter__(self):
        self.session = await self._cm.__aenter__()
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                try:
                    await self.session.commit()
                except DBAPIError as err:
                    await self.session.rollback()
                    conflict = conflict_from_db_error(err)
                    if conflict is not None:
                        raise conflict from None
                    raise
            else:
                await self.session.rollback()
                if isinstance(exc, DBAPIError):
                    conflict = conflict_from_db_error(exc)
                    if conflict is not None:
                        raise conflict from None
        finally:
            await self._cm.__aexit__(None, None, None)
        return False


# ── D1 publish ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PublishResult:
    id: int
    version_number: int | None
    status: str
    published_at: datetime | None
    snapshot_tool_uuid: str | None
    overwritten_tool_fields: list[str]


async def publish_draft(
    workflow_id: int,
    organization_id: int,
    actor: Actor,
    validate_definition: DefinitionValidator,
    expected_draft_id: int | None = None,
) -> PublishResult:
    """Promote the draft: validate under the row locks, apply the attached tool
    config, snapshot, record — one transaction (design D1 steps 1–6)."""
    async with _Transaction() as session:
        workflow = await _lock_workflow(session, workflow_id, organization_id)
        draft = await _lock_draft(session, workflow_id)
        if draft is None:
            raise NoDraft("No draft to publish")
        if expected_draft_id is not None and draft.id != expected_draft_id:
            raise Conflict("草稿已變更，請重新載入")

        resolved = await _check_content(
            session,
            organization_id,
            workflow_id,
            draft.workflow_json,
            validate_definition,
            top_level_whitelist=False,
        )

        overwritten: list[str] = []
        override: tuple[str, dict] | None = None
        attached = (
            await session.execute(
                text(
                    "SELECT config FROM ccp_draft_tool_configs WHERE definition_id = :d"
                ),
                {"d": draft.id},
            )
        ).one_or_none()
        if attached is not None:
            clean = _attached_speech_layer(attached.config)
            tool = await _managed_transfer_tool(session, organization_id)
            overwritten = await _write_tool_config(session, tool, clean)
            override = (tool.tool_uuid, clean)
            await session.execute(
                text("DELETE FROM ccp_draft_tool_configs WHERE definition_id = :d"),
                {"d": draft.id},
            )

        await _promote(session, workflow_id, draft.id)
        try:
            snapshot_tool = await _snapshot_referenced_tool(
                session,
                organization_id,
                draft.id,
                resolved,
                "publish",
                config_override=override,
            )
        except adm.AdmissionRejected as exc:
            raise Invalid("轉接工具現值不過驗證，無法寫快照", exc.problems) from None
        await _insert_event(
            session,
            workflow_id=workflow_id,
            action="publish",
            actor=actor,
            from_definition_id=workflow.released_definition_id,
            to_definition_id=draft.id,
            overwritten=overwritten,
        )
        published = (
            await session.execute(
                text(
                    "SELECT id, version_number, status, published_at "
                    "FROM workflow_definitions WHERE id = :d"
                ),
                {"d": draft.id},
            )
        ).one()
    return PublishResult(
        id=published.id,
        version_number=published.version_number,
        status=published.status,
        published_at=published.published_at,
        snapshot_tool_uuid=snapshot_tool,
        overwritten_tool_fields=overwritten,
    )


# ── D4 discard ──────────────────────────────────────────────────────────────


async def _discard_draft(
    session, workflow, draft, expected_draft_id: int | None, actor: Actor
) -> None:
    """Discard the locked ``draft`` of the locked ``workflow`` (design D4).

    The one discard path: the discard route, and ``discard_draft`` on rollback
    (D3) and import (D5). The row is marked ``discarded``, never deleted — a
    text-chat run may point at it (``workflow_runs.definition_id`` is a NO
    ACTION foreign key). The attached tool config goes, the workflows table's
    three columns return to the released version, and an event is written.
    """
    if expected_draft_id is None or draft.id != expected_draft_id:
        raise Conflict("草稿已變更，請重新載入")
    marked = await session.execute(
        text(
            "UPDATE workflow_definitions SET status = 'discarded' "
            "WHERE id = :d AND status = 'draft'"
        ),
        {"d": draft.id},
    )
    if marked.rowcount != 1:
        raise Conflict("草稿已變更，請重新載入")
    await session.execute(
        text("DELETE FROM ccp_draft_tool_configs WHERE definition_id = :d"),
        {"d": draft.id},
    )
    if workflow.released_definition_id is not None:
        await _sync_workflow_columns(
            session, workflow.id, workflow.released_definition_id
        )
    await _insert_event(
        session,
        workflow_id=workflow.id,
        action="discard",
        actor=actor,
        from_definition_id=draft.id,
        to_definition_id=workflow.released_definition_id,
    )


async def discard_draft(
    workflow_id: int, organization_id: int, actor: Actor, expected_draft_id: int
) -> int:
    """``POST /ccp/workflows/{id}/draft/discard``: 404 without a draft, 409 when
    the draft is not ``expected_draft_id``. Returns the discarded draft's id."""
    async with _Transaction() as session:
        workflow = await _lock_workflow(session, workflow_id, organization_id)
        draft = await _lock_draft(session, workflow_id)
        if draft is None:
            raise NotFound("沒有草稿")
        await _discard_draft(session, workflow, draft, expected_draft_id, actor)
    return draft.id


# ── host-bound references (recordings, documents) ───────────────────────────

#: ``RECORDING_ID: <recording_id>`` inside a prompt (upstream
#: ``workflow_recording_client.py`` rewrites exactly this pattern). A marker
#: with no usable id yields an empty value, which never resolves.
_PROMPT_RECORDING_RE = re.compile(r"RECORDING_ID:\s*([A-Za-z0-9_\-]*)")

RECORDING_PK = "recording_pk"
RECORDING_ID = "recording_id"
DOCUMENT = "document"


@dataclass(frozen=True)
class HostRef:
    """A reference only valid on the host that holds the material."""

    where: str
    kind: str  # RECORDING_PK | RECORDING_ID | DOCUMENT
    value: str


def _present(value: Any) -> bool:
    return value not in (None, "", [], {})


def host_refs(workflow_json: Any) -> list[HostRef]:
    """Recordings and documents a graph points at (design D3, D5 step 5).

    Node ``greeting_recording_id`` and ``document_uuids``, edge
    ``transition_speech_recording_id``, and ``RECORDING_ID:`` in node prompts.
    ``where`` names the node or edge (filtered) and the field.
    """
    ident = adm.load().checker.safe_ident
    refs: list[HostRef] = []
    graph = workflow_json if isinstance(workflow_json, dict) else {}
    for node in graph.get("nodes") or []:
        data = node.get("data") if isinstance(node, dict) else None
        if not isinstance(data, dict):
            continue
        label = f"節點 {ident(str(node.get('id')))}"
        value = data.get("greeting_recording_id")
        if _present(value):
            refs.append(
                HostRef(f"{label} 的 greeting_recording_id", RECORDING_PK, str(value))
            )
        documents = data.get("document_uuids")
        if _present(documents):
            for document in documents if isinstance(documents, list) else [documents]:
                refs.append(
                    HostRef(f"{label} 的 document_uuids", DOCUMENT, str(document))
                )
        prompt = data.get("prompt")
        if isinstance(prompt, str):
            for match in _PROMPT_RECORDING_RE.finditer(prompt):
                refs.append(
                    HostRef(
                        f"{label} 的 prompt（RECORDING_ID:）", RECORDING_ID, match[1]
                    )
                )
    for edge in graph.get("edges") or []:
        data = edge.get("data") if isinstance(edge, dict) else None
        if not isinstance(data, dict):
            continue
        value = data.get("transition_speech_recording_id")
        if _present(value):
            refs.append(
                HostRef(
                    f"連線 {ident(str(edge.get('id')))} 的 transition_speech_recording_id",
                    RECORDING_PK,
                    str(value),
                )
            )
    return refs


def transfer_host_refs(config: Any) -> list[HostRef]:
    value = config.get("audioRecordingId") if isinstance(config, dict) else None
    if not _present(value):
        return []
    return [HostRef("轉接工具設定的 audioRecordingId", RECORDING_PK, str(value))]


async def _missing_host_material(
    session, organization_id: int, refs: list[HostRef]
) -> list[str]:
    """``where`` of every recording or document reference with no active row of
    the organization behind it (C4: a missing recording is a silent turn; the
    knowledge base only retrieves the organization's active documents)."""
    pks = {r.value for r in refs if r.kind == RECORDING_PK and r.value.isdigit()}
    ids = {r.value for r in refs if r.kind == RECORDING_ID and r.value}
    found_pks: set[str] = set()
    found_ids: set[str] = set()
    if pks:
        rows = await session.execute(
            text(
                "SELECT id FROM workflow_recordings WHERE organization_id = :o"
                " AND is_active AND id = ANY(:p)"
            ),
            {"o": organization_id, "p": sorted(int(p) for p in pks)},
        )
        found_pks = {str(r.id) for r in rows}
    if ids:
        rows = await session.execute(
            text(
                "SELECT recording_id FROM workflow_recordings WHERE organization_id"
                " = :o AND is_active AND recording_id = ANY(:i)"
            ),
            {"o": organization_id, "i": sorted(ids)},
        )
        found_ids = {r.recording_id for r in rows}
    documents = {r.value for r in refs if r.kind == DOCUMENT and r.value}
    found_documents: set[str] = set()
    if documents:
        rows = await session.execute(
            text(
                "SELECT document_uuid FROM knowledge_base_documents WHERE"
                " organization_id = :o AND is_active AND document_uuid = ANY(:u)"
            ),
            {"o": organization_id, "u": sorted(documents)},
        )
        found_documents = {r.document_uuid for r in rows}
    found = {
        RECORDING_PK: found_pks,
        RECORDING_ID: found_ids,
        DOCUMENT: found_documents,
    }
    missing = [
        f"{ref.where} 指向的{'文件' if ref.kind == DOCUMENT else '錄音'}不存在於本組織"
        for ref in refs
        if ref.value not in found[ref.kind]
    ]
    return list(dict.fromkeys(missing))


async def _insert_definition(
    session, workflow_id: int, workflow_json: Any, settings_from: int
):
    """A new draft row: ``workflow_json`` given; ``workflow_configurations`` and
    ``template_context_variables`` copied from ``settings_from`` (the released
    version — deployment-site settings never travel with a version)."""
    return (
        await session.execute(
            text(
                "INSERT INTO workflow_definitions (workflow_id, workflow_json,"
                " workflow_configurations, template_context_variables, status,"
                " version_number, is_current, created_at)"
                " SELECT :w, CAST(:j AS json), s.workflow_configurations,"
                " s.template_context_variables, 'draft',"
                " (SELECT COALESCE(max(version_number), 0) + 1"
                "  FROM workflow_definitions WHERE workflow_id = :w), false, now()"
                " FROM workflow_definitions AS s WHERE s.id = :s"
                " RETURNING id, version_number"
            ),
            {"w": workflow_id, "j": _dumps(workflow_json), "s": settings_from},
        )
    ).one()


# ── D3 rollback ─────────────────────────────────────────────────────────────

TOOLS_NO_SNAPSHOT = "目標版本沒有工具快照，轉接工具設定維持現值"
TOOLS_REPLACED = (
    "目標版本快照的轉接工具已不是本組織唯一啟用中的轉接工具，轉接工具設定維持現值"
)


@dataclass(frozen=True)
class RollbackResult:
    id: int
    version_number: int
    tools_restored: bool
    tools_reason: str | None
    overwritten_tool_fields: list[str]
    discarded_draft_id: int | None


async def rollback(
    workflow_id: int,
    definition_id: int,
    organization_id: int,
    actor: Actor,
    validate_definition: DefinitionValidator,
    *,
    discard_draft: bool = False,
    expected_draft_id: int | None = None,
) -> RollbackResult:
    """Publish a new version with ``definition_id``'s graph (design D3).

    The target must belong to the workflow (404), have been published (422)
    and not be the released version (409). A draft blocks the rollback unless
    ``discard_draft`` names it (409). Settings come from the released version.
    The tool is restored from the target's snapshot only when that snapshot's
    tool is still the organization's single active transfer tool. One
    transaction, the D1 lock order.
    """
    async with _Transaction() as session:
        workflow = await _lock_workflow(session, workflow_id, organization_id)
        target = await _definition(session, definition_id, workflow_id)
        if target is None:
            raise NotFound("版本不存在")
        if target.published_at is None:
            raise Invalid("只能回退到曾經發布的版本")
        released = await _released(session, workflow)
        if target.id == released.id:
            raise Conflict("目標就是目前的已發布版")
        draft = await _lock_draft(session, workflow_id)
        if draft is not None:
            if not discard_draft:
                raise Conflict("存在未發布的草稿；須明確捨棄草稿才能回退")
            await _discard_draft(session, workflow, draft, expected_draft_id, actor)

        resolved = await _check_content(
            session,
            organization_id,
            workflow_id,
            target.workflow_json,
            validate_definition,
            top_level_whitelist=True,
        )
        snapshot = (
            await session.execute(
                text(
                    "SELECT tool_uuid, config FROM ccp_version_tool_snapshots "
                    "WHERE definition_id = :d"
                ),
                {"d": target.id},
            )
        ).one_or_none()
        tool = None
        restore: dict | None = None
        reason: str | None = TOOLS_NO_SNAPSHOT
        if snapshot is not None:
            tools = await _transfer_tools(session, organization_id)
            if len(tools) == 1 and tools[0].tool_uuid == snapshot.tool_uuid:
                tool, reason = tools[0], None
                try:
                    restore = adm.transfer_speech_layer(
                        _json(snapshot.config), strip_deployment=True
                    )
                except adm.AdmissionRejected as exc:
                    raise Invalid(
                        "目標版本的工具快照不過現行驗證", exc.problems
                    ) from None
            else:
                reason = TOOLS_REPLACED
        refs = host_refs(_json(target.workflow_json))
        if restore is not None:
            refs += transfer_host_refs(restore)
        missing = await _missing_host_material(session, organization_id, refs)
        if missing:
            raise Invalid("目標版本引用的錄音或文件已不存在", missing)

        overwritten: list[str] = []
        override: tuple[str, dict] | None = None
        if tool is not None and restore is not None:
            overwritten = await _write_tool_config(session, tool, restore)
            override = (tool.tool_uuid, restore)

        new = await _insert_definition(
            session, workflow_id, _json(target.workflow_json), released.id
        )
        await _promote(session, workflow_id, new.id)
        try:
            await _snapshot_referenced_tool(
                session,
                organization_id,
                new.id,
                resolved,
                "rollback",
                config_override=override,
            )
        except adm.AdmissionRejected as exc:
            raise Invalid("轉接工具現值不過驗證，無法寫快照", exc.problems) from None
        await _insert_event(
            session,
            workflow_id=workflow_id,
            action="rollback",
            actor=actor,
            from_definition_id=released.id,
            to_definition_id=new.id,
            overwritten=overwritten,
        )
    return RollbackResult(
        id=new.id,
        version_number=new.version_number,
        tools_restored=restore is not None,
        tools_reason=reason,
        overwritten_tool_fields=overwritten,
        discarded_draft_id=draft.id if draft is not None else None,
    )


# ── D2 backfill ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class BackfillResult:
    #: False when the released version already has a snapshot (nothing to do).
    needed: bool
    definition_id: int
    tool_uuid: str | None = None
    reason: str | None = None


async def _released(session, workflow) -> Any:
    row = await _definition(session, workflow.released_definition_id, workflow.id)
    if row is None or row.status != "published":
        raise NotFound("沒有已發布版")
    return row


def _referenced_uuids(workflow_json: Any) -> list[str]:
    """Every tool the graph references (``tool_uuids`` at any depth)."""
    try:
        return adm.tool_refs(_json(workflow_json))
    except adm.AdmissionRejected:
        return []


async def backfill(workflow_id: int, organization_id: int) -> BackfillResult:
    """Snapshot the released version from the tool's current value when it has
    none (versions published before this feature; design D2〈回填〉)."""
    async with _Transaction() as session:
        workflow = await _lock_workflow(session, workflow_id, organization_id)
        released = await _released(session, workflow)
        existing = (
            await session.execute(
                text(
                    "SELECT 1 FROM ccp_version_tool_snapshots WHERE definition_id = :d"
                ),
                {"d": released.id},
            )
        ).first()
        if existing is not None:
            return BackfillResult(needed=False, definition_id=released.id)
        refs = _referenced_uuids(released.workflow_json)
        try:
            tool_uuid = await _snapshot_referenced_tool(
                session,
                organization_id,
                released.id,
                dict.fromkeys(refs, "transfer_call"),
                "backfill",
            )
        except adm.AdmissionRejected as exc:
            raise Invalid("轉接工具現值不過驗證，無法補建快照", exc.problems) from None
        if tool_uuid is None:
            return BackfillResult(
                needed=True,
                definition_id=released.id,
                reason="已發布版未引用唯一一支啟用中的轉接工具",
            )
        await _insert_event(
            session,
            workflow_id=workflow_id,
            action="backfill",
            actor=deploy_actor(),
            to_definition_id=released.id,
        )
    return BackfillResult(needed=True, definition_id=released.id, tool_uuid=tool_uuid)


# ── D5 export ───────────────────────────────────────────────────────────────

EXPORT_FORMAT = "ccp-workflow-export/1"


def canonical_export_bytes(document: dict) -> bytes:
    """The bytes the export hash covers: the document without ``sha256``,
    UTF-8, sorted keys, no whitespace, non-ASCII kept (design D5, r2 R24)."""
    body = {key: value for key, value in document.items() if key != "sha256"}
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def export_sha256(document: dict) -> str:
    return hashlib.sha256(canonical_export_bytes(document)).hexdigest()


def _keyed(value: Any, key: str) -> Iterator[Any]:
    """Every value stored under ``key``, at any depth."""
    if isinstance(value, dict):
        for k, v in value.items():
            if k == key:
                yield v
            yield from _keyed(v, key)
    elif isinstance(value, list):
        for item in value:
            yield from _keyed(item, key)


def mcp_filter_refs(workflow_json: Any) -> list[str]:
    """Tool UUIDs used as ``mcp_tool_filters`` keys (sorted, unique)."""
    refs: set[str] = set()
    for filters in _keyed(workflow_json, "mcp_tool_filters"):
        if filters is None:
            continue
        if not isinstance(filters, dict):
            raise Invalid("內容不過現行驗證", ["節點的 mcp_tool_filters 不是物件"])
        refs.update(filters)
    return sorted(refs)


async def _tool_names(session, organization_id: int, uuids: list[str]) -> dict:
    if not uuids:
        return {}
    rows = (
        await session.execute(
            text(
                "SELECT tool_uuid, name FROM tools "
                "WHERE organization_id = :o AND tool_uuid = ANY(:u)"
            ),
            {"o": organization_id, "u": list(uuids)},
        )
    ).all()
    return {row.tool_uuid: row.name for row in rows}


async def _export_transfer_config(
    session, organization_id: int, target, is_current: bool, transfer_refs: list
) -> dict | None:
    """Speech layer of the managed transfer tool the version references.

    The current released version exports the tool's live value (what calls use
    now); an older version exports its snapshot — what a rollback to it would
    restore — and the live value when it has none (design D3〈產生新版本〉).
    """
    if not transfer_refs:
        return None
    if len(transfer_refs) > 1:
        raise Invalid(
            "版本引用多支轉接工具，無法匯出",
            [f"版本引用 {len(transfer_refs)} 支轉接工具（須至多一支）"],
        )
    tool_uuid = transfer_refs[0]
    config = None
    if not is_current:
        snapshot = (
            await session.execute(
                text(
                    "SELECT config FROM ccp_version_tool_snapshots "
                    "WHERE definition_id = :d AND tool_uuid = :t "
                    "ORDER BY created_at DESC, id DESC LIMIT 1"
                ),
                {"d": target.id, "t": tool_uuid},
            )
        ).one_or_none()
        if snapshot is not None:
            config = _json(snapshot.config)
    if config is None:
        row = (
            await session.execute(
                text(
                    "SELECT definition FROM tools "
                    "WHERE organization_id = :o AND tool_uuid = :t"
                ),
                {"o": organization_id, "t": tool_uuid},
            )
        ).one()
        config = _tool_config(row)
    return adm.transfer_speech_layer(config, strip_deployment=True)


async def export_version(
    workflow_id: int,
    organization_id: int,
    actor: Actor,
    definition_id: int | None = None,
) -> dict:
    """The export file of a published version (default: the current one).

    No ``workflow_configurations`` / ``template_context_variables``; refused
    (422) when the graph fails D6 or the transfer config fails ``shape="tool"``.
    Writes an ``export`` event carrying the file hash.
    """
    async with _Transaction() as session:
        workflow = await _lock_workflow(session, workflow_id, organization_id)
        if definition_id is None:
            target = await _released(session, workflow)
        else:
            target = await _definition(session, definition_id, workflow_id)
            if target is None:
                raise NotFound("版本不存在")
            if target.published_at is None:
                raise Invalid("只能匯出曾經發布的版本")
        workflow_json = _json(target.workflow_json)
        try:
            await adm.check_workflow(organization_id, workflow_json, session=session)
            refs = sorted(
                set(adm.tool_refs(workflow_json)) | set(mcp_filter_refs(workflow_json))
            )
            categories = await adm.resolve_tool_categories(
                organization_id, refs, session=session
            )
            transfer_config = await _export_transfer_config(
                session,
                organization_id,
                target,
                target.id == workflow.released_definition_id,
                sorted(u for u, c in categories.items() if c == "transfer_call"),
            )
        except adm.AdmissionRejected as exc:
            raise Invalid("內容不過現行驗證", exc.problems) from None
        names = await _tool_names(session, organization_id, refs)
        anchor = workflow_json.get("template_version")
        document = {
            "format": EXPORT_FORMAT,
            "workflow_name": workflow.name,
            "version_number": target.version_number,
            "template_anchor": anchor if isinstance(anchor, str) else None,
            "workflow_json": workflow_json,
            "tool_refs": {
                u: {"category": categories[u], "name": names.get(u)} for u in refs
            },
            "transfer_config": transfer_config,
            "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
            # Self-reported and untrusted on import; for humans only.
            "source_host": adm.load().checker.safe_ident(socket.gethostname()),
        }
        document["sha256"] = export_sha256(document)
        await _insert_event(
            session,
            workflow_id=workflow_id,
            action="export",
            actor=actor,
            from_definition_id=target.id,
            source_sha256=document["sha256"],
        )
    return document


# ── D5 import ───────────────────────────────────────────────────────────────

#: Same caps as the editor gateway (``limits.py``: 1 MiB, depth 100;
#: ``admission.py``: 32 tool references).
IMPORT_MAX_BYTES = 1 * 1024 * 1024
IMPORT_MAX_DEPTH = 100
IMPORT_TOO_LARGE = f"匯入檔超過上限（{IMPORT_MAX_BYTES} 位元組）"

EXPORT_KEYS = frozenset(
    {
        "format",
        "workflow_name",
        "version_number",
        "template_anchor",
        "workflow_json",
        "tool_refs",
        "transfer_config",
        "exported_at",
        "source_host",
        "sha256",
    }
)
_EXPORT_REQUIRED = ("format", "workflow_json", "tool_refs", "sha256")
_TOOL_REF_KEYS = frozenset({"category", "name"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")

IMPORT_SOURCE_IMPORT = "import"
IMPORT_SOURCE_TEMPLATE = "template"
_IMPORT_ACTIONS = {
    IMPORT_SOURCE_IMPORT: "import",
    IMPORT_SOURCE_TEMPLATE: "load_template",
}
IMPORT_NOTICE = (
    "文字試問不含附帶的工具設定，發布後才生效；試問抓不到只在特定條件觸發的內容，"
    "請逐行讀過 prompt 差異"
)


class TooLarge(VersionError):
    status = 413


def _depth(value: Any) -> int:
    """Iterative depth (a recursive walk over a hostile document overflows)."""
    depth, frontier = 0, [(value, 1)]
    while frontier:
        node, level = frontier.pop()
        depth = max(depth, level)
        if level > IMPORT_MAX_DEPTH:
            return level
        if isinstance(node, dict):
            frontier.extend((v, level + 1) for v in node.values())
        elif isinstance(node, list):
            frontier.extend((v, level + 1) for v in node)
    return depth


def parse_import(raw: bytes) -> dict:
    """Size, JSON, depth, then the export file's own shape and hash (D5 1–3).

    413 over the gateway caps; 422 for anything that is not an untampered
    ``ccp-workflow-export/1`` file. Names keys only, never values.
    """
    if len(raw) > IMPORT_MAX_BYTES:
        raise TooLarge(IMPORT_TOO_LARGE)
    try:
        document = json.loads(raw.decode("utf-8"))
    except RecursionError:
        raise TooLarge(f"匯入檔巢狀深度超過上限（{IMPORT_MAX_DEPTH}）") from None
    except (UnicodeDecodeError, ValueError):
        raise Invalid("匯入檔不是 UTF-8 JSON") from None
    if _depth(document) > IMPORT_MAX_DEPTH:
        raise TooLarge(f"匯入檔巢狀深度超過上限（{IMPORT_MAX_DEPTH}）")
    if not isinstance(document, dict):
        raise Invalid("匯入檔不是物件")
    ident = adm.load().checker.safe_ident
    extra = sorted(k for k in document if k not in EXPORT_KEYS)
    if extra:
        raise Invalid(
            "匯入檔含不允許的欄位",
            [f"匯入檔含不允許的欄位：{ident(k)}" for k in extra],
        )
    missing = [k for k in _EXPORT_REQUIRED if k not in document]
    if missing:
        raise Invalid("匯入檔缺少欄位", [f"匯入檔缺少欄位：{k}" for k in missing])
    if document["format"] != EXPORT_FORMAT:
        raise Invalid(f"不認得的匯入檔格式（須為 {EXPORT_FORMAT}）")
    sha = document["sha256"]
    if not isinstance(sha, str) or not _SHA256_RE.match(sha):
        raise Invalid("匯入檔的 sha256 不是 64 位小寫十六進位")
    if not hmac.compare_digest(sha, export_sha256(document)):
        raise Invalid("匯入檔內容與 sha256 不符")
    if not isinstance(document["workflow_json"], dict):
        raise Invalid("匯入檔的 workflow_json 不是物件")
    refs = document["tool_refs"]
    if not isinstance(refs, dict):
        raise Invalid("匯入檔的 tool_refs 不是物件")
    if len(refs) > adm.MAX_TOOL_REFS:
        raise TooLarge(
            f"匯入檔的工具引用數超過上限（{len(refs)} > {adm.MAX_TOOL_REFS}）"
        )
    for value in refs.values():
        if not isinstance(value, dict) or set(value) != _TOOL_REF_KEYS:
            stray = (
                sorted(set(value) - _TOOL_REF_KEYS) if isinstance(value, dict) else []
            )
            raise Invalid(
                "匯入檔的 tool_refs 形狀不符",
                [
                    f"tool_refs 的項目只能有 category 與 name（多出：{ident(k)}）"
                    for k in stray
                ]
                or ["tool_refs 的項目只能有 category 與 name"],
            )
    config = document.get("transfer_config")
    if config is not None and not isinstance(config, dict):
        raise Invalid("匯入檔的 transfer_config 不是物件")
    return document


async def _map_tools(session, organization_id: int, document: dict) -> dict[str, str]:
    """Source tool UUID → this organization's tool, by category (D5 step 4).

    ``transfer_call`` → the single active managed transfer tool; ``mcp`` → the
    single active kb tool (restricted, one fixed definition); ``end_call`` →
    the active ``end_call`` tool of the same name. Anything else, or no single
    match, is refused naming the tool.
    """
    ident = adm.load().checker.safe_ident
    workflow_json = document["workflow_json"]
    try:
        used = set(adm.tool_refs(workflow_json)) | set(mcp_filter_refs(workflow_json))
    except adm.AdmissionRejected as exc:
        raise Invalid("內容不過現行驗證", exc.problems) from None
    refs: dict = document["tool_refs"]
    unlisted = sorted(used - set(refs))
    if unlisted:
        raise Invalid(
            "匯入檔的節點引用了 tool_refs 未列出的工具",
            [f"未列於 tool_refs 的工具引用 {len(unlisted)} 個"],
        )
    if document.get("transfer_config") is not None and not any(
        str(r.get("category")).casefold() == "transfer_call" for r in refs.values()
    ):
        raise Invalid("transfer_config 只接受轉接工具，但匯入檔未引用轉接工具")

    async def single(sql: str, **params) -> list[str]:
        rows = await session.execute(text(sql), {"o": organization_id, **params})
        return [r.tool_uuid for r in rows]

    mapping: dict[str, str] = {}
    problems: list[str] = []
    for source, ref in sorted(refs.items()):
        category = str(ref.get("category")).casefold()
        name = ref.get("name")
        label = f"工具〈{ident(name) if isinstance(name, str) else '?'}〉（{ident(category)}）"
        if category == "transfer_call":
            found = [
                r.tool_uuid for r in await _transfer_tools(session, organization_id)
            ]
        elif category == "mcp":
            found = await single(
                "SELECT tool_uuid FROM tools WHERE organization_id = :o"
                " AND category = 'mcp' AND status = 'active' ORDER BY id"
            )
        elif category == "end_call":
            if not isinstance(name, str) or not name:
                problems.append(f"{label}：end_call 工具須有名稱才能對應")
                continue
            found = await single(
                "SELECT tool_uuid FROM tools WHERE organization_id = :o"
                " AND category = 'end_call' AND status = 'active' AND name = :n"
                " ORDER BY id",
                n=name,
            )
            if not found:
                problems.append(f"目標主機缺少 end_call 工具〈{ident(name)}〉")
                continue
        else:
            problems.append(f"{label}：只接受轉接、知識檢索與結束通話工具")
            continue
        if len(found) != 1:
            problems.append(
                f"{label}：目標主機須恰有一支對應工具（目前 {len(found)} 支）"
            )
            continue
        mapping[source] = found[0]
    if problems:
        raise Invalid("匯入檔的工具無法對應到本機", problems)
    return mapping


def _renumber(value: Any, mapping: dict[str, str]) -> Any:
    """``tool_uuids`` entries and ``mcp_tool_filters`` keys → target UUIDs."""
    if isinstance(value, list):
        return [_renumber(v, mapping) for v in value]
    if not isinstance(value, dict):
        return value
    out: dict = {}
    for key, item in value.items():
        if key == "tool_uuids" and isinstance(item, list):
            out[key] = list(dict.fromkeys(mapping.get(u, u) for u in item))
        elif key == "mcp_tool_filters" and isinstance(item, dict):
            out[key] = {
                mapping.get(k, k): _renumber(v, mapping) for k, v in item.items()
            }
        else:
            out[key] = _renumber(item, mapping)
    return out


#: Node / edge fields shown in the import review diff (G10): everything that
#: changes what the AI says, extracts or how it routes — including the
#: after-hours opening and what follows it (a template without them would
#: otherwise drop them on publish unseen: 7.3 MED-1).
_NODE_REVIEW_FIELDS = (
    "name",
    "prompt",
    "greeting",
    "closed_greeting",
    "closed_action",
    "extraction_prompt",
    "extraction_variables",
)
_EDGE_REVIEW_FIELDS = ("transition_speech", "condition", "label")
TOOL_REFS_LABEL = "工具引用"


def _review_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _node_tool_refs(data: dict) -> list[str]:
    """Tool UUIDs a node references (``tool_uuids`` and ``mcp_tool_filters`` keys)."""
    refs: set[str] = set()
    uuids = data.get("tool_uuids")
    if isinstance(uuids, list):
        refs.update(str(u) for u in uuids)
    filters = data.get("mcp_tool_filters")
    if isinstance(filters, dict):
        refs.update(str(u) for u in filters)
    return sorted(refs)


def _speech_texts(workflow_json: Any) -> dict[str, str]:
    """Reviewed text per node / edge field, and each node's tool references one
    per line, for the full-text diff."""
    ident = adm.load().checker.safe_ident
    texts: dict[str, str] = {}
    graph = workflow_json if isinstance(workflow_json, dict) else {}
    for kind, items, fields in (
        ("節點", graph.get("nodes") or [], _NODE_REVIEW_FIELDS),
        ("連線", graph.get("edges") or [], _EDGE_REVIEW_FIELDS),
    ):
        for item in items:
            data = item.get("data") if isinstance(item, dict) else None
            if not isinstance(data, dict):
                continue
            where = f"{kind} {ident(str(item.get('id')))} 的"
            for field in fields:
                rendered = _review_text(data.get(field))
                if rendered is not None:
                    texts[f"{where} {field}"] = rendered
            if kind == "節點":
                refs = _node_tool_refs(data)
                if refs:
                    texts[f"{where}{TOOL_REFS_LABEL}"] = "\n".join(refs)
    return texts


def prompt_diff(released_json: Any, draft_json: Any) -> list[dict]:
    """Full-text unified diff of every reviewed text (see :func:`_speech_texts`)
    that differs; tool references show as added / removed lines."""
    old, new = _speech_texts(released_json), _speech_texts(draft_json)
    diffs = []
    for where in sorted(set(old) | set(new)):
        before, after = old.get(where, ""), new.get(where, "")
        if before == after:
            continue
        lines_before, lines_after = before.splitlines(), after.splitlines()
        diff = difflib.unified_diff(
            lines_before,
            lines_after,
            fromfile="已發布版",
            tofile="匯入草稿",
            lineterm="",
            n=max(len(lines_before), len(lines_after)),
        )
        diffs.append({"where": where, "diff": "\n".join(diff)})
    return diffs


_SUMMARY_LENGTH = 120


def _summary(value: Any) -> str:
    rendered = json.dumps(value, ensure_ascii=False)
    if len(rendered) > _SUMMARY_LENGTH:
        return rendered[: _SUMMARY_LENGTH - 1] + "…"
    return rendered


def tool_diff(live: dict, attached: dict) -> list[dict]:
    """Speech-layer fields where the attached config differs from the live tool."""
    current, imported = _speech_layer_lenient(live), _speech_layer_lenient(attached)
    return [
        {
            "field": field,
            "current": _summary(current.get(field)),
            "imported": _summary(imported.get(field)),
        }
        for field in changed_fields(live, attached)
    ]


@dataclass(frozen=True)
class ImportResult:
    definition_id: int
    version_number: int
    discarded_draft_id: int | None
    tool_diff: list[dict]
    prompt_diff: list[dict]


async def import_version(
    workflow_id: int,
    organization_id: int,
    actor: Actor,
    document: dict,
    *,
    discard_draft: bool = False,
    expected_draft_id: int | None = None,
    source: str = IMPORT_SOURCE_IMPORT,
) -> ImportResult:
    """Create a draft from a parsed export file (:func:`parse_import`; D5 4–8).

    Host-bound references are refused; tools are mapped by category and
    renumbered; the graph passes D6 with the top-level whitelist and the
    transfer config passes ``TransferCallConfig`` + ``shape="tool"``. The draft
    takes the released version's settings; the transfer config waits in
    ``ccp_draft_tool_configs`` until publish. Under the workflow row lock, so
    it serialises with publish, rollback and discard.
    """
    workflow_json = document["workflow_json"]
    transfer_config = document.get("transfer_config")
    host = host_refs(workflow_json) + transfer_host_refs(transfer_config)
    if host:
        raise Invalid(
            "匯入檔引用只在來源主機有效的素材",
            list(
                dict.fromkeys(
                    f"{r.where} 只在來源主機有效（錄音與文件在本機另建）" for r in host
                )
            ),
        )
    attached = None
    if transfer_config is not None:
        try:
            attached = adm.transfer_speech_layer(
                transfer_config, strip_deployment=False
            )
        except adm.AdmissionRejected as exc:
            raise Invalid("附帶的轉接工具設定不過驗證", exc.problems) from None

    async with _Transaction() as session:
        workflow = await _lock_workflow(session, workflow_id, organization_id)
        released = await _released(session, workflow)
        draft = await _lock_draft(session, workflow_id)
        if draft is not None:
            if not discard_draft:
                raise Conflict("已有未發布的草稿；須明確捨棄草稿才能匯入")
            await _discard_draft(session, workflow, draft, expected_draft_id, actor)
        mapping = await _map_tools(session, organization_id, document)
        mapped = _renumber(workflow_json, mapping)
        try:
            await adm.check_workflow(
                organization_id, mapped, session=session, top_level_whitelist=True
            )
        except adm.AdmissionRejected as exc:
            raise Invalid("內容不過現行驗證", exc.problems) from None

        new = await _insert_definition(session, workflow_id, mapped, released.id)
        await _sync_workflow_columns(session, workflow_id, new.id)
        diff_tools: list[dict] = []
        if attached is not None:
            await session.execute(
                text(
                    "INSERT INTO ccp_draft_tool_configs (definition_id, config,"
                    " source, source_sha256) VALUES (:d, CAST(:c AS jsonb), :s, :sha)"
                ),
                {
                    "d": new.id,
                    "c": _dumps(attached),
                    "s": source,
                    "sha": document["sha256"],
                },
            )
            tools = await _transfer_tools(session, organization_id)
            if len(tools) == 1:
                diff_tools = tool_diff(_tool_config(tools[0]), attached)
        await _insert_event(
            session,
            workflow_id=workflow_id,
            action=_IMPORT_ACTIONS[source],
            actor=actor,
            from_definition_id=released.id,
            to_definition_id=new.id,
            source_sha256=document["sha256"],
        )
    return ImportResult(
        definition_id=new.id,
        version_number=new.version_number,
        discarded_draft_id=draft.id if draft is not None else None,
        tool_diff=diff_tools,
        prompt_diff=prompt_diff(_json(released.workflow_json), mapped),
    )


# ── reads: /released (D9) and version-meta (D10) ────────────────────────────


async def _workflow_row(session, workflow_id: int, organization_id: int):
    """The workflow, organization-filtered, without a lock (read-only paths)."""
    row = (
        await session.execute(
            text(
                "SELECT id, name, released_definition_id FROM workflows "
                "WHERE id = :w AND organization_id = :o"
            ),
            {"w": workflow_id, "o": organization_id},
        )
    ).one_or_none()
    if row is None:
        raise NotFound("工作流不存在")
    return row


async def released(workflow_id: int, organization_id: int) -> dict:
    """What the drift check reads (design D9〈讀取〉, r3 S10): the released
    ``workflow_json``, its tool snapshots and the latest version event — never
    ``workflow_configurations`` or ``template_context_variables``."""
    async with db_client.async_session() as session:
        workflow = await _workflow_row(session, workflow_id, organization_id)
        definition = await _released(session, workflow)
        snapshots = (
            await session.execute(
                text(
                    "SELECT tool_uuid, config, origin, created_at "
                    "FROM ccp_version_tool_snapshots WHERE definition_id = :d "
                    "ORDER BY created_at, id"
                ),
                {"d": definition.id},
            )
        ).all()
        event = (
            await session.execute(
                text(
                    "SELECT action, actor, actor_channel, from_definition_id,"
                    " to_definition_id, created_at FROM ccp_version_events "
                    "WHERE workflow_id = :w ORDER BY created_at DESC, id DESC LIMIT 1"
                ),
                {"w": workflow_id},
            )
        ).one_or_none()
    return {
        "definition_id": definition.id,
        "version_number": definition.version_number,
        "workflow_json": _json(definition.workflow_json),
        "tool_snapshots": [
            {
                "tool_uuid": s.tool_uuid,
                "config": _json(s.config),
                "origin": s.origin,
                "created_at": s.created_at,
            }
            for s in snapshots
        ],
        "last_event": None
        if event is None
        else {
            "action": event.action,
            "actor": event.actor,
            "actor_channel": event.actor_channel,
            "from_definition_id": event.from_definition_id,
            "to_definition_id": event.to_definition_id,
            "created_at": event.created_at,
        },
    }


SNAPSHOT_NONE = "none"


@dataclass(frozen=True)
class VersionMetaRow:
    definition_id: int
    version_number: int
    status: str
    snapshot_origin: str
    snapshot_tool_uuid: str | None
    #: Speech-layer field names where the snapshot differs from the managed
    #: transfer tool's live value; None when not comparable (no snapshot, or
    #: the snapshot's tool is not the organization's single active one).
    differing_fields: list[str] | None


@dataclass(frozen=True)
class VersionMeta:
    draft_id: int | None
    transfer_tool_uuid: str | None
    #: Active workflows of the organization referencing the managed transfer
    #: tool (released version or the live columns); None without one tool.
    transfer_tool_workflow_count: int | None
    versions: list[VersionMetaRow]
    #: The draft carries a transfer config that its publish applies (G11).
    draft_has_attached_tool_config: bool = False
    #: Speech-layer field names that publish would change on the managed tool
    #: (the attached config's own fields when there is no single such tool).
    draft_attached_tool_fields: list[str] = dataclasses.field(default_factory=list)


async def _referencing_workflow_count(
    session, organization_id: int, tool_uuid: str
) -> int:
    # Released version and the workflows table's live column (the call path
    # reads the latter, r2 G3); ``tool_uuids`` at any depth.
    path = "$.**.tool_uuids[*] ? (@ == $u)"
    return (
        await session.execute(
            text(
                "SELECT count(*) FROM workflows AS w "
                "LEFT JOIN workflow_definitions AS d "
                "ON d.id = w.released_definition_id "
                "WHERE w.organization_id = :o AND w.status = 'active' AND ("
                " jsonb_path_exists(COALESCE(d.workflow_json::jsonb, '{}'),"
                "  CAST(:p AS jsonpath), jsonb_build_object('u', CAST(:u AS text)))"
                " OR jsonb_path_exists(COALESCE(w.workflow_definition::jsonb, '{}'),"
                "  CAST(:p AS jsonpath), jsonb_build_object('u', CAST(:u AS text))))"
            ),
            {"o": organization_id, "u": tool_uuid, "p": path},
        )
    ).scalar_one()


async def version_meta(
    workflow_id: int,
    organization_id: int,
    *,
    limit: int | None = None,
    offset: int = 0,
) -> VersionMeta:
    """Per-version snapshot metadata for the editor's version panel (D10).

    Rows and paging match upstream ``GET /workflow/{id}/versions`` (same order,
    ``limit``/``offset`` in SQL, rows without a version number dropped), so the
    panel can join the two pages by definition id. Field names only, no values.
    """
    async with db_client.async_session() as session:
        await _workflow_row(session, workflow_id, organization_id)
        sql = (
            "SELECT id, version_number, status FROM workflow_definitions "
            "WHERE workflow_id = :w AND status IN ('published', 'draft', 'archived') "
            "ORDER BY version_number DESC"
        )
        params: dict[str, Any] = {"w": workflow_id}
        if offset:
            sql += " OFFSET :off"
            params["off"] = offset
        if limit is not None:
            sql += " LIMIT :lim"
            params["lim"] = limit
        rows = [
            r
            for r in (await session.execute(text(sql), params)).all()
            if r.version_number is not None
        ]
        ids = [r.id for r in rows]
        snapshots = {
            s.definition_id: s
            for s in (
                await session.execute(
                    text(
                        "SELECT DISTINCT ON (definition_id) definition_id, tool_uuid,"
                        " config, origin FROM ccp_version_tool_snapshots "
                        "WHERE definition_id = ANY(:ids) "
                        "ORDER BY definition_id, created_at DESC, id DESC"
                    ),
                    {"ids": ids},
                )
            ).all()
        }
        draft = (
            await session.execute(
                text(
                    "SELECT id FROM workflow_definitions "
                    "WHERE workflow_id = :w AND status = 'draft'"
                ),
                {"w": workflow_id},
            )
        ).scalar_one_or_none()
        attached = (
            (
                await session.execute(
                    text(
                        "SELECT config FROM ccp_draft_tool_configs "
                        "WHERE definition_id = :d"
                    ),
                    {"d": draft},
                )
            ).one_or_none()
            if draft is not None
            else None
        )
        tools = (
            await session.execute(
                text(
                    "SELECT tool_uuid, definition FROM tools WHERE organization_id = :o"
                    " AND category = 'transfer_call' AND status = 'active'"
                ),
                {"o": organization_id},
            )
        ).all()
        managed = tools[0] if len(tools) == 1 else None
        count = (
            await _referencing_workflow_count(
                session, organization_id, managed.tool_uuid
            )
            if managed is not None
            else None
        )
    live = _tool_config(managed) if managed is not None else None
    attached_fields: list[str] = []
    if attached is not None:
        attached_config = _json(attached.config)
        attached_config = attached_config if isinstance(attached_config, dict) else {}
        attached_fields = (
            changed_fields(live, attached_config)
            if live is not None
            else sorted(_speech_layer_lenient(attached_config))
        )
    versions = []
    for r in rows:
        snap = snapshots.get(r.id)
        comparable = snap is not None and managed is not None
        comparable = comparable and snap.tool_uuid == managed.tool_uuid
        versions.append(
            VersionMetaRow(
                definition_id=r.id,
                version_number=r.version_number,
                status=r.status,
                snapshot_origin=snap.origin if snap is not None else SNAPSHOT_NONE,
                snapshot_tool_uuid=snap.tool_uuid if snap is not None else None,
                differing_fields=changed_fields(_json(snap.config), live)
                if comparable
                else None,
            )
        )
    return VersionMeta(
        draft_id=draft,
        transfer_tool_uuid=managed.tool_uuid if managed is not None else None,
        transfer_tool_workflow_count=count,
        versions=versions,
        draft_has_attached_tool_config=attached is not None,
        draft_attached_tool_fields=attached_fields,
    )

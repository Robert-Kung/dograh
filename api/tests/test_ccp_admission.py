"""g2-single-source-console task 1.3: ``api/services/ccp/admission.py`` (design D6).

Runs against the real shared validator. It lives in the platform repo and is
bind-mounted at ``/opt/platform/``; without it (this fork's own CI) the module
skips, like the other shared-artifact tests (``support/platform_artifacts.py``).
"""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from api.db.models import OrganizationModel, UserModel
from api.services.ccp import admission as adm
from api.tests.support.platform_artifacts import (
    requires_ccp_validator,
    validator_env,
)

pytestmark = requires_ccp_validator

VECTORS = json.loads(
    (Path(__file__).parent / "support" / "ccp_tool_category_vectors.json").read_text(
        encoding="utf-8"
    )
)

TRANSFER = "11111111-1111-4111-8111-111111111111"
KB = "33333333-3333-4333-8333-333333333333"
END_CALL = "22222222-2222-4222-8222-222222222222"
HTTP_API = "44444444-4444-4444-8444-444444444444"

#: Stored shape of the delivered reception graph: bare UUIDs and an
#: ``mcp_tool_filters`` keyed by the kb tool's UUID, plus the template anchor.
RECEPTION = {
    "nodes": [
        {
            "id": "reception",
            "type": "startCall",
            "position": {"x": 0, "y": 0},
            "data": {
                "name": "Reception",
                "prompt": "你是 AI 接待員。",
                "is_start": True,
                "greeting_type": "text",
                "greeting": "您好",
                "allow_interrupt": True,
                "add_global_prompt": False,
                "tool_uuids": [TRANSFER, KB],
                "mcp_tool_filters": {KB: ["search_knowledge"]},
            },
        },
        {
            "id": "farewell",
            "type": "endCall",
            "position": {"x": 0, "y": 240},
            "data": {
                "name": "Farewell",
                "prompt": "道別",
                "is_end": True,
                "allow_interrupt": False,
                "add_global_prompt": False,
            },
        },
    ],
    "edges": [
        {
            "id": "e",
            "source": "reception",
            "target": "farewell",
            "data": {"label": "End", "condition": "done"},
        }
    ],
    "template_version": "reception@5",
}

#: Tools-table value of the managed transfer tool after W3a: the six
#: deployment keys present and null (services/editor-gateway/tests/db_shapes.py).
DB_TRANSFER_CONFIG = {
    "destination": None,
    "messageType": "custom",
    "customMessage": "好的，正在為您轉接真人客服，請稍候。",
    "audioRecordingId": None,
    "timeout": 30,
    "schedule": None,
    "afterHoursAction": "back_to_ai",
    "afterHoursMessage": "目前是非營業時間。",
    "alternateDestination": None,
    "transferFailedMessage": "轉接暫時沒有成功。",
    "transferUnavailableMessage": "真人客服目前無法接聽。",
    "unavailableAnnounceLimit": 2,
    "queueHealthUrl": None,
    "queueHealthToken": None,
    "queueHealthTimeoutSeconds": None,
    "queueHealthCacheTtlSeconds": None,
}


@pytest.fixture(autouse=True)
def _delivered_validator(monkeypatch):
    for key, value in validator_env().items():
        monkeypatch.setenv(key, value)
    adm.reset_cache()
    yield
    adm.reset_cache()


@pytest.fixture
async def orgs(async_session, db_session):
    """Own and other organization with the vector tools inserted."""
    own = OrganizationModel(provider_id=f"ccp-adm-own-{uuid.uuid4().hex[:8]}")
    other = OrganizationModel(provider_id=f"ccp-adm-other-{uuid.uuid4().hex[:8]}")
    async_session.add_all([own, other])
    await async_session.flush()
    user = UserModel(
        provider_id=f"ccp-adm-u-{uuid.uuid4().hex[:8]}", selected_organization_id=own.id
    )
    async_session.add(user)
    await async_session.flush()
    for tool in VECTORS["tools"]:
        await async_session.execute(
            text(
                "INSERT INTO tools (tool_uuid, organization_id, name, category, status,"
                " definition, created_by, created_at, updated_at) VALUES (:u, :o, :n,"
                " CAST(:c AS tool_category), CAST(:s AS tool_status), CAST(:d AS json),"
                " :by, now(), now())"
            ),
            {
                "u": tool["uuid"],
                "o": own.id if tool["org"] == "own" else other.id,
                "n": f"t_{tool['category']}",
                "c": tool["category"],
                "s": tool["status"],
                "d": json.dumps({"type": tool["category"], "config": {}}),
                "by": user.id,
            },
        )
    await async_session.flush()
    return own.id, other.id


def _refs(case) -> list[str]:
    if "refs_generate" in case:
        return sorted(str(uuid.uuid4()) for _ in range(case["refs_generate"]))
    return sorted(set(case["refs"]))


# ── shared vectors with the gateway's _resolve_categories ──────────────────


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
async def test_category_resolution_matches_the_shared_vectors(
    case, orgs, async_session
):
    own, _other = orgs
    refs = _refs(case)
    expect = case["expect"]
    try:
        resolved = await adm.resolve_tool_categories(own, refs, session=async_session)
    except adm.AdmissionRejected:
        resolved = None
    assert resolved == expect["resolved"]
    if resolved is None:
        verdict = "reject"
    else:
        v = adm.load()
        problems = v.checker.check_tool_categories(
            v.scope, [resolved[u] for u in refs], "t"
        )
        verdict = "reject" if problems else "accept"
    assert verdict == expect["verdict"]


# ── workflow content ───────────────────────────────────────────────────────


async def test_reception_with_bare_uuids_and_mcp_filters_passes(orgs, async_session):
    own, _ = orgs
    resolved = await adm.check_workflow(
        own, copy.deepcopy(RECEPTION), session=async_session, top_level_whitelist=True
    )
    assert resolved == {TRANSFER: "transfer_call", KB: "mcp"}


def test_check_definition_would_reject_the_same_stored_content():
    """Why the fix matters (r2 G1): the version-file entry point refuses bare
    UUIDs, so routing stored content through it turns the positive case red."""
    v = adm.load()
    problems = v.checker.check_definition(
        v.scope,
        {"name": "r", "workflow_definition": copy.deepcopy(RECEPTION)},
        "t",
        mode="post-substitution",
    )
    assert problems


def _with_node(node: dict) -> dict:
    graph = copy.deepcopy(RECEPTION)
    graph["nodes"].append(node)
    return graph


@pytest.mark.parametrize(
    ("graph", "needle"),
    [
        (_with_node({"id": "w", "type": "webhook", "data": {"name": "W"}}), "webhook"),
        ({"nodes": {"0": {"type": "startCall"}}, "edges": []}, "nodes"),
        (
            _with_node(
                {
                    "id": "a",
                    "type": "agentNode",
                    "data": {
                        "name": "A",
                        "prompt": "p",
                        "nested": {"pre_call_fetch_url": "http://x/"},
                    },
                }
            ),
            "pre_call_fetch_url",
        ),
    ],
    ids=["webhook node", "nodes not a list", "nested pre_call_fetch_url"],
)
async def test_workflow_rejections(graph, needle, orgs, async_session):
    own, _ = orgs
    with pytest.raises(adm.AdmissionRejected) as info:
        await adm.check_workflow(own, graph, session=async_session)
    assert needle in str(info.value)


async def test_reference_to_blocked_category_tool_is_rejected(orgs, async_session):
    own, _ = orgs
    graph = copy.deepcopy(RECEPTION)
    graph["nodes"][0]["data"]["tool_uuids"].append(HTTP_API)
    with pytest.raises(adm.AdmissionRejected) as info:
        await adm.check_workflow(own, graph, session=async_session)
    assert "封鎖清單" in str(info.value)


async def test_top_level_whitelist(orgs, async_session):
    own, _ = orgs
    graph = copy.deepcopy(RECEPTION)
    graph["node_summaries"] = {}
    await adm.check_workflow(own, graph, session=async_session)
    with pytest.raises(adm.AdmissionRejected) as info:
        await adm.check_workflow(
            own, graph, session=async_session, top_level_whitelist=True
        )
    assert "node_summaries" in str(info.value)


# ── transfer tool config ───────────────────────────────────────────────────


def test_tool_value_with_null_deployment_keys_yields_a_clean_speech_layer():
    clean = adm.transfer_speech_layer(dict(DB_TRANSFER_CONFIG), strip_deployment=True)
    assert not set(adm.DEPLOYMENT_KEYS) & set(clean)
    assert clean["transferFailedMessage"] == "轉接暫時沒有成功。"


def test_attached_config_with_a_deployment_key_is_rejected_by_name():
    with pytest.raises(adm.AdmissionRejected) as info:
        adm.transfer_speech_layer(dict(DB_TRANSFER_CONFIG), strip_deployment=False)
    assert "destination" in str(info.value)


def test_missing_transfer_failed_message_is_rejected():
    config = dict(DB_TRANSFER_CONFIG)
    config.pop("transferFailedMessage")
    with pytest.raises(adm.AdmissionRejected) as info:
        adm.transfer_speech_layer(config, strip_deployment=True)
    assert "transferFailedMessage" in str(info.value)


def test_bare_config_without_definition_envelope_is_rejected():
    config = {
        k: v for k, v in DB_TRANSFER_CONFIG.items() if k not in adm.DEPLOYMENT_KEYS
    }
    with pytest.raises(adm.AdmissionRejected):
        adm.check_tool_body(config)
    adm.check_tool_body({"definition": {"type": "transfer_call", "config": config}})


@pytest.mark.parametrize(
    ("patch", "needle"),
    [
        # tasks.md lists "whole week blank"; the shared validator accepts empty
        # days by design (dograh-feature-scope spec: 含空段的合法週表), so the
        # rejected schedule case here is a malformed segment instead.
        ({"schedule": {"tz": "Asia/Taipei", "mon": [["9:00"]]}}, "schedule"),
        ({"timeout": 999}, "timeout"),
        ({"unavailableAnnounceLimit": 11}, "unavailableAnnounceLimit"),
    ],
    ids=[
        "malformed schedule segment",
        "seconds out of range",
        "announce limit out of range",
    ],
)
def test_tool_value_rejections(patch, needle):
    with pytest.raises(adm.AdmissionRejected) as info:
        adm.transfer_speech_layer(
            {**DB_TRANSFER_CONFIG, **patch}, strip_deployment=True
        )
    assert needle in str(info.value)


# ── availability ───────────────────────────────────────────────────────────


def test_missing_validator_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setenv(adm.VALIDATOR_ENV, str(tmp_path / "absent.py"))
    adm.reset_cache()
    with pytest.raises(adm.ValidatorUnavailable):
        adm.load()


def test_unreadable_scope_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setenv(adm.SCOPE_ENV, str(tmp_path / "absent.json"))
    adm.reset_cache()
    with pytest.raises(adm.ValidatorUnavailable):
        adm.load()

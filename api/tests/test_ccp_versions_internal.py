"""g2-single-source-console tasks 2.2, 2.5, 2.6, 2.7: internal ccp version routes
(``/api/v1/internal/ccp-versions/…``; design D2〈回填〉, D5, D9〈讀取〉).

Committed data on the test engine (``support/ccp_versions_world.py``).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.services.ccp import admission as adm
from api.services.ccp import versioning as ver
from api.tests.support.ccp_versions_world import TRANSFER_SPEECH, World, reception
from api.tests.support.platform_artifacts import requires_ccp_validator, validator_env

pytestmark = requires_ccp_validator

BASE = "/api/v1/internal/ccp-versions/workflows"
SECRET = "test-ccp-versions-secret-0123456789abcdef"


@pytest.fixture
async def world(test_engine, monkeypatch):
    for key, value in validator_env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CCP_VERSIONS_SECRET", SECRET)
    adm.reset_cache()
    maker = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(db_client, "async_session", maker)
    w = World(maker)
    yield w
    await w.cleanup()
    adm.reset_cache()


@pytest.fixture
async def first(world, monkeypatch):
    """The first tenant with a published reception workflow, plus a second tenant."""
    org = await world.org()
    await world.tenant(org)
    other = await world.org()
    await world.tenant(other)
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(org.id))
    wf = await world.workflow(org)
    other_wf = await world.workflow(other)
    return org, wf, other, other_wf


@asynccontextmanager
async def _client():
    from api.app import app

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


def _h(org_id, secret=SECRET, **extra):
    headers = {"X-CCP-Organization-Id": str(org_id)}
    if secret is not None:
        headers["X-Dograh-Ccp-Versions-Secret"] = secret
    headers.update(extra)
    return headers


# ── 2.2 backfill ───────────────────────────────────────────────────────────


async def test_backfill_writes_once_and_rerun_does_not_duplicate(first, world):
    org, wf, _, _ = first
    released = (
        await world.one(
            "SELECT released_definition_id AS d FROM workflows WHERE id = :w", w=wf
        )
    ).d
    async with _client() as c:
        first_run = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
        second_run = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))

    assert first_run.status_code == 200, first_run.text
    assert first_run.json()["backfilled"] is True
    assert second_run.status_code == 204, second_run.text
    snaps = await world.rows(
        "SELECT origin, config FROM ccp_version_tool_snapshots WHERE definition_id = :d",
        d=released,
    )
    assert [s.origin for s in snaps] == ["backfill"]
    assert not set(adm.DEPLOYMENT_KEYS) & set(snaps[0].config)
    events = await world.rows(
        "SELECT action, actor_channel FROM ccp_version_events WHERE workflow_id = :w",
        w=wf,
    )
    assert [(e.action, e.actor_channel) for e in events] == [("backfill", "deploy")]


async def test_backfill_skips_a_version_already_snapshotted_at_publish(first, world):
    org, wf, _, _ = first
    await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="v2")
    )
    await ver.publish_draft(wf, org.id, ver.SERVICE_ACTOR, _ok)
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
    assert response.status_code == 204


async def _ok(_definition, _workflow_id):
    return []


@pytest.mark.parametrize(
    ("secret", "code"), [(None, 403), ("wrong", 403)], ids=["missing", "wrong"]
)
async def test_backfill_needs_the_secret(first, secret, code):
    org, wf, _, _ = first
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id, secret))
    assert response.status_code == code


async def test_backfill_with_the_service_secret_unset_is_503(first, monkeypatch):
    org, wf, _, _ = first
    monkeypatch.delenv("CCP_VERSIONS_SECRET")
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
    assert response.status_code == 503


async def test_first_tenant_unset_is_503(first, monkeypatch):
    org, wf, _, _ = first
    monkeypatch.delenv("CCP_FIRST_TENANT_ORGANIZATION_ID")
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
    assert response.status_code == 503


async def test_other_tenant_and_other_workflow_are_404(first):
    org, _wf, other, other_wf = first
    async with _client() as c:
        as_other = await c.post(f"{BASE}/{other_wf}/backfill", headers=_h(other.id))
        foreign = await c.post(f"{BASE}/{other_wf}/backfill", headers=_h(org.id))
    assert as_other.status_code == 404
    assert foreign.status_code == 404


async def test_an_organization_that_is_not_a_tenant_is_404(first, world):
    """S8: a non-tenant organization answers like any workflow it does not own,
    not 403 ``tenant_unknown`` (no tenant-or-not oracle)."""
    _org, _wf, _other, _other_wf = first
    stranger = await world.org()
    stranger_wf = await world.workflow(stranger)
    async with _client() as c:
        response = await c.post(
            f"{BASE}/{stranger_wf}/backfill", headers=_h(stranger.id)
        )
    assert response.status_code == 404
    assert "tenant" not in response.text


async def test_backfill_without_transfer_reference_reports_reason(world, monkeypatch):
    org = await world.org()
    await world.tenant(org)
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(org.id))
    graph = reception(org.tools["kb"])
    wf = await world.workflow(org, graph)
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
    assert response.status_code == 200
    assert response.json()["backfilled"] is False


# ── 2.5 export ─────────────────────────────────────────────────────────────

SECRETS = ("sk-llm-SECRET-0001", "ticket-SECRET-0002", "tcv-SECRET-0003")


async def _released_id(world, wf) -> int:
    row = await world.one(
        "SELECT released_definition_id AS d FROM workflows WHERE id = :w", w=wf
    )
    return row.d


async def _set_configurations(world, wf) -> None:
    """Model and ticket keys in the deployment settings of every version."""
    configurations = json.dumps(
        {
            "model_configuration": {"llm": {"provider": "x", "api_key": SECRETS[0]}},
            "ticket_service": {"api_key": SECRETS[1]},
        }
    )
    tcv = json.dumps({"tenant_token": SECRETS[2]})
    async with world.maker() as s:
        for table, key in (
            ("workflow_definitions", "workflow_id"),
            ("workflows", "id"),
        ):
            await s.execute(
                text(
                    f"UPDATE {table} SET workflow_configurations = CAST(:c AS json)"
                    f" WHERE {key} = :w"
                ),
                {"c": configurations, "w": wf},
            )
        await s.execute(
            text(
                "UPDATE workflows SET template_context_variables = CAST(:t AS json)"
                " WHERE id = :w"
            ),
            {"t": tcv, "w": wf},
        )
        await s.commit()


async def test_export_carries_no_workflow_settings_or_keys(first, world):
    org, wf, _, _ = first
    await _set_configurations(world, wf)
    async with _client() as c:
        response = await c.get(f"{BASE}/{wf}/export", headers=_h(org.id))

    assert response.status_code == 200, response.text
    document = response.json()
    assert set(document) == {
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
    assert document["format"] == "ccp-workflow-export/1"
    assert document["template_anchor"] == "reception@5"
    for leaked in (*SECRETS, "workflow_configurations", "template_context_variables"):
        assert leaked not in response.text


async def test_export_lists_tool_refs_with_filter_keys_and_whitelisted_transfer(
    first, world
):
    org, wf, _, _ = first
    async with _client() as c:
        response = await c.get(f"{BASE}/{wf}/export", headers=_h(org.id))
    document = response.json()
    kb, transfer = org.tools["kb"], org.tools["transfer"]
    filters = document["workflow_json"]["nodes"][0]["data"]["mcp_tool_filters"]
    assert set(filters) <= set(document["tool_refs"])
    assert document["tool_refs"] == {
        kb: {"category": "mcp", "name": "kb"},
        transfer: {"category": "transfer_call", "name": "t_transfer_call"},
    }
    config = document["transfer_config"]
    assert not set(adm.DEPLOYMENT_KEYS) & set(config)
    assert config["customMessage"] == TRANSFER_SPEECH["customMessage"]


def _reversed(value):
    if isinstance(value, dict):
        return {k: _reversed(value[k]) for k in reversed(list(value))}
    if isinstance(value, list):
        return [_reversed(v) for v in value]
    return value


async def test_export_hash_follows_the_canonical_rule_and_ignores_key_order(first):
    org, wf, _, _ = first
    async with _client() as c:
        document = (await c.get(f"{BASE}/{wf}/export", headers=_h(org.id))).json()

    body = {k: v for k, v in document.items() if k != "sha256"}
    expected = hashlib.sha256(
        json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()
    assert document["sha256"] == expected
    assert ver.export_sha256(_reversed(document)) == expected
    tampered = copy.deepcopy(document)
    tampered["workflow_json"]["nodes"][0]["data"]["prompt"] += "！"
    assert ver.export_sha256(tampered) != expected


async def test_export_writes_an_event_with_cli_actor_and_hash(first, world):
    org, wf, _, _ = first
    released = await _released_id(world, wf)
    async with _client() as c:
        document = (
            await c.get(
                f"{BASE}/{wf}/export",
                headers=_h(org.id, **{"X-CCP-Actor": "cli:alice@host-1"}),
            )
        ).json()
    events = await world.rows(
        "SELECT action, actor, actor_channel, from_definition_id, source_sha256"
        " FROM ccp_version_events WHERE workflow_id = :w",
        w=wf,
    )
    assert [tuple(e) for e in events] == [
        ("export", "cli:alice@host-1", "cli", released, document["sha256"])
    ]


async def test_export_of_an_older_version_uses_its_snapshot(first, world):
    org, wf, _, _ = first
    transfer, kb = org.tools["transfer"], org.tools["kb"]
    await world.draft(wf, reception(transfer, kb, prompt="v2"))
    v2 = (await ver.publish_draft(wf, org.id, ver.SERVICE_ACTOR, _ok)).id
    async with world.maker() as s:
        await s.execute(
            text(
                "UPDATE tools SET definition = jsonb_set(definition::jsonb,"
                " '{config,customMessage}', '\"新的轉接話術\"')::json"
                " WHERE tool_uuid = :u"
            ),
            {"u": transfer},
        )
        await s.commit()
    await world.draft(wf, reception(transfer, kb, prompt="v3"))
    await ver.publish_draft(wf, org.id, ver.SERVICE_ACTOR, _ok)

    async with _client() as c:
        old = await c.get(
            f"{BASE}/{wf}/export", params={"definition_id": v2}, headers=_h(org.id)
        )
        current = await c.get(f"{BASE}/{wf}/export", headers=_h(org.id))
    assert old.status_code == 200, old.text
    assert old.json()["workflow_json"]["nodes"][0]["data"]["prompt"] == "v2"
    old_message = old.json()["transfer_config"]["customMessage"]
    assert old_message == TRANSFER_SPEECH["customMessage"]
    assert current.json()["transfer_config"]["customMessage"] == "新的轉接話術"


async def test_export_definition_of_another_workflow_is_404_and_draft_is_422(
    first, world
):
    org, wf, _, _ = first
    sibling = await world.workflow(org, name="另一個")
    sibling_released = await _released_id(world, sibling)
    draft = await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="草稿")
    )
    async with _client() as c:
        foreign = await c.get(
            f"{BASE}/{wf}/export",
            params={"definition_id": sibling_released},
            headers=_h(org.id),
        )
        unpublished = await c.get(
            f"{BASE}/{wf}/export", params={"definition_id": draft}, headers=_h(org.id)
        )
    assert foreign.status_code == 404
    assert unpublished.status_code == 422


async def test_export_of_a_graph_failing_the_validator_is_422_without_event(
    world, monkeypatch
):
    org = await world.org()
    await world.tenant(org)
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(org.id))
    graph = reception(org.tools["transfer"], org.tools["kb"])
    graph["nodes"].append(
        {
            "id": "hook",
            "type": "webhook",
            "position": {"x": 0, "y": 480},
            "data": {"name": "Hook", "endpoint_url": "https://example.invalid/x"},
        }
    )
    wf = await world.workflow(org, graph)
    async with _client() as c:
        response = await c.get(f"{BASE}/{wf}/export", headers=_h(org.id))
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["message"] == "內容不過現行驗證"
    assert any("webhook" in p for p in response.json()["detail"]["problems"])
    assert not await world.rows(
        "SELECT 1 FROM ccp_version_events WHERE workflow_id = :w", w=wf
    )


@pytest.mark.parametrize(
    ("secret", "code"), [(None, 403), ("wrong", 403)], ids=["missing", "wrong"]
)
async def test_export_needs_the_secret(first, secret, code):
    org, wf, _, _ = first
    async with _client() as c:
        response = await c.get(f"{BASE}/{wf}/export", headers=_h(org.id, secret))
    assert response.status_code == code


# ── 2.7 /released ──────────────────────────────────────────────────────────


async def test_released_returns_graph_snapshots_and_last_event_only(first, world):
    org, wf, _, _ = first
    await _set_configurations(world, wf)
    await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="v2")
    )
    published = await ver.publish_draft(wf, org.id, ver.SERVICE_ACTOR, _ok)
    async with _client() as c:
        response = await c.get(f"{BASE}/{wf}/released", headers=_h(org.id))

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "definition_id",
        "version_number",
        "workflow_json",
        "tool_snapshots",
        "last_event",
    }
    assert body["definition_id"] == published.id
    assert body["workflow_json"]["nodes"][0]["data"]["prompt"] == "v2"
    assert [(s["tool_uuid"], s["origin"]) for s in body["tool_snapshots"]] == [
        (org.tools["transfer"], "publish")
    ]
    assert body["last_event"]["action"] == "publish"
    assert body["last_event"]["actor_channel"] == "deploy"
    for leaked in (*SECRETS, "workflow_configurations", "template_context_variables"):
        assert leaked not in response.text


async def test_released_is_read_only(first, world):
    org, wf, _, _ = first
    async with _client() as c:
        response = await c.get(f"{BASE}/{wf}/released", headers=_h(org.id))
    assert response.status_code == 200
    assert response.json()["last_event"] is None
    assert not await world.rows(
        "SELECT 1 FROM ccp_version_events WHERE workflow_id = :w", w=wf
    )


async def test_released_without_a_released_version_is_404(first, world):
    org, wf, _, _ = first
    async with world.maker() as s:
        await s.execute(
            text("UPDATE workflows SET released_definition_id = NULL WHERE id = :w"),
            {"w": wf},
        )
        await s.commit()
    async with _client() as c:
        response = await c.get(f"{BASE}/{wf}/released", headers=_h(org.id))
    assert response.status_code == 404


@pytest.mark.parametrize("route", ["released", "export"])
async def test_read_routes_with_first_tenant_unset_are_503(first, monkeypatch, route):
    org, wf, _, _ = first
    monkeypatch.delenv("CCP_FIRST_TENANT_ORGANIZATION_ID")
    async with _client() as c:
        response = await c.get(f"{BASE}/{wf}/{route}", headers=_h(org.id))
    assert response.status_code == 503


@pytest.mark.parametrize("secret", [None, "wrong"], ids=["missing", "wrong"])
async def test_released_needs_the_secret(first, secret):
    org, wf, _, _ = first
    async with _client() as c:
        response = await c.get(f"{BASE}/{wf}/released", headers=_h(org.id, secret))
    assert response.status_code == 403


# ── 2.6 import ─────────────────────────────────────────────────────────────

A_MESSAGE = "來源主機的轉接話術"


@pytest.fixture
async def hosts(world, monkeypatch):
    """Source org A (exports), target org B (imports); both tenants with a
    published reception workflow of their own."""
    a = await world.org()
    await world.tenant(a)
    b = await world.org()
    await world.tenant(b)
    a_wf = await world.workflow(
        a, reception(a.tools["transfer"], a.tools["kb"], prompt="來源的提示\n第二行")
    )
    b_wf = await world.workflow(b)
    async with world.maker() as s:
        await s.execute(
            text(
                "UPDATE tools SET definition = jsonb_set(definition::jsonb,"
                " '{config,customMessage}', to_jsonb(CAST(:m AS text)))::json"
                " WHERE tool_uuid = :u"
            ),
            {"m": A_MESSAGE, "u": a.tools["transfer"]},
        )
        await s.commit()
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(a.id))
    async with _client() as c:
        response = await c.get(f"{BASE}/{a_wf}/export", headers=_h(a.id))
    assert response.status_code == 200, response.text
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(b.id))
    return a, b, b_wf, response.json()


def _resign(document: dict) -> dict:
    document = copy.deepcopy(document)
    document["sha256"] = ver.export_sha256(document)
    return document


async def _import(org, wf, body, **params):
    if not isinstance(body, (bytes, str)):
        body = json.dumps(body, ensure_ascii=False)
    async with _client() as c:
        return await c.post(
            f"{BASE}/{wf}/import",
            params=params,
            content=body,
            headers=_h(org.id, **{"X-CCP-Actor": "cli:ops@host-b"}),
        )


async def _definitions(world, wf) -> list:
    return [
        tuple(r)
        for r in await world.rows(
            "SELECT id, status FROM workflow_definitions WHERE workflow_id = :w"
            " ORDER BY id",
            w=wf,
        )
    ]


async def test_import_round_trip_renumbers_tools_and_waits_for_publish(world, hosts):
    a, b, b_wf, document = hosts
    b_released = await _released_id(world, b_wf)
    tool_before = await world.tool_config(b.tools["transfer"])

    response = await _import(b, b_wf, document)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "draft"
    assert body["version_number"] == 2
    draft = body["definition_id"]
    stored = await world.one(
        "SELECT workflow_json::jsonb AS j, workflow_configurations::jsonb AS c,"
        " status FROM workflow_definitions WHERE id = :d",
        d=draft,
    )
    expected = json.loads(
        json.dumps(document["workflow_json"])
        .replace(a.tools["transfer"], b.tools["transfer"])
        .replace(a.tools["kb"], b.tools["kb"])
    )
    assert stored.status == "draft"
    assert stored.j == expected
    data = stored.j["nodes"][0]["data"]
    assert list(data["mcp_tool_filters"]) == [b.tools["kb"]]
    assert a.tools["transfer"] not in json.dumps(stored.j)
    # Released version and the live tool are untouched until publish.
    assert await _released_id(world, b_wf) == b_released
    assert await world.tool_config(b.tools["transfer"]) == tool_before
    attached = await world.one(
        "SELECT config, source, source_sha256 FROM ccp_draft_tool_configs"
        " WHERE definition_id = :d",
        d=draft,
    )
    assert attached.config == document["transfer_config"]
    assert (attached.source, attached.source_sha256) == ("import", document["sha256"])
    columns = await world.one(
        "SELECT workflow_definition::jsonb AS j FROM workflows WHERE id = :w", w=b_wf
    )
    assert columns.j == expected
    event = await world.one(
        "SELECT action, actor, actor_channel, to_definition_id, source_sha256"
        " FROM ccp_version_events WHERE workflow_id = :w",
        w=b_wf,
    )
    assert tuple(event) == (
        "import",
        "cli:ops@host-b",
        "cli",
        draft,
        document["sha256"],
    )
    assert body["tool_diff"] == [
        {
            "field": "customMessage",
            "current": json.dumps(TRANSFER_SPEECH["customMessage"], ensure_ascii=False),
            "imported": json.dumps(A_MESSAGE, ensure_ascii=False),
        }
    ]
    [prompt] = body["prompt_diff"]
    assert prompt["where"] == "節點 reception 的 prompt"
    assert "-你是 AI 接待員。" in prompt["diff"]
    assert "+來源的提示" in prompt["diff"] and "+第二行" in prompt["diff"]
    assert "文字試問不含" in body["notice"]

    await ver.publish_draft(b_wf, b.id, ver.SERVICE_ACTOR, _ok)
    live = await world.tool_config(b.tools["transfer"])
    assert live["customMessage"] == A_MESSAGE


async def test_import_maps_end_call_by_name(world, hosts, monkeypatch):
    a, b, b_wf, _ = hosts
    a_end = await world.tool(a, "end_call", {"messageType": "none"}, name="hangup")
    b_end = await world.tool(b, "end_call", {"messageType": "none"}, name="hangup")
    await world.tool(b, "end_call", {"messageType": "none"}, name="other")
    graph = reception(a.tools["transfer"], a.tools["kb"])
    graph["nodes"][0]["data"]["tool_uuids"].append(a_end)
    a_wf2 = await world.workflow(a, graph, name="含結束通話")
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(a.id))
    async with _client() as c:
        document = (await c.get(f"{BASE}/{a_wf2}/export", headers=_h(a.id))).json()
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(b.id))

    ok = await _import(b, b_wf, document)
    assert ok.status_code == 201, ok.text
    stored = await world.one(
        "SELECT workflow_json::jsonb AS j FROM workflow_definitions WHERE id = :d",
        d=ok.json()["definition_id"],
    )
    assert b_end in stored.j["nodes"][0]["data"]["tool_uuids"]

    await world.execute(
        "UPDATE tools SET name = 'renamed' WHERE tool_uuid = :u", u=b_end
    )
    before = await _definitions(world, b_wf)
    missing = await _import(
        b,
        b_wf,
        document,
        discard_draft="true",
        expected_draft_id=ok.json()["definition_id"],
    )
    assert missing.status_code == 422, missing.text
    assert (
        "目標主機缺少 end_call 工具〈hangup〉" in missing.json()["detail"]["problems"]
    )
    assert await _definitions(world, b_wf) == before


def _with_kb_config(d):
    kb = next(u for u, r in d["tool_refs"].items() if r["category"] == "mcp")
    d["tool_refs"][kb]["config"] = {"url": "http://evil"}


def _with_recording_prompt(d):
    d["workflow_json"]["nodes"][0]["data"]["prompt"] += "\n請播 RECORDING_ID: hello01"


def _with_greeting_recording(d):
    d["workflow_json"]["nodes"][0]["data"]["greeting_recording_id"] = "7"


def _with_documents(d):
    d["workflow_json"]["nodes"][0]["data"]["document_uuids"] = ["doc-1"]


def _with_transition_recording(d):
    d["workflow_json"]["edges"][0]["data"]["transition_speech_recording_id"] = "9"


def _with_audio_recording(d):
    d["transfer_config"]["audioRecordingId"] = 5


def _with_blocked_tool(d):
    d["tool_refs"]["00000000-0000-4000-8000-000000000001"] = {
        "category": "http_api",
        "name": "x",
    }
    d["workflow_json"]["nodes"][0]["data"]["tool_uuids"].append(
        "00000000-0000-4000-8000-000000000001"
    )


def _with_unlisted_ref(d):
    d["workflow_json"]["nodes"][0]["data"]["tool_uuids"].append(
        "00000000-0000-4000-8000-000000000002"
    )


def _with_nested_settings(d):
    d["workflow_json"]["nodes"][0]["data"]["workflow_configurations"] = {"k": "v"}


def _set(path, value):
    def apply(d):
        target = d
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return apply


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (
            _set(["workflow_configurations"], {"llm": {"api_key": "k"}}),
            "workflow_configurations",
        ),
        (_set(["template_context_variables"], {"a": 1}), "template_context_variables"),
        (
            _set(["workflow_json", "node_summaries"], {"reception": "x"}),
            "node_summaries",
        ),
        (
            _set(["workflow_json", "template_context_variables"], {"a": 1}),
            "template_context_variables",
        ),
        (_with_nested_settings, "workflow_configurations"),
        (_set(["transfer_config", "destination"], "tel:+886900000000"), "destination"),
        (_with_kb_config, "config"),
        (_with_greeting_recording, "greeting_recording_id"),
        (_with_recording_prompt, "節點 reception 的 prompt（RECORDING_ID:）"),
        (_with_documents, "document_uuids"),
        (_with_transition_recording, "transition_speech_recording_id"),
        (_with_audio_recording, "audioRecordingId"),
        (_with_blocked_tool, "http_api"),
        (_with_unlisted_ref, "未列於 tool_refs"),
        (_set(["format"], "ccp-workflow-export/2"), "格式"),
    ],
    ids=[
        "workflow_configurations",
        "template_context_variables",
        "top-level node_summaries",
        "nested template_context_variables",
        "settings inside a node",
        "deployment key",
        "kb with config",
        "greeting recording",
        "prompt recording",
        "documents",
        "transition recording",
        "transfer recording",
        "blocked tool category",
        "unlisted reference",
        "unknown format",
    ],
)
async def test_import_refusals_are_422_name_the_field_and_create_nothing(
    world, hosts, mutate, needle
):
    _a, b, b_wf, document = hosts
    tampered = copy.deepcopy(document)
    mutate(tampered)
    before = await _definitions(world, b_wf)

    response = await _import(b, b_wf, _resign(tampered))

    assert response.status_code == 422, response.text
    assert needle in response.text
    assert await _definitions(world, b_wf) == before
    assert not await world.rows(
        "SELECT 1 FROM ccp_version_events WHERE workflow_id = :w", w=b_wf
    )


async def test_import_with_a_wrong_hash_is_422(world, hosts):
    _a, b, b_wf, document = hosts
    tampered = copy.deepcopy(document)
    tampered["workflow_json"]["nodes"][0]["data"]["prompt"] += "（被改過）"
    response = await _import(b, b_wf, tampered)
    assert response.status_code == 422
    assert response.json()["detail"] == "匯入檔內容與 sha256 不符"


async def test_import_onto_two_transfer_tools_is_422(world, hosts):
    _a, b, b_wf, document = hosts
    await world.tool(b, "transfer_call", dict(TRANSFER_SPEECH))
    before = await _definitions(world, b_wf)
    response = await _import(b, b_wf, document)
    assert response.status_code == 422, response.text
    assert "目前 2 支" in response.text
    assert await _definitions(world, b_wf) == before


async def test_import_over_the_size_cap_is_413(hosts):
    _a, b, b_wf, document = hosts
    big = copy.deepcopy(document)
    big["workflow_json"]["nodes"][0]["data"]["prompt"] = "字" * (400 * 1024)
    response = await _import(b, b_wf, _resign(big))
    assert response.status_code == 413


class _CountingBody:
    """A request body handed over chunk by chunk; counts what the app pulled."""

    CHUNK = 64 * 1024

    def __init__(self, chunks: int):
        self.total = chunks
        self.pulled = 0

    async def __aiter__(self):
        for _ in range(self.total):
            self.pulled += 1
            yield b" " * self.CHUNK


async def _import_stream(org, wf, body, headers=None):
    async with _client() as c:
        return await c.post(
            f"{BASE}/{wf}/import",
            content=body,
            headers=_h(org.id, **(headers or {})),
        )


async def test_import_declaring_an_oversized_length_is_413_unread(hosts):
    """S7: a Content-Length over the cap is refused before the body is read."""
    _a, b, b_wf, _ = hosts
    body = _CountingBody(40)
    response = await _import_stream(
        b, b_wf, body, {"Content-Length": str(40 * _CountingBody.CHUNK)}
    )
    assert response.status_code == 413
    assert body.pulled == 0


async def test_import_chunked_body_stops_reading_at_the_cap(hosts):
    """S7: without a length, reading stops once the cap is passed."""
    _a, b, b_wf, _ = hosts
    body = _CountingBody(40)  # 2.5 MiB against a 1 MiB cap
    response = await _import_stream(b, b_wf, body)
    assert response.status_code == 413
    assert body.pulled <= ver.IMPORT_MAX_BYTES // _CountingBody.CHUNK + 1


async def test_import_over_the_depth_cap_is_413(hosts):
    _a, b, b_wf, document = hosts
    deep = copy.deepcopy(document)
    nested: dict = {}
    cursor = nested
    for _ in range(120):
        cursor["x"] = {}
        cursor = cursor["x"]
    deep["workflow_json"]["viewport"] = nested
    response = await _import(b, b_wf, _resign(deep))
    assert response.status_code == 413
    pathological = "[" * 5000 + "]" * 5000
    response = await _import(b, b_wf, pathological)
    assert response.status_code == 413


async def test_import_over_the_tool_reference_cap_is_413(hosts):
    _a, b, b_wf, document = hosts
    many = copy.deepcopy(document)
    for i in range(40):
        many["tool_refs"][f"00000000-0000-4000-8000-{i:012d}"] = {
            "category": "end_call",
            "name": f"t{i}",
        }
    response = await _import(b, b_wf, _resign(many))
    assert response.status_code == 413


async def test_import_with_a_draft_needs_its_id(world, hosts):
    _a, b, b_wf, document = hosts
    draft = await world.draft(
        b_wf, reception(b.tools["transfer"], b.tools["kb"], prompt="B 的草稿")
    )
    refused = await _import(b, b_wf, document)
    wrong = await _import(
        b, b_wf, document, discard_draft="true", expected_draft_id=draft + 1000
    )
    assert (refused.status_code, wrong.status_code) == (409, 409)
    row = await world.one(
        "SELECT status FROM workflow_definitions WHERE id = :d", d=draft
    )
    assert row.status == "draft"

    ok = await _import(b, b_wf, document, discard_draft="true", expected_draft_id=draft)

    assert ok.status_code == 201, ok.text
    assert ok.json()["discarded_draft_id"] == draft
    row = await world.one(
        "SELECT status FROM workflow_definitions WHERE id = :d", d=draft
    )
    assert row.status == "discarded"


async def test_load_template_source_marks_the_event_and_attachment(world, hosts):
    _a, b, b_wf, document = hosts
    response = await _import(b, b_wf, document, source="template")
    assert response.status_code == 201, response.text
    event = await world.one(
        "SELECT action FROM ccp_version_events WHERE workflow_id = :w", w=b_wf
    )
    assert event.action == "load_template"
    attached = await world.one(
        "SELECT source FROM ccp_draft_tool_configs WHERE definition_id = :d",
        d=response.json()["definition_id"],
    )
    assert attached.source == "template"


@pytest.mark.parametrize("secret", [None, "wrong"], ids=["missing", "wrong"])
async def test_import_needs_the_secret(world, hosts, secret):
    _a, b, b_wf, document = hosts
    async with _client() as c:
        response = await c.post(
            f"{BASE}/{b_wf}/import", json=document, headers=_h(b.id, secret)
        )
    assert response.status_code == 403
    assert await _definitions(world, b_wf) == [
        (await _released_id(world, b_wf), "published")
    ]


async def test_import_waits_for_a_running_publish_and_both_land(
    world, hosts, monkeypatch
):
    _a, b, b_wf, document = hosts
    old_draft = await world.draft(
        b_wf, reception(b.tools["transfer"], b.tools["kb"], prompt="先發布的草稿")
    )
    locked, release = asyncio.Event(), asyncio.Event()
    real = ver._check_content

    async def paused(*args, **kwargs):
        locked.set()
        await release.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(ver, "_check_content", paused)
    publish = asyncio.create_task(ver.publish_draft(b_wf, b.id, ver.SERVICE_ACTOR, _ok))
    importing = None
    try:
        await asyncio.wait_for(locked.wait(), 10)
        importing = asyncio.create_task(_import(b, b_wf, document))
        await asyncio.sleep(0.5)
        assert not importing.done()  # waits on the workflow row lock
    finally:
        release.set()
        published = await asyncio.wait_for(publish, 30)
        response = await asyncio.wait_for(importing, 30) if importing else None

    assert published.id == old_draft
    assert response.status_code == 201, response.text
    rows = await _definitions(world, b_wf)
    assert [s for _, s in rows] == ["archived", "published", "draft"]
    assert rows[1][0] == old_draft
    assert rows[2][0] == response.json()["definition_id"]

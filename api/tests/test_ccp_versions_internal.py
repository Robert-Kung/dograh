"""g2-single-source-console tasks 2.2, 2.5, 2.7: internal ccp version routes
(``/api/v1/internal/ccp-versions/…``; design D2〈回填〉, D5, D9〈讀取〉).

Committed data on the test engine (``support/ccp_versions_world.py``).
"""

from __future__ import annotations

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

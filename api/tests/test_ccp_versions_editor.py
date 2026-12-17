"""g2-single-source-console task 2.7: editor ccp version routes
(``/api/v1/ccp/workflows/…``; design D10).

Organization = the caller's selected organization (``get_user``). Committed
data on the test engine (``support/ccp_versions_world.py``).
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.services.ccp import admission as adm
from api.services.ccp import versioning as ver
from api.tests.support.ccp_versions_world import (
    DB_TRANSFER_CONFIG,
    World,
    client_for,
    reception,
)
from api.tests.support.platform_artifacts import requires_ccp_validator, validator_env

pytestmark = requires_ccp_validator

BASE = "/api/v1/ccp/workflows"


@pytest.fixture
async def world(test_engine, monkeypatch):
    for key, value in validator_env().items():
        monkeypatch.setenv(key, value)
    adm.reset_cache()
    maker = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(db_client, "async_session", maker)
    w = World(maker)
    yield w
    await w.cleanup()
    adm.reset_cache()


async def _ok(_definition, _workflow_id):
    return []


async def _set_live_message(world, tool_uuid: str, message: str) -> None:
    async with world.maker() as s:
        await s.execute(
            text(
                "UPDATE tools SET definition = jsonb_set(definition::jsonb,"
                " '{config,customMessage}', to_jsonb(CAST(:m AS text)))::json"
                " WHERE tool_uuid = :u"
            ),
            {"m": message, "u": tool_uuid},
        )
        await s.commit()


@pytest.fixture
async def history(world):
    """v1 backfilled, v2 published, live tool edited after v2, v3 draft."""
    org = await world.org()
    transfer, kb = org.tools["transfer"], org.tools["kb"]
    wf = await world.workflow(org)
    await ver.backfill(wf, org.id)
    await world.draft(wf, reception(transfer, kb, prompt="v2"))
    await ver.publish_draft(wf, org.id, ver.SERVICE_ACTOR, _ok)
    await _set_live_message(world, transfer, "存檔即生效的新話術")
    draft = await world.draft(wf, reception(transfer, kb, prompt="v3"))
    return org, wf, draft


async def test_version_meta_reports_origins_draft_and_differing_field_names(
    world, history
):
    org, wf, draft = history
    async with client_for(org.user_id, org.id) as c:
        response = await c.get(f"{BASE}/{wf}/version-meta")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["draft_id"] == draft
    assert body["transfer_tool_uuid"] == org.tools["transfer"]
    assert body["transfer_tool_workflow_count"] == 1
    rows = [
        (v["version_number"], v["status"], v["snapshot_origin"], v["differing_fields"])
        for v in body["versions"]
    ]
    assert rows == [
        (3, "draft", "none", None),
        (2, "published", "publish", ["customMessage"]),
        (1, "archived", "backfill", ["customMessage"]),
    ]
    # Names only: neither the old nor the live value is in the answer.
    assert "存檔即生效的新話術" not in response.text
    assert DB_TRANSFER_CONFIG["customMessage"] not in response.text


async def test_version_meta_pages_like_versions(world, history):
    org, wf, _ = history
    async with client_for(org.user_id, org.id) as c:
        meta = await c.get(f"{BASE}/{wf}/version-meta?limit=1&offset=1")
        versions = await c.get(f"/api/v1/workflow/{wf}/versions?limit=1&offset=1")
    assert meta.status_code == 200, meta.text
    assert [v["definition_id"] for v in meta.json()["versions"]] == [
        v["id"] for v in versions.json()
    ]
    assert [v["version_number"] for v in meta.json()["versions"]] == [2]


async def test_version_meta_counts_active_workflows_sharing_the_tool(world, history):
    org, wf, _ = history
    await world.workflow(org, name="第二個")
    await world.workflow(org, reception(org.tools["kb"]), name="不引用轉接")
    archived = await world.workflow(org, name="已封存")
    async with world.maker() as s:
        await s.execute(
            text("UPDATE workflows SET status = 'archived' WHERE id = :w"),
            {"w": archived},
        )
        await s.commit()
    async with client_for(org.user_id, org.id) as c:
        body = (await c.get(f"{BASE}/{wf}/version-meta")).json()
    assert body["transfer_tool_workflow_count"] == 2


async def test_version_meta_does_not_compare_a_snapshot_of_a_replaced_tool(
    world, history
):
    org, wf, _ = history
    async with world.maker() as s:
        await s.execute(
            text("UPDATE tools SET status = 'archived' WHERE tool_uuid = :u"),
            {"u": org.tools["transfer"]},
        )
        await s.commit()
    rebuilt = await world.tool(org, "transfer_call", DB_TRANSFER_CONFIG)
    async with client_for(org.user_id, org.id) as c:
        body = (await c.get(f"{BASE}/{wf}/version-meta")).json()
    assert body["transfer_tool_uuid"] == rebuilt
    assert [v["differing_fields"] for v in body["versions"]] == [None, None, None]
    assert [v["snapshot_tool_uuid"] for v in body["versions"][1:]] == [
        org.tools["transfer"]
    ] * 2


async def test_version_meta_without_a_single_transfer_tool_reports_none(world):
    org = await world.org()
    wf = await world.workflow(org)
    await world.tool(org, "transfer_call", DB_TRANSFER_CONFIG)
    async with client_for(org.user_id, org.id) as c:
        body = (await c.get(f"{BASE}/{wf}/version-meta")).json()
    assert body["transfer_tool_uuid"] is None
    assert body["transfer_tool_workflow_count"] is None
    assert body["versions"][0]["snapshot_origin"] == "none"


async def test_version_meta_of_unknown_workflow_is_404(world):
    org = await world.org()
    async with client_for(org.user_id, org.id) as c:
        response = await c.get(f"{BASE}/987654321/version-meta")
    assert response.status_code == 404

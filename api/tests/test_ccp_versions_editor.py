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


# ── 2.4 discard (D4) ───────────────────────────────────────────────────────


async def _workflow_columns(world, wf):
    return await world.one(
        "SELECT workflow_definition::jsonb AS j,"
        " workflow_configurations::jsonb AS c,"
        " template_context_variables::jsonb AS tcv FROM workflows WHERE id = :w",
        w=wf,
    )


async def _definition_columns(world, definition_id):
    return await world.one(
        "SELECT workflow_json::jsonb AS j, workflow_configurations::jsonb AS c,"
        " template_context_variables::jsonb AS tcv FROM workflow_definitions"
        " WHERE id = :d",
        d=definition_id,
    )


async def _released_id(world, wf) -> int:
    return (
        await world.one(
            "SELECT released_definition_id AS d FROM workflows WHERE id = :w", w=wf
        )
    ).d


async def test_discard_marks_the_draft_and_restores_the_released_columns(
    world, history
):
    org, wf, draft = history
    transfer = org.tools["transfer"]
    released = await _released_id(world, wf)
    await world.attach(draft, {**DB_TRANSFER_CONFIG, "customMessage": "附帶的話術"})
    await world.draft(
        wf,
        reception(transfer, org.tools["kb"], prompt="v3 改"),
        template_context_variables={"company": "草稿值"},
    )
    tool_before = await world.tool_config(transfer)
    assert (await _workflow_columns(world, wf)).tcv == {"company": "草稿值"}

    async with client_for(org.user_id, org.id) as c:
        response = await c.post(
            f"{BASE}/{wf}/draft/discard",
            params={"expected_draft_id": draft},
            headers={"X-CCP-Actor": "42"},
        )

    assert response.status_code == 204, response.text
    row = await world.one(
        "SELECT status FROM workflow_definitions WHERE id = :d", d=draft
    )
    assert row.status == "discarded"
    assert not await world.rows(
        "SELECT 1 FROM ccp_draft_tool_configs WHERE definition_id = :d", d=draft
    )
    assert await world.tool_config(transfer) == tool_before
    assert await _released_id(world, wf) == released
    published = await world.one(
        "SELECT status FROM workflow_definitions WHERE id = :d", d=released
    )
    assert published.status == "published"
    assert tuple(await _workflow_columns(world, wf)) == tuple(
        await _definition_columns(world, released)
    )
    events = await world.rows(
        "SELECT action, actor, actor_channel, from_definition_id, to_definition_id"
        " FROM ccp_version_events WHERE workflow_id = :w AND action = 'discard'",
        w=wf,
    )
    assert [tuple(e) for e in events] == [
        ("discard", "editor:42", "editor", draft, released)
    ]


async def test_discard_a_draft_used_in_text_chat_keeps_the_run_pointer(world, history):
    org, wf, draft = history
    run = await db_client.create_workflow_run(
        name="試問",
        workflow_id=wf,
        mode="textchat",
        user_id=org.user_id,
        use_draft=True,
        organization_id=org.id,
    )
    assert run.definition_id == draft

    async with client_for(org.user_id, org.id) as c:
        response = await c.post(
            f"{BASE}/{wf}/draft/discard", params={"expected_draft_id": draft}
        )

    assert response.status_code == 204, response.text
    pointer = await world.one(
        "SELECT r.definition_id AS d, d.status AS s FROM workflow_runs AS r"
        " JOIN workflow_definitions AS d ON d.id = r.definition_id WHERE r.id = :r",
        r=run.id,
    )
    assert (pointer.d, pointer.s) == (draft, "discarded")


async def test_after_discard_a_new_draft_gets_a_new_number_and_lists_hide_it(
    world, history
):
    org, wf, draft = history
    async with client_for(org.user_id, org.id) as c:
        discarded = await c.post(
            f"{BASE}/{wf}/draft/discard", params={"expected_draft_id": draft}
        )
        assert discarded.status_code == 204, discarded.text
        new_draft = await world.draft(
            wf, reception(org.tools["transfer"], org.tools["kb"], prompt="v4")
        )
        versions = await c.get(f"/api/v1/workflow/{wf}/versions")
        meta = await c.get(f"{BASE}/{wf}/version-meta")

    numbers = await world.rows(
        "SELECT id, version_number, status FROM workflow_definitions"
        " WHERE workflow_id = :w ORDER BY version_number",
        w=wf,
    )
    assert [(r.version_number, r.status) for r in numbers] == [
        (1, "archived"),
        (2, "published"),
        (3, "discarded"),
        (4, "draft"),
    ]
    assert versions.json()[0]["id"] == new_draft
    assert draft not in [v["id"] for v in versions.json()]
    assert meta.json()["draft_id"] == new_draft
    assert draft not in [v["definition_id"] for v in meta.json()["versions"]]


async def test_discard_without_a_draft_is_404(world):
    org = await world.org()
    wf = await world.workflow(org)
    released = await _released_id(world, wf)
    async with client_for(org.user_id, org.id) as c:
        response = await c.post(
            f"{BASE}/{wf}/draft/discard", params={"expected_draft_id": released}
        )
    assert response.status_code == 404
    assert not await world.rows(
        "SELECT 1 FROM ccp_version_events WHERE workflow_id = :w", w=wf
    )


async def test_discard_of_another_draft_id_is_409_and_changes_nothing(world, history):
    org, wf, draft = history
    await world.attach(draft, dict(DB_TRANSFER_CONFIG))
    released = await _released_id(world, wf)
    async with client_for(org.user_id, org.id) as c:
        response = await c.post(
            f"{BASE}/{wf}/draft/discard", params={"expected_draft_id": released}
        )
    assert response.status_code == 409
    row = await world.one(
        "SELECT status FROM workflow_definitions WHERE id = :d", d=draft
    )
    assert row.status == "draft"
    assert await world.rows(
        "SELECT 1 FROM ccp_draft_tool_configs WHERE definition_id = :d", d=draft
    )

"""g2-single-source-console task 2.7: editor ccp version routes
(``/api/v1/ccp/workflows/…``; design D10).

Organization = the caller's selected organization (``get_user``). Committed
data on the test engine (``support/ccp_versions_world.py``).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.services.ccp import admission as adm
from api.services.ccp import versioning as ver
from api.services.pipecat import transfer_call_config as tcc
from api.tests.support.ccp_versions_world import (
    DB_TRANSFER_CONFIG,
    TRANSFER_SPEECH,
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


async def test_version_meta_discloses_a_draft_attached_tool_config(world, history):
    """G11: the editor must be able to say a publish will also apply the
    attached transfer config, and which fields it changes (names only)."""
    org, wf, draft = history
    async with client_for(org.user_id, org.id) as c:
        before = (await c.get(f"{BASE}/{wf}/version-meta")).json()
    assert before["draft_has_attached_tool_config"] is False
    assert before["draft_attached_tool_fields"] == []

    attached = {**TRANSFER_SPEECH, "customMessage": "附帶的話術", "timeout": 41}
    await world.attach(draft, attached)
    async with client_for(org.user_id, org.id) as c:
        response = await c.get(f"{BASE}/{wf}/version-meta")
    body = response.json()
    assert body["draft_has_attached_tool_config"] is True
    assert body["draft_attached_tool_fields"] == ["customMessage", "timeout"]
    assert "附帶的話術" not in response.text


async def test_upstream_publish_answers_the_overwritten_tool_fields(world, history):
    """G11: the upstream publish route keeps ``overwritten_tool_fields``."""
    org, wf, draft = history
    await world.attach(draft, {**TRANSFER_SPEECH, "customMessage": "附帶的話術"})
    async with client_for(org.user_id, org.id) as c:
        response = await c.post(
            f"/api/v1/workflow/{wf}/publish", params={"expected_draft_id": draft}
        )
    assert response.status_code == 200, response.text
    assert response.json()["overwritten_tool_fields"] == ["customMessage"]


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


# ── 2.3 rollback (D3) ──────────────────────────────────────────────────────

OLD_SETTINGS = {"model_overrides": {"llm": {"api_key": "old-rotated-key"}}}
NEW_SETTINGS = {"model_overrides": {"llm": {"api_key": "current-key"}}}
V3_MESSAGE = "v3 的轉接話術"


@pytest.fixture
async def published3(world):
    """v1 (no snapshot), v2 published (snapshot = original speech, old
    settings), live tool edited, v3 published (snapshot = edited, current
    settings)."""
    org = await world.org()
    transfer, kb = org.tools["transfer"], org.tools["kb"]
    wf = await world.workflow(org)
    await world.draft(
        wf, reception(transfer, kb, prompt="v2"), workflow_configurations=OLD_SETTINGS
    )
    v2 = (await ver.publish_draft(wf, org.id, ver.SERVICE_ACTOR, _ok)).id
    await _set_live_message(world, transfer, V3_MESSAGE)
    await world.draft(
        wf, reception(transfer, kb, prompt="v3"), workflow_configurations=NEW_SETTINGS
    )
    v3 = (await ver.publish_draft(wf, org.id, ver.SERVICE_ACTOR, _ok)).id
    return org, wf, v2, v3


def _rollback_url(wf, definition_id):
    return f"{BASE}/{wf}/versions/{definition_id}/rollback"


async def _rollback(org, wf, definition_id, **params):
    async with client_for(org.user_id, org.id) as c:
        return await c.post(
            _rollback_url(wf, definition_id),
            params=params,
            headers={"X-CCP-Actor": "42"},
        )


async def test_rollback_publishes_v4_with_v2_graph_v2_tool_and_current_settings(
    world, published3
):
    org, wf, v2, v3 = published3
    transfer = org.tools["transfer"]

    response = await _rollback(org, wf, v2)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version_number"] == 4
    assert body["status"] == "published"
    assert body["tools_restored"] is True
    assert body["tools_not_restored_reason"] is None
    assert body["overwritten_tool_fields"] == ["customMessage"]
    v4 = body["id"]
    assert await _released_id(world, wf) == v4
    graph_v4 = (await _definition_columns(world, v4)).j
    graph_v2 = (await _definition_columns(world, v2)).j
    assert graph_v4 == graph_v2
    assert (await _definition_columns(world, v4)).c == NEW_SETTINGS
    assert tuple(await _workflow_columns(world, wf)) == tuple(
        await _definition_columns(world, v4)
    )
    live = await world.tool_config(transfer)
    assert live["customMessage"] == DB_TRANSFER_CONFIG["customMessage"]
    assert {k: live[k] for k in adm.DEPLOYMENT_KEYS} == dict.fromkeys(
        adm.DEPLOYMENT_KEYS
    )
    snap = await world.one(
        "SELECT tool_uuid, origin, config FROM ccp_version_tool_snapshots"
        " WHERE definition_id = :d",
        d=v4,
    )
    assert (snap.tool_uuid, snap.origin) == (transfer, "rollback")
    assert snap.config["customMessage"] == DB_TRANSFER_CONFIG["customMessage"]
    history = await world.rows(
        "SELECT version_number, status FROM workflow_definitions"
        " WHERE workflow_id = :w ORDER BY version_number",
        w=wf,
    )
    assert [(r.version_number, r.status) for r in history] == [
        (1, "archived"),
        (2, "archived"),
        (3, "archived"),
        (4, "published"),
    ]
    event = await world.one(
        "SELECT actor, actor_channel, from_definition_id, to_definition_id,"
        " overwritten_tool_fields FROM ccp_version_events"
        " WHERE workflow_id = :w AND action = 'rollback'",
        w=wf,
    )
    assert tuple(event) == ("editor:42", "editor", v3, v4, ["customMessage"])


def _graph_workflow(graph: dict):
    """What ``find_transfer_call_config`` reads off a running call's workflow."""
    return SimpleNamespace(
        nodes={
            n["id"]: SimpleNamespace(tool_uuids=n["data"].get("tool_uuids"))
            for n in graph["nodes"]
        }
    )


async def _transfer_message_for(world, org, definition_id) -> str:
    graph = (await _definition_columns(world, definition_id)).j
    config = await tcc.find_transfer_call_config(_graph_workflow(graph), org.id)
    return config["customMessage"]


async def test_a_lookup_after_the_rollback_reads_the_v2_speech(
    world, published3, monkeypatch
):
    """A transfer-config lookup made after the rollback reads the v2 speech,
    while a run created before it stays bound to v3's graph and prompt.

    This only proves that ``find_transfer_call_config`` re-reads the tool
    table on each lookup, so calls that arrive after the rollback get the v2
    speech. A call already in progress does **not** pick it up: press-0
    resolves its config when the call is built and the AI transfer captures
    it on entering the node; neither re-reads afterwards (PR #60 codex
    review; spec corrected 2026-12-18).
    """
    org, wf, v2, v3 = published3
    monkeypatch.setenv("DOGRAH_TRANSFER_DESTINATION", "tel:+886912345678")
    run = await db_client.create_workflow_run(
        name="進行中",
        workflow_id=wf,
        mode="textchat",
        user_id=org.user_id,
        organization_id=org.id,
    )
    assert run.definition_id == v3
    assert await _transfer_message_for(world, org, v3) == V3_MESSAGE

    response = await _rollback(org, wf, v2)

    assert response.status_code == 200, response.text
    bound = await world.one(
        "SELECT definition_id AS d FROM workflow_runs WHERE id = :r", r=run.id
    )
    assert bound.d == v3  # graph and prompt stay the call's own version
    assert (
        await _transfer_message_for(world, org, bound.d)
        == DB_TRANSFER_CONFIG["customMessage"]
    )


async def test_another_workflow_sharing_the_tool_transfers_with_the_v2_speech(
    world, published3, monkeypatch
):
    org, wf, v2, _v3 = published3
    monkeypatch.setenv("DOGRAH_TRANSFER_DESTINATION", "tel:+886912345678")
    other = await world.workflow(org, name="另一個工作流")
    other_released = await _released_id(world, other)
    assert await _transfer_message_for(world, org, other_released) == V3_MESSAGE

    response = await _rollback(org, wf, v2)

    assert response.status_code == 200, response.text
    assert await _released_id(world, other) == other_released
    assert (
        await _transfer_message_for(world, org, other_released)
        == DB_TRANSFER_CONFIG["customMessage"]
    )


async def test_rollback_to_a_version_without_snapshot_keeps_the_tool(world, published3):
    org, wf, _v2, _v3 = published3
    v1 = (
        await world.one(
            "SELECT id FROM workflow_definitions WHERE workflow_id = :w"
            " AND version_number = 1",
            w=wf,
        )
    ).id

    response = await _rollback(org, wf, v1)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tools_restored"] is False
    assert body["tools_not_restored_reason"] == ver.TOOLS_NO_SNAPSHOT
    assert (await world.tool_config(org.tools["transfer"]))["customMessage"] == (
        V3_MESSAGE
    )
    snap = await world.one(
        "SELECT origin, config FROM ccp_version_tool_snapshots"
        " WHERE definition_id = :d",
        d=body["id"],
    )
    assert (snap.origin, snap.config["customMessage"]) == ("rollback", V3_MESSAGE)


async def test_rollback_after_the_tool_was_rebuilt_does_not_restore_it(
    world, published3
):
    org, wf, v2, _v3 = published3
    await world.execute(
        "UPDATE tools SET status = 'archived' WHERE tool_uuid = :u",
        u=org.tools["transfer"],
    )
    rebuilt = await world.tool(
        org, "transfer_call", {**DB_TRANSFER_CONFIG, "customMessage": "重建後"}
    )

    response = await _rollback(org, wf, v2)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tools_restored"] is False
    assert body["tools_not_restored_reason"] == ver.TOOLS_REPLACED
    assert body["overwritten_tool_fields"] == []
    assert (await world.tool_config(rebuilt))["customMessage"] == "重建後"
    assert (await world.tool_config(org.tools["transfer"]))["customMessage"] == (
        V3_MESSAGE
    )


async def test_rollback_discards_the_named_draft(world, published3):
    org, wf, v2, _v3 = published3
    draft = await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="草稿")
    )
    await world.attach(draft, dict(DB_TRANSFER_CONFIG))

    response = await _rollback(
        org, wf, v2, discard_draft="true", expected_draft_id=draft
    )

    assert response.status_code == 200, response.text
    assert response.json()["discarded_draft_id"] == draft
    assert response.json()["version_number"] == 5
    row = await world.one(
        "SELECT status FROM workflow_definitions WHERE id = :d", d=draft
    )
    assert row.status == "discarded"
    assert not await world.rows(
        "SELECT 1 FROM ccp_draft_tool_configs WHERE definition_id = :d", d=draft
    )
    actions = await world.rows(
        "SELECT action FROM ccp_version_events WHERE workflow_id = :w"
        " AND action IN ('discard', 'rollback') ORDER BY id",
        w=wf,
    )
    assert [a.action for a in actions] == ["discard", "rollback"]


async def _state(world, wf, transfer):
    rows = await world.rows(
        "SELECT id, status FROM workflow_definitions WHERE workflow_id = :w"
        " ORDER BY id",
        w=wf,
    )
    events = await world.rows(
        "SELECT id FROM ccp_version_events WHERE workflow_id = :w", w=wf
    )
    return (
        [tuple(r) for r in rows],
        await _released_id(world, wf),
        await world.tool_config(transfer),
        len(events),
        tuple(await _workflow_columns(world, wf)),
    )


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("unknown definition", 404),
        ("definition of another workflow", 404),
        ("unknown workflow", 404),
        ("target is the released version", 409),
        ("draft without discard", 409),
        ("discard naming another draft", 409),
        ("discard without a draft id", 409),
        ("target never published", 422),
    ],
)
async def test_rollback_refusals_change_nothing(world, published3, case, code):
    org, wf, v2, v3 = published3
    draft = await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="草稿")
    )
    sibling = await world.workflow(org, name="另一個")
    workflow, target, params = wf, v2, {}
    if case == "unknown definition":
        target = 987654321
    elif case == "definition of another workflow":
        target = await _released_id(world, sibling)
    elif case == "unknown workflow":
        workflow = 987654321
    elif case == "target is the released version":
        target = v3
        params = {"discard_draft": "true", "expected_draft_id": draft}
    elif case == "discard naming another draft":
        params = {"discard_draft": "true", "expected_draft_id": v3}
    elif case == "discard without a draft id":
        params = {"discard_draft": "true"}
    elif case == "target never published":
        target = draft
        params = {"discard_draft": "true", "expected_draft_id": draft}
    before = await _state(world, wf, org.tools["transfer"])

    response = await _rollback(org, workflow, target, **params)

    assert response.status_code == code, response.text
    assert await _state(world, wf, org.tools["transfer"]) == before


async def _archived_version(world, wf, graph) -> int:
    """An earlier published (now archived) version, written directly: content
    that passed the rules in force when it was published."""
    async with world.maker() as s:
        definition_id = (
            await s.execute(
                text(
                    "INSERT INTO workflow_definitions (workflow_id, workflow_json,"
                    " status, version_number, is_current, published_at, created_at)"
                    " VALUES (:w, CAST(:j AS json), 'archived', 0, false, now(),"
                    " now()) RETURNING id"
                ),
                {"w": wf, "j": json.dumps(graph, ensure_ascii=False)},
            )
        ).scalar_one()
        await s.commit()
    return definition_id


async def test_rollback_target_referencing_a_blocked_tool_is_422(world, published3):
    org, wf, _v2, _v3 = published3
    http_tool = await world.tool(
        org, "http_api", {"url": "https://example.invalid", "method": "GET"}
    )
    target = await _archived_version(
        world, wf, reception(org.tools["transfer"], http_tool)
    )
    before = await _state(world, wf, org.tools["transfer"])

    response = await _rollback(org, wf, target)

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["message"] == "內容不過現行驗證"
    assert await _state(world, wf, org.tools["transfer"]) == before


async def test_rollback_target_with_an_extra_top_level_key_is_422(world, published3):
    org, wf, _v2, _v3 = published3
    graph = reception(org.tools["transfer"], org.tools["kb"])
    graph["node_summaries"] = {"reception": "摘要"}
    target = await _archived_version(world, wf, graph)

    response = await _rollback(org, wf, target)

    assert response.status_code == 422, response.text
    assert any("node_summaries" in p for p in response.json()["detail"]["problems"])


@pytest.mark.parametrize("where", ["greeting", "prompt"])
async def test_rollback_target_whose_recording_was_deleted_is_422(
    world, published3, where
):
    org, wf, _v2, _v3 = published3
    pk = await world.recording(org, "hello01")
    graph = reception(org.tools["transfer"], org.tools["kb"])
    data = graph["nodes"][0]["data"]
    if where == "greeting":
        data["greeting_type"] = "audio"
        data["greeting_recording_id"] = str(pk)
    else:
        data["prompt"] += "\n開場請播 RECORDING_ID: hello01"
    target = await _archived_version(world, wf, graph)
    await world.execute(
        "UPDATE workflow_recordings SET is_active = false WHERE id = :p", p=pk
    )
    before = await _state(world, wf, org.tools["transfer"])

    response = await _rollback(org, wf, target)

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["message"] == "目標版本引用的錄音或文件已不存在"
    field = "greeting_recording_id" if where == "greeting" else "RECORDING_ID:"
    assert any("reception" in p and field in p for p in detail["problems"])
    assert await _state(world, wf, org.tools["transfer"]) == before


DOC_A = "00000000-0000-4000-8000-0000000000d1"


@pytest.mark.parametrize("case", ["soft_deleted", "other_org"])
async def test_rollback_target_whose_document_is_not_active_here_is_422(
    world, published3, case
):
    # PR #60 codex review: knowledge-base retrieval only reads active documents
    # of the organization, so a rollback must not publish a stale reference.
    org, wf, _v2, _v3 = published3
    if case == "other_org":
        other = await world.org(transfer=False, kb=False)
        await world.document(other, DOC_A)
    else:
        await world.document(org, DOC_A)
    graph = reception(org.tools["transfer"], org.tools["kb"])
    graph["nodes"][0]["data"]["document_uuids"] = [DOC_A]
    target = await _archived_version(world, wf, graph)
    if case == "soft_deleted":
        await world.execute(
            "UPDATE knowledge_base_documents SET is_active = false"
            " WHERE document_uuid = :u",
            u=DOC_A,
        )
    before = await _state(world, wf, org.tools["transfer"])

    response = await _rollback(org, wf, target)

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["message"] == "目標版本引用的錄音或文件已不存在"
    assert any(
        "reception" in p and "document_uuids" in p and "文件" in p
        for p in detail["problems"]
    ), detail["problems"]
    assert await _state(world, wf, org.tools["transfer"]) == before


async def test_rollback_target_whose_document_is_active_succeeds(world, published3):
    org, wf, _v2, _v3 = published3
    await world.document(org, DOC_A)
    graph = reception(org.tools["transfer"], org.tools["kb"])
    graph["nodes"][0]["data"]["document_uuids"] = [DOC_A]
    target = await _archived_version(world, wf, graph)

    response = await _rollback(org, wf, target)

    assert response.status_code == 200, response.text


async def test_rollback_target_whose_recording_exists_succeeds(world, published3):
    org, wf, _v2, _v3 = published3
    await world.recording(org, "hello01")
    graph = reception(org.tools["transfer"], org.tools["kb"])
    graph["nodes"][0]["data"]["prompt"] += "\n開場請播 RECORDING_ID: hello01"
    target = await _archived_version(world, wf, graph)

    response = await _rollback(org, wf, target)

    assert response.status_code == 200, response.text


async def test_concurrent_publish_and_rollback_leave_one_published(world, published3):
    org, wf, v2, _v3 = published3
    await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="v4")
    )

    results = await asyncio.gather(
        ver.publish_draft(wf, org.id, ver.SERVICE_ACTOR, _ok),
        ver.rollback(wf, v2, org.id, ver.SERVICE_ACTOR, _ok),
        return_exceptions=True,
    )

    assert not [
        r
        for r in results
        if isinstance(r, Exception) and not isinstance(r, ver.VersionError)
    ], results
    published = await world.rows(
        "SELECT id FROM workflow_definitions WHERE workflow_id = :w"
        " AND status = 'published'",
        w=wf,
    )
    assert len(published) == 1
    assert [r.id for r in published] == [await _released_id(world, wf)]

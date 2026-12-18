"""g2-single-source-console task 2.1: ccp ``publish_draft`` and the two upstream
route changes (design D1, r3 H2).

Committed data on the test engine (``support/ccp_versions_world.py``): row
locks, whole-transaction rollback and races cannot be shown on the shared
transactional session.
"""

from __future__ import annotations

import asyncio
import copy

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.services.ccp import admission as adm
from api.services.ccp import versioning as ver
from api.tests.support.ccp_versions_world import (
    DB_TRANSFER_CONFIG,
    TRANSFER_SPEECH,
    World,
    client_for,
    reception,
)
from api.tests.support.platform_artifacts import requires_ccp_validator, validator_env

pytestmark = requires_ccp_validator

NEW_SPEECH = {**TRANSFER_SPEECH, "customMessage": "新的轉接話術", "timeout": 40}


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


async def _no_upstream_errors(_definition, _workflow_id):
    return []


async def _publish(org, workflow_id, **kwargs):
    return await ver.publish_draft(
        workflow_id,
        org.id,
        kwargs.pop("actor", ver.SERVICE_ACTOR),
        kwargs.pop("validate", _no_upstream_errors),
        **kwargs,
    )


async def _state(world, workflow_id):
    defs = await world.rows(
        "SELECT id, status, is_current, published_at, workflow_json::text AS j"
        " FROM workflow_definitions WHERE workflow_id = :w ORDER BY id",
        w=workflow_id,
    )
    wf = await world.one(
        "SELECT released_definition_id, workflow_definition::text AS j"
        " FROM workflows WHERE id = :w",
        w=workflow_id,
    )
    return defs, wf


# ── publish, attached config, snapshot, event ─────────────────────────────


async def test_publish_applies_attached_config_snapshots_and_records(world):
    org = await world.org()
    wf = await world.workflow(org)
    graph = reception(org.tools["transfer"], org.tools["kb"], prompt="v2")
    draft = await world.draft(wf, graph)
    await world.attach(draft, NEW_SPEECH)

    async with client_for(org.user_id, org.id) as client:
        response = await client.post(
            f"/api/v1/workflow/{wf}/publish", headers={"X-CCP-Actor": "42"}
        )

    assert response.status_code == 200, response.text
    assert response.json()["id"] == draft
    tool = await world.tool_config(org.tools["transfer"])
    assert tool["customMessage"] == "新的轉接話術" and tool["timeout"] == 40
    assert all(tool[k] is None for k in adm.DEPLOYMENT_KEYS)
    snap = await world.one(
        "SELECT tool_uuid, config, origin FROM ccp_version_tool_snapshots"
        " WHERE definition_id = :d",
        d=draft,
    )
    assert snap.tool_uuid == org.tools["transfer"] and snap.origin == "publish"
    assert not set(adm.DEPLOYMENT_KEYS) & set(snap.config)
    assert snap.config["customMessage"] == "新的轉接話術"
    event = await world.one(
        "SELECT action, actor, actor_channel, overwritten_tool_fields,"
        " to_definition_id FROM ccp_version_events WHERE workflow_id = :w",
        w=wf,
    )
    assert (event.action, event.actor, event.actor_channel) == (
        "publish",
        "editor:42",
        "editor",
    )
    assert event.overwritten_tool_fields == ["customMessage", "timeout"]
    assert event.to_definition_id == draft
    assert not await world.rows(
        "SELECT 1 FROM ccp_draft_tool_configs WHERE definition_id = :d", d=draft
    )


async def test_publish_without_actor_header_is_the_deployment(world):
    org = await world.org()
    wf = await world.workflow(org)
    await world.draft(wf, reception(org.tools["transfer"], org.tools["kb"], prompt="x"))

    async with client_for(org.user_id, org.id) as client:
        response = await client.post(f"/api/v1/workflow/{wf}/publish")

    assert response.status_code == 200, response.text
    event = await world.one(
        "SELECT actor, actor_channel FROM ccp_version_events WHERE workflow_id = :w",
        w=wf,
    )
    assert (event.actor, event.actor_channel) == ("service", "deploy")


async def test_snapshot_of_a_tool_holding_deployment_values_has_no_deployment_key(
    world,
):
    org = await world.org(transfer=False)
    org.tools["transfer"] = await world.tool(
        org,
        "transfer_call",
        {
            **DB_TRANSFER_CONFIG,
            "destination": "sip:q@pbx",
            "queueHealthTimeoutSeconds": 0,
        },
    )
    wf = await world.workflow(org)
    draft = await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="y")
    )

    await _publish(org, wf)

    snap = await world.one(
        "SELECT config FROM ccp_version_tool_snapshots WHERE definition_id = :d",
        d=draft,
    )
    assert not set(adm.DEPLOYMENT_KEYS) & set(snap.config)


async def test_expected_draft_mismatch_is_a_conflict(world):
    org = await world.org()
    wf = await world.workflow(org)
    draft = await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="z")
    )
    with pytest.raises(ver.Conflict):
        await _publish(org, wf, expected_draft_id=draft + 1000)
    async with client_for(org.user_id, org.id) as client:
        response = await client.post(
            f"/api/v1/workflow/{wf}/publish", params={"expected_draft_id": draft + 1000}
        )
    assert response.status_code == 409, response.text


async def test_shared_validator_rejection_is_422_and_changes_nothing(world):
    org = await world.org()
    http = await world.tool(org, "http_api", {"url": "http://x"}, name="h")
    wf = await world.workflow(org)
    graph = reception(org.tools["transfer"], org.tools["kb"])
    graph["nodes"][0]["data"]["tool_uuids"].append(http)
    await world.draft(wf, graph)
    before = await _state(world, wf)

    async with client_for(org.user_id, org.id) as client:
        response = await client.post(f"/api/v1/workflow/{wf}/publish")

    assert response.status_code == 422, response.text
    assert "封鎖清單" in response.text
    assert await _state(world, wf) == before


async def test_attached_config_with_a_deployment_key_is_rejected(world):
    org = await world.org()
    wf = await world.workflow(org)
    draft = await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="d")
    )
    await world.attach(draft, {**NEW_SPEECH, "destination": "sip:evil@x"})
    with pytest.raises(ver.Invalid) as info:
        await _publish(org, wf)
    assert "destination" in "；".join(info.value.problems)
    assert await world.tool_config(org.tools["transfer"]) == DB_TRANSFER_CONFIG


async def test_attached_config_needs_exactly_one_managed_transfer_tool(world):
    org = await world.org()
    await world.tool(org, "transfer_call", DB_TRANSFER_CONFIG, name="second")
    wf = await world.workflow(org)
    draft = await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="e")
    )
    await world.attach(draft, NEW_SPEECH)
    with pytest.raises(ver.Invalid) as info:
        await _publish(org, wf)
    assert "2 支" in "；".join(info.value.problems)


# ── atomicity (failure injection) ─────────────────────────────────────────


async def test_snapshot_failure_after_tool_write_rolls_everything_back(
    world, monkeypatch
):
    org = await world.org()
    wf = await world.workflow(org)
    draft = await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="f")
    )
    await world.attach(draft, NEW_SPEECH)
    before = await _state(world, wf)
    written = []
    real_write = ver._write_tool_config

    async def write_then_note(session, row, speech):
        result = await real_write(session, row, speech)
        written.append(True)
        return result

    async def failing_snapshot(*_args, **_kwargs):
        assert written, "the failure must come after the tool write"
        raise RuntimeError("injected snapshot failure")

    monkeypatch.setattr(ver, "_write_tool_config", write_then_note)
    monkeypatch.setattr(ver, "_insert_snapshot", failing_snapshot)

    with pytest.raises(RuntimeError):
        await _publish(org, wf)

    assert await _state(world, wf) == before
    assert await world.tool_config(org.tools["transfer"]) == DB_TRANSFER_CONFIG
    assert await world.rows(
        "SELECT 1 FROM ccp_draft_tool_configs WHERE definition_id = :d", d=draft
    )
    assert not await world.rows(
        "SELECT 1 FROM ccp_version_events WHERE workflow_id = :w", w=wf
    )
    assert not await world.rows(
        "SELECT 1 FROM ccp_version_tool_snapshots WHERE definition_id = :d", d=draft
    )


# ── races ──────────────────────────────────────────────────────────────────


async def test_two_concurrent_publishes_leave_exactly_one_published(world):
    org = await world.org()
    wf = await world.workflow(org)
    await world.draft(wf, reception(org.tools["transfer"], org.tools["kb"], prompt="g"))

    results = await asyncio.gather(
        _publish(org, wf), _publish(org, wf), return_exceptions=True
    )

    ok = [r for r in results if isinstance(r, ver.PublishResult)]
    refused = [r for r in results if isinstance(r, ver.VersionError)]
    assert len(ok) == 1 and len(refused) == 1, results
    published = await world.rows(
        "SELECT id FROM workflow_definitions WHERE workflow_id = :w AND status = 'published'",
        w=wf,
    )
    assert [r.id for r in published] == [ok[0].id]


def _no_sql(text_: str) -> None:
    for needle in ("UPDATE", "workflow_definitions", "ccp:", "SQL", "asyncpg"):
        assert needle not in text_, text_


async def _pause_publish_after_locks(monkeypatch):
    locked, release = asyncio.Event(), asyncio.Event()
    real = ver._check_content

    async def paused(*args, **kwargs):
        locked.set()
        await release.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(ver, "_check_content", paused)
    return locked, release


async def test_save_waiting_on_a_publish_gets_409_and_published_content_holds(
    world, monkeypatch
):
    """Lock order 1: publish holds the draft row; the save's UPDATE waits on it."""
    org = await world.org()
    wf = await world.workflow(org)
    validated = reception(org.tools["transfer"], org.tools["kb"], prompt="validated")
    await world.draft(wf, validated)
    locked, release = await _pause_publish_after_locks(monkeypatch)

    publish = asyncio.create_task(_publish(org, wf))
    await asyncio.wait_for(locked.wait(), 5)
    late = reception(org.tools["transfer"], org.tools["kb"], prompt="late save")
    async with client_for(org.user_id, org.id) as client:
        save = asyncio.create_task(
            client.put(f"/api/v1/workflow/{wf}", json={"workflow_definition": late})
        )
        await asyncio.sleep(0.5)
        assert not save.done(), "the save must be waiting on the draft row lock"
        release.set()
        result = await asyncio.wait_for(publish, 10)
        response = await asyncio.wait_for(save, 10)

    assert response.status_code == 409, response.text
    _no_sql(response.text)
    row = await world.one(
        "SELECT workflow_json FROM workflow_definitions WHERE id = :d", d=result.id
    )
    assert row.workflow_json["nodes"][0]["data"]["prompt"] == "validated"


async def test_save_that_read_the_draft_before_a_publish_gets_409(world, monkeypatch):
    """Lock order 2: the save read the draft, a publish completed, then the save
    takes the workflow row and writes — the guard trigger refuses it."""
    org = await world.org()
    wf = await world.workflow(org)
    validated = reception(org.tools["transfer"], org.tools["kb"], prompt="validated")
    await world.draft(wf, validated)

    maker = world.maker
    reached, release = asyncio.Event(), asyncio.Event()

    def stalling_maker():
        # Stall the save after it read the draft, just before it takes the
        # workflow row lock (G5) and writes the draft.
        session = maker()
        real_execute = session.execute

        async def execute(*args, **kwargs):
            if getattr(args[0], "_for_update_arg", None) is not None:
                reached.set()
                await release.wait()
            return await real_execute(*args, **kwargs)

        session.execute = execute
        return session

    monkeypatch.setattr(db_client, "async_session", stalling_maker)
    late = reception(org.tools["transfer"], org.tools["kb"], prompt="late save")
    async with client_for(org.user_id, org.id) as client:
        save = asyncio.create_task(
            client.put(f"/api/v1/workflow/{wf}", json={"workflow_definition": late})
        )
        await asyncio.wait_for(reached.wait(), 5)
        result = await _publish(org, wf)
        release.set()
        response = await asyncio.wait_for(save, 10)

    assert response.status_code == 409, response.text
    _no_sql(response.text)
    row = await world.one(
        "SELECT workflow_json FROM workflow_definitions WHERE id = :d", d=result.id
    )
    assert row.workflow_json["nodes"][0]["data"]["prompt"] == "validated"


async def _wait_for_lock_waiter(world, timeout=5.0):
    """Until some backend of this database waits on a heavyweight lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        rows = await world.rows(
            "SELECT 1 FROM pg_stat_activity WHERE datname = current_database()"
            " AND wait_event_type = 'Lock'"
        )
        if rows:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("nothing came to wait on a row lock")


async def test_save_takes_the_workflow_row_before_the_draft_row(world, monkeypatch):
    """G5: publish locks ``workflows`` then the draft; the upstream save must take
    them in the same order. While the save waits on the workflow row it must not
    hold the draft row (otherwise publish's next lock is a 40P01 deadlock)."""
    org = await world.org()
    wf = await world.workflow(org)
    validated = reception(org.tools["transfer"], org.tools["kb"], prompt="validated")
    draft = await world.draft(wf, validated)

    between, release = asyncio.Event(), asyncio.Event()
    real_lock_draft = ver._lock_draft

    async def lock_draft_later(session, workflow_id):
        between.set()
        await release.wait()
        return await real_lock_draft(session, workflow_id)

    monkeypatch.setattr(ver, "_lock_draft", lock_draft_later)
    publish = asyncio.create_task(_publish(org, wf))
    await asyncio.wait_for(between.wait(), 5)
    late = reception(org.tools["transfer"], org.tools["kb"], prompt="late save")
    async with client_for(org.user_id, org.id) as client:
        save = asyncio.create_task(
            client.put(f"/api/v1/workflow/{wf}", json={"workflow_definition": late})
        )
        try:
            await _wait_for_lock_waiter(world)
            async with world.maker() as probe:
                await probe.execute(text("SET LOCAL lock_timeout = '200ms'"))
                await probe.execute(
                    text("SELECT 1 FROM workflow_definitions WHERE id = :d FOR UPDATE"),
                    {"d": draft},
                )
                await probe.rollback()
        finally:
            release.set()
            result = await asyncio.wait_for(publish, 10)
            response = await asyncio.wait_for(save, 10)

    assert isinstance(result, ver.PublishResult)
    assert response.status_code == 409, response.text
    _no_sql(response.text)
    row = await world.one(
        "SELECT workflow_json FROM workflow_definitions WHERE id = :d", d=result.id
    )
    assert row.workflow_json["nodes"][0]["data"]["prompt"] == "validated"


class _FakeOrig(Exception):
    def __init__(self, code):
        super().__init__(f"secret row value {code}")
        self.sqlstate = code


def _db_error(code):
    from sqlalchemy.exc import DBAPIError

    return DBAPIError("UPDATE workflow_definitions SET ...", {}, _FakeOrig(code))


@pytest.mark.parametrize(
    ("code", "status"),
    [("40P01", 409), ("40001", 409), ("CCP09", 409), ("23505", 409), ("22P02", 500)],
)
async def test_save_route_maps_database_errors_without_the_error_text(
    world, monkeypatch, code, status
):
    org = await world.org()
    wf = await world.workflow(org)

    async def failing(*_args, **_kwargs):
        raise _db_error(code)

    monkeypatch.setattr(db_client, "save_workflow_draft", failing)
    graph = reception(org.tools["transfer"], org.tools["kb"], prompt="x")
    async with client_for(org.user_id, org.id) as client:
        response = await client.put(
            f"/api/v1/workflow/{wf}", json={"workflow_definition": graph}
        )
    assert response.status_code == status, response.text
    _no_sql(response.text)
    assert "secret" not in response.text


async def test_save_route_unexpected_error_detail_is_fixed_text(world, monkeypatch):
    org = await world.org()
    wf = await world.workflow(org)

    async def failing(*_args, **_kwargs):
        raise RuntimeError("secret internal state")

    monkeypatch.setattr(db_client, "save_workflow_draft", failing)
    graph = reception(org.tools["transfer"], org.tools["kb"], prompt="x")
    async with client_for(org.user_id, org.id) as client:
        response = await client.put(
            f"/api/v1/workflow/{wf}", json={"workflow_definition": graph}
        )
    assert response.status_code == 500
    assert "secret" not in response.text


@pytest.mark.parametrize("code", ["23505", "40P01", "CCP09"])
async def test_create_draft_route_maps_conflicts_to_409(world, monkeypatch, code):
    org = await world.org()
    wf = await world.workflow(org)

    async def failing(*_args, **_kwargs):
        raise _db_error(code)

    monkeypatch.setattr(db_client, "save_workflow_draft", failing)
    async with client_for(org.user_id, org.id) as client:
        response = await client.post(f"/api/v1/workflow/{wf}/create-draft")
    assert response.status_code == 409, response.text
    assert "secret" not in response.text


async def test_two_workflows_attaching_to_the_shared_tool_run_in_order(
    world, monkeypatch
):
    org = await world.org()
    wf_a = await world.workflow(org, name="A")
    wf_b = await world.workflow(org, name="B")
    draft_a = await world.draft(
        wf_a, reception(org.tools["transfer"], org.tools["kb"], prompt="a")
    )
    draft_b = await world.draft(
        wf_b, reception(org.tools["transfer"], org.tools["kb"], prompt="b")
    )
    speech_a = {**TRANSFER_SPEECH, "customMessage": "A 的話術"}
    speech_b = {**TRANSFER_SPEECH, "customMessage": "B 的話術"}
    await world.attach(draft_a, speech_a)
    await world.attach(draft_b, speech_b)

    written, release = asyncio.Event(), asyncio.Event()
    real_write = ver._write_tool_config

    async def write_then_hold(session, row, speech):
        result = await real_write(session, row, speech)
        if speech["customMessage"] == "A 的話術":
            written.set()
            await release.wait()
        return result

    monkeypatch.setattr(ver, "_write_tool_config", write_then_hold)
    first = asyncio.create_task(_publish(org, wf_a))
    await asyncio.wait_for(written.wait(), 5)
    second = asyncio.create_task(_publish(org, wf_b))
    await asyncio.sleep(0.5)
    assert not second.done(), "B must wait on the shared tool row"
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 10)

    snaps = {
        r.definition_id: r.config
        for r in await world.rows(
            "SELECT definition_id, config FROM ccp_version_tool_snapshots"
            " WHERE definition_id = ANY(:d)",
            d=[draft_a, draft_b],
        )
    }
    assert snaps[draft_a]["customMessage"] == "A 的話術"
    assert snaps[draft_b]["customMessage"] == "B 的話術"
    final = await world.tool_config(org.tools["transfer"])
    assert final["customMessage"] == "B 的話術"
    assert {k: final[k] for k in snaps[draft_b]} == snaps[draft_b]


# ── upstream semantics kept ────────────────────────────────────────────────


async def test_route_keeps_upstream_400_without_draft(world):
    org = await world.org()
    wf = await world.workflow(org)
    async with client_for(org.user_id, org.id) as client:
        response = await client.post(f"/api/v1/workflow/{wf}/publish")
    assert response.status_code == 400
    assert response.json()["detail"] == "No draft to publish"


async def test_route_answers_503_when_the_validator_is_missing(world, monkeypatch):
    org = await world.org()
    wf = await world.workflow(org)
    await world.draft(
        wf, copy.deepcopy(reception(org.tools["transfer"], org.tools["kb"], prompt="h"))
    )
    monkeypatch.setenv(adm.VALIDATOR_ENV, "/nonexistent/feature_scope_check.py")
    adm.reset_cache()
    async with client_for(org.user_id, org.id) as client:
        response = await client.post(f"/api/v1/workflow/{wf}/publish")
    assert response.status_code == 503

"""Recording retention per tenant (mt-s1-tenant-settings 6.5–6.7).

call-recording-compliance〈保存期限與自動刪除〉: each organization's runs are
swept on its own tenant's periods, a suspended tenant included; a non-tenant
organization uses the first tenant's periods with an event; one tenant's
missing transcript setting or failure only skips that tenant.
〈刪除稽核軌跡〉: audit rows and ``retention.recording_deleted`` carry the
organization.
"""

from __future__ import annotations

import types
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from api.db.models import (
    RecordingRetentionAuditModel,
    UserModel,
    WorkflowRunModel,
)
from api.services.ccp import tenant_settings as ts
from api.tasks import recording_retention as rr
from api.tests.test_tenant_settings import ENV, UNSET, _org, _row


class _FS:
    def __init__(self):
        self.deleted: list[str] = []

    async def adelete_file(self, key):
        self.deleted.append(key)
        return True


@pytest.fixture
async def world(db_session, async_session, monkeypatch):
    for name, value in ENV.items():  # env: audio 180, transcript 30
        monkeypatch.setenv(name, value)
    for name in UNSET:
        monkeypatch.delenv(name, raising=False)
    fs = _FS()
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(rr, "get_storage_for_backend", lambda backend: fs)
    monkeypatch.setattr(
        rr, "emit", lambda event, **fields: events.append((event, fields))
    )

    async def org(tag, **kw):
        return await _org(async_session, f"ret_{tag}", **kw)

    workflows: dict[int, int] = {}

    async def run(org_id: int, age_days: int) -> int:
        row = WorkflowRunModel(
            name="tenant-retention-run",
            workflow_id=workflows.get(org_id)
            or workflows.setdefault(
                org_id, await _workflow(db_session, async_session, org_id)
            ),
            organization_id=org_id,
            mode="livekit",
            created_at=datetime.now(UTC) - timedelta(days=age_days),
            recording_url=f"recordings/{org_id}-{age_days}.wav",
            transcript_url=f"transcripts/{org_id}-{age_days}.txt",
            storage_backend="minio",
        )
        async_session.add(row)
        await async_session.flush()
        return row.id

    async def state(run_id: int):
        row = (
            await async_session.execute(
                select(WorkflowRunModel)
                .where(WorkflowRunModel.id == run_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        return types.SimpleNamespace(
            audio=row.recording_url is not None,
            transcript=row.transcript_url is not None,
        )

    async def audits(run_id: int):
        rows = await async_session.execute(
            select(RecordingRetentionAuditModel).where(
                RecordingRetentionAuditModel.workflow_run_id == run_id
            )
        )
        return [(a.scope, a.organization_id, a.retention_days) for a in rows.scalars()]

    return types.SimpleNamespace(
        org=org,
        run=run,
        state=state,
        audits=audits,
        events=events,
        fs=fs,
        row=lambda o, k, v: _row(async_session, o, k, v),
        first=lambda o: monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(o)),
        monkeypatch=monkeypatch,
    )


async def _workflow(db_session, async_session, org_id: int) -> int:
    user = UserModel(provider_id=f"ret-user-{org_id}", selected_organization_id=org_id)
    async_session.add(user)
    await async_session.flush()
    user_id = user.id
    wf = await db_session.create_workflow(
        name=f"retention-{org_id}",
        workflow_definition={"nodes": [], "edges": []},
        user_id=user_id,
        organization_id=org_id,
    )
    return wf.id


def _retention(audio: int, transcript) -> dict:
    return {"audio_days": audio, "transcript_days": transcript}


def _named(events, name):
    return [f for e, f in events if e == name]


async def test_two_tenants_each_on_their_own_period(world):
    a, b = await world.org("a"), await world.org("b")
    world.first(a)
    await world.row(a, ts.RETENTION, _retention(30, 30))
    await world.row(b, ts.RETENTION, _retention(90, 90))
    run_a, run_b = await world.run(a, 31), await world.run(b, 31)

    await rr.enforce_recording_retention(None)

    assert (await world.state(run_a)).audio is False
    assert (await world.state(run_a)).transcript is False
    assert (await world.state(run_b)).audio is True
    assert (await world.state(run_b)).transcript is True
    assert sorted(await world.audits(run_a)) == [
        ("audio", a, 30),
        ("transcript", a, 30),
    ]
    assert await world.audits(run_b) == []
    deleted = _named(world.events, "retention.recording_deleted")
    assert {(f["workflow_run_id"], f["organization_id"]) for f in deleted} == {
        (run_a, a)
    }


async def test_second_tenant_period_shorter_than_env(world):
    """The second tenant's 30 days applies although env (first tenant) says 180."""
    a, b = await world.org("a"), await world.org("b")
    world.first(a)
    await world.row(b, ts.RETENTION, _retention(30, "never"))
    run_a, run_b = await world.run(a, 31), await world.run(b, 31)

    await rr.enforce_recording_retention(None)

    assert (await world.state(run_a)).audio is True  # env 180
    assert (await world.state(run_a)).transcript is False  # env 30
    state_b = await world.state(run_b)
    assert state_b.audio is False and state_b.transcript is True  # never
    assert await world.audits(run_b) == [("audio", b, 30)]


async def test_suspended_tenant_is_swept(world):
    a = await world.org("a")
    b = await world.org("b", status="suspended")
    world.first(a)
    await world.row(b, ts.RETENTION, _retention(30, 30))
    run_b = await world.run(b, 31)

    await rr.enforce_recording_retention(None)

    state = await world.state(run_b)
    assert state.audio is False and state.transcript is False


async def test_missing_transcript_setting_skips_only_that_tenant(world):
    a, b = await world.org("a"), await world.org("b")
    world.first(a)  # env transcript 30; b wrote nothing → transcript absent
    run_a, run_b = await world.run(a, 200), await world.run(b, 200)

    await rr.enforce_recording_retention(None)

    assert (await world.state(run_a)).transcript is False
    state_b = await world.state(run_b)
    assert state_b.transcript is True  # skipped
    assert state_b.audio is False  # code default 180 still applies
    missing = _named(world.events, "retention.transcript_setting_missing")
    assert [f["organization_id"] for f in missing] == [b]


async def test_one_tenant_failure_does_not_stop_others(world):
    a, b = await world.org("a"), await world.org("b")
    world.first(a)
    await world.row(b, ts.RETENTION, _retention(30, 30))
    run_a, run_b = await world.run(a, 200), await world.run(b, 31)
    real = ts._tenant_rows

    async def rows(org):
        if org == a:
            raise ConnectionError("db blip")
        return await real(org)

    world.monkeypatch.setattr(ts, "_tenant_rows", rows)

    await rr.enforce_recording_retention(None)

    # a's settings could not be read: nothing deleted on a stand-in period
    state_a = await world.state(run_a)
    assert state_a.audio is True and state_a.transcript is True
    assert (await world.state(run_b)).audio is False
    failed = _named(world.events, "retention.organization_failed")
    assert [f["organization_id"] for f in failed] == [a]


async def test_non_tenant_organization_uses_first_tenant_period(world):
    a = await world.org("a")
    stray = await world.org("stray", tenant=False)
    world.first(a)
    await world.row(a, ts.RETENTION, _retention(30, "never"))
    run = await world.run(stray, 31)

    await rr.enforce_recording_retention(None)

    state = await world.state(run)
    assert state.audio is False and state.transcript is True
    assert await world.audits(run) == [("audio", stray, 30)]
    noted = _named(world.events, "retention.non_tenant_organization")
    assert [f["organization_id"] for f in noted] == [stray]


async def test_non_tenant_organization_without_first_tenant_is_skipped(world):
    stray = await world.org("stray", tenant=False)
    world.monkeypatch.delenv("CCP_FIRST_TENANT_ORGANIZATION_ID", raising=False)
    run = await world.run(stray, 400)

    await rr.enforce_recording_retention(None)

    state = await world.state(run)
    assert state.audio is True and state.transcript is True
    skipped = _named(world.events, "retention.organization_skipped")
    assert [f["organization_id"] for f in skipped] == [stray]


async def test_single_tenant_matches_env_baseline(world):
    """AC1: only the first tenant, no CCP_ rows → env 180 / 30, as before."""
    a = await world.org("a")
    world.first(a)
    runs = {age: await world.run(a, age) for age in (29, 31, 179, 181)}

    await rr.enforce_recording_retention(None)

    got = {age: await world.state(rid) for age, rid in runs.items()}
    assert {age: (s.audio, s.transcript) for age, s in got.items()} == {
        29: (True, True),
        31: (True, False),
        179: (True, False),
        181: (False, False),
    }
    assert sorted(world.fs.deleted) == sorted(
        [
            f"recordings/{a}-181.wav",
            f"transcripts/{a}-31.txt",
            f"transcripts/{a}-179.txt",
            f"transcripts/{a}-181.txt",
        ]
    )

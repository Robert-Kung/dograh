"""Recording notice and retention per call tenant (mt-s1-tenant-settings 6.3–6.4).

call-recording-compliance: each tenant's notice text and version come from
one snapshot taken at call start; a tenant without a notice is "not enabled"
and is not recorded; a settings change applies to the next call.
call-records〈錄音狀態與保存期限呈現〉: "recording enabled" and the retention
shown are the requesting organization's.
"""

from __future__ import annotations

import types

import pytest

from api.enums import WorkflowRunMode
from api.services.ccp import call_records
from api.services.ccp import tenant_settings as ts
from api.services.pipecat import livekit_consent as lc
from api.tests.test_tenant_settings import ENV, UNSET, _org, _row

A_NOTICE = {"text": "甲公司通話將錄音。", "script_version": "a-v1"}
B_NOTICE = {"text": "乙公司通話將錄音，以確保服務品質。", "script_version": "b-v3"}


@pytest.fixture
async def tenants_ab(db_session, async_session, monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    for name in UNSET:
        monkeypatch.delenv(name, raising=False)
    first = await _org(async_session, "rec_first")
    second = await _org(async_session, "rec_second")
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(first))
    return types.SimpleNamespace(first=first, second=second, session=async_session)


@pytest.fixture
def persisted(monkeypatch):
    from api.db import db_client

    captured = []

    async def fake_update(run_id, **kwargs):
        captured.append(kwargs["annotations"]["consent_notice"])

    monkeypatch.setattr(db_client, "update_workflow_run", fake_update)
    monkeypatch.setattr(lc, "log_consent_event", lambda *a, **k: None)
    return captured


def _run(run_id: int):
    return types.SimpleNamespace(
        id=run_id,
        mode=WorkflowRunMode.LIVEKIT.value,
        initial_context={"direction": "inbound", "room_name": f"cs-{run_id}"},
    )


def _engine():
    frames = []

    async def queue_frame(frame):
        frames.append(frame.text)

    return types.SimpleNamespace(
        task=types.SimpleNamespace(queue_frame=queue_frame)
    ), frames


async def _drain():
    import asyncio

    while lc._pending_writes:
        await asyncio.gather(*list(lc._pending_writes))


async def _call(org: int, run_id: int):
    """One call: snapshot at call start, gate built from it, notice played."""
    engine, frames = _engine()
    settings = await ts.load_tenant_settings(org)
    gate = lc.maybe_build_consent_gate(_run(run_id), engine, settings=settings)
    return gate, frames


async def test_each_tenant_plays_and_records_its_own_notice(tenants_ab, persisted):
    await _row(tenants_ab.session, tenants_ab.first, ts.CONSENT, A_NOTICE)
    await _row(tenants_ab.session, tenants_ab.second, ts.CONSENT, B_NOTICE)
    await tenants_ab.session.commit()

    gate_a, frames_a = await _call(tenants_ab.first, 1)
    gate_b, frames_b = await _call(tenants_ab.second, 2)
    await gate_a.play_notice()
    await gate_b.play_notice()
    await _drain()

    assert frames_a == [A_NOTICE["text"]] and frames_b == [B_NOTICE["text"]]
    assert gate_a.should_record and gate_b.should_record
    assert [p["script_version"] for p in persisted] == ["a-v1", "b-v3"]


async def test_second_tenant_without_notice_is_not_recorded(
    tenants_ab, persisted, monkeypatch
):
    """env has a notice (first tenant's default); the second tenant must not
    borrow it."""
    monkeypatch.setenv("RECORD_CONSENT_NOTICE_TEXT", "第一號租戶的告知。")
    gate, frames = await _call(tenants_ab.second, 3)
    await gate.play_notice()
    await _drain()
    assert frames == []
    assert not gate.should_record
    assert persisted == [{"disabled": True}]


async def test_in_flight_call_keeps_its_version(tenants_ab, persisted):
    await _row(tenants_ab.session, tenants_ab.second, ts.CONSENT, B_NOTICE)
    await tenants_ab.session.commit()
    gate, frames = await _call(tenants_ab.second, 4)

    await _rewrite(tenants_ab, "b-v4")  # the implementer changes it mid-call

    await gate.play_notice()
    await _drain()
    assert frames == [B_NOTICE["text"]]
    assert persisted[-1]["script_version"] == "b-v3"
    # …and the next call picks the new version.
    nxt, frames_next = await _call(tenants_ab.second, 5)
    await nxt.play_notice()
    await _drain()
    assert persisted[-1]["script_version"] == "b-v4"


async def _rewrite(t, version: str) -> None:
    from sqlalchemy import update

    from api.db.models import OrganizationConfigurationModel as M

    await t.session.execute(
        update(M)
        .where(M.organization_id == t.second, M.key == ts.CONSENT)
        .values(value={"text": "乙公司新版告知。", "script_version": version})
    )
    await t.session.commit()


# ── call records ──────────────────────────────────────────────────────────


def _detail_row():
    return types.SimpleNamespace(
        id=9,
        created_at=None,
        secs=0,
        cls="ai_resolved",
        outcome_raw=None,
        code=None,
        caller_masked=None,
        did=None,
        recording_status="available",
        transcript_status="available",
        audio_started_at=None,
        extracted=None,
    )


async def _detail(monkeypatch, org: int) -> dict:
    async def fake_read(fn):
        return _detail_row(), []

    monkeypatch.setattr(call_records, "_read", fake_read)
    return await call_records.get_call(9, (), organization_id=org)


async def test_retention_shown_is_the_requesting_tenants(tenants_ab, monkeypatch):
    await _row(
        tenants_ab.session,
        tenants_ab.first,
        ts.RETENTION,
        {"audio_days": 30, "transcript_days": "never"},
    )
    await _row(
        tenants_ab.session,
        tenants_ab.second,
        ts.RETENTION,
        {"audio_days": 90, "transcript_days": 60},
    )
    await tenants_ab.session.commit()
    a = await _detail(monkeypatch, tenants_ab.first)
    b = await _detail(monkeypatch, tenants_ab.second)
    assert a["retention"] == {"audio_days": 30, "transcript": "never"}
    assert b["retention"] == {"audio_days": 90, "transcript": 60}


async def test_first_tenant_retention_matches_baseline(tenants_ab, monkeypatch):
    detail = await _detail(monkeypatch, tenants_ab.first)
    assert detail["retention"] == {
        "audio_days": int(ENV["RECORD_AUDIO_RETENTION_DAYS"]),
        "transcript": int(ENV["RECORD_TRANSCRIPT_RETENTION_DAYS"]),
    }


async def test_recording_enabled_is_per_tenant(tenants_ab, monkeypatch):
    await _row(tenants_ab.session, tenants_ab.second, ts.CONSENT, B_NOTICE)
    await tenants_ab.session.commit()

    async def fake_read(fn):
        return 0, 0, 1, [], None, None

    monkeypatch.setattr(call_records, "_read", fake_read)
    from api.tests.test_ccp_call_records import _q

    query = _q()

    async def enabled(org):
        result = await call_records.query_calls(
            query, organization_id=org, timezone="Asia/Taipei"
        )
        return result["recording_enabled"]

    # env has no notice in the baseline: the first tenant is "not enabled".
    assert await enabled(tenants_ab.first) is False
    assert await enabled(tenants_ab.second) is True

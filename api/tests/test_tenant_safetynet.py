"""Fallback and overflow destinations per call tenant (mt-s1-tenant-settings 6.1–6.2).

livekit-safetynet〈保底與溢流目的地依來電租戶解析〉: the safetynet and overflow
REFER to the call tenant's own queue; a second tenant never inherits env or
the first tenant's destination; overflow falls back to the same tenant's
fallback queue; a call no tenant owns (no number row, no DID) keeps today's
behaviour — the first tenant's queue — unless the first tenant is suspended.
Real DB for the snapshots; LiveKit faked at the answering-participant seam.
"""

from __future__ import annotations

import types
from contextlib import asynccontextmanager

import pytest

from api.db.telephony_phone_number_client import ResolvedDid
from api.services.ccp import tenant_settings as ts
from api.services.pipecat import capacity_gate
from api.services.pipecat import livekit_safetynet as sn
from api.tests.test_tenant_settings import ENV, UNSET, _org, _row

pytestmark = pytest.mark.usefixtures("reset_safetynet_latch")

ENV_QUEUE = ENV["SAFETYNET_FALLBACK_QUEUE"]
B_QUEUE = "tel:+886255550002"
B_OVERFLOW = "tel:+886255550003"
ROOM = "cs-_+886255550001_abc"


@pytest.fixture
async def tenants_ab(db_session, async_session, monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    for name in UNSET:
        monkeypatch.delenv(name, raising=False)
    first = await _org(async_session, "sn_first")
    second = await _org(async_session, "sn_second")
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(first))
    return types.SimpleNamespace(
        first=first, second=second, session=async_session, monkeypatch=monkeypatch
    )


async def _set_b_queue(t, *, overflow: str | None = None) -> None:
    await _row(t.session, t.second, ts.FALLBACK, {"destination": B_QUEUE})
    if overflow is not None:
        await _row(t.session, t.second, ts.OVERFLOW, {"destination": overflow})
    await t.session.commit()


@pytest.fixture
def exits(monkeypatch):
    """Where each answered exit was sent: the destination handed to the
    answering participant (None = end prompt), per call."""
    seen: list[str | None] = []

    @asynccontextmanager
    async def fake_api(given=None):
        yield given if given is not None else types.SimpleNamespace()

    async def caller(room, **kwargs):
        return "sip_caller"

    async def answer(room, *, client, identity, destination, reason, **kwargs):
        seen.append(destination)
        return sn.AnswerExit("ended")

    async def nothing(*args, **kwargs):
        return None

    from api.services.pipecat import livekit_cold_transfer

    monkeypatch.setattr(livekit_cold_transfer, "livekit_api", fake_api)
    monkeypatch.setattr(livekit_cold_transfer, "wait_for_sip_participant", caller)
    monkeypatch.setattr(sn, "answer_then_exit", answer)
    monkeypatch.setattr(sn, "record_call_outcome", nothing)
    monkeypatch.setattr(sn, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(capacity_gate.call_events, "emit", lambda *a, **k: None)
    return seen


# ── dispatch face ──────────────────────────────────────────────────────────


async def test_second_tenant_dispatch_failure_uses_its_own_queue(tenants_ab, exits):
    await _set_b_queue(tenants_ab)
    resolved = ResolvedDid(11, tenants_ab.second, "active", True)
    await sn.dispatch_safetynet(ROOM, "launch_failed", 5, resolved)
    assert exits == [B_QUEUE]


async def test_second_tenant_without_queue_never_gets_env(tenants_ab, exits):
    resolved = ResolvedDid(11, tenants_ab.second, "active", True)
    await sn.dispatch_safetynet(ROOM, "launch_failed", 5, resolved)
    assert exits == [None]  # end prompt, not ENV_QUEUE


async def test_first_tenant_dispatch_failure_matches_baseline(tenants_ab, exits):
    resolved = ResolvedDid(11, tenants_ab.first, "active", True)
    await sn.dispatch_safetynet(ROOM, "launch_failed", 5, resolved)
    assert exits == [ENV_QUEUE]


async def test_no_did_call_keeps_the_first_tenant_queue(tenants_ab, exits):
    """Unattributable (no number row / no DID): today's behaviour (AC1)."""
    await _set_b_queue(tenants_ab)
    await sn.dispatch_safetynet(ROOM, "no_did", None, None)
    assert exits == [ENV_QUEUE]


async def test_suspended_first_tenant_ends_unattributable_calls(tenants_ab, exits):
    from api.services.ccp import tenants

    await tenants.set_tenant_status(tenants_ab.first, "suspended", actor="test")
    await sn.dispatch_safetynet(ROOM, "no_did", None, None)
    assert exits == [None]


@pytest.mark.parametrize(
    "status", ["active", "suspended", None], ids=["row-off", "suspended", "non-tenant"]
)
async def test_unmapped_number_of_another_org_never_gets_the_first_tenants_queue(
    tenants_ab, status
):
    """Number row disabled / workflow of another org / org not a tenant: the
    number row's organization decides, never the first tenant (D7)."""
    org = tenants_ab.second
    if status is None:
        org = await _org(tenants_ab.session, "sn_nontenant", tenant=False)
        await tenants_ab.session.commit()
    snapshot = await ts.settings_for_resolved(ResolvedDid(None, org, status, False))
    assert snapshot.organization_id == org
    assert sn.fallback_queue(snapshot) is None


async def test_unmapped_number_of_another_org_ends_through_dispatch(tenants_ab, exits):
    """From the public dispatch entry with the route's real fallback."""
    from api.routes import livekit as livekit_route
    from api.services.pipecat.livekit_dispatcher import (
        SIP_DIALED_ATTRIBUTE,
        dispatch_livekit_call,
    )

    spawned = []

    async def fallback(*args, **kwargs):
        spawned.append(await livekit_route._fallback(*args, **kwargs))

    async def resolver(did):
        return ResolvedDid(None, tenants_ab.second, "active", False)

    await dispatch_livekit_call(
        ROOM, {SIP_DIALED_ATTRIBUTE: "+886255550001"}, resolver, fallback
    )
    for task in spawned:
        await task
    assert exits == [None]


# ── mid-call face ──────────────────────────────────────────────────────────


def _engine(snapshot):
    from api.services.pipecat.livekit_failure_exits import CallFailureState

    async def get_tenant_settings():
        return snapshot

    async def no_transfer_config():
        return None

    return types.SimpleNamespace(
        task=types.SimpleNamespace(queue_frame=lambda *a, **k: None),
        is_call_disposed=lambda: False,
        get_tenant_settings=get_tenant_settings,
        resolve_transfer_call_config=no_transfer_config,
        failure_state=CallFailureState(),
    )


async def _midcall_destination(monkeypatch, snapshot) -> str:
    from api.services.pipecat import livekit_transfer_flow

    seen = {}

    async def fake_execute(engine, *, destination, **kwargs):
        seen["destination"] = destination
        return {"status": "success"}

    monkeypatch.setattr(livekit_transfer_flow, "execute_cold_transfer", fake_execute)
    monkeypatch.setattr(sn, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(sn, "_interrupt_stalled_turn", lambda engine: _noop())
    engine = _engine(snapshot)
    await sn.midcall_safetynet(
        engine,
        room_name=ROOM,
        reason="bot_silence",
        workflow_run_id=31,
        state=engine.failure_state,
    )
    return seen["destination"]


async def _noop():
    return None


async def test_midcall_uses_the_engine_snapshot(tenants_ab):
    await _set_b_queue(tenants_ab)
    snapshot = await ts.load_tenant_settings(tenants_ab.second)
    assert await _midcall_destination(tenants_ab.monkeypatch, snapshot) == B_QUEUE


async def test_midcall_second_tenant_without_queue_never_gets_env(tenants_ab):
    snapshot = await ts.load_tenant_settings(tenants_ab.second)
    # No fallback queue, no transfer tool: blank → refused transfer → end.
    assert await _midcall_destination(tenants_ab.monkeypatch, snapshot) == ""


async def test_pipeline_exception_uses_the_runs_snapshot(tenants_ab, monkeypatch):
    """The pipeline-exception safetynet reads the snapshot the run loaded."""
    from api.services.pipecat import run_pipeline

    await _set_b_queue(tenants_ab)
    seen = {}

    async def boom(*args, **kwargs):
        raise RuntimeError("transport connect failed")

    async def capture(room, reason, run_id, lk=None, *, settings, end_only=False):
        seen["queue"] = sn.fallback_queue(settings)

    async def nothing(*args, **kwargs):
        return None

    from api.services.pipecat import livekit_call_events

    monkeypatch.setattr(run_pipeline, "_run_pipeline_livekit_impl", boom)
    monkeypatch.setattr(sn, "server_side_safetynet", capture)
    monkeypatch.setattr(livekit_call_events, "delete_room_at_run_end", nothing)
    with pytest.raises(RuntimeError):
        await run_pipeline.run_pipeline_livekit(
            url="ws://x",
            token="t",
            room_name=ROOM,
            workflow_id=1,
            workflow_run_id=41,
            organization_id=tenants_ab.second,
        )
    assert seen == {"queue": B_QUEUE}


# ── overflow ───────────────────────────────────────────────────────────────


async def _overflow(t, org) -> None:
    async def gate_open(*args, **kwargs):
        return True

    t.monkeypatch.setattr(capacity_gate, "_gate_allows", gate_open)
    await capacity_gate.capacity_overflow(
        ROOM, active=6, limit=6, workflow_id=1, organization_id=org
    )


async def test_overflow_falls_back_to_the_same_tenants_queue(tenants_ab, exits):
    await _set_b_queue(tenants_ab)
    await _overflow(tenants_ab, tenants_ab.second)
    assert exits == [B_QUEUE]


async def test_overflow_prefers_the_tenants_explicit_target(tenants_ab, exits):
    await _set_b_queue(tenants_ab, overflow=B_OVERFLOW)
    await _overflow(tenants_ab, tenants_ab.second)
    assert exits == [B_OVERFLOW]


async def test_overflow_second_tenant_unset_never_gets_env(tenants_ab, exits):
    await _overflow(tenants_ab, tenants_ab.second)
    assert exits == [None]


async def test_overflow_first_tenant_matches_baseline(tenants_ab, exits):
    await _overflow(tenants_ab, tenants_ab.first)
    assert exits == [ENV["CAPACITY_OVERFLOW_TRANSFER_TO"]]


# ── 6.8–6.9: failures before a run re-resolve the DID ──────────────────────

B_DID = "+886255550001"


def _resolver_for(org):
    async def resolver(did):
        assert did == B_DID
        return ResolvedDid(11, org, "active", True)

    return resolver


async def _db_down_resolver(did):
    raise ConnectionRefusedError("db down")


async def _dispatch(resolver, *, attributes=None):
    """The public dispatch entry with the route's real fallback."""
    from api.routes import livekit as livekit_route
    from api.services.pipecat.livekit_dispatcher import (
        SIP_DIALED_ATTRIBUTE,
        dispatch_livekit_call,
    )

    spawned = []

    async def fallback(*args, **kwargs):
        spawned.append(await livekit_route._fallback(*args, **kwargs))

    await dispatch_livekit_call(
        ROOM,
        {SIP_DIALED_ATTRIBUTE: B_DID} if attributes is None else attributes,
        resolver,
        fallback,
    )
    for task in spawned:
        await task


def _explode_after_resolution(monkeypatch):
    def boom():
        raise RuntimeError("after resolution")

    monkeypatch.setattr(capacity_gate, "max_concurrent_calls", boom)


def _reconcile_lk(attributes):
    from api.services.pipecat.livekit_cold_transfer import SIP_KIND

    caller = types.SimpleNamespace(
        identity="sip_caller",
        kind=SIP_KIND,
        joined_at=0,
        attributes=attributes,
        sid="PA",
    )

    async def list_rooms(_req):
        return types.SimpleNamespace(rooms=[types.SimpleNamespace(name=ROOM)])

    async def list_participants(_req):
        return types.SimpleNamespace(participants=[caller])

    return types.SimpleNamespace(
        room=types.SimpleNamespace(
            list_rooms=list_rooms, list_participants=list_participants
        )
    )


async def _reconcile(resolver, attributes=None):
    from api.services.pipecat.livekit_dispatcher import DispatchDedup

    attributes = (
        {"sip.trunkPhoneNumber": B_DID, "sip.callID": "SCL_1"}
        if attributes is None
        else attributes
    )
    return await sn.reconcile_undispatched_rooms(
        _reconcile_lk(attributes), now=1_000.0, dedup=DispatchDedup(), resolver=resolver
    )


@pytest.mark.parametrize("who", ["second", "first"])
async def test_exception_after_resolution_uses_the_resolved_tenant(
    tenants_ab, exits, monkeypatch, who
):
    await _set_b_queue(tenants_ab)
    _explode_after_resolution(monkeypatch)
    await _dispatch(_resolver_for(getattr(tenants_ab, who)))
    assert exits == [B_QUEUE if who == "second" else ENV_QUEUE]


@pytest.mark.parametrize("who", ["second", "first"])
async def test_launch_failed_uses_the_resolved_tenant(
    tenants_ab, exits, monkeypatch, who
):
    from api.db import db_client

    await _set_b_queue(tenants_ab)

    async def broken_create(**kwargs):
        raise RuntimeError("db blip")

    monkeypatch.setattr(capacity_gate, "max_concurrent_calls", lambda: 0)
    monkeypatch.setattr(db_client, "create_workflow_run", broken_create)
    await _dispatch(_resolver_for(getattr(tenants_ab, who)))
    assert exits == [B_QUEUE if who == "second" else ENV_QUEUE]


@pytest.mark.parametrize("who", ["second", "first"])
async def test_undispatched_room_re_resolves_its_tenant(tenants_ab, exits, who):
    await _set_b_queue(tenants_ab)
    assert await _reconcile(_resolver_for(getattr(tenants_ab, who))) == 1
    assert exits == [B_QUEUE if who == "second" else ENV_QUEUE]


async def test_db_down_two_tenants_unknown_calls_end(tenants_ab, exits, monkeypatch):
    """Resolution itself fails with two tenants in memory: neither the
    dispatch_error nor the undispatched exit REFERs to env (D6 ③)."""
    monkeypatch.setattr(ts, "_tenant_count", 2)
    await _dispatch(_db_down_resolver)
    assert await _reconcile(_db_down_resolver) == 1
    assert exits == [None, None]


async def test_db_down_single_tenant_still_refers_to_env(
    tenants_ab, exits, monkeypatch
):
    monkeypatch.setattr(ts, "_tenant_count", 1)
    await _dispatch(_db_down_resolver)
    assert await _reconcile(_db_down_resolver) == 1
    assert exits == [ENV_QUEUE, ENV_QUEUE]


async def test_known_organization_beats_the_tenant_count(
    tenants_ab, exits, monkeypatch
):
    """Count memory still 1 (second tenant just created), the DB drops right
    after this call resolved to the second tenant: its (empty) settings
    decide, not env (D6 ①)."""
    monkeypatch.setattr(ts, "_tenant_count", 1)
    calls = []

    async def resolves_once(did):
        calls.append(did)
        if len(calls) > 1:
            raise ConnectionRefusedError("db down")
        return ResolvedDid(11, tenants_ab.second, "active", True)

    async def rows_down(org):
        raise ConnectionRefusedError("db down")

    _explode_after_resolution(monkeypatch)
    monkeypatch.setattr(ts, "_tenant_rows", rows_down)
    await _dispatch(resolves_once)
    assert exits == [None]


async def test_tenant_count_includes_suspended(tenants_ab, exits, monkeypatch):
    """A suspended tenant's numbers still ring: one active + one suspended is
    two tenants, so an unknown call ends rather than REFERring to env."""
    monkeypatch.setattr(ts, "_tenant_count", None)  # restored after the test
    await ts.refresh_tenant_count()
    before = ts.known_tenant_count()
    await _org(tenants_ab.session, "sn_suspended", status="suspended")
    await tenants_ab.session.commit()
    await ts.refresh_tenant_count()
    assert ts.known_tenant_count() == before + 1
    monkeypatch.setattr(ts, "_tenant_count", 2)  # first active + one suspended
    await _dispatch(_db_down_resolver)
    assert exits == [None]


@pytest.mark.parametrize(
    "attribute",
    ["+886255550001", "0255550001", "tel:+886255550001", "sip:+886255550001@carrier"],
)
def test_attribute_and_room_name_give_the_same_number(attribute):
    from api.services.pipecat import livekit_dispatcher as d

    from_attribute = d.did_from_sip_attributes({d.SIP_DIALED_ATTRIBUTE: attribute})
    assert from_attribute == d.did_from_room_name(ROOM) == B_DID
    assert d.did_for_reresolve(ROOM, {}) == B_DID  # room name when no attribute


def test_attribute_wins_over_a_disagreeing_room_name():
    from loguru import logger

    from api.services.pipecat import livekit_dispatcher as d

    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)))
    try:
        did = d.did_for_reresolve(ROOM, {d.SIP_DIALED_ATTRIBUTE: "+886277770000"})
    finally:
        logger.remove(sink)
    text = "".join(logged)
    assert did == "+886277770000"
    assert d.DID_SOURCE_MISMATCH_EVENT in text
    assert "+886277770000" not in text and "886255550001" not in text.replace(ROOM, "")

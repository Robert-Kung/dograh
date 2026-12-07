"""The console override folded into the shared transfer gate
(r3b-open-close-toggle tasks 3.3–3.4).

Schedule dimension = 主控台公休 > 主控台例外日 > 週表; health only when the
merged schedule says open; the safetynet bypasses the lookup with an explicit
flag; the capacity overflow gate gives the same verdict and its stage budget
covers both serial lookups.
"""

import asyncio
import types
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from api.services.observability import call_events
from api.services.pipecat import capacity_gate
from api.services.pipecat import hours_override as ho
from api.services.pipecat import queue_health as qh
from api.services.pipecat.livekit_transfer_flow import (
    TransferDecision,
    plan_transfer,
    resolve_transfer_decision,
)

TPE = ZoneInfo("Asia/Taipei")
SCHED = {"tz": "Asia/Taipei", "mon": [["09:00", "18:00"]]}
OPEN = datetime(2026, 6, 29, 10, 0, tzinfo=TPE)  # Monday in hours
CLOSED = datetime(2026, 6, 29, 20, 0, tzinfo=TPE)  # Monday after hours
HEALTH_CFG = {
    "queueHealthUrl": "http://queue:8080/internal/health",
    "queueHealthToken": "tok",
}

try:
    import pipecat.frames.frames  # noqa: F401

    PIPECAT = True
except ImportError:
    PIPECAT = False


@pytest.fixture
def console(monkeypatch):
    """Set what the console answers; records every lookup."""
    state = {"answer": "none", "calls": []}

    async def probe(url, token, timeout):
        state["calls"].append(url)
        answer = state["answer"]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(ho, "_default_probe", probe)
    return state


@pytest.fixture
def health(monkeypatch):
    state = {"healthy": True, "calls": 0}

    async def fake(config, **kw):
        state["calls"] += 1
        return state["healthy"]

    monkeypatch.setattr(qh, "queue_is_healthy", fake)
    return state


@pytest.fixture
def events(monkeypatch):
    captured = []
    monkeypatch.setattr(
        call_events, "emit", lambda event, **fields: captured.append((event, fields))
    )
    return captured


# --- plan_transfer(override=...) (pure) ---------------------------------------


def test_override_closed_beats_open_schedule():
    assert (
        plan_transfer(SCHED, "announce_and_hangup", OPEN, override="closed")
        is TransferDecision.AFTER_HOURS_HANGUP
    )


def test_override_open_beats_closed_schedule():
    assert plan_transfer(SCHED, None, CLOSED, override="open") is TransferDecision.REFER
    assert (
        plan_transfer(SCHED, None, CLOSED, queue_healthy=False, override="open")
        is TransferDecision.UNAVAILABLE
    )


@pytest.mark.parametrize("schedule", [SCHED, None, {"tz": "Bad/Zone"}])
@pytest.mark.parametrize("now", [OPEN, CLOSED])
@pytest.mark.parametrize(
    "action", [None, "back_to_ai", "announce_and_hangup", "alternate_queue", "x"]
)
@pytest.mark.parametrize("healthy", [True, False])
def test_override_none_is_the_old_behavior(schedule, now, action, healthy):
    assert plan_transfer(
        schedule, action, now, queue_healthy=healthy, override=None
    ) is plan_transfer(schedule, action, now, queue_healthy=healthy)


# --- resolve_transfer_decision ------------------------------------------------


async def test_suspension_beats_open_schedule_and_skips_health(console, health):
    console["answer"] = "closed"
    decision = await resolve_transfer_decision(
        SCHED, "announce_and_hangup", OPEN, HEALTH_CFG, room_name="r"
    )
    assert decision is TransferDecision.AFTER_HOURS_HANGUP
    assert health["calls"] == 0  # closed never pays the health probe
    assert console["calls"] == ["http://queue:8080/internal/business-hours"]


async def test_exception_open_beats_closed_schedule_when_healthy(console, health):
    console["answer"] = "open"
    decision = await resolve_transfer_decision(SCHED, None, CLOSED, HEALTH_CFG)
    assert decision is TransferDecision.REFER
    assert health["calls"] == 1


async def test_exception_open_but_unhealthy_is_unavailable(console, health):
    console["answer"] = "open"
    health["healthy"] = False
    decision = await resolve_transfer_decision(SCHED, None, CLOSED, HEALTH_CFG)
    assert decision is TransferDecision.UNAVAILABLE


@pytest.mark.parametrize("now", [OPEN, CLOSED])
@pytest.mark.parametrize("healthy", [True, False])
@pytest.mark.parametrize("action", [None, "announce_and_hangup", "alternate_queue"])
async def test_none_matches_the_old_gate(console, health, now, healthy, action):
    console["answer"] = "none"
    health["healthy"] = healthy
    decision = await resolve_transfer_decision(SCHED, action, now, HEALTH_CFG)
    assert decision is plan_transfer(SCHED, action, now, queue_healthy=healthy)


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(),
        ho.OverrideProbeFailed("http_status"),
        ho.OverrideProbeFailed("bad_response"),
        ConnectionResetError(),
    ],
)
async def test_lookup_failure_falls_back_to_schedule(console, health, events, failure):
    console["answer"] = failure
    assert (
        await resolve_transfer_decision(SCHED, None, OPEN, HEALTH_CFG, room_name="r")
        is TransferDecision.REFER
    )
    assert [e for e, _ in events] == ["hours.override_unavailable"]
    # within the TTL the next verdict neither queries nor emits again
    assert (
        await resolve_transfer_decision(
            SCHED, "announce_and_hangup", CLOSED, HEALTH_CFG, room_name="r"
        )
        is TransferDecision.AFTER_HOURS_HANGUP
    )
    assert len(console["calls"]) == 1
    assert len(events) == 1


async def test_no_schedule_but_suspension_is_after_hours(console, health):
    console["answer"] = "closed"
    assert (
        await resolve_transfer_decision(None, None, OPEN, HEALTH_CFG)
        is TransferDecision.AFTER_HOURS_BACK_TO_AI
    )


async def test_no_health_source_does_not_query(console, health, monkeypatch):
    notified = []
    from api.services.observability import alerts

    monkeypatch.setattr(alerts, "notify", lambda e, f: notified.append((e, f)))
    console["answer"] = "closed"
    config = {"destination": "tel:+886277001234", "schedule": SCHED}
    assert (
        await resolve_transfer_decision(SCHED, None, OPEN, config)
        is TransferDecision.REFER
    )
    assert console["calls"] == []
    assert [e for e, _ in notified] == ["hours.override_unconfigured"]
    await resolve_transfer_decision(SCHED, None, OPEN, config)
    assert len(notified) == 1  # once per process


async def test_explicit_bypass_does_not_query(console, health, events):
    console["answer"] = "closed"
    assert (
        await resolve_transfer_decision(
            None, None, OPEN, HEALTH_CFG, consult_hours_override=False
        )
        is TransferDecision.REFER
    )
    assert console["calls"] == []
    assert events == []


# --- executor and safetynet ---------------------------------------------------


def _fake_engine():
    frames, ended = [], []

    async def queue_frame(frame):
        frames.append(frame)

    async def end_call_with_reason(reason, abort_immediately=False):
        ended.append(reason)

    return types.SimpleNamespace(
        task=types.SimpleNamespace(queue_frame=queue_frame),
        end_call_with_reason=end_call_with_reason,
        is_call_disposed=lambda: False,
        _frames=frames,
        _ended=ended,
    )


def _fake_lk():
    from api.services.pipecat.livekit_cold_transfer import SIP_KIND

    captured = {}

    async def list_participants(req):
        return types.SimpleNamespace(
            participants=[types.SimpleNamespace(kind=SIP_KIND, identity="sip_caller")]
        )

    async def transfer(req):
        captured["transfer_to"] = req.transfer_to

    async def aclose():
        pass

    lk = types.SimpleNamespace(
        room=types.SimpleNamespace(list_participants=list_participants),
        sip=types.SimpleNamespace(transfer_sip_participant=transfer),
        aclose=aclose,
    )
    return lk, captured


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_voice_transfer_during_suspension_announces_after_hours(
    console, health, monkeypatch
):
    """Positive control for the safetynet test below: same console state, a
    voice-triggered transfer (health config present) consults and is closed."""
    from api.services.pipecat.livekit_transfer_flow import execute_cold_transfer

    console["answer"] = "closed"
    eng = _fake_engine()
    lk, cap = _fake_lk()
    result = await execute_cold_transfer(
        eng,
        room_name="cs-room",
        destination="tel:+886277001234",
        schedule=SCHED,
        now=OPEN,
        lk=lk,
        queue_health_config=HEALTH_CFG,
        transfer_reason="voice_tool",
    )
    assert result == {"status": "after_hours", "action": "back_to_ai"}
    assert console["calls"] != []
    assert health["calls"] == 0
    assert "transfer_to" not in cap


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_safetynet_shaped_call_refers_during_suspension(
    console, health, events, monkeypatch
):
    """The safetynet's call shape REFERs even while the console says closed:
    no lookup, no hours.override_* event. A usable health config is passed on
    purpose, so the explicit bypass flag alone is what skips the lookup (with
    the config absent the lookup would be skipped anyway)."""
    from api.services.observability import call_outcome
    from api.services.pipecat import transfer_context_handoff
    from api.services.pipecat.livekit_transfer_flow import execute_cold_transfer

    async def no_handoff(*a, **k):
        return None

    async def no_outcome(*a, **k):
        return None

    monkeypatch.setattr(
        transfer_context_handoff, "prepare_transfer_handoff", no_handoff
    )
    monkeypatch.setattr(call_outcome, "record_call_outcome", no_outcome)
    console["answer"] = "closed"
    eng = _fake_engine()
    lk, cap = _fake_lk()
    result = await execute_cold_transfer(
        eng,
        room_name="cs-room",
        destination="tel:+886900000000",
        schedule=None,
        now=OPEN,
        lk=lk,
        transfer_reason="safetynet",
        queue_health_config=HEALTH_CFG,
        consult_hours_override=False,
    )
    assert result["status"] == "success"
    assert health["calls"] == 1  # the config is live: health is still probed
    assert cap["transfer_to"] == "tel:+886900000000"
    assert console["calls"] == []
    assert not [e for e, _ in events if e.startswith("hours.override")]


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_executor_passes_room_and_flag_to_the_gate(monkeypatch):
    from api.services.pipecat import livekit_transfer_flow as flow

    seen = {}

    async def fake_resolve(schedule, action, now, config, **kw):
        seen.update(kw)
        return TransferDecision.AFTER_HOURS_BACK_TO_AI

    monkeypatch.setattr(flow, "resolve_transfer_decision", fake_resolve)
    eng = _fake_engine()
    await flow.execute_cold_transfer(
        eng,
        room_name="cs-room",
        destination="tel:+886277001234",
        consult_hours_override=False,
    )
    assert seen == {"room_name": "cs-room", "consult_hours_override": False}


# --- capacity overflow gate ---------------------------------------------------


def _patch_transfer_config(monkeypatch, config):
    from api.db import db_client
    from api.services.pipecat import transfer_call_config
    from api.tests.support.workflow_rows import workflow_row

    async def fake_get_workflow(workflow_id, *, organization_id):
        return workflow_row(organization_id=9)

    async def fake_find(workflow, organization_id):
        return config

    monkeypatch.setattr(db_client, "get_workflow", fake_get_workflow)
    monkeypatch.setattr(transfer_call_config, "find_transfer_call_config", fake_find)


async def test_overflow_gate_follows_suspension(console, health, monkeypatch):
    _patch_transfer_config(monkeypatch, {**HEALTH_CFG, "schedule": SCHED})
    console["answer"] = "closed"
    assert not await capacity_gate._gate_allows(1, 2, OPEN, room_name="r")
    assert health["calls"] == 0


async def test_overflow_gate_follows_exception_open(console, health, monkeypatch):
    _patch_transfer_config(monkeypatch, {**HEALTH_CFG, "schedule": SCHED})
    console["answer"] = "open"
    assert await capacity_gate._gate_allows(1, 2, CLOSED, room_name="r")


async def test_overflow_gate_without_transfer_tool_stays_quiet(
    console, health, events, monkeypatch
):
    notified = []
    from api.services.observability import alerts

    monkeypatch.setattr(alerts, "notify", lambda e, f: notified.append((e, f)))
    _patch_transfer_config(monkeypatch, None)
    assert await capacity_gate._gate_allows(1, 2, OPEN)
    assert console["calls"] == []
    assert not [e for e, _ in notified if e.startswith("hours.override")]


async def test_overflow_passes_room_name_to_the_gate(monkeypatch):
    seen = {}

    async def allow(workflow_id, organization_id, now, *, room_name=""):
        seen["room_name"] = room_name
        return False

    monkeypatch.setattr(capacity_gate, "_gate_allows", allow)
    monkeypatch.delenv("CAPACITY_OVERFLOW_TRANSFER_TO", raising=False)
    monkeypatch.setenv("CAPACITY_OVERFLOW_TRANSFER_TO", "tel:+886900000000")

    async def no_participant(room_name, lk=None):
        return None

    from api.services.pipecat import livekit_cold_transfer, livekit_safetynet

    class _Api:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(livekit_cold_transfer, "livekit_api", lambda lk=None: _Api())
    monkeypatch.setattr(
        livekit_cold_transfer, "wait_for_sip_participant", no_participant
    )

    async def delete_room(room_name, client):
        return None

    monkeypatch.setattr(livekit_safetynet, "delete_room", delete_room)
    monkeypatch.setattr(capacity_gate.call_events, "emit", lambda *a, **k: None)
    await capacity_gate.capacity_overflow(
        "cs-overflow", active=6, limit=6, workflow_id=1, organization_id=2
    )
    assert seen == {"room_name": "cs-overflow"}


async def test_both_lookups_stuck_stay_within_gate_stage_budget(monkeypatch):
    """Both serial lookups sleep to their caps: the gate stage still ends
    within OVERFLOW_GATE_PROBE_SECONDS (+1 s scheduling slack — the stage
    itself is 2 × 2 s of real timeouts; without the doubled budget it would
    overrun by a whole 2 s probe), so it cannot eat the budget the overflow
    chain reserves for the later stages."""
    _patch_transfer_config(
        monkeypatch,
        {**HEALTH_CFG, "schedule": None, "queueHealthTimeoutSeconds": 99},
    )

    async def stuck_console(url, token, timeout):
        await asyncio.sleep(60)

    async def stuck_health(url, token, timeout):
        await asyncio.sleep(60)

    monkeypatch.setattr(ho, "_default_probe", stuck_console)
    monkeypatch.setattr(qh, "_http_health", stuck_health)
    qh.reset_cache()
    loop = asyncio.get_running_loop()
    start = loop.time()
    try:
        allowed = await capacity_gate._gate_allows(
            1, 2, datetime.now(UTC), room_name="r"
        )
    finally:
        qh.reset_cache()
    elapsed = loop.time() - start
    assert allowed is False  # health timed out -> unhealthy -> no REFER
    assert capacity_gate.OVERFLOW_GATE_PROBE_SECONDS == 2 * qh.MAX_TIMEOUT_SECONDS
    assert elapsed <= capacity_gate.OVERFLOW_GATE_PROBE_SECONDS + 1.0
    # the chain bound still reserves every later stage in full
    from api.services.pipecat.livekit_answer import hard_cap_seconds

    assert capacity_gate.overflow_action_timeout() == pytest.approx(
        capacity_gate.OVERFLOW_GATE_PROBE_SECONDS
        + capacity_gate.OVERFLOW_POLL_SECONDS
        + hard_cap_seconds()
        + capacity_gate.OVERFLOW_REFER_SECONDS
        + capacity_gate.OVERFLOW_DELETE_SECONDS
    )

"""Safetynet tests (S-L3-SAFETYNET): dispatch-face fallback, mid-call fatal
transfer, silence watchdog, config validation, structured events."""

import asyncio
import types

import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    ClientConnectedFrame,
    ErrorFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
)

from api.db.telephony_phone_number_client import ResolvedDid
from api.services.ccp.tenant_settings import env_settings
from api.services.pipecat import livekit_safetynet as sn
from api.services.pipecat.livekit_safetynet import (
    SafetynetWatchdog,
    claim,
    midcall_safetynet,
    release,
    server_side_safetynet,
    validate_safetynet_config,
)
from api.tests.support.livekit_failure_fakes import env_snapshot

# Single-tenant baseline (mt-s1-tenant-settings AC1): every call's tenant
# snapshot is the first tenant's env defaults.
pytestmark = pytest.mark.usefixtures("single_tenant_env")


@pytest.fixture(autouse=True)
def _reset_latch():
    sn._fired_runs.clear()
    sn._fired_order.clear()
    yield


@pytest.fixture(autouse=True)
def answer(monkeypatch):
    """No rtc in these tests: the answering participant is faked, and its log
    is shared with ``_fake_lk(log=answer.log)`` to assert the exit order."""
    from api.tests.support.answer_fakes import install

    return install(monkeypatch, [])


@pytest.fixture
def events(monkeypatch):
    captured = []

    def fake_log_event(event, **fields):
        captured.append({"event": event, **fields})

    monkeypatch.setattr(sn, "log_event", fake_log_event)
    return captured


def _fake_lk(participants, *, raise_on_transfer=False, log=None, delete_error=None):
    captured = {"deleted": [], "transfers": []}
    log = [] if log is None else log

    async def list_participants(req):
        return types.SimpleNamespace(participants=participants)

    async def transfer(req):
        if raise_on_transfer:
            raise RuntimeError("provider rejected")
        captured["transfers"].append(req.transfer_to)
        log.append(("refer", req.transfer_to))

    async def delete_room(req):
        if delete_error is not None:
            raise delete_error
        captured["deleted"].append(req.room)
        log.append(("delete", req.room))

    return types.SimpleNamespace(
        room=types.SimpleNamespace(
            list_participants=list_participants, delete_room=delete_room
        ),
        sip=types.SimpleNamespace(transfer_sip_participant=transfer),
    ), captured


def _sip_caller():
    from api.services.pipecat.livekit_cold_transfer import SIP_KIND

    return types.SimpleNamespace(kind=SIP_KIND, identity="sip_abc")


async def await_fallback(fallback_coro):
    """Await the route's _fallback and the background safetynet task it spawns."""
    task = await fallback_coro
    if task is not None:
        await task


# --- config validation (1.1) ---


def test_validate_config_unset_ok(monkeypatch):
    monkeypatch.delenv("SAFETYNET_FALLBACK_QUEUE", raising=False)
    monkeypatch.delenv("SAFETYNET_MAX_SILENCE_SECONDS", raising=False)
    validate_safetynet_config()


def test_validate_config_valid_queue_ok(monkeypatch):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    validate_safetynet_config()


def test_validate_config_bad_queue_fails(monkeypatch):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "0912345678")
    with pytest.raises(RuntimeError, match="SAFETYNET_FALLBACK_QUEUE"):
        validate_safetynet_config()


def test_validate_config_premium_rate_queue_fails(monkeypatch):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+19005550000")
    with pytest.raises(RuntimeError, match="premium-rate"):
        validate_safetynet_config()


def test_validate_config_premium_rate_sip_user_fails(monkeypatch):
    # three-step normalisation: sip: user part before the @, leading + stripped
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "sip:1900@pbx.example")
    with pytest.raises(RuntimeError, match="premium-rate"):
        validate_safetynet_config()


def test_validate_config_premium_rate_queue_fails_with_explicit_overflow(monkeypatch):
    # The gap this closes: with an explicit overflow target set,
    # overflow_transfer_to() returns it verbatim, so validate_capacity_config
    # never sees the safetynet value — it was unchecked at every enforcement
    # point despite being what the dispatch face actually dials.
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+19005550000")
    monkeypatch.setenv("CAPACITY_OVERFLOW_TRANSFER_TO", "tel:+886900000000")
    with pytest.raises(RuntimeError, match="premium-rate"):
        validate_safetynet_config()


def test_validate_config_non_premium_sip_queue_ok(monkeypatch):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "sip:queue@pbx.example")
    validate_safetynet_config()


def test_validate_config_bad_seconds_fails(monkeypatch):
    monkeypatch.setenv("SAFETYNET_MAX_SILENCE_SECONDS", "eight")
    with pytest.raises(RuntimeError, match="SAFETYNET_MAX_SILENCE_SECONDS"):
        validate_safetynet_config()


def test_validate_config_nonpositive_seconds_fails(monkeypatch):
    monkeypatch.setenv("SAFETYNET_MAX_SILENCE_SECONDS", "0")
    with pytest.raises(RuntimeError, match="must be > 0"):
        validate_safetynet_config()


# --- once-per-run latch ---


def test_claim_is_sticky_per_run():
    assert claim(41)
    assert not claim(41)
    assert claim(42)


def test_claim_without_run_id_never_latches():
    # Pre-run dispatch failures repeat per DID (room names are cs-<DID>);
    # latching them would poison the phone number for later calls.
    assert claim(None)
    assert claim(None)


def test_release_reopens_claim():
    assert claim(41)
    release(41)
    assert claim(41)


def test_claim_evicts_oldest_beyond_cap():
    for i in range(sn._MAX_FIRED + 1):
        assert claim(i)
    assert claim(0)  # evicted, claimable again
    assert not claim(sn._MAX_FIRED)


# --- dispatch face (2.x) ---


@pytest.mark.asyncio
async def test_non_cs_room_ignored(monkeypatch, events):
    lk, cap = _fake_lk([_sip_caller()])
    await server_side_safetynet(
        "playground-room", "no_did", lk=lk, settings=env_settings(None)
    )
    assert cap["transfers"] == [] and cap["deleted"] == []
    assert events == []


@pytest.mark.asyncio
async def test_dispatch_refer_to_fallback_queue(monkeypatch, events):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    lk, cap = _fake_lk([_sip_caller()])
    await server_side_safetynet(
        "cs-+886912",
        "unmapped_did",
        workflow_run_id=7,
        lk=lk,
        settings=env_settings(None),
    )
    assert cap["transfers"] == ["tel:+886900000000"]
    assert cap["deleted"] == []
    assert [e["event"] for e in events] == [
        "safetynet.triggered",
        "safetynet.transfer_ok",
    ]
    assert events[0]["reason"] == "unmapped_did"
    assert events[0]["workflow_run_id"] == 7
    assert events[1]["elapsed_ms"] is not None


@pytest.mark.asyncio
async def test_dispatch_refer_failure_deletes_room(monkeypatch, events):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    lk, cap = _fake_lk([_sip_caller()], raise_on_transfer=True)
    await server_side_safetynet(
        "cs-+886912", "launch_failed", lk=lk, settings=env_settings(None)
    )
    assert cap["deleted"] == ["cs-+886912"]
    assert [e["event"] for e in events] == [
        "safetynet.triggered",
        "safetynet.transfer_failed",
        "safetynet.terminated",
    ]


@pytest.mark.asyncio
async def test_dispatch_no_sip_caller_deletes_room(monkeypatch, events):
    from api.services.pipecat import livekit_cold_transfer

    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    # exhaust the SIP-participant wait without 6×500ms of real sleeping
    monkeypatch.setattr(livekit_cold_transfer, "WAIT_SIP_INTERVAL_SECONDS", 0.0)
    web = types.SimpleNamespace(kind=0, identity="agent-1")
    lk, cap = _fake_lk([web])
    await server_side_safetynet(
        "cs-+886912", "no_did", lk=lk, settings=env_settings(None)
    )
    assert cap["transfers"] == []
    assert cap["deleted"] == ["cs-+886912"]
    assert events[-1]["event"] == "safetynet.terminated"


@pytest.mark.asyncio
async def test_dispatch_unconfigured_queue_deletes_room(monkeypatch, events):
    monkeypatch.delenv("SAFETYNET_FALLBACK_QUEUE", raising=False)
    lk, cap = _fake_lk([_sip_caller()])
    await server_side_safetynet(
        "cs-+886912", "no_did", lk=lk, settings=env_settings(None)
    )
    assert cap["transfers"] == []
    assert cap["deleted"] == ["cs-+886912"]


@pytest.mark.asyncio
async def test_dispatch_second_trigger_same_run_skipped(monkeypatch, events):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    lk, cap = _fake_lk([_sip_caller()])
    await server_side_safetynet(
        "cs-+886912",
        "launch_failed",
        workflow_run_id=9,
        lk=lk,
        settings=env_settings(None),
    )
    await server_side_safetynet(
        "cs-+886912",
        "pipeline_exception",
        workflow_run_id=9,
        lk=lk,
        settings=env_settings(None),
    )
    assert cap["transfers"] == ["tel:+886900000000"]
    assert len([e for e in events if e["event"] == "safetynet.triggered"]) == 1


@pytest.mark.asyncio
async def test_dispatch_next_call_same_room_not_poisoned(monkeypatch, events):
    """Room names repeat per DID (cs-{call.to}): a fired safetynet for one call
    must not block the next call's safetynet on the same number."""
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    lk, cap = _fake_lk([_sip_caller()])
    await server_side_safetynet(
        "cs-+886912",
        "launch_failed",
        workflow_run_id=1,
        lk=lk,
        settings=env_settings(None),
    )
    await server_side_safetynet(
        "cs-+886912",
        "launch_failed",
        workflow_run_id=2,
        lk=lk,
        settings=env_settings(None),
    )
    assert len(cap["transfers"]) == 2


@pytest.mark.asyncio
async def test_launch_failed_via_done_callback(monkeypatch):
    """Real launch failures happen inside the fire-and-forget pipeline task;
    the done callback must route them to fallback with the run id (2.2)."""
    from api.services.pipecat import livekit_dispatcher, run_pipeline

    async def resolver(did):
        return ResolvedDid(
            workflow_id=1, organization_id=2, tenant_status="active", mapped=True
        )

    async def fake_create_workflow_run(**kw):
        return types.SimpleNamespace(id=77)

    async def exploding_pipeline(**kw):
        raise RuntimeError("transport connect failed")

    fb = {}

    async def fallback(room, reason, workflow_run_id=None, resolved=None):
        fb.update(room=room, reason=reason, workflow_run_id=workflow_run_id)

    from api.db import db_client

    monkeypatch.setattr(db_client, "create_workflow_run", fake_create_workflow_run)
    monkeypatch.setattr(run_pipeline, "run_pipeline_livekit", exploding_pipeline)
    monkeypatch.setattr(livekit_dispatcher, "_sign_agent_token", lambda r, i: "jwt")
    monkeypatch.setenv("LIVEKIT_URL", "ws://test")

    await livekit_dispatcher.dispatch_livekit_call(
        "cs-+886912345678",
        {"sip.trunkPhoneNumber": "+886912345678"},
        resolver,
        fallback,
    )
    for _ in range(10):  # let the task die and the callback's task run
        await asyncio.sleep(0)
    assert fb == {
        "room": "cs-+886912345678",
        "reason": "launch_failed",
        "workflow_run_id": 77,
    }


@pytest.mark.asyncio
async def test_prelaunch_failure_routes_to_fallback(monkeypatch):
    """DB/env/token failures before the task exists must also hit fallback,
    not escape to the webhook handler as a 500."""
    from api.services.pipecat import livekit_dispatcher

    async def resolver(did):
        return ResolvedDid(
            workflow_id=1, organization_id=2, tenant_status="active", mapped=True
        )

    async def broken_create_workflow_run(**kw):
        raise RuntimeError("db blip")

    fb = {}

    async def fallback(room, reason, workflow_run_id=None, resolved=None):
        fb.update(reason=reason, workflow_run_id=workflow_run_id)

    from api.db import db_client

    monkeypatch.setattr(db_client, "create_workflow_run", broken_create_workflow_run)
    await livekit_dispatcher.dispatch_livekit_call(
        "cs-+886912345678",
        {"sip.trunkPhoneNumber": "+886912345678"},
        resolver,
        fallback,
    )
    assert fb == {"reason": "launch_failed", "workflow_run_id": None}


@pytest.mark.asyncio
async def test_closing_end_never_refers_even_with_queue(monkeypatch, events, answer):
    """Another org's unmapped number: end prompt, then the room is deleted;
    the platform fallback queue (first tenant's agents) is not used."""
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    lk, cap = _fake_lk([_sip_caller()], log=answer.log)
    await server_side_safetynet(
        "cs-+886912",
        "unmapped_did_other_org",
        lk=lk,
        closing="end",
        settings=env_settings(None),
    )
    assert cap["transfers"] == []
    assert cap["deleted"] == ["cs-+886912"]
    # review round 2 R13: the caller hears the end prompt before the room goes
    assert answer.log == [
        ("answer", "cs-+886912"),
        ("play", "end"),
        ("delete", "cs-+886912"),
        ("disconnect", "cs-+886912"),
    ]
    assert [e["event"] for e in events] == [
        "safetynet.triggered",
        "safetynet.terminated",
    ]


@pytest.fixture
def emitted(monkeypatch):
    from api.services.observability import call_events

    captured = []

    def fake_emit(event, **fields):
        captured.append({"event": event, **fields})

    monkeypatch.setattr(call_events, "emit", fake_emit)
    return captured


async def _dispatch_through_route(monkeypatch, answer, resolved, attributes=None):
    """Public dispatch entry with the route's real fallback (no layer between
    the dispatcher and the answering participant mocked)."""
    from contextlib import asynccontextmanager

    from api.db.telephony_phone_number_client import ResolvedDid
    from api.routes import livekit as livekit_route
    from api.services.pipecat import livekit_cold_transfer
    from api.services.pipecat.livekit_dispatcher import (
        SIP_DIALED_ATTRIBUTE,
        dispatch_livekit_call,
    )

    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", "1")
    lk, cap = _fake_lk([_sip_caller()], log=answer.log)

    @asynccontextmanager
    async def fake_api(given=None):
        yield lk

    monkeypatch.setattr(livekit_cold_transfer, "livekit_api", fake_api)
    spawned = []
    real_fallback = livekit_route._fallback

    async def fallback(*args, **kwargs):
        spawned.append(await real_fallback(*args, **kwargs))

    async def resolver(did):
        return ResolvedDid(*resolved)

    await dispatch_livekit_call(
        "cs-+886912",
        attributes or {SIP_DIALED_ATTRIBUTE: "+886221110002"},
        resolver,
        fallback,
    )
    for task in spawned:
        await task
    return cap


@pytest.mark.asyncio
async def test_other_org_call_through_dispatch_plays_end_prompt(
    monkeypatch, events, answer
):
    """review round 2 R13: a call that must not be REFERred is answered,
    hears the end prompt and is ended — never sent to the platform queue."""
    cap = await _dispatch_through_route(monkeypatch, answer, (None, 7, "active", False))
    assert cap["transfers"] == []
    assert answer.log == [
        ("answer", "cs-+886912"),
        ("play", "end"),
        ("delete", "cs-+886912"),
        ("disconnect", "cs-+886912"),
    ]
    assert [e["event"] for e in events] == [
        "safetynet.triggered",
        "safetynet.terminated",
    ]
    assert events[0]["reason"] == "unmapped_did_other_org"


@pytest.mark.asyncio
@pytest.mark.parametrize("mapped", [True, False], ids=["mapped", "unmapped"])
async def test_suspended_call_through_dispatch_plays_suspended_prompt(
    monkeypatch, events, emitted, answer, mapped
):
    """mt-s1-tenant-settings 7.3: the "service suspended" prompt, then the room
    is deleted; no REFER, no safetynet page, one ``tenant.suspended_call``
    without the caller's number."""
    cap = await _dispatch_through_route(
        monkeypatch,
        answer,
        (11 if mapped else None, 7, "suspended", mapped),
        {"sip.trunkPhoneNumber": "+886221110002", "sip.phoneNumber": "+886912000111"},
    )
    assert cap["transfers"] == []
    assert answer.log == [
        ("answer", "cs-+886912"),
        ("play", "suspended"),
        ("delete", "cs-+886912"),
        ("disconnect", "cs-+886912"),
    ]
    assert events == []  # no run: not a safetynet incident
    suspended = [e for e in emitted if e["event"] == "tenant.suspended_call"]
    assert suspended == [
        {
            "event": "tenant.suspended_call",
            "room_name": "cs-+886912",
            "reason": "tenant_suspended",
            "organization_id": 7,
            "stage": "answer",
        }
    ]
    assert "+886912000111" not in repr(emitted)


@pytest.mark.asyncio
async def test_suspended_prompt_unavailable_deletes_room_unanswered(
    monkeypatch, events, emitted, answer
):
    answer.unavailable.add("suspended")
    cap = await _dispatch_through_route(monkeypatch, answer, (11, 7, "suspended", True))
    assert cap["transfers"] == []
    assert answer.entered == []  # never answered: the delete is a 486
    assert cap["deleted"] == ["cs-+886912"]
    assert [e["stage"] for e in emitted if e["event"] == "tenant.suspended_call"] == [
        "prompt_unavailable"
    ]


@pytest.mark.asyncio
async def test_suspended_prompt_failure_still_deletes_room(
    monkeypatch, emitted, answer
):
    """The prompt fails mid-play (or the participant is saturated): the room
    is still deleted — an explicit end, never a silent room (C4)."""
    answer.fail_at["suspended"] = "play"
    cap = await _dispatch_through_route(monkeypatch, answer, (11, 7, "suspended", True))
    assert cap["transfers"] == []
    assert cap["deleted"] == ["cs-+886912"]


def test_suspended_call_pages_only_when_unanswered(monkeypatch):
    from api.services.observability import alerts

    sent = []
    monkeypatch.setenv("OBS_ALERT_WEBHOOK_URL", "http://alert.invalid")
    monkeypatch.setattr(alerts, "spawn", lambda coro: (sent.append(coro), coro.close()))
    for stage in ("answer", "prompt_unavailable"):
        alerts.notify(
            "tenant.suspended_call",
            {"room_name": "cs-+886912", "reason": "tenant_suspended", "stage": stage},
        )
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_route_fallback_passes_closing(monkeypatch):
    from api.routes import livekit as livekit_route

    called = {}

    async def fake_safetynet(
        room, reason, workflow_run_id=None, lk=None, *, settings, closing=None
    ):
        called.update(reason=reason, closing=closing, settings=settings)

    monkeypatch.setattr(sn, "server_side_safetynet", fake_safetynet)
    await await_fallback(
        livekit_route._fallback(
            "cs-+886912", "unmapped_did_other_org", None, None, closing="end"
        )
    )
    # A closing never loads a snapshot: nothing to REFER to.
    assert called == {
        "reason": "unmapped_did_other_org",
        "closing": "end",
        "settings": None,
    }


@pytest.mark.asyncio
async def test_route_fallback_wired_to_safetynet(monkeypatch):
    from api.routes import livekit as livekit_route

    called = {}

    async def fake_safetynet(
        room, reason, workflow_run_id=None, lk=None, *, settings, closing=None
    ):
        called.update(room=room, reason=reason, workflow_run_id=workflow_run_id)

    monkeypatch.setattr(sn, "server_side_safetynet", fake_safetynet)
    await await_fallback(livekit_route._fallback("cs-+886912", "no_did", None, None))
    assert called == {"room": "cs-+886912", "reason": "no_did", "workflow_run_id": None}


@pytest.mark.asyncio
async def test_e2e_route_fallback_refers_caller(monkeypatch, events):
    """Route fallback → server-side safetynet → SIP REFER, no layer mocked in
    between (4.2): the caller lands on the fallback queue, not in silence."""
    from api.routes import livekit as livekit_route
    from api.services.pipecat import livekit_cold_transfer

    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "sip:queue@pbx.example")
    monkeypatch.setenv("LIVEKIT_URL", "ws://test")
    monkeypatch.setenv("LIVEKIT_API_KEY", "k")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "s")
    captured = {}

    async def fake_transfer(room, destination, **kwargs):
        captured.update(
            room=room,
            destination=destination,
            play_dialtone=kwargs.get("play_dialtone"),
        )
        return {"status": "success", "action": "transferred"}

    async def fake_wait(room, **kwargs):
        return "sip_abc"

    monkeypatch.setattr(livekit_cold_transfer, "cold_transfer_to_human", fake_transfer)
    monkeypatch.setattr(livekit_cold_transfer, "wait_for_sip_participant", fake_wait)
    await await_fallback(
        livekit_route._fallback("cs-+886912345678", "unmapped_did", None, None)
    )
    assert captured == {
        "room": "cs-+886912345678",
        "destination": "sip:queue@pbx.example",
        "play_dialtone": True,
    }
    assert [e["event"] for e in events] == [
        "safetynet.triggered",
        "safetynet.transfer_ok",
    ]


# --- mid-call face (3.x) ---


def _fake_engine():
    """Engine whose TTS is healthy: a queued prompt plays and ends at once."""
    from pipecat.frames.frames import TTSSpeakFrame

    from api.services.pipecat.livekit_failure_exits import CallFailureState

    frames = []
    state = CallFailureState()

    async def queue_frame(frame, *_direction):
        frames.append(frame)
        if isinstance(frame, TTSSpeakFrame):
            state.playback.note_started(BotStartedSpeakingFrame())
            state.playback.note_stopped(BotStoppedSpeakingFrame())

    async def end_call_with_reason(reason, abort_immediately=False):
        calls.append(reason)

    async def resolve_transfer_call_config():
        return {"destination": "tel:+886955555555"}

    calls = []
    engine = types.SimpleNamespace(
        task=types.SimpleNamespace(queue_frame=queue_frame),
        end_call_with_reason=end_call_with_reason,
        resolve_transfer_call_config=resolve_transfer_call_config,
        is_call_disposed=lambda: False,
        get_tenant_settings=env_snapshot,
        failure_state=state,
    )
    return engine, frames, calls


def _capture_execute(monkeypatch, result):
    from api.services.pipecat import livekit_transfer_flow

    captured = {}

    async def fake_execute(engine, **kwargs):
        captured.update(kwargs)
        if kwargs.get("before_refer") is not None:
            await kwargs["before_refer"]()
        return result

    monkeypatch.setattr(livekit_transfer_flow, "execute_cold_transfer", fake_execute)
    return captured


@pytest.mark.asyncio
async def test_midcall_bypasses_business_hours(monkeypatch, events):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    captured = _capture_execute(
        monkeypatch, {"status": "success", "action": "transferred"}
    )
    engine, frames, _ = _fake_engine()
    await midcall_safetynet(
        engine,
        room_name="cs-+886912",
        reason="bot_silence",
        workflow_run_id=11,
        state=engine.failure_state,
    )
    assert captured["schedule"] is None
    assert captured["destination"] == "tel:+886900000000"
    assert captured["transfer_reason"] == "safetynet"
    assert any(
        "轉接專員" in getattr(f, "text", "") for f in frames
    )  # pre-REFER announce
    assert [e["event"] for e in events] == [
        "safetynet.triggered",
        "safetynet.transfer_ok",
    ]


@pytest.mark.asyncio
async def test_midcall_destination_falls_back_to_workflow_config(monkeypatch, events):
    monkeypatch.delenv("SAFETYNET_FALLBACK_QUEUE", raising=False)
    captured = _capture_execute(
        monkeypatch, {"status": "success", "action": "transferred"}
    )
    engine, _, _ = _fake_engine()
    await midcall_safetynet(
        engine,
        room_name="cs-+886912",
        reason="fatal_error",
        workflow_run_id=11,
        state=engine.failure_state,
    )
    assert captured["destination"] == "tel:+886955555555"


@pytest.mark.asyncio
async def test_midcall_failure_announces_and_ends(monkeypatch, events):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    _capture_execute(
        monkeypatch,
        {"status": "failed", "action": "transfer_failed", "reason": "sip_refer_error"},
    )
    engine, frames, calls = _fake_engine()
    await midcall_safetynet(
        engine,
        room_name="cs-+886912",
        reason="bot_silence",
        workflow_run_id=11,
        state=engine.failure_state,
    )
    assert any("請稍後再撥" in getattr(f, "text", "") for f in frames)
    assert calls == ["pipeline_error"]
    assert [e["event"] for e in events] == [
        "safetynet.triggered",
        "safetynet.transfer_failed",
        "safetynet.terminated",
    ]


@pytest.mark.asyncio
async def test_midcall_yields_to_inflight_transfer(monkeypatch, events):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    _capture_execute(
        monkeypatch,
        {
            "status": "failed",
            "action": "transfer_failed",
            "reason": "already_transferring",
        },
    )
    engine, _, calls = _fake_engine()
    outcome = await midcall_safetynet(
        engine,
        room_name="cs-+886912",
        reason="fatal_error",
        workflow_run_id=11,
        state=engine.failure_state,
    )
    assert outcome == "yielded"  # the watchdog re-arms on this
    assert claim(11)  # latch released for the next trigger
    assert calls == []  # the in-flight transfer owns the exit
    assert [e["event"] for e in events] == ["safetynet.triggered"]


@pytest.mark.asyncio
async def test_midcall_engine_exception_falls_back_to_server_side(monkeypatch, events):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    from api.services.pipecat import livekit_transfer_flow

    async def broken_execute(engine, **kwargs):
        raise RuntimeError("engine half dead")

    monkeypatch.setattr(livekit_transfer_flow, "execute_cold_transfer", broken_execute)

    called = {}

    async def fake_server_side(room, reason, workflow_run_id=None, lk=None, **kw):
        called.update(room=room, reason=reason, workflow_run_id=workflow_run_id)

    monkeypatch.setattr(sn, "server_side_safetynet", fake_server_side)
    engine, _, _ = _fake_engine()
    await midcall_safetynet(
        engine,
        room_name="cs-+886912",
        reason="bot_silence",
        workflow_run_id=11,
        state=engine.failure_state,
    )
    # release() reopened the claim so the server-side path can take over
    assert called == {
        "room": "cs-+886912",
        "reason": "midcall_safetynet_error",
        "workflow_run_id": 11,
    }
    assert claim(11)


@pytest.mark.asyncio
async def test_midcall_second_trigger_skipped(monkeypatch, events):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+886900000000")
    captured = _capture_execute(
        monkeypatch,
        {"status": "failed", "action": "transfer_failed", "reason": "sip_refer_error"},
    )
    engine, _, _ = _fake_engine()
    await midcall_safetynet(
        engine,
        room_name="cs-+886912",
        reason="bot_silence",
        workflow_run_id=11,
        state=engine.failure_state,
    )
    captured.clear()
    await midcall_safetynet(
        engine,
        room_name="cs-+886912",
        reason="fatal_error",
        workflow_run_id=11,
        state=engine.failure_state,
    )
    assert captured == {}  # sticky latch: no second transfer even after failure


# --- watchdog (3.2) ---


def _push(frame):
    return types.SimpleNamespace(frame=frame)


def _watchdog(t, fired):
    async def on_fatal(reason):
        fired.append(reason)

    return SafetynetWatchdog(
        on_fatal=on_fatal,
        threshold_seconds=8.0,
        poll_seconds=999,  # monitor loop idle; tests drive due() directly
        clock=lambda: t[0],
    )


@pytest.mark.asyncio
async def test_watchdog_fires_on_owed_reply_silence():
    t, fired = [0.0], []
    wd = _watchdog(t, fired)
    await wd.on_push_frame(_push(UserStoppedSpeakingFrame()))
    t[0] = 7.9
    assert not wd.due(t[0])
    t[0] = 8.1
    assert wd.due(t[0])
    wd._fire("bot_silence")
    await asyncio.sleep(0)
    assert fired == ["bot_silence"]
    await wd.stop()


@pytest.mark.asyncio
async def test_watchdog_disarms_on_bot_speech():
    t, fired = [0.0], []
    wd = _watchdog(t, fired)
    await wd.on_push_frame(_push(UserStoppedSpeakingFrame()))
    await wd.on_push_frame(_push(BotStartedSpeakingFrame()))
    t[0] = 100.0
    assert not wd.due(t[0])
    await wd.stop()


@pytest.mark.asyncio
async def test_watchdog_disarms_when_user_speaks_again():
    t, fired = [0.0], []
    wd = _watchdog(t, fired)
    await wd.on_push_frame(_push(UserStoppedSpeakingFrame()))
    await wd.on_push_frame(
        _push(VADUserStartedSpeakingFrame(start_secs=0.2, timestamp=0.0))
    )
    t[0] = 100.0
    assert not wd.due(t[0])
    await wd.stop()


@pytest.mark.asyncio
async def test_watchdog_arms_for_greeting_on_connect():
    t, fired = [0.0], []
    wd = _watchdog(t, fired)
    await wd.on_push_frame(_push(ClientConnectedFrame()))
    t[0] = 8.1
    assert wd.due(t[0])
    await wd.stop()


@pytest.mark.asyncio
async def test_watchdog_suspended_during_tool_call():
    t, fired = [0.0], []
    wd = _watchdog(t, fired)
    await wd.on_push_frame(_push(UserStoppedSpeakingFrame()))
    await wd.on_push_frame(
        _push(
            FunctionCallInProgressFrame(
                function_name="lookup_ticket", tool_call_id="t1", arguments={}
            )
        )
    )
    t[0] = 100.0  # a slow MCP lookup must not be judged fatal
    assert not wd.due(t[0])
    await wd.on_push_frame(
        _push(
            FunctionCallResultFrame(
                function_name="lookup_ticket",
                tool_call_id="t1",
                arguments={},
                result={},
            )
        )
    )
    t[0] = 107.9  # clock restarts from the tool result
    assert not wd.due(t[0])
    t[0] = 108.1
    assert wd.due(t[0])
    await wd.stop()


@pytest.mark.asyncio
async def test_watchdog_fatal_error_fires_immediately():
    t, fired = [0.0], []
    wd = _watchdog(t, fired)
    await wd.on_push_frame(_push(ErrorFrame("llm dead", fatal=True)))
    await asyncio.sleep(0)
    assert fired == ["fatal_error"]
    await wd.on_push_frame(_push(ErrorFrame("stt dead", fatal=True)))
    await asyncio.sleep(0)
    assert fired == ["fatal_error"]  # fires once
    await wd.stop()


@pytest.mark.asyncio
async def test_watchdog_fatal_error_does_not_block_frame_path():
    """on_push_frame is awaited inline on the frame path; the safetynet's
    announce + REFER I/O must run in a background task, not inline."""
    started = asyncio.Event()
    release_cb = asyncio.Event()

    async def slow_on_fatal(reason):
        started.set()
        await release_cb.wait()

    wd = SafetynetWatchdog(on_fatal=slow_on_fatal, threshold_seconds=8.0)
    await asyncio.wait_for(
        wd.on_push_frame(_push(ErrorFrame("llm dead", fatal=True))), timeout=1.0
    )
    await asyncio.wait_for(started.wait(), timeout=1.0)
    release_cb.set()
    await wd.stop()


@pytest.mark.asyncio
async def test_watchdog_monitor_loop_fires():
    fired = []

    async def on_fatal(reason):
        fired.append(reason)

    wd = SafetynetWatchdog(on_fatal=on_fatal, threshold_seconds=0.02, poll_seconds=0.01)
    await wd.on_push_frame(_push(UserStoppedSpeakingFrame()))
    await asyncio.sleep(0.1)
    assert fired == ["bot_silence"]
    await wd.stop()


# --- ccp#7 D3: the watchdog install decision is a visible fact ---


def _livekit_run(room_name="cs-+886912345678", mode=None):
    from api.enums import WorkflowRunMode

    return types.SimpleNamespace(
        id=42,
        mode=WorkflowRunMode.LIVEKIT.value if mode is None else mode,
        initial_context={"room_name": room_name} if room_name else {},
    )


@pytest.fixture
def install_observability(monkeypatch):
    from api.services.observability import call_events

    events, outcomes = [], []
    monkeypatch.setattr(
        call_events, "emit", lambda event, **fields: events.append((event, fields))
    )

    async def fake_record(engine, workflow_run_id, *, outcome, transfer_reason=None):
        outcomes.append((workflow_run_id, outcome, transfer_reason))

    monkeypatch.setattr(sn, "record_call_outcome", fake_record)

    async def fake_fact(workflow_run_id, **facts):
        outcomes.append((workflow_run_id, "fact", facts))

    monkeypatch.setattr(sn, "record_call_fact", fake_fact)
    return events, outcomes


@pytest.mark.asyncio
async def test_watchdog_installs_quietly_with_room_name(install_observability):
    events, outcomes = install_observability
    engine, _, _ = _fake_engine()

    wd = await sn.resolve_safetynet_watchdog(engine, _livekit_run())

    assert isinstance(wd, SafetynetWatchdog)
    assert wd._room_name == "cs-+886912345678" and wd._workflow_run_id == 42
    assert events == [] and outcomes == []
    await wd.stop()


@pytest.mark.asyncio
async def test_watchdog_missing_room_name_is_visible_and_does_not_raise(
    install_observability,
):
    """The old install point was ``if safetynet_room:`` with no else — zero
    trace that C4's last line was absent for the whole call."""
    events, outcomes = install_observability
    engine, _, _ = _fake_engine()

    wd = await sn.resolve_safetynet_watchdog(engine, _livekit_run(room_name=None))

    assert wd is None
    assert [e[0] for e in events] == ["transfer.failed"]
    assert events[0][1]["reason"] == "safetynet_not_installed"
    assert events[0][1]["transfer_reason"] == "safetynet"
    assert events[0][1]["workflow_run_id"] == 42
    assert outcomes == [
        (
            42,
            "fact",
            {"safetynet_installed": False, "safetynet_not_installed_reason": "no_room"},
        )
    ]


@pytest.mark.asyncio
async def test_both_setup_markers_land_on_the_same_engine(monkeypatch):
    """Review gate #1: the production sequence is resolve_press0_gate then
    resolve_safetynet_watchdog on the *same* engine, both hitting the same
    missing room_name. With both as rank-1 outcomes the second was dropped.
    Real record_call_outcome / record_call_fact here — only the DB write and
    the event sink are captured."""
    from api.db import db_client
    from api.services.observability import call_events
    from api.services.pipecat.press0_gate import resolve_press0_gate

    events, annotations = [], []
    monkeypatch.setattr(
        call_events, "emit", lambda event, **fields: events.append(fields["reason"])
    )

    async def fake_update(run_id, **kwargs):
        annotations.append(kwargs["annotations"])

    async def fake_get(run_id):
        return None

    from api.services.observability import call_outcome as call_outcome_module

    monkeypatch.setattr(db_client, "update_workflow_run", fake_update)
    monkeypatch.setattr(call_outcome_module, "_persisted_outcome", fake_get)

    async def resolve_transfer_call_config():
        return {"destination": "tel:+886912345678"}

    engine = types.SimpleNamespace(
        _call_outcome=None, resolve_transfer_call_config=resolve_transfer_call_config
    )
    run = _livekit_run(room_name=None)

    assert await resolve_press0_gate(engine, run) is None
    assert await sn.resolve_safetynet_watchdog(engine, run) is None

    assert events == ["no_room", "safetynet_not_installed"]
    assert engine._call_outcome == "transfer_failed:press0_not_installed"
    assert {
        "safetynet_installed": False,
        "safetynet_not_installed_reason": "no_room",
    } in annotations
    # And the fact survives the outcome the call then ends with.
    from api.services.observability.call_outcome import record_call_outcome

    await record_call_outcome(engine, 42, outcome="transferred:voice_tool")
    merged = {}
    for a in annotations:
        merged.update(a)
    assert merged["safetynet_installed"] is False
    assert merged["call_outcome"] == "transferred:voice_tool"


@pytest.mark.asyncio
async def test_watchdog_skips_non_livekit_runs_quietly(install_observability):
    from api.enums import WorkflowRunMode

    events, outcomes = install_observability
    engine, _, _ = _fake_engine()

    assert (
        await sn.resolve_safetynet_watchdog(
            engine, _livekit_run(room_name=None, mode=WorkflowRunMode.WEBRTC.value)
        )
        is None
    )
    assert events == [] and outcomes == []


@pytest.mark.asyncio
async def test_watchdog_on_fatal_routes_to_midcall_with_the_run_room(
    monkeypatch, install_observability
):
    captured = {}

    async def fake_midcall(engine, *, room_name, reason, workflow_run_id, state):
        captured.update(room_name=room_name, reason=reason, run=workflow_run_id)

    monkeypatch.setattr(sn, "midcall_safetynet", fake_midcall)
    engine, _, _ = _fake_engine()
    wd = await sn.resolve_safetynet_watchdog(engine, _livekit_run())
    await wd._on_fatal("bot_silence")
    await wd.stop()
    assert captured == {
        "room_name": "cs-+886912345678",
        "reason": "bot_silence",
        "run": 42,
    }


@pytest.mark.asyncio
async def test_midcall_survives_resolver_returning_none(monkeypatch, events):
    """The mid-call call site (D4): a failed lookup now comes back as ``None``
    from the resolver itself; the safetynet must still reach the transfer
    flow (which reports the blank destination) instead of dying on setup."""
    monkeypatch.delenv("SAFETYNET_FALLBACK_QUEUE", raising=False)
    captured = _capture_execute(
        monkeypatch, {"status": "failed", "action": "transfer_failed", "reason": "x"}
    )
    engine, frames, calls = _fake_engine()

    async def resolve_none():
        return None

    engine.resolve_transfer_call_config = resolve_none
    await midcall_safetynet(
        engine,
        room_name="cs-+886912",
        reason="fatal_error",
        workflow_run_id=11,
        state=engine.failure_state,
    )
    assert captured["destination"] == ""
    assert calls  # explicit end, not silence


# --- reconciliation of undispatched rooms (livekit-event-wiring §2.4) -------


def _recon_lk(rooms: dict, *, fail=False):
    """rooms: name -> list of (identity, kind, joined_at, attributes)."""
    import types

    async def list_rooms(req):
        if fail:
            raise ConnectionError("livekit unreachable")
        return types.SimpleNamespace(
            rooms=[types.SimpleNamespace(name=n) for n in rooms]
        )

    async def list_participants(req):
        return types.SimpleNamespace(
            participants=[
                types.SimpleNamespace(
                    identity=i, kind=k, joined_at=j, attributes=a, sid=f"PA_{i}"
                )
                for i, k, j, a in rooms[req.room]
            ]
        )

    return types.SimpleNamespace(
        room=types.SimpleNamespace(
            list_rooms=list_rooms, list_participants=list_participants
        )
    )


NOW = 1_791_250_000.0
SIP = 3
STANDARD = 0


@pytest.fixture
def recon(monkeypatch):
    from api.services.pipecat import livekit_safetynet
    from api.services.pipecat.livekit_dispatcher import DispatchDedup

    handed = []

    async def fake_safetynet(room, reason, run_id=None, lk=None, **kw):
        handed.append((room, reason))

    monkeypatch.setattr(livekit_safetynet, "server_side_safetynet", fake_safetynet)
    return livekit_safetynet, DispatchDedup(), handed


async def test_reconcile_hands_stranded_caller_to_safetynet(recon):
    sn, dedup, handed = recon
    lk = _recon_lk(
        {"cs-_+886212345678_a": [("sip_x", SIP, NOW - 20, {"sip.callID": "SCL_1"})]}
    )
    n = await sn.reconcile_undispatched_rooms(lk, now=NOW, dedup=dedup)
    assert n == 1
    assert handed == [("cs-_+886212345678_a", "undispatched")]
    assert not dedup.claim("SCL_1")  # committed: a late webhook won't dispatch


@pytest.fixture
def recon_kw(monkeypatch):
    from api.services.pipecat import livekit_safetynet
    from api.services.pipecat.livekit_dispatcher import DispatchDedup

    handed = []

    async def fake_safetynet(room, reason, run_id=None, lk=None, **kw):
        handed.append((room, reason, kw))

    monkeypatch.setattr(livekit_safetynet, "server_side_safetynet", fake_safetynet)
    return livekit_safetynet, DispatchDedup(), handed


async def test_reconcile_suspended_tenant_gets_suspended_prompt(
    recon_kw, emitted, answer
):
    """7.4: no ``ResolvedDid`` — the same resolver gives the status; suspended
    → the suspended closing, no snapshot (nothing to REFER to)."""
    from api.db.telephony_phone_number_client import ResolvedDid

    sn_, dedup, handed = recon_kw

    async def resolver(did):
        return ResolvedDid(11, 7, "suspended", True)

    lk = _recon_lk(
        {
            "cs-_+886212345678_a": [
                ("sip_x", SIP, NOW - 20, {"sip.trunkPhoneNumber": "+886212345678"})
            ]
        }
    )
    n = await sn_.reconcile_undispatched_rooms(
        lk, now=NOW, dedup=dedup, resolver=resolver
    )
    assert n == 1
    assert handed == [
        (
            "cs-_+886212345678_a",
            "undispatched",
            {"settings": None, "closing": "suspended"},
        )
    ]
    assert [e["stage"] for e in emitted if e["event"] == "tenant.suspended_call"] == [
        "answer"
    ]


async def test_reconcile_status_lookup_failure_treated_as_active(
    recon_kw, emitted, monkeypatch
):
    """7.4: the lookup fails → not a closing (treated as active), D6's order
    picks the snapshot and pages ``tenant_settings.unresolved``."""
    from api.services.ccp import tenant_settings as ts
    from api.services.observability import alerts

    sn_, dedup, handed = recon_kw
    paged = []
    monkeypatch.setattr(alerts, "notify", lambda event, fields: paged.append(event))
    monkeypatch.setattr(ts, "_tenant_count", 1)
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", "1")

    async def resolver(did):
        raise ConnectionError("db down")

    lk = _recon_lk(
        {
            "cs-_+886212345678_a": [
                ("sip_x", SIP, NOW - 20, {"sip.trunkPhoneNumber": "+886212345678"})
            ]
        }
    )
    assert (
        await sn_.reconcile_undispatched_rooms(
            lk, now=NOW, dedup=dedup, resolver=resolver
        )
        == 1
    )
    [(room, reason, kw)] = handed
    assert kw["closing"] is None
    assert kw["settings"] is not None
    assert paged == ["tenant_settings.unresolved"]
    assert "tenant.suspended_call" not in [e["event"] for e in emitted]


async def test_reconcile_skips_rooms_that_need_no_rescue(recon):
    sn, dedup, handed = recon
    lk = _recon_lk(
        {
            # agent present
            "cs-_a": [
                ("sip_x", SIP, NOW - 60, {"sip.callID": "SCL_a"}),
                ("agent-7", STANDARD, NOW - 50, {}),
            ],
            # caller joined 5 s ago: normal dispatch still has time
            "cs-_b": [("sip_y", SIP, NOW - 5, {"sip.callID": "SCL_b"})],
            # no SIP caller left (e.g. transferred)
            "cs-_c": [],
            # not ours
            "queue-_d": [("sip_z", SIP, NOW - 60, {"sip.callID": "SCL_d"})],
        }
    )
    assert await sn.reconcile_undispatched_rooms(lk, now=NOW, dedup=dedup) == 0
    assert handed == []


async def test_reconcile_leaves_in_flight_dispatch_alone(recon):
    """派工進行中不誤收: the dispatcher's claim is the in-flight marker."""
    sn, dedup, handed = recon
    assert dedup.claim("SCL_1")  # webhook dispatch in progress, agent not in yet
    lk = _recon_lk({"cs-_a": [("sip_x", SIP, NOW - 20, {"sip.callID": "SCL_1"})]})
    assert await sn.reconcile_undispatched_rooms(lk, now=NOW, dedup=dedup) == 0
    assert handed == []


async def test_reconciler_loop_reports_listing_failure_and_continues(monkeypatch):
    import asyncio

    from api.services.pipecat import livekit_safetynet

    rounds = []
    emitted = []

    async def failing(lk=None, **kw):
        rounds.append(1)
        raise ConnectionError("livekit unreachable")

    monkeypatch.setattr(livekit_safetynet, "reconcile_undispatched_rooms", failing)
    monkeypatch.setattr(
        livekit_safetynet.call_events,
        "emit",
        lambda event, **kw: emitted.append(event),
    )
    task = asyncio.create_task(livekit_safetynet.run_reconciler(interval_seconds=0.01))
    for _ in range(50):
        if len(rounds) >= 2:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    assert len(rounds) >= 2
    assert set(emitted) == {livekit_safetynet.RECONCILE_FAILED_EVENT}


def test_reconciler_runs_only_in_the_webhook_worker(monkeypatch):
    from api.services.pipecat import livekit_safetynet

    started = []
    monkeypatch.setattr(
        livekit_safetynet, "spawn", lambda coro: started.append(coro.close()) or "task"
    )
    monkeypatch.setenv("LIVEKIT_URL", "ws://livekit-server:7880")
    monkeypatch.setattr("sys.argv", ["uvicorn", "api.app:app", "--port", "8001"])
    assert livekit_safetynet.start_reconciler() is None
    monkeypatch.setattr("sys.argv", ["uvicorn", "api.app:app", "--port", "8000"])
    assert livekit_safetynet.start_reconciler() == "task"
    monkeypatch.delenv("LIVEKIT_URL")
    assert livekit_safetynet.start_reconciler() is None


# --- forced end after a stalled graceful end (livekit-event-wiring 5.3) -----


async def test_force_end_after_deadline_deletes_room_and_cancels(monkeypatch):
    import types
    from unittest.mock import AsyncMock

    from api.services.pipecat import livekit_safetynet

    monkeypatch.setattr(livekit_safetynet, "SAFETYNET_END_DEADLINE_SECONDS", 0)
    deleted = AsyncMock()
    monkeypatch.setattr(
        "api.services.pipecat.livekit_call_events.delete_room_at_run_end", deleted
    )
    emitted = []
    monkeypatch.setattr(
        livekit_safetynet, "log_event", lambda event, **kw: emitted.append(event)
    )
    pipeline = types.SimpleNamespace(queue_frame=AsyncMock())
    task = types.SimpleNamespace(
        has_finished=lambda: False, cancel=AsyncMock(), _pipeline=pipeline
    )
    engine = types.SimpleNamespace(task=task)

    await livekit_safetynet._force_end_after_deadline(engine, "cs-x", 9)

    deleted.assert_awaited_once_with("cs-x", 9)
    from pipecat.frames.frames import CancelFrame

    # straight into the pipeline, not the worker's (blocked) push queue (F1)
    assert isinstance(pipeline.queue_frame.await_args.args[0], CancelFrame)
    task.cancel.assert_not_awaited()
    assert emitted == [livekit_safetynet.SAFETYNET_END_FORCED_EVENT]


async def test_force_end_is_noop_once_pipeline_finished(monkeypatch):
    import types
    from unittest.mock import AsyncMock

    from api.services.pipecat import livekit_safetynet

    monkeypatch.setattr(livekit_safetynet, "SAFETYNET_END_DEADLINE_SECONDS", 0)
    deleted = AsyncMock()
    monkeypatch.setattr(
        "api.services.pipecat.livekit_call_events.delete_room_at_run_end", deleted
    )
    task = types.SimpleNamespace(has_finished=lambda: True, cancel=AsyncMock())

    await livekit_safetynet._force_end_after_deadline(
        types.SimpleNamespace(task=task), "cs-x", 9
    )

    deleted.assert_not_awaited()
    task.cancel.assert_not_awaited()


def test_forced_end_alerts_immediately():
    from api.services.observability.alerts import IMMEDIATE_EVENTS
    from api.services.pipecat.livekit_safetynet import SAFETYNET_END_FORCED_EVENT

    assert SAFETYNET_END_FORCED_EVENT in IMMEDIATE_EVENTS


async def test_safetynet_interrupts_stalled_turn_upstream():
    import types

    from pipecat.frames.frames import InterruptionWorkerFrame
    from pipecat.processors.frame_processor import FrameDirection

    from api.services.pipecat import livekit_safetynet

    sent = []

    async def queue_frame(frame, direction=FrameDirection.DOWNSTREAM):
        sent.append((type(frame), direction))

    engine = types.SimpleNamespace(task=types.SimpleNamespace(queue_frame=queue_frame))
    await livekit_safetynet._interrupt_stalled_turn(engine)
    assert sent == [(InterruptionWorkerFrame, FrameDirection.UPSTREAM)]

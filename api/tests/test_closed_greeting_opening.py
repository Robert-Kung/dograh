"""Where the closed-hours opening plugs in, and its no-pipeline branches
(r3b-closed-greeting tasks 3.1–3.3).

- 3.2: ``maybe_trigger_initial_response`` asks for the verdict on LIVEKIT
  streaming calls only, at connect, and opens with ``queue_closed_opening``
  after the notice when closed — unchanged otherwise;
- 3.1: the table's last row (no playback tracker) and the notice that cannot
  be confirmed played;
- 3.3: the watchdog holds triggers back while the closed hang-up owns the exit
  and gets them back when it lets go, without touching the idle hangup's flag.

The playback races themselves are pipeline-level:
``test_closed_greeting_pipeline``.
"""

import asyncio
import inspect
import types
from unittest.mock import AsyncMock, MagicMock

import pytest
from pipecat.frames.frames import TTSSpeakFrame

from api.services.observability import call_events
from api.services.pipecat import closed_greeting as cg
from api.services.pipecat import event_handlers
from api.services.pipecat.livekit_failure_exits import CallFailureState
from api.services.pipecat.livekit_idle_farewell import idle_farewell_in_progress
from api.services.pipecat.livekit_safetynet import SafetynetWatchdog

pytestmark = pytest.mark.usefixtures("no_leaked_background_tasks")

TEXT = "今日公休，明日請早。"


@pytest.fixture
def events(monkeypatch):
    captured = []
    monkeypatch.setattr(
        call_events, "emit", lambda event, **fields: captured.append((event, fields))
    )
    return captured


# ── 3.2 wiring ────────────────────────────────────────────────────────────


class _LiveKitLike:
    """Stands in for LiveKitTransport (the isinstance check is patched to it)."""

    def output(self):
        return types.SimpleNamespace(queue_frame=AsyncMock())


class _OtherTransport:
    """A telephony / web test call transport: plain event handlers."""

    def output(self):
        return types.SimpleNamespace(queue_frame=AsyncMock())

    def add_event_handler(self, name, fn):
        self.handlers[name] = fn

    def __init__(self):
        self.handlers = {}


def _register(
    monkeypatch,
    *,
    transport,
    verdict=False,
    realtime=False,
    consent=True,
    pre_call_fetch_task=None,
):
    log = []
    checks = []

    class FakeCheck:
        def __init__(self, engine):
            checks.append(engine)
            log.append("check_started")

        async def closed(self):
            log.append("check_awaited")
            return verdict

    connected = {}

    class FakeCallEvents:
        def __init__(self, transport, engine, *, on_caller_connected, on_caller_hangup):
            connected["fn"] = on_caller_connected

        def register(self):
            pass

    monkeypatch.setattr(event_handlers, "OpeningCheck", FakeCheck)
    monkeypatch.setattr(event_handlers, "LiveKitTransport", _LiveKitLike)
    monkeypatch.setattr(event_handlers, "LiveKitCallEvents", FakeCallEvents)
    monkeypatch.setattr(event_handlers, "_capture_call_event", AsyncMock())
    monkeypatch.setattr(event_handlers.call_meta, "on_connected", MagicMock())

    engine = MagicMock()
    engine.workflow.start_node_id = "start"

    async def set_node(node_id):
        log.append(("set_node", node_id))

    async def queue_node_opening(**kwargs):
        log.append(("queue_node_opening", kwargs))

    async def queue_closed_opening(**kwargs):
        log.append(("queue_closed_opening", kwargs))

    engine.set_node = set_node
    engine.queue_node_opening = queue_node_opening
    engine.queue_closed_opening = queue_closed_opening

    gate = None
    if consent:

        async def play_notice():
            log.append("notice")

        gate = types.SimpleNamespace(
            room_name="cs-x",
            play_notice=play_notice,
            notice_queued=True,
            notice_greets=True,
        )

    state = CallFailureState()
    state.playback.started = 3
    failure_exits = types.SimpleNamespace(
        is_realtime=realtime, state=None if realtime else state, watchdog=None
    )
    started = {}
    task = types.SimpleNamespace(
        event_handler=lambda name: lambda fn: started.setdefault(name, fn) or fn,
        turn_trace_observer=None,
    )
    audio_buffer = MagicMock()
    audio_buffer.start_recording = AsyncMock()
    event_handlers.register_event_handlers(
        task,
        transport,
        workflow_run_id=7,
        engine=engine,
        audio_buffer=audio_buffer,
        in_memory_logs_buffer=MagicMock(),
        pipeline_metrics_aggregator=MagicMock(),
        audio_config=types.SimpleNamespace(pipeline_sample_rate=16000),
        consent_gate=gate,
        failure_exits=failure_exits,
        pre_call_fetch_task=pre_call_fetch_task,
    )
    on_connected = connected.get("fn") or transport.handlers["on_client_connected"]

    async def connect():
        await started["on_pipeline_started"](task, None)
        await on_connected()

    return types.SimpleNamespace(connect=connect, log=log, checks=checks, engine=engine)


def _calls(log):
    return [entry if isinstance(entry, str) else entry[0] for entry in log]


async def test_closed_livekit_call_opens_closed_after_the_notice(monkeypatch):
    call = _register(monkeypatch, transport=_LiveKitLike(), verdict=True)
    await call.connect()

    assert _calls(call.log) == [
        "check_started",
        "notice",
        "check_awaited",
        "set_node",
        "queue_closed_opening",
    ]
    kwargs = call.log[-1][1]
    assert kwargs["notice"] == cg.NoticeMark(queued=True, started_mark=3, greets=True)
    assert kwargs["exits"].state.playback.started == 3


async def test_open_livekit_call_opens_exactly_as_before(monkeypatch):
    call = _register(monkeypatch, transport=_LiveKitLike(), verdict=False)
    await call.connect()

    assert _calls(call.log) == [
        "check_started",
        "notice",
        "check_awaited",
        "set_node",
        "queue_node_opening",
    ]
    # opening-greeting-intro: the notice was queued, so a text greeting drops
    # its greeting word; this call has no watchdog, so nothing is waited for.
    assert call.log[-1][1] == {
        "node_id": "start",
        "previous_node_id": None,
        "generate_if_no_greeting": True,
        "after_greeting": True,
        "wait_before_generation": None,
        "opening_speech_ahead": 1,
    }


async def test_no_notice_marks_the_notice_as_not_queued(monkeypatch):
    call = _register(monkeypatch, transport=_LiveKitLike(), verdict=True, consent=False)
    await call.connect()
    assert call.log[-1][1]["notice"] == cg.NoticeMark(queued=False, started_mark=3)


@pytest.mark.parametrize(
    "transport, realtime",
    [(_OtherTransport(), False), (_LiveKitLike(), True)],
    ids=["telephony-or-web-test-call", "livekit-realtime"],
)
async def test_other_calls_never_ask_and_open_as_before(
    monkeypatch, transport, realtime
):
    call = _register(monkeypatch, transport=transport, realtime=realtime, verdict=True)
    await call.connect()

    assert call.checks == []
    assert _calls(call.log) == ["notice", "set_node", "queue_node_opening"]


async def test_the_check_starts_before_the_pre_call_fetch_is_done(monkeypatch):
    fetch = asyncio.get_running_loop().create_future()
    call = _register(
        monkeypatch, transport=_LiveKitLike(), verdict=False, pre_call_fetch_task=fetch
    )
    monkeypatch.setattr(event_handlers, "play_audio_loop", AsyncMock())
    connecting = asyncio.create_task(call.connect())
    await asyncio.sleep(0.05)
    assert call.log == ["check_started"]  # asked while the fetch still runs
    fetch.set_result(None)
    await connecting
    assert _calls(call.log)[-1] == "queue_node_opening"


def test_text_chat_keeps_its_opening():
    """text-chat opens through queue_node_opening on its own and never asks."""
    from api.services.workflow import text_chat_runner

    source = inspect.getsource(text_chat_runner)
    assert "queue_node_opening" in source
    assert "closed_greeting" not in source
    assert "queue_closed_opening" not in source


# ── 3.1 the no-tracker row and an unconfirmed notice ──────────────────────


def _engine(greeting=None):
    queued = []
    log = []

    async def queue_frame(frame):
        queued.append(frame)
        log.append(("speak", frame.text))

    async def queue_node_opening(**kwargs):
        log.append(("opening", kwargs["node_id"]))

    async def end_call_with_reason(reason, abort_immediately=False):
        log.append(("end", reason))

    engine = types.SimpleNamespace(
        task=types.SimpleNamespace(queue_frame=queue_frame),
        workflow=types.SimpleNamespace(start_node_id="start"),
        get_start_greeting=lambda: greeting,
        queue_node_opening=queue_node_opening,
        end_call_with_reason=end_call_with_reason,
        set_mute_pipeline=lambda mute: log.append(("mute", mute)),
        is_call_disposed=lambda: False,
        disarm_opening_lock=lambda reason: None,
        _room_name="cs-x",
        _workflow_run_id=7,
        _transfer_attempts=0,
    )
    engine.log = log
    return engine


NO_WATCHDOG = types.SimpleNamespace(state=CallFailureState(), watchdog=None)


async def test_no_tracker_default_sentence_only_ahead_of_a_text_greeting(events):
    engine = _engine(greeting=("text", "您好"))
    await cg.queue_closed_opening(
        engine, cg.OpeningSettings(None, "answer"), exits=NO_WATCHDOG
    )
    assert engine.log == [("speak", cg.DEFAULT_CLOSED_GREETING), ("opening", "start")]


@pytest.mark.parametrize("greeting", [("audio", "7"), None], ids=["recorded", "llm"])
async def test_no_tracker_skips_the_default_sentence_otherwise(events, greeting):
    engine = _engine(greeting=greeting)
    await cg.queue_closed_opening(
        engine, cg.OpeningSettings(None, "answer"), exits=NO_WATCHDOG
    )
    assert engine.log == [("opening", "start")]


async def test_no_tracker_hangup_degrades_to_answering(events):
    engine = _engine(greeting=("text", "您好"))
    await cg.queue_closed_opening(
        engine, cg.OpeningSettings(TEXT, "hangup"), exits=NO_WATCHDOG
    )
    assert engine.log == [("speak", TEXT)]
    ((event, fields),) = events
    assert event == cg.APPLIED_EVENT
    assert (fields["action"], fields["text"]) == ("answer", "custom")
    assert TEXT not in repr(fields)


async def test_custom_text_answering_is_queued_for_the_context():
    engine = _engine()
    frames = []

    async def queue_frame(frame):
        frames.append(frame)

    engine.task.queue_frame = queue_frame
    await cg.queue_closed_opening(engine, cg.OpeningSettings(TEXT, "answer"))
    (frame,) = frames
    assert isinstance(frame, TTSSpeakFrame)
    assert frame.text == TEXT and frame.append_to_context is True


def _exits_with_watchdog():
    state = CallFailureState(playback_start_timeout=0.2, playback_gap_timeout=0.2)
    watchdog = SafetynetWatchdog(
        on_fatal=AsyncMock(), room_name="cs-x", workflow_run_id=7, state=state
    )
    return types.SimpleNamespace(state=state, watchdog=watchdog)


async def test_an_unconfirmed_notice_turns_hangup_into_answering(events):
    """N5: the marks can no longer tell notice and text apart."""
    engine = _engine()
    exits = _exits_with_watchdog()

    await cg.play_closed_and_hang_up(
        engine, exits, TEXT, cg.NoticeMark(queued=True, started_mark=0)
    )

    assert ("end", "end_call_tool") not in engine.log
    assert [e for e in engine.log if e[0] in ("speak", "end")] == [("speak", TEXT)]
    assert engine.log[-2:] == [("mute", False), ("speak", TEXT)]
    ((event, fields),) = events
    assert event == cg.UNPLAYED_EVENT and fields["reason"] == "playback_stalled"
    assert exits.state.closed_end_in_progress is False
    await exits.watchdog.stop()


async def test_a_call_already_ending_is_left_to_its_end(events):
    engine = _engine()
    engine.is_call_disposed = lambda: True
    exits = _exits_with_watchdog()

    await cg.play_closed_and_hang_up(engine, exits, TEXT)

    assert [e for e in engine.log if e[0] == "end"] == []
    assert events == []
    assert exits.state.closed_end_in_progress is False
    await exits.watchdog.stop()


async def test_tts_down_during_the_notice_is_reported_as_such_and_not_retried(events):
    """review IR7: the notice wait was aborted because TTS went down."""
    engine = _engine()
    exits = _exits_with_watchdog()
    exits.state.mark_tts_unavailable("TTS error during the notice")

    await cg.play_closed_and_hang_up(
        engine, exits, TEXT, cg.NoticeMark(queued=True, started_mark=0)
    )

    ((event, fields),) = events
    assert event == cg.UNPLAYED_EVENT and fields["reason"] == "tts_unavailable"
    assert [e for e in engine.log if e[0] in ("speak", "end")] == []
    assert exits.state.closed_end_in_progress is False
    await exits.watchdog.stop()


async def test_a_call_ending_during_the_default_sentence_stays_muted(events):
    """review IR4: nobody is left to answer; the opening does not follow."""
    engine = _engine(greeting=("text", "您好"))
    engine.is_call_disposed = lambda: True
    exits = _exits_with_watchdog()

    await cg.queue_closed_opening(
        engine, cg.OpeningSettings(None, "answer"), exits=exits
    )

    assert ("mute", True) in engine.log
    assert ("mute", False) not in engine.log
    assert ("opening", "start") not in engine.log
    await exits.watchdog.stop()


async def test_a_cancelled_hangup_clears_its_flag_and_replays_nothing(events):
    """review IR5: cancelled with the run — no trigger to a call that is over."""
    fired = []

    async def on_fatal(reason):
        fired.append(reason)

    engine = _engine()
    state = CallFailureState(playback_start_timeout=5, playback_gap_timeout=5)
    watchdog = SafetynetWatchdog(on_fatal=on_fatal, state=state, poll_seconds=999)
    exits = types.SimpleNamespace(state=state, watchdog=watchdog)

    flow = asyncio.create_task(cg.play_closed_and_hang_up(engine, exits, TEXT))
    await asyncio.sleep(0.05)
    watchdog._fire("llm_error")  # held back while the closed flow owns the exit
    flow.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flow
    await asyncio.sleep(0.01)

    assert state.closed_end_in_progress is False
    assert fired == []
    assert engine.log[-1] == ("mute", False)  # the call itself is not ending
    await watchdog.stop()


# ── 3.3 the exit owner ────────────────────────────────────────────────────


async def test_triggers_are_held_back_and_handed_back():
    fired = []

    async def on_fatal(reason):
        fired.append(reason)

    state = CallFailureState()
    watchdog = SafetynetWatchdog(on_fatal=on_fatal, state=state, poll_seconds=999)
    exits = types.SimpleNamespace(state=state, watchdog=watchdog)

    state.closed_end_in_progress = True
    watchdog._fire("stt_errors")
    watchdog._fire("bot_silence")
    await asyncio.sleep(0)
    assert fired == [] and not watchdog._fired
    # The idle hangup reads its own flag only.
    assert idle_farewell_in_progress(exits) is False

    state.closed_end_in_progress = False
    watchdog.replay_dropped_trigger()
    await asyncio.sleep(0.01)
    assert fired == ["stt_errors"]  # silence is re-evaluated, not replayed
    await watchdog.stop()


async def test_the_idle_hangup_flag_still_holds_triggers_back():
    fired = []

    async def on_fatal(reason):
        fired.append(reason)

    state = CallFailureState()
    watchdog = SafetynetWatchdog(on_fatal=on_fatal, state=state, poll_seconds=999)
    state.idle_end_in_progress = True
    watchdog._fire("llm_error")
    await asyncio.sleep(0)
    assert fired == []
    assert state.closed_end_in_progress is False
    await watchdog.stop()

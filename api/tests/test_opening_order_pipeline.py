"""The opening's order behind the recording notice, through a real pipeline
(opening-greeting-intro tasks 1.2(b), 2.2, 2.4, 2.6).

Pipeline-level on purpose: the real ``LLMContextAggregatorPair`` with its mute
strategies, the real engine, safetynet watchdog and LLM gates, a mock LLM and
a mock TTS (``api/tests/support/idle_pipeline.py``). The opening runs through
the real ``event_handlers.maybe_trigger_initial_response`` with the real
recording consent gate; only the LiveKit room side (connect event, verdict
lookup, DB writes) is faked. What the caller heard is read at the output
transport.

The root cause the design infers (D2): the notice is a ``TTSSpeakFrame``
queued at the pipeline head, an AI first turn is an ``LLMContextFrame``
queued straight into the LLM. While STT is still connecting and holds frames
back, the notice waits upstream of the LLM and the AI's first sentence
overtakes it. :class:`SttStillConnecting` stands in for that STT.
"""

import asyncio
import types
from unittest.mock import AsyncMock, MagicMock

import pytest
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.frames.frames import (
    CancelFrame,
    Frame,
    InputDTMFFrame,
    LLMContextFrame,
    SystemFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.tests.mock_transport import MockTransport
from pipecat.utils.enums import EndTaskReason

from api.services.observability import call_events
from api.services.pipecat import closed_greeting as cg
from api.services.pipecat import event_handlers
from api.services.pipecat import livekit_safetynet as sn
from api.services.pipecat.in_memory_buffers import InMemoryLogsBuffer
from api.services.pipecat.livekit_consent import RecordingConsentGate
from api.services.pipecat.realtime_feedback_observer import (
    RealtimeFeedbackObserver,
    register_turn_log_handlers,
)
from api.services.workflow.dto import (
    AgentNodeData,
    EdgeDataDTO,
    EndCallNodeData,
    Position,
    ReactFlowDTO,
    RFEdgeDTO,
    RFNodeDTO,
    StartCallNodeData,
)
from api.services.workflow.workflow_graph import WorkflowGraph
from api.tests.support.idle_pipeline import (
    ROOM,
    RUN,
    UTTERANCE_MS,
    ScriptedTTS,
    build_idle_call,
    other_mode_run,
    scripted_llm,
    seen,
)
from api.tests.support.livekit_failure_fakes import FALLBACK
from pipecat.tests import MockTTSService

pytestmark = pytest.mark.usefixtures(
    "reset_safetynet_latch", "no_leaked_background_tasks"
)

NOTICE = "您好，為維護服務品質，本通電話將會錄音並留存文字紀錄。"
SCRIPT_VERSION = "v1-20261207"
GREETING = "您好，我是 AI 客服。請問有什麼需要？"
GREETING_AFTER_NOTICE = "我是 AI 客服。請問有什麼需要？"
CLOSED = "您好，目前非營業時間，請於上班時間再來電。"
REPLY = "請問有什麼可以幫您？"  # the AI's generated first sentence
NOTICE_MS = 900

# How long the STT stand-in holds the first frame back: well inside the
# production playback start timeout (3 s), so the wait is for the notice.
STT_CONNECT_DELAY = 1.0

# Scaled-down playback bounds for the cases that run into them.
START_TIMEOUT = 0.5
GAP_TIMEOUT = 0.4


def _bytes(ms: int) -> int:
    return len(MockTTSService.create_mock_audio(ms))


# One output frame (20 ms at 16 kHz) may land before the tap records the
# BotStartedSpeaking (see test_closed_greeting_pipeline).
_FIRST_FRAME = 640


def _played_out(segment: int, ms: int) -> bool:
    return _bytes(ms) - _FIRST_FRAME <= segment <= _bytes(ms)


class SttStillConnecting(FrameProcessor):
    """Where STT sits: holds the first downstream data frame for ``delay``
    (a connecting STT service), then lets everything through."""

    def __init__(self, delay: float, **kwargs):
        super().__init__(**kwargs)
        self._delay = delay
        self._held = False

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if (
            not self._held
            and direction is FrameDirection.DOWNSTREAM
            and not isinstance(frame, SystemFrame)
        ):
            self._held = True
            await asyncio.sleep(self._delay)
        await self.push_frame(frame, direction)


class _TTS(ScriptedTTS):
    """Every utterance through the scripted path (all texts recorded); the
    notice takes ``notice_mode`` / ``notice_delay`` and is NOTICE_MS long."""

    def __init__(self, notice_mode="play", notice_delay=0.0):
        super().__init__(marker="")
        self.notice_mode = notice_mode
        self.notice_delay = notice_delay

    async def run_tts(self, text: str, context_id: str):
        notice = text == NOTICE
        self.duration_ms = NOTICE_MS if notice else UTTERANCE_MS
        self.mode = self.notice_mode if notice else "play"
        self.first_audio_delay = self.notice_delay if notice else 0.0
        async for frame in super().run_tts(text, context_id):
            yield frame


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    async def org_id(_run_id):
        return 1

    monkeypatch.setattr(
        "api.db.db_client.get_organization_id_by_workflow_run_id", org_id
    )


@pytest.fixture
def consent_records(monkeypatch):
    """The consent records the gate writes on the run (instead of the DB)."""
    records = []

    async def update_workflow_run(run_id, **kwargs):
        records.append((run_id, kwargs))

    monkeypatch.setattr("api.db.db_client.update_workflow_run", update_workflow_run)
    return records


@pytest.fixture
def notice_set(monkeypatch):
    monkeypatch.setenv("RECORD_CONSENT_NOTICE_TEXT", NOTICE)
    monkeypatch.setenv("RECORD_CONSENT_SCRIPT_VERSION", SCRIPT_VERSION)


@pytest.fixture
def exits(monkeypatch):
    """Server-side exits recorded instead of reaching LiveKit."""
    from api.services.observability import call_outcome
    from api.services.pipecat import (
        livekit_call_events,
        livekit_cold_transfer,
        transfer_context_handoff,
    )

    seen_ = types.SimpleNamespace(refers=[], facts=[])

    async def cold_transfer(room_name, destination, **kwargs):
        seen_.refers.append((room_name, destination))
        return {"status": "success"}

    async def nothing(*args, **kwargs):
        return None

    async def write_call_fact(workflow_run_id, **facts):
        # line-missed-call-push 2.2: the persistent markers are recorded here,
        # never written to a real DB, and never left unasserted.
        seen_.facts.extend(facts)

    monkeypatch.setattr(call_outcome, "write_call_fact", write_call_fact)
    monkeypatch.setattr(sn, "log_event", lambda event, **fields: None)
    monkeypatch.setattr(sn, "record_call_fact", nothing)
    monkeypatch.setattr(sn, "record_call_outcome", nothing)
    monkeypatch.setattr(call_outcome, "record_call_outcome", nothing)
    monkeypatch.setattr(transfer_context_handoff, "prepare_transfer_handoff", nothing)
    monkeypatch.setattr(livekit_cold_transfer, "cold_transfer_to_human", cold_transfer)
    monkeypatch.setattr(livekit_call_events, "delete_room_at_run_end", nothing)
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", FALLBACK)
    return seen_


class _Events(list):
    def named(self, event):
        return [fields for name, fields in self if name == event]


@pytest.fixture
def events(monkeypatch):
    captured = _Events()
    monkeypatch.setattr(
        call_events, "emit", lambda event, **fields: captured.append((event, fields))
    )
    return captured


def _workflow(**start) -> WorkflowGraph:
    return WorkflowGraph(
        ReactFlowDTO(
            nodes=[
                RFNodeDTO(
                    id="start",
                    type="startCall",
                    position=Position(x=0, y=0),
                    data=StartCallNodeData(
                        name="Start Call",
                        prompt="Start",
                        allow_interrupt=True,
                        add_global_prompt=False,
                        extraction_enabled=False,
                        **start,
                    ),
                ),
                RFNodeDTO(
                    id="agent",
                    type="agentNode",
                    position=Position(x=0, y=200),
                    data=AgentNodeData(name="Agent", prompt="Agent"),
                ),
                RFNodeDTO(
                    id="end",
                    type="endCall",
                    position=Position(x=0, y=400),
                    data=EndCallNodeData(name="End", prompt="End"),
                ),
            ],
            edges=[
                RFEdgeDTO(
                    id="s-a",
                    source="start",
                    target="agent",
                    data=EdgeDataDTO(label="next", condition="always"),
                ),
                RFEdgeDTO(
                    id="a-e",
                    source="agent",
                    target="end",
                    data=EdgeDataDTO(label="end", condition="done"),
                ),
            ],
        )
    )


async def _call(
    *,
    tts=None,
    stt_delay=0.0,
    scaled=False,
    press0_config=None,
    workflow_run=None,
    **start,
):
    upstream = [SttStillConnecting(stt_delay)] if stt_delay else None
    call = await build_idle_call(
        _workflow(**start),
        scripted_llm(REPLY, REPLY),
        tts=tts or _TTS(),
        idle_timeout=30.0,
        press0_config=press0_config,
        upstream=upstream,
        workflow_run=workflow_run,
    )
    state = call.failure_exits.state
    if scaled and state is not None:
        state.playback_start_timeout = START_TIMEOUT
        state.playback_gap_timeout = GAP_TIMEOUT

    llm_queue = call.llm.queue_frame

    async def recording_llm_queue(frame, direction=FrameDirection.DOWNSTREAM):
        if isinstance(frame, LLMContextFrame):
            call.recording.add("llm_context")
        await llm_queue(frame, direction)

    call.llm.queue_frame = recording_llm_queue

    # The run's transcript, kept the way run_pipeline keeps it.
    call.transcript = InMemoryLogsBuffer(RUN)
    call.task.add_observer(
        RealtimeFeedbackObserver(ws_sender=None, logs_buffer=call.transcript)
    )
    register_turn_log_handlers(
        call.transcript, call.user_aggregator, call.assistant_aggregator
    )
    return call


def _bot_lines(call) -> list[str]:
    """The AI's distinct lines in the run's transcript, in first-seen order.

    The notice is written twice — when it is queued (``persist_to_logs``) and
    again as an assistant turn once spoken (``TTSSpeakFrame`` appends to the
    context by default) — so repeats are folded.
    """
    lines: list[str] = []
    for event in call.transcript._events:
        text = event["payload"]["text"] if event.get("type") == "rtf-bot-text" else None
        if text is not None and text not in lines:
            lines.append(text)
    return lines


def _wire(monkeypatch, call, *, closed=False, livekit=True):
    """Register the real event handlers on ``call``; returns ``connect``.

    LIVEKIT calls get the real recording consent gate; the room's connect
    event, the business-hours lookup and PostHog are faked.
    """
    connected = {}

    class FakeCallEvents:
        def __init__(self, transport, engine, *, on_caller_connected, on_caller_hangup):
            connected["fn"] = on_caller_connected

        def register(self):
            pass

    class FakeCheck:
        def __init__(self, engine):
            pass

        async def closed(self):
            return closed

    monkeypatch.setattr(event_handlers, "OpeningCheck", FakeCheck)
    monkeypatch.setattr(event_handlers, "LiveKitCallEvents", FakeCallEvents)
    monkeypatch.setattr(event_handlers, "_capture_call_event", AsyncMock())
    monkeypatch.setattr(event_handlers.call_meta, "on_connected", MagicMock())
    gate = None
    if livekit:
        monkeypatch.setattr(event_handlers, "LiveKitTransport", MockTransport)
        gate = RecordingConsentGate(call.engine, room_name=ROOM, workflow_run_id=RUN)
    else:
        call.transport.add_event_handler = lambda name, fn: connected.setdefault(
            name, fn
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
        call.transport,
        workflow_run_id=RUN,
        engine=call.engine,
        audio_buffer=audio_buffer,
        in_memory_logs_buffer=MagicMock(),
        pipeline_metrics_aggregator=MagicMock(),
        audio_config=types.SimpleNamespace(pipeline_sample_rate=16000),
        consent_gate=gate,
        safetynet_watchdog=call.failure_exits.watchdog,
        failure_exits=call.failure_exits,
    )
    on_connected = connected.get("fn") or connected["on_client_connected"]

    async def connect():
        call.recording.add("connected")
        await started["on_pipeline_started"](task, None)
        await on_connected()

    return connect


async def _run(call, script, *, timeout=20.0):
    from api.services.pipecat.worker_runner import run_pipeline_worker

    ready = asyncio.Event()

    @call.task.event_handler("on_pipeline_started")
    async def on_pipeline_started(_task, _frame):
        ready.set()

    async def start():
        await ready.wait()
        await call.engine.initialize()
        await script(call)

    try:
        await asyncio.wait_for(
            asyncio.gather(run_pipeline_worker(call.task), start()), timeout=timeout
        )
    finally:
        watchdog = call.failure_exits.watchdog
        if watchdog is not None:
            await watchdog.stop()
    return call.recording


async def _hang_up(call):
    """End a call the test is done with (a stuck TTS holds the worker queue)."""
    await call.task.cancel()
    await call.task._pipeline.queue_frame(CancelFrame(reason="test_over"))


def _until_then_hang_up(stopped: int, *, settle: float = 0.3):
    async def script(call, connect):
        await connect()
        await seen(call, "bot_stopped", stopped)
        await asyncio.sleep(settle)
        await _hang_up(call)

    return script


def _end_reasons(recording):
    return [e[2] for e in recording.events if e[0] == "end_call"]


# ── 1.2(b) / 2.2 the AI first turn behind the notice ──────────────────────


async def test_ai_first_turn_plays_after_the_notice_while_stt_holds_it(
    monkeypatch, notice_set, consent_records, exits, events
):
    """1.2(b): red on the code before opening-greeting-intro (the AI's first
    sentence reached TTS first); green once it waits for the notice."""
    call = await _call(stt_delay=STT_CONNECT_DELAY)
    connect = _wire(monkeypatch, call)

    recording = await _run(call, lambda c: _until_then_hang_up(2)(c, connect))

    assert call.tts.received_texts[:2] == [NOTICE, REPLY]
    notice, reply = recording.segments_before_end()[:2]
    assert _played_out(notice, NOTICE_MS)
    assert _played_out(reply, UTTERANCE_MS)
    first_stop = recording.times("bot_stopped")[0]
    assert recording.times("bot_started")[1] >= first_stop  # no overlap
    (asked_at,) = recording.times("llm_context")
    assert asked_at >= first_stop
    assert exits.refers == []
    # The transcript shows the notice first (it is written when the notice is
    # queued, so this alone never proved the order — the audio above does).
    assert _bot_lines(call)[:2] == [NOTICE, REPLY]


async def test_a_greeting_that_renders_empty_still_waits_for_the_notice(
    monkeypatch, notice_set, consent_records, exits, events
):
    """The branch is decided by the rendered greeting (design D2 / review R10):
    a greeting rendering empty falls to the AI first turn, which still waits."""
    call = await _call(
        stt_delay=STT_CONNECT_DELAY, greeting_type="text", greeting="{{caller_name}}"
    )
    connect = _wire(monkeypatch, call)

    recording = await _run(call, lambda c: _until_then_hang_up(2)(c, connect))

    assert call.tts.received_texts[:2] == [NOTICE, REPLY]
    (asked_at,) = recording.times("llm_context")
    assert asked_at >= recording.times("bot_stopped")[0]


async def test_a_notice_that_does_not_start_does_not_hold_the_opening_past_the_bound(
    monkeypatch, notice_set, consent_records, exits, events
):
    call = await _call(tts=_TTS(notice_delay=START_TIMEOUT * 3), scaled=True)
    connect = _wire(monkeypatch, call)

    recording = await _run(call, lambda c: _until_then_hang_up(2)(c, connect))

    connected_at = recording.first("connected")[1]
    (asked_at,) = recording.times("llm_context")
    # Queued once the start bound ran out (C4), not once the notice played...
    assert START_TIMEOUT <= asked_at - connected_at < START_TIMEOUT + 0.4
    assert asked_at < recording.times("bot_started")[0]
    # ...and still behind it: the caller hears both, in order, nothing dropped.
    assert call.tts.received_texts[:2] == [NOTICE, REPLY]
    assert exits.refers == []


async def test_a_notice_held_upstream_past_the_bound_is_not_overtaken(
    monkeypatch, notice_set, consent_records, exits, events
):
    """STT holds the notice longer than the start bound: the first turn is let
    go (C4) but queued from the pipeline head, so it still follows the notice
    (merge review S1: going straight to the LLM it reached TTS first)."""
    call = await _call(stt_delay=START_TIMEOUT * 3, scaled=True)
    connect = _wire(monkeypatch, call)

    recording = await _run(call, lambda c: _until_then_hang_up(2)(c, connect))

    assert call.tts.received_texts[:2] == [NOTICE, REPLY]
    starts, stops = recording.times("bot_started"), recording.times("bot_stopped")
    assert starts[1] >= stops[0]  # no overlap
    # It reached the LLM only once STT let the notice through, not at the bound.
    connected_at = recording.first("connected")[1]
    (asked_at,) = recording.times("llm_context")
    assert asked_at - connected_at >= START_TIMEOUT * 3
    assert exits.refers == []


async def test_tts_down_during_the_notice_leaves_the_call_to_the_safetynet(
    monkeypatch, notice_set, consent_records, exits, events
):
    call = await _call(tts=_TTS(notice_mode="error"), scaled=True)
    connect = _wire(monkeypatch, call)

    async def script(call):
        await connect()
        # The mock TTS stays stuck after its error, so the transfer's EndFrame
        # never gets through; end the run once the safetynet REFERred.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while not exits.refers and loop.time() < deadline:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)
        await _hang_up(call)

    recording = await _run(call, script)

    assert call.failure_exits.state.tts_unavailable is True
    assert exits.refers == [(ROOM, FALLBACK)]  # one exit: the safetynet's
    assert _end_reasons(recording) == [EndTaskReason.TRANSFER_CALL.value]
    assert recording.kinds("llm_context") == []  # no opening raced it
    assert call.tts.received_texts == [NOTICE]


TRANSFER_TOOL = {"destination": "tel:+886912345678"}


async def test_pressing_0_during_the_notice_opens_nothing_more(
    monkeypatch, notice_set, consent_records, exits, events
):
    call = await _call(press0_config=dict(TRANSFER_TOOL, schedule=None))
    connect = _wire(monkeypatch, call)

    async def script(call):
        async def press_0_midway():
            await seen(call, "bot_started")
            await asyncio.sleep(0.2)
            await call.caller.push_frame(InputDTMFFrame(button=KeypadEntry.ZERO))

        await asyncio.gather(connect(), press_0_midway())
        await asyncio.sleep(0.5)
        if not call.recording.ended:
            await _hang_up(call)

    recording = await _run(call, script)

    assert len(exits.refers) == 1  # pressing 0 transferred
    assert recording.kinds("llm_context") == []
    assert REPLY not in call.tts.received_texts


async def test_without_a_notice_the_ai_first_turn_is_not_held(
    monkeypatch, consent_records, exits, events
):
    monkeypatch.delenv("RECORD_CONSENT_NOTICE_TEXT", raising=False)
    call = await _call()
    connect = _wire(monkeypatch, call)

    recording = await _run(call, lambda c: _until_then_hang_up(1)(c, connect))

    connected_at = recording.first("connected")[1]
    (asked_at,) = recording.times("llm_context")
    assert asked_at - connected_at < 0.3
    assert call.tts.received_texts[:1] == [REPLY]
    assert consent_records == [
        (RUN, {"annotations": {"consent_notice": {"disabled": True}}})
    ]


# ── 2.3 / 2.4 a text greeting after system speech ─────────────────────────


async def test_a_text_greeting_follows_the_notice_without_its_greeting_word(
    monkeypatch, notice_set, consent_records, exits, events
):
    call = await _call(greeting_type="text", greeting=GREETING)
    connect = _wire(monkeypatch, call)

    recording = await _run(call, lambda c: _until_then_hang_up(2)(c, connect))

    assert call.tts.received_texts[:2] == [NOTICE, GREETING_AFTER_NOTICE]
    assert recording.times("bot_started")[1] >= recording.times("bot_stopped")[0]
    assert recording.kinds("llm_context") == []


async def test_without_a_notice_the_text_greeting_keeps_its_greeting_word(
    monkeypatch, consent_records, exits, events
):
    monkeypatch.delenv("RECORD_CONSENT_NOTICE_TEXT", raising=False)
    call = await _call(greeting_type="text", greeting=GREETING)
    connect = _wire(monkeypatch, call)

    await _run(call, lambda c: _until_then_hang_up(1)(c, connect))

    assert call.tts.received_texts[:1] == [GREETING]


async def test_closed_default_sentence_then_the_opening_without_its_greeting_word(
    monkeypatch, notice_set, consent_records, exits, events
):
    call = await _call(greeting_type="text", greeting=GREETING)
    connect = _wire(monkeypatch, call, closed=True)

    recording = await _run(call, lambda c: _until_then_hang_up(3)(c, connect))

    assert call.tts.received_texts[:3] == [
        NOTICE,
        cg.DEFAULT_CLOSED_GREETING,
        GREETING_AFTER_NOTICE,
    ]
    segments = recording.segments_before_end()[:3]
    assert _played_out(segments[0], NOTICE_MS)
    assert all(_played_out(seg, UTTERANCE_MS) for seg in segments[1:]), segments
    starts, stops = recording.times("bot_started"), recording.times("bot_stopped")
    assert starts[1] >= stops[0] and starts[2] >= stops[1]  # no overlap


async def test_closed_default_sentence_without_a_notice_keeps_the_greeting_word(
    monkeypatch, consent_records, exits, events
):
    """「目前為非營業時間。」 does not greet, so the opening keeps its 您好."""
    monkeypatch.delenv("RECORD_CONSENT_NOTICE_TEXT", raising=False)
    call = await _call(greeting_type="text", greeting=GREETING)
    connect = _wire(monkeypatch, call, closed=True)

    await _run(call, lambda c: _until_then_hang_up(2)(c, connect))

    assert call.tts.received_texts[:2] == [cg.DEFAULT_CLOSED_GREETING, GREETING]


@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
async def test_a_notice_without_a_greeting_word_leaves_the_opening_as_written(
    monkeypatch, consent_records, exits, events, closed
):
    notice = "本通電話將會錄音並留存文字紀錄。"
    monkeypatch.setenv("RECORD_CONSENT_NOTICE_TEXT", notice)
    monkeypatch.setenv("RECORD_CONSENT_SCRIPT_VERSION", SCRIPT_VERSION)
    call = await _call(greeting_type="text", greeting=GREETING)
    connect = _wire(monkeypatch, call, closed=closed)
    spoken = (
        [notice, cg.DEFAULT_CLOSED_GREETING, GREETING] if closed else [notice, GREETING]
    )

    await _run(call, lambda c: _until_then_hang_up(len(spoken))(c, connect))

    assert call.tts.received_texts[: len(spoken)] == spoken


async def test_a_custom_closed_text_is_spoken_as_written_and_nothing_follows(
    monkeypatch, notice_set, consent_records, exits, events
):
    call = await _call(greeting_type="text", greeting=GREETING, closed_greeting=CLOSED)
    connect = _wire(monkeypatch, call, closed=True)

    await _run(call, lambda c: _until_then_hang_up(2, settle=0.5)(c, connect))

    assert call.tts.received_texts == [NOTICE, CLOSED]


async def test_a_web_test_call_keeps_the_greeting_as_written(
    monkeypatch, notice_set, consent_records, exits, events
):
    call = await _call(
        workflow_run=other_mode_run(), greeting_type="text", greeting=GREETING
    )
    connect = _wire(monkeypatch, call, livekit=False)

    await _run(call, lambda c: _until_then_hang_up(1)(c, connect))

    assert call.tts.received_texts[:1] == [GREETING]
    assert consent_records == []  # no notice on a web test call


# ── 2.6 the audit trail is unchanged ──────────────────────────────────────


@pytest.mark.parametrize("greeting", [GREETING, None], ids=["text", "ai-first-turn"])
async def test_the_notice_record_and_event_are_as_before(
    monkeypatch, notice_set, consent_records, exits, events, greeting
):
    start = {"greeting_type": "text", "greeting": greeting} if greeting else {}
    call = await _call(**start)
    connect = _wire(monkeypatch, call)

    recording = await _run(call, lambda c: _until_then_hang_up(2)(c, connect))

    (played,) = events.named("consent.notice_played")
    assert played == {
        "room_name": ROOM,
        "reason": SCRIPT_VERSION,
        "workflow_run_id": RUN,
    }
    assert events.named("consent.notice_failed") == []
    ((run_id, written),) = consent_records
    record = written["annotations"]["consent_notice"]
    assert run_id == RUN and set(record) == {"played_at", "script_version"}
    assert record["script_version"] == SCRIPT_VERSION
    # The notice went out verbatim (its 您好 kept) and first. The evidence
    # that it played before the opening is playback
    # (call-recording-compliance 〈告知與開場的銜接可稽核〉): the notice plays
    # out as its own segment before the opening's, and an AI first turn is
    # asked for only once the notice has stopped. (Bot started/stopped
    # alternate, so comparing their counts alone proves nothing.) The
    # transcript is written at queue time, so it only shows the queue order.
    opening = GREETING_AFTER_NOTICE if greeting else REPLY
    assert call.tts.received_texts[:2] == [NOTICE, opening]
    notice_seg, opening_seg = recording.segments_before_end()[:2]
    assert _played_out(notice_seg, NOTICE_MS)
    assert _played_out(opening_seg, UTTERANCE_MS)
    if not greeting:
        (asked_at,) = recording.times("llm_context")
        assert asked_at >= recording.times("bot_stopped")[0]
    assert _bot_lines(call)[:2] == [NOTICE, opening]  # queue order only

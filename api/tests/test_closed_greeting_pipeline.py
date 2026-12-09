"""The closed-hours opening through a real pipeline (r3b-closed-greeting 3.1, 3.4).

Pipeline-level on purpose (design E5, memory "先中斷再播的競態"): the real
``LLMContextAggregatorPair`` with its mute strategies, the real engine, the
real safetynet watchdog and LLM gates, the real press-0 gate where a test
presses 0, a mock LLM and a mock TTS (``api/tests/support/idle_pipeline.py``).
What the caller heard is read at the output transport.

The opening is run the way ``event_handlers.maybe_trigger_initial_response``
runs it once the verdict says closed: the recording notice (when set) is
queued after the bot-speech mark is taken, the start node is set, then
``engine.queue_closed_opening``.

Design E5's race cases: (a) the text is written out in full before the
EndFrame; (a2) notice and text both in full; (b) the caller speaking does not
cut it and gets no reply; (c) no interruption before it; (d1) TTS silent → start
timeout, event, the safetynet transfers (review IR1); (d2) TTS error mid-text → event, the safetynet
gets the error back, the closed flow does not end the call; (d3) STT error
mid-text → no transfer while it plays, full text, then the end; (e1) press 0,
after-hours back to AI → no end, unmuted, the AI answers; (e2) press 0, REFER
fails → the same; (f) notice set, text unset, the caller speaks during the
default sentence → it plays out, the opening follows, no reply in between.
"""

import asyncio
import types

import pytest
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.frames.frames import (
    CancelFrame,
    ErrorFrame,
    InputDTMFFrame,
    InterruptionFrame,
    LLMContextFrame,
    TTSSpeakFrame,
)
from pipecat.observers.base_observer import BaseObserver
from pipecat.processors.frame_processor import FrameDirection
from pipecat.utils.enums import EndTaskReason

from api.services.observability import call_events
from api.services.observability.call_outcome import (
    write_call_fact as _REAL_WRITE_CALL_FACT,
)
from api.services.pipecat import closed_greeting as cg
from api.services.pipecat import livekit_safetynet as sn
from api.services.pipecat.livekit_failure_exits import SttErrorWindow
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
    UTTERANCE_MS,
    ScriptedTTS,
    build_idle_call,
    scripted_llm,
    seen,
)
from api.tests.support.livekit_failure_fakes import FALLBACK
from pipecat.tests import MockTTSService

pytestmark = pytest.mark.usefixtures(
    "reset_safetynet_latch", "no_leaked_background_tasks"
)

CLOSED = "本中心今日休館，明早九點再撥，謝謝來電。"
NOTICE = "本通電話將會錄音。"
GREETING = "您好，這裡是客服中心。"
REPLY = "好的，我來為您查詢。"
CLOSED_MS = 1200
END_CALL = EndTaskReason.END_CALL_TOOL_REASON.value

# Scaled-down playback bounds for the cases that run into them.
START_TIMEOUT = 0.5
GAP_TIMEOUT = 0.4


def _bytes(ms: int) -> int:
    return len(MockTTSService.create_mock_audio(ms))


# One output frame (20 ms at 16 kHz): a short utterance's first write can land
# before the tap records its BotStartedSpeaking, so it is not counted in the
# segment (measured: 300 ms utterances read 8960 of 9600 bytes, the 1200 ms
# closed text reads in full). A cut utterance loses far more than this.
_FIRST_FRAME = 640


def _played_out(segment: int, ms: int) -> bool:
    return _bytes(ms) - _FIRST_FRAME <= segment <= _bytes(ms)


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    async def org_id(_run_id):
        return 1

    monkeypatch.setattr(
        "api.db.db_client.get_organization_id_by_workflow_run_id", org_id
    )


@pytest.fixture
def exits(monkeypatch):
    """Server-side exits recorded instead of reaching LiveKit."""
    from api.services.observability import call_outcome
    from api.services.pipecat import (
        livekit_call_events,
        livekit_cold_transfer,
        transfer_context_handoff,
    )

    seen_ = types.SimpleNamespace(
        refers=[], deleted=[], refer_result="success", facts=[]
    )

    async def cold_transfer(room_name, destination, **kwargs):
        seen_.refers.append((room_name, destination))
        if seen_.refer_result == "success":
            return {"status": "success"}
        return {"status": "failed", "action": "transfer_failed", "reason": "busy"}

    async def delete_room(room_name, workflow_run_id, lk=None):
        seen_.deleted.append(room_name)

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
    monkeypatch.setattr(livekit_call_events, "delete_room_at_run_end", delete_room)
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


class _TTS(ScriptedTTS):
    """Every utterance through the scripted path (its audio is written out in
    full, so a segment's size says whether it played to the end); only the
    closed text takes ``closed_mode`` and is :data:`CLOSED_MS` long."""

    def __init__(self, closed_mode="play"):
        super().__init__(marker="")
        self.closed_mode = closed_mode

    async def run_tts(self, text: str, context_id: str):
        closed = CLOSED[:6] in text
        self.duration_ms = CLOSED_MS if closed else UTTERANCE_MS
        self.mode = self.closed_mode if closed else "play"
        async for frame in super().run_tts(text, context_id):
            yield frame


def _tts(mode="play"):
    return _TTS(closed_mode=mode)


class _Interruptions(BaseObserver):
    """When an InterruptionFrame first moved through the pipeline."""

    def __init__(self, recording, **kwargs):
        super().__init__(**kwargs)
        self._recording = recording
        self._seen = set()

    async def on_push_frame(self, data):
        frame = data.frame
        if isinstance(frame, InterruptionFrame) and frame.id not in self._seen:
            self._seen.add(frame.id)
            self._recording.add("interruption")


async def _call(*, tts=None, press0_config=None, **start):
    call = await build_idle_call(
        _workflow(**start),
        scripted_llm(REPLY, REPLY),
        tts=tts or _tts(),
        idle_timeout=30.0,
        press0_config=press0_config,
    )
    state = call.failure_exits.state
    state.playback_start_timeout = START_TIMEOUT
    state.playback_gap_timeout = GAP_TIMEOUT
    call.task.add_observer(_Interruptions(call.recording))

    llm_queue = call.llm.queue_frame

    async def recording_llm_queue(frame, direction=FrameDirection.DOWNSTREAM):
        if isinstance(frame, LLMContextFrame):
            call.recording.add("llm_context")
        await llm_queue(frame, direction)

    call.llm.queue_frame = recording_llm_queue
    return call


async def _open(call, *, notice=False):
    """What maybe_trigger_initial_response does once the verdict is closed."""
    state = call.failure_exits.state
    mark = state.playback.started
    if notice:
        await call.engine.task.queue_frame(TTSSpeakFrame(NOTICE, persist_to_logs=True))
    await call.engine.set_node(call.engine.workflow.start_node_id)
    await call.engine.queue_closed_opening(
        exits=call.failure_exits,
        notice=cg.NoticeMark(queued=notice, started_mark=mark),
    )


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
        await call.failure_exits.watchdog.stop()
    return call.recording


async def _hang_up(call):
    """End a call the closed flow left running (the test is over).

    Both ways in, as the forced ends do: a stuck TTS holds the worker's queue.
    """
    await call.task.cancel()
    await call.task._pipeline.queue_frame(CancelFrame(reason="test_over"))


def _end_reasons(recording):
    return [e[2] for e in recording.events if e[0] == "end_call"]


# ── 3.4 the race cases ────────────────────────────────────────────────────


async def test_a_the_text_is_written_out_before_the_end_frame(exits, events):
    call = await _call(tts=_tts(), closed_greeting=CLOSED, closed_action="hangup")

    recording = await _run(call, _open)

    assert recording.ended
    assert recording.segments_before_end() == [_bytes(CLOSED_MS)]
    assert recording.audio_after_end() == 0
    assert _end_reasons(recording) == [END_CALL]
    assert recording.first("end_call")[1] >= recording.times("bot_stopped")[0]
    assert call.engine._gathered_context["call_disposition"] == END_CALL
    assert events.named(cg.APPLIED_EVENT)[0]["action"] == "hangup"
    assert events.named(cg.UNPLAYED_EVENT) == []
    assert exits.refers == []
    # line-missed-call-push〈打烊來電的落錄〉播完掛斷: the marker, not the outcome.
    assert exits.facts == ["after_hours_hangup"]


async def test_a2_notice_and_text_are_both_written_out(exits, events):
    call = await _call(tts=_tts(), closed_greeting=CLOSED, closed_action="hangup")

    recording = await _run(call, lambda c: _open(c, notice=True))

    notice, closed = recording.segments_before_end()
    assert _played_out(notice, UTTERANCE_MS)
    assert closed == _bytes(CLOSED_MS)
    assert _end_reasons(recording) == [END_CALL]
    assert recording.first("end_call")[1] >= recording.times("bot_stopped")[1]


async def test_b_the_caller_speaking_neither_cuts_the_text_nor_gets_a_reply(
    exits, events
):
    call = await _call(tts=_tts(), closed_greeting=CLOSED, closed_action="hangup")

    async def script(call):
        async def speak_midway():
            await seen(call, "bot_started")
            await asyncio.sleep(0.3)
            await call.caller.says("我要找真人")

        await asyncio.gather(_open(call), speak_midway())

    recording = await _run(call, script)

    assert recording.segments_before_end() == [_bytes(CLOSED_MS)]
    assert _end_reasons(recording) == [END_CALL]
    assert call.llm.get_current_step() == 0
    assert recording.kinds("llm_context") == []


async def test_c_no_interruption_goes_out_ahead_of_the_text(exits, events):
    call = await _call(tts=_tts(), closed_greeting=CLOSED, closed_action="hangup")

    recording = await _run(call, _open)

    assert recording.kinds("interruption") == []
    assert recording.ended


async def test_d1_a_silent_tts_is_reported_and_the_safetynet_transfers(exits, events):
    call = await _call(
        tts=_tts(mode="hang"), closed_greeting=CLOSED, closed_action="hangup"
    )
    loop = asyncio.get_running_loop()
    times = {}

    async def script(call):
        await _open(call)
        times["opened"] = loop.time()
        # The mock TTS stays stuck, so the transfer's EndFrame never gets
        # through; end the run once it REFERred (or the bound ran out).
        deadline = loop.time() + 5
        while not exits.refers and loop.time() < deadline:
            await asyncio.sleep(0.02)
        times["refer"] = loop.time()
        await _hang_up(call)

    recording = await _run(call, script)

    (unplayed,) = events.named(cg.UNPLAYED_EVENT)
    assert unplayed["reason"] == "start_timeout"
    assert unplayed["elapsed_ms"] >= START_TIMEOUT * 1000
    # review IR1: TTS counts as down and the safetynet takes the call —
    # "answer as usual" would leave the caller in silence (no reply is owed
    # at the opening, so the silence monitor never arms).
    assert call.failure_exits.state.tts_unavailable is True
    assert exits.refers == [(ROOM, FALLBACK)]
    assert times["refer"] - times["opened"] < 2.0
    assert END_CALL not in _end_reasons(recording)  # the closed flow did not end it
    assert call.failure_exits.state.closed_end_in_progress is False


async def test_d2_a_tts_error_goes_to_the_safetynet_not_to_a_hangup(exits, events):
    call = await _call(
        tts=_tts(mode="error"), closed_greeting=CLOSED, closed_action="hangup"
    )

    async def script(call):
        await _open(call)
        # The mock TTS stays stuck after its error, so the EndFrame of the
        # safetynet's transfer never gets through; end the run once it REFERred.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while not exits.refers and loop.time() < deadline:
            await asyncio.sleep(0.02)
        await _hang_up(call)

    recording = await _run(call, script)

    (unplayed,) = events.named(cg.UNPLAYED_EVENT)
    assert unplayed["reason"] == "tts_unavailable"
    # The held-back TTS error was handed back: the safetynet transferred.
    assert exits.refers == [(ROOM, FALLBACK)]
    assert END_CALL not in _end_reasons(recording)
    assert _end_reasons(recording) == [EndTaskReason.TRANSFER_CALL.value]


async def test_d3_an_stt_error_while_the_text_plays_does_not_transfer(
    exits, events, services
):
    call = await _call(tts=_tts(), closed_greeting=CLOSED, closed_action="hangup")
    # One STT error is enough to call for the exit here, so the case does not
    # depend on how errors are spaced.
    call.failure_exits.state.stt_errors = SttErrorWindow(threshold=1)

    async def script(call):
        async def stt_fails_midway():
            await seen(call, "bot_started")
            await asyncio.sleep(0.3)
            error = ErrorFrame(error="STT: stream closed", processor=services.stt)
            await call.caller.push_frame(error, FrameDirection.UPSTREAM)

        await asyncio.gather(_open(call), stt_fails_midway())

    recording = await _run(call, script)

    assert exits.refers == []
    assert recording.segments_before_end() == [_bytes(CLOSED_MS)]
    assert _end_reasons(recording) == [END_CALL]


TRANSFER_TOOL = {
    "destination": "tel:+886912345678",
    "afterHoursAction": "back_to_ai",
    "afterHoursMessage": "目前非營業時間，將由 AI 繼續為您服務。",
}
ALWAYS_CLOSED = {"tz": "Asia/Taipei"}  # no hours on any day


@pytest.mark.parametrize(
    ("schedule", "refer_result"),
    [(ALWAYS_CLOSED, "success"), (None, "failed")],
    ids=["e1-after-hours-back-to-ai", "e2-refer-failed"],
)
async def test_e_pressing_0_while_the_text_plays_keeps_the_call_with_the_ai(
    exits, events, schedule, refer_result
):
    exits.refer_result = refer_result
    call = await _call(
        tts=_tts(),
        press0_config=dict(TRANSFER_TOOL, schedule=schedule),
        closed_greeting=CLOSED,
        closed_action="hangup",
    )

    async def script(call):
        async def press_0_midway():
            await seen(call, "bot_started")
            await asyncio.sleep(0.2)
            await call.caller.push_frame(InputDTMFFrame(button=KeypadEntry.ZERO))

        await asyncio.gather(_open(call), press_0_midway())
        # The after-hours / transfer-failed message, then the caller speaks.
        await seen(call, "bot_stopped", 2)
        assert call.engine._mute_pipeline is False
        await call.caller.says("請問明天幾點開？")
        await seen(call, "bot_stopped", 3)
        await _hang_up(call)

    recording = await _run(call, script)

    assert _end_reasons(recording) == []  # neither hung up nor transferred
    assert call.llm.get_current_step() == 1  # the AI answered the caller
    assert call.failure_exits.state.closed_end_in_progress is False
    assert len(exits.refers) == (1 if schedule is None else 0)
    assert events.named(cg.UNPLAYED_EVENT) == []
    # line-missed-call-push〈打烊來電的落錄〉播完掛斷讓出: no hang-up marker.
    assert "after_hours_hangup" not in exits.facts


# ── line-missed-call-push 2.2: the hang-up marker never delays the hangup ──


@pytest.fixture
def db_writes(monkeypatch, exits):
    """The real ``write_call_fact`` against a ``update_workflow_run`` double."""
    from api.services.observability import call_outcome

    monkeypatch.setattr(call_outcome, "write_call_fact", _REAL_WRITE_CALL_FACT)
    writes = types.SimpleNamespace(calls=[], mode="ok")

    async def update_workflow_run(run_id, **kwargs):
        writes.calls.append((run_id, kwargs))
        if writes.mode == "stuck":
            await asyncio.Event().wait()
        if writes.mode == "error":
            raise RuntimeError("SENTINEL-db-said-0912345678")

    monkeypatch.setattr("api.db.db_client.update_workflow_run", update_workflow_run)
    return writes


async def test_a_stuck_hang_up_marker_does_not_delay_the_end(db_writes, events):
    """〈打烊落錄不影響通話〉寫入卡住不延後掛斷: the same race-case (a) timing."""
    db_writes.mode = "stuck"
    call = await _call(tts=_tts(), closed_greeting=CLOSED, closed_action="hangup")

    recording = await _run(call, _open)

    assert recording.ended
    assert recording.segments_before_end() == [_bytes(CLOSED_MS)]
    assert _end_reasons(recording) == [END_CALL]
    end_at = recording.first("end_call")[1]
    assert end_at >= recording.times("bot_stopped")[0]
    assert end_at - recording.times("bot_stopped")[0] < 1.0
    assert [
        key for _, kw in db_writes.calls for key in (kw.get("annotations") or {})
    ] == ["after_hours_hangup"]  # attempted, still pending
    assert events.named("call_fact.write_failed") == []


async def test_a_failed_hang_up_marker_is_reported_and_the_call_ends(
    db_writes, events, monkeypatch
):
    """〈通話標記寫入失敗事件〉: error and timeout, the call ends as usual."""
    from loguru import logger

    from api.services.observability import call_outcome

    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        db_writes.mode = "error"
        call = await _call(tts=_tts(), closed_greeting=CLOSED, closed_action="hangup")
        recording = await _run(call, _open)
        for _ in range(20):
            await asyncio.sleep(0)
        assert _end_reasons(recording) == [END_CALL]
        (failed,) = events.named("call_fact.write_failed")
        assert failed["reason"] == "error"
        assert failed["fact"] == "after_hours_hangup"

        monkeypatch.setattr(call_outcome, "CALL_FACT_WRITE_TIMEOUT_S", 0.05)
        db_writes.mode = "stuck"
        call = await _call(tts=_tts(), closed_greeting=CLOSED, closed_action="hangup")
        recording = await _run(call, _open)
        await asyncio.sleep(0.2)
        assert _end_reasons(recording) == [END_CALL]
        timeout = events.named("call_fact.write_failed")[1]
        assert timeout["reason"] == "timeout"
        assert timeout["fact"] == "after_hours_hangup"
    finally:
        logger.remove(sink)
    assert not any("SENTINEL" in line for line in lines)
    assert "SENTINEL" not in repr(list(events))


async def test_f_the_default_sentence_plays_out_before_the_opening(exits, events):
    call = await _call(greeting_type="text", greeting=GREETING)

    async def script(call):
        async def speak_during_default():
            await seen(call, "bot_started", 2)  # the notice, then the sentence
            await asyncio.sleep(0.1)
            await call.caller.says("喂？")

        await asyncio.gather(_open(call, notice=True), speak_during_default())
        await seen(call, "bot_stopped", 3)
        await asyncio.sleep(0.3)
        await _hang_up(call)

    recording = await _run(call, script)

    segments = recording.segments_before_end()
    assert len(segments) == 3
    assert all(_played_out(seg, UTTERANCE_MS) for seg in segments), segments
    # opening-greeting-intro D3: neither this notice nor the default sentence
    # greets, so the opening keeps its 您好.
    assert call.tts.received_texts[:3] == [NOTICE, cg.DEFAULT_CLOSED_GREETING, GREETING]
    assert call.llm.get_current_step() == 0
    assert recording.kinds("llm_context") == []


# ── 3.1 the opening's order (pipeline-level) ──────────────────────────────


async def test_a_custom_text_answering_as_usual_replaces_the_opening(exits, events):
    fetched = []

    async def fetch(recording_pk):
        fetched.append(recording_pk)

    call = await _call(
        tts=_tts(), closed_greeting=CLOSED, greeting_type="text", greeting=GREETING
    )
    call.engine.set_fetch_recording_audio(fetch)

    async def script(call):
        await _open(call)
        await seen(call, "bot_stopped")
        await asyncio.sleep(0.3)
        await _hang_up(call)

    recording = await _run(call, script)

    assert recording.segments_before_end() == [_bytes(CLOSED_MS)]
    assert call.tts.received_texts == [CLOSED]
    assert recording.kinds("llm_context") == []
    assert fetched == []
    (applied,) = events.named(cg.APPLIED_EVENT)
    assert (applied["action"], applied["text"]) == ("answer", "custom")


async def test_the_recorded_greeting_starts_after_the_default_sentence(exits, events):
    recorded = MockTTSService.create_mock_audio(500)
    fetched_at = []

    async def fetch(recording_pk):
        fetched_at.append(asyncio.get_running_loop().time())
        return types.SimpleNamespace(audio=recorded, transcript="錄音開場")

    call = await _call(greeting_type="audio", greeting_recording_id="7")
    call.engine.set_fetch_recording_audio(fetch)
    call.engine.set_transport_output(call.transport.output())

    async def script(call):
        await _open(call)
        await seen(call, "bot_stopped", 2)
        await _hang_up(call)

    recording = await _run(call, script)

    default, played = recording.segments_before_end()
    assert _played_out(default, UTTERANCE_MS)
    assert played > 0  # the recording went out (its own playback is not ours)
    assert call.tts.received_texts == [cg.DEFAULT_CLOSED_GREETING]
    first_stop = recording.times("bot_stopped")[0]
    assert recording.times("bot_started")[1] >= first_stop
    assert fetched_at and fetched_at[0] >= first_stop


async def test_the_llm_first_turn_starts_after_the_default_sentence(exits, events):
    call = await _call()  # no greeting: the LLM opens

    async def script(call):
        await _open(call)
        await seen(call, "bot_stopped", 2)
        await _hang_up(call)

    recording = await _run(call, script)

    default, _reply = recording.segments_before_end()
    assert _played_out(default, UTTERANCE_MS)
    (asked_at,) = recording.times("llm_context")
    assert asked_at >= recording.times("bot_stopped")[0]
    assert call.llm.get_current_step() == 1
    (applied,) = events.named(cg.APPLIED_EVENT)
    assert (applied["action"], applied["text"]) == ("answer", "default")

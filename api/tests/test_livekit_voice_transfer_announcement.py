"""The AI's transfer: announcement heard out, then REFER with a dial tone
(livekit-silent-gaps 3.1, design D5).

The tool call goes through the idle harness's pipeline — the LLM's own text,
the user aggregator that mutes the caller for the call, the watchdog feeding
the playback tracker — into the real LiveKit output transport, and is handled
by the real ``_handle_livekit_cold_transfer``. Only the SIP REFER is a fake.
"""

import asyncio
import time
import types
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InputDTMFFrame,
    InterruptionFrame,
    TTSSpeakFrame,
    VADUserStartedSpeakingFrame,
)

from api.services.observability import call_events
from api.services.pipecat.livekit_failure_exits import (
    OUTPUT_DRAIN_SECONDS,
    PlaybackTracker,
)
from api.services.workflow import pipecat_engine_custom_tools as custom_tools
from api.services.workflow.pipecat_engine_custom_tools import CustomToolManager
from api.tests.support.idle_pipeline import (
    GREETING,
    DelayedMockLLM,
    ScriptedTTS,
    build_idle_call,
    livekit_run,
    run_idle_call,
    seen,
)
from api.tests.support.livekit_failure_fakes import FALLBACK, until
from api.tests.support.livekit_playout import RATE, PlayoutTransport
from pipecat.tests import MockLLMService

pytestmark = pytest.mark.usefixtures(
    "reset_safetynet_latch", "no_leaked_background_tasks"
)

ANNOUNCEMENT = "馬上為您轉接專人。"
# Whole 40 ms output chunks: the transport drops a shorter remainder.
ANNOUNCEMENT_MS = 720
REPLY = "目前轉接沒有成功，還有什麼可以幫您？"
START_TIMEOUT = 0.6
GAP_TIMEOUT = 0.4
SLACK = 0.25
NIGHT = "tel:+886911111111"
CLOSED = {"timezone": "Asia/Taipei", "weekly": {}}

SPOKEN = ScriptedTTS.create_mock_audio(ANNOUNCEMENT_MS)
RECORDED = (9000 * np.cos(np.arange(int(RATE * 0.6)) / 7)).astype(np.int16).tobytes()
# Whatever else the bot says: told apart from the announcement by its samples.
OTHER = (np.full(int(RATE * 0.32), 5000, np.int16)).tobytes()


@pytest.fixture(autouse=True)
def _no_db():
    with patch(
        "api.db:db_client.get_organization_id_by_workflow_run_id",
        new_callable=AsyncMock,
        return_value=1,
    ):
        yield


@pytest.fixture
def refer(monkeypatch):
    from api.services.observability import call_outcome
    from api.services.pipecat import livekit_cold_transfer

    out = types.SimpleNamespace(calls=[], call=None, outcomes=[])

    async def cold_transfer(room_name, destination, **kwargs):
        out.calls.append(
            types.SimpleNamespace(
                to=destination,
                at=time.monotonic(),
                heard=out.call.transport.source.heard(),
                dialtone=kwargs.get("play_dialtone"),
            )
        )
        return {
            "status": "failed",
            "action": "transfer_failed",
            "reason": "sip_refer_error",
        }

    async def record(*args, outcome, **kwargs):
        out.outcomes.append(outcome)

    monkeypatch.setattr(livekit_cold_transfer, "cold_transfer_to_human", cold_transfer)
    monkeypatch.setattr(call_outcome, "record_call_outcome", record)
    return out


def _config(**kwargs):
    return {
        "destination": FALLBACK,
        "messageType": "custom",
        "customMessage": ANNOUNCEMENT,
        **kwargs,
    }


def _after_hours(**kwargs):
    return _config(
        schedule=CLOSED,
        afterHoursAction="alternate_queue",
        alternateDestination=NIGHT,
        **kwargs,
    )


async def _build(refer, workflow, *, text="", tts=None, **kwargs):
    """A call whose LLM greets, then calls the transfer tool, then replies."""
    tool = MockLLMService.create_mixed_chunks(text, "transfer_call", {})
    if not text:
        tool = MockLLMService.create_function_call_chunks("transfer_call", {})
    llm = DelayedMockLLM(
        mock_steps=[
            MockLLMService.create_text_chunks(GREETING),
            tool,
            MockLLMService.create_text_chunks(REPLY),
        ],
        chunk_delay=0.001,
    )
    if tts is None:
        tts = ScriptedTTS(marker=ANNOUNCEMENT[:4], duration_ms=ANNOUNCEMENT_MS)
    tts._mock_audio_data = OTHER
    call = await build_idle_call(
        workflow,
        llm,
        tts=tts,
        idle_timeout=60,
        function_call_mute=True,
        transport=PlayoutTransport(),
        **kwargs,
    )
    state = call.failure_exits.state
    state.playback_start_timeout = START_TIMEOUT
    state.playback_gap_timeout = GAP_TIMEOUT
    refer.call, call.refer = call, refer
    return call


async def _transfer(call, config, *, meanwhile=None, reply=True, pause=0.0):
    """The caller asks for a human, ``pause`` seconds after the greeting;
    returns once the AI has had its say on the failed transfer."""
    call.tool_results = []

    async def handler(params):
        call.tool_called = time.monotonic()
        result_callback = params.result_callback

        async def record(result, **kwargs):
            call.tool_results.append(result)
            await result_callback(result, **kwargs)

        params.result_callback = record
        await CustomToolManager(call.engine)._handle_livekit_cold_transfer(
            config, livekit_run(), params, None
        )

    call.llm.register_function("transfer_call", handler)

    async def script(call):
        await seen(call, "bot_stopped")
        # The caller hears the greeting out; asking would cut its tail.
        await until(lambda: OTHER in call.transport.source.heard())
        await asyncio.sleep(pause)
        call.engine._current_node.allow_interrupt = True
        await call.caller.says("我要找真人")
        if meanwhile is not None:
            await until(lambda: hasattr(call, "tool_called"))
            await meanwhile()
        await until(lambda: call.tool_results, timeout=10)
        if reply:
            before = len(call.refer.calls[-1].heard)
            await until(
                lambda: OTHER in call.transport.source.heard()[before:], timeout=5
            )
        await call.engine.end_call_with_reason("test", abort_immediately=True)

    await run_idle_call(call, script=script)


async def test_spoken_announcement_is_heard_out_before_the_refer(
    refer, three_node_workflow_no_variable_extraction
):
    call = await _build(refer, three_node_workflow_no_variable_extraction)
    await _transfer(call, _config())

    [sent] = refer.calls
    assert sent.dialtone is True
    assert SPOKEN in sent.heard
    # The failed transfer leaves the AI able to talk (heard in _transfer).
    assert call.tool_results[0]["status"] == "transfer_failed"
    assert not call.failure_exits.state.tts_unavailable


async def test_recorded_announcement_is_heard_out_before_the_refer(
    refer, three_node_workflow_no_variable_extraction
):
    call = await _build(refer, three_node_workflow_no_variable_extraction)
    call.engine.set_fetch_recording_audio(
        AsyncMock(return_value=types.SimpleNamespace(audio=RECORDED, transcript="轉接"))
    )
    await _transfer(call, _config(messageType="audio", audioRecordingId="7"))

    [sent] = refer.calls
    assert sent.dialtone is True
    assert RECORDED in sent.heard


async def test_no_announcement_refers_at_once_with_the_dial_tone(
    refer, three_node_workflow_no_variable_extraction
):
    call = await _build(refer, three_node_workflow_no_variable_extraction)
    call.failure_exits.state.output_drain = 0.0  # the greeting's own tail
    await _transfer(call, _config(messageType="none"))

    [sent] = refer.calls
    assert sent.dialtone is True
    assert sent.at - call.tool_called < SLACK


async def test_what_the_ai_said_with_the_tool_call_is_heard_out_too(
    refer, three_node_workflow_no_variable_extraction
):
    call = await _build(
        refer, three_node_workflow_no_variable_extraction, text="好的，請稍等。"
    )
    await _transfer(call, _config(messageType="none"))

    [sent] = refer.calls
    assert sent.heard.count(OTHER) == 2  # greeting and reply


@pytest.mark.parametrize("stuck", ["never-starts", "stalls", "fetch-hangs"])
async def test_stuck_announcement_does_not_hold_the_refer(
    refer, three_node_workflow_no_variable_extraction, stuck
):
    tts = ScriptedTTS(
        marker=ANNOUNCEMENT[:4],
        mode="hang" if stuck == "never-starts" else "play",
        duration_ms=ANNOUNCEMENT_MS,
    )
    call = await _build(refer, three_node_workflow_no_variable_extraction, tts=tts)
    call.failure_exits.state.output_drain = 0.0
    config = _config()
    if stuck == "fetch-hangs":
        config = _config(messageType="audio", audioRecordingId="7")

        async def fetch(**kwargs):
            await asyncio.Event().wait()

        call.engine.set_fetch_recording_audio(fetch)

    async def meanwhile():
        if stuck == "stalls":
            call.output_blocks_after = 3

    # A hung TTS or output holds the AI's reply back too.
    await _transfer(call, config, meanwhile=meanwhile, reply=stuck == "fetch-hangs")

    [sent] = refer.calls
    assert sent.dialtone is True
    bound = GAP_TIMEOUT if stuck == "stalls" else START_TIMEOUT
    assert bound <= sent.at - call.tool_called < bound + 0.2 + SLACK
    # The AI still has to tell the caller if the transfer fails.
    assert not call.failure_exits.state.tts_unavailable


async def _with_earlier(call, earlier, config, **kwargs):
    """The transfer, with another sentence queued just ahead of it."""
    queue_frame = call.task.queue_frame
    original = custom_tools.execute_cold_transfer

    async def handle_after_earlier(*args, **kwargs):
        await queue_frame(TTSSpeakFrame(earlier))
        return await original(*args, **kwargs)

    with patch.object(custom_tools, "execute_cold_transfer", handle_after_earlier):
        await _transfer(call, config, **kwargs)


async def test_announcement_behind_stuck_speech_is_given_up(
    refer, three_node_workflow_no_variable_extraction
):
    """The earlier sentence starts only after its wait has run out: it is not
    waited for as if it were the announcement, which is not queued."""
    earlier = "這句話很晚才播"
    call = await _build(
        refer,
        three_node_workflow_no_variable_extraction,
        tts=ScriptedTTS(marker=earlier, first_audio_delay=START_TIMEOUT + 0.3),
    )
    call.failure_exits.state.output_drain = 0.0
    await _with_earlier(call, earlier, _config(), reply=False)

    [sent] = refer.calls
    assert START_TIMEOUT <= sent.at - call.tool_called < START_TIMEOUT + SLACK
    assert ANNOUNCEMENT not in call.tts.received_texts


@pytest.mark.parametrize("when", ["before-it-is-queued", "before-it-starts"])
async def test_tts_error_gives_up_the_announcement_at_once(
    refer, three_node_workflow_no_variable_extraction, when
):
    tts = ScriptedTTS(marker=ANNOUNCEMENT[:4], mode="hang")
    call = await _build(refer, three_node_workflow_no_variable_extraction, tts=tts)
    state = call.failure_exits.state
    state.playback_start_timeout = 3.0
    state.output_drain = 0.0
    if when == "before-it-is-queued":
        state.tts_unavailable = True

    async def meanwhile():
        if when == "before-it-starts":
            await until(lambda: ANNOUNCEMENT in call.tts.received_texts)
            await asyncio.sleep(0.1)
            await call.tts.push_error("mock TTS failure")

    await _transfer(call, _config(), meanwhile=meanwhile, reply=False)

    [sent] = refer.calls
    assert sent.dialtone is True
    assert sent.at - call.tool_called < 0.1 + 2 * SLACK


async def test_tts_error_does_not_cost_a_recorded_announcement(
    refer, three_node_workflow_no_variable_extraction
):
    call = await _build(refer, three_node_workflow_no_variable_extraction)
    call.failure_exits.state.tts_unavailable = True
    call.engine.set_fetch_recording_audio(
        AsyncMock(return_value=types.SimpleNamespace(audio=RECORDED, transcript="轉接"))
    )
    await _transfer(
        call, _config(messageType="audio", audioRecordingId="7"), reply=False
    )

    [sent] = refer.calls
    assert RECORDED in sent.heard


async def test_speech_still_to_come_is_not_taken_for_the_announcement(
    refer, three_node_workflow_no_variable_extraction
):
    """An earlier sentence is still being synthesized when the tool runs: its
    start must not count as the announcement's."""
    earlier = "這句話還沒播完"
    tts = ScriptedTTS(marker=earlier, first_audio_delay=0.3, duration_ms=480)
    call = await _build(refer, three_node_workflow_no_variable_extraction, tts=tts)
    # Without the drain, the REFER follows the last utterance waited for.
    call.failure_exits.state.output_drain = 0.0
    await _with_earlier(call, earlier, _config())

    [sent] = refer.calls
    spoken_by_then = [at for at in call.recording.times("bot_stopped") if at < sent.at]
    # Greeting, the earlier sentence, the announcement.
    assert len(spoken_by_then) == 3
    assert call.tts.received_texts[1:3] == [earlier, ANNOUNCEMENT]


@pytest.mark.parametrize("when", ["before-it-starts", "while-it-plays"])
async def test_caller_noise_does_not_cut_the_announcement_short(
    refer, three_node_workflow_no_variable_extraction, when
):
    """The tool call mutes the caller at the (real) aggregator, but their VAD
    frames are seen on the way there."""
    tts = ScriptedTTS(
        marker=ANNOUNCEMENT[:4], first_audio_delay=0.3, duration_ms=ANNOUNCEMENT_MS
    )
    call = await _build(refer, three_node_workflow_no_variable_extraction, tts=tts)
    spoke = []

    async def meanwhile():
        if when == "while-it-plays":
            await seen(call, "bot_started", 2)
        await asyncio.sleep(0.1)
        spoke.append(call.failure_exits.state.playback.user_spoke)
        await call.caller.push_frame(VADUserStartedSpeakingFrame())
        await asyncio.sleep(0.05)
        spoke.append(call.failure_exits.state.playback.user_spoke)

    # Past the drain of the greeting, which would hold the REFER back as well.
    await _transfer(call, _config(), meanwhile=meanwhile, pause=OUTPUT_DRAIN_SECONDS)

    [sent] = refer.calls
    assert spoke[1] == spoke[0] + 1  # the tracker did see it
    assert SPOKEN in sent.heard


async def test_stuck_speech_does_not_cost_a_recorded_announcement(
    refer, three_node_workflow_no_variable_extraction
):
    """A recording goes straight to the output, past the TTS that is stuck."""
    earlier = "這句話播不出來"
    call = await _build(
        refer,
        three_node_workflow_no_variable_extraction,
        tts=ScriptedTTS(marker=earlier, mode="hang"),
    )
    call.engine.set_fetch_recording_audio(
        AsyncMock(return_value=types.SimpleNamespace(audio=RECORDED, transcript="轉接"))
    )
    config = _config(messageType="audio", audioRecordingId="7")
    await _with_earlier(call, earlier, config, reply=False)

    [sent] = refer.calls
    assert RECORDED in sent.heard


async def test_after_hours_alternate_queue_gets_the_tone_without_announcement(
    refer, three_node_workflow_no_variable_extraction
):
    call = await _build(refer, three_node_workflow_no_variable_extraction)
    await _transfer(call, _after_hours())

    [sent] = refer.calls
    assert (sent.to, sent.dialtone) == (NIGHT, True)
    assert ANNOUNCEMENT not in call.tts.received_texts


async def test_alternate_queue_waits_for_what_the_ai_just_said(
    refer, three_node_workflow_no_variable_extraction
):
    """Down to what is still in the output buffer: the dial tone comes after."""
    call = await _build(
        refer, three_node_workflow_no_variable_extraction, text="好的，請稍等。"
    )
    await _transfer(call, _after_hours())

    [sent] = refer.calls
    assert sent.to == NIGHT
    assert sent.heard.count(OTHER) == 2  # greeting and reply
    assert ANNOUNCEMENT not in call.tts.received_texts


async def test_stuck_speech_does_not_hold_the_alternate_queue_refer(
    refer, three_node_workflow_no_variable_extraction
):
    earlier = "這句話播不出來"
    call = await _build(
        refer,
        three_node_workflow_no_variable_extraction,
        tts=ScriptedTTS(marker=earlier, mode="hang"),
    )
    call.failure_exits.state.output_drain = 0.0
    await _with_earlier(call, earlier, _after_hours(), reply=False)

    [sent] = refer.calls
    assert START_TIMEOUT <= sent.at - call.tool_called < START_TIMEOUT + SLACK


@pytest.mark.parametrize("interruptible", [True, False])
async def test_pressing_0_after_hours_does_not_wait_for_the_bot(
    refer, three_node_workflow_no_variable_extraction, interruptible
):
    """Cut off by the key press or, on a node that cannot be interrupted, still
    talking: the caller asked for a human, the REFER goes out."""
    sentence = "這句話很長，按 0 的時候還在說。"
    call = await _build(
        refer,
        three_node_workflow_no_variable_extraction,
        press0_config=_after_hours(),
        tts=ScriptedTTS(marker=sentence, duration_ms=3000),
    )

    async def script(call):
        await seen(call, "bot_stopped")
        await until(lambda: OTHER in call.transport.source.heard())
        call.engine._current_node.allow_interrupt = interruptible
        await call.task.queue_frame(TTSSpeakFrame(sentence))
        await seen(call, "bot_started", 2)
        pressed = time.monotonic()
        await call.caller.push_frame(InputDTMFFrame(button=KeypadEntry.ZERO))
        await until(lambda: refer.calls, timeout=5)
        call.waited = refer.calls[0].at - pressed
        await call.engine.end_call_with_reason("test", abort_immediately=True)

    await run_idle_call(call, script=script)

    [sent] = refer.calls
    assert (sent.to, sent.dialtone) == (NIGHT, True)
    assert call.waited < SLACK


@pytest.mark.parametrize("hours", ["open", "alternate-queue"])
@pytest.mark.parametrize("over", ["caller-left", "ended"])
async def test_call_over_while_waiting_sends_no_refer(
    refer, monkeypatch, three_node_workflow_no_variable_extraction, hours, over
):
    """No REFER and no alert; on record as a transfer that did not happen, so the
    missed-call list still has the caller. A caller who left ends the call the
    way it does during a REFER."""
    alerts = []
    monkeypatch.setattr(call_events, "emit", lambda event, **_: alerts.append(event))
    call = await _build(
        refer, three_node_workflow_no_variable_extraction, text="好的，請稍等。"
    )

    async def meanwhile():
        await seen(call, "bot_stopped", 2)
        if over == "caller-left":
            call.engine._livekit_caller_left = True  # as the hangup handler does
        else:
            await call.engine.end_call_with_reason("call_duration_exceeded")

    config = _config() if hours == "open" else _after_hours()
    await _transfer(call, config, meanwhile=meanwhile, reply=False)

    assert refer.calls == []
    assert [o for o in refer.outcomes if "transfer" in o] == [
        "transfer_failed:voice_tool"
    ]
    assert not [e for e in alerts if e.startswith("transfer")]
    [ended] = [e[2] for e in call.recording.events if e[0] == "end_call"][:1]
    assert ended == (
        "user_hangup" if over == "caller-left" else "call_duration_exceeded"
    )
    assert call.llm.get_current_step() == 2  # nothing more to say to nobody


async def test_all_three_triggers_ask_for_the_dial_tone(
    refer, monkeypatch, three_node_workflow_no_variable_extraction
):
    from api.services.pipecat import livekit_safetynet as sn
    from api.services.pipecat.press0_gate import Press0Gate

    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", FALLBACK)
    call = await _build(refer, three_node_workflow_no_variable_extraction)
    state = call.failure_exits.state
    state.output_drain = 0.0

    async def meanwhile():
        await until(lambda: refer.calls and call.tool_results, timeout=5)
        gate = Press0Gate(call.engine, room_name="cs-x", config=_config())
        await gate._run_transfer()
        monkeypatch.setattr(sn, "record_call_outcome", AsyncMock())
        await sn.midcall_safetynet(
            call.engine, room_name="cs-x", reason="llm_error", state=state
        )

    from api.services.pipecat import livekit_call_events

    monkeypatch.setattr(livekit_call_events, "delete_room_at_run_end", AsyncMock())
    await _transfer(call, _config(), meanwhile=meanwhile, reply=False)

    assert [sent.dialtone for sent in refer.calls] == [True, True, True]


async def test_nothing_to_drain_after_an_interruption():
    """An interruption takes back what was not heard yet: no drain wait."""
    tracker = PlaybackTracker()
    tracker.note_started(BotStartedSpeakingFrame())
    tracker.note_output(InterruptionFrame())
    tracker.note_stopped(BotStoppedSpeakingFrame())
    before = time.monotonic()
    assert await tracker.wait_drained(1.0)
    assert time.monotonic() - before < 0.5

    # The next speech has something to hear out again.
    tracker.note_started(BotStartedSpeakingFrame())
    tracker.note_stopped(BotStoppedSpeakingFrame())
    before = time.monotonic()
    assert await tracker.wait_drained(0.3)
    assert time.monotonic() - before >= 0.29


async def test_call_without_playback_tracking_keeps_queue_and_go(monkeypatch):
    """Realtime: no failure state, so nothing to wait on and no dial tone."""
    captured = {}

    async def execute(engine, **kwargs):
        captured.update(kwargs)
        await kwargs["before_refer"]()
        return {"status": "success"}

    monkeypatch.setattr(custom_tools, "execute_cold_transfer", execute)
    queued = []

    async def queue_frame(frame):
        queued.append(frame)

    engine = types.SimpleNamespace(
        _failure_state=None, task=types.SimpleNamespace(queue_frame=queue_frame)
    )
    await CustomToolManager(engine)._handle_livekit_cold_transfer(
        _config(),
        livekit_run(),
        types.SimpleNamespace(result_callback=AsyncMock()),
        None,
    )

    assert [f.text for f in queued] == [ANNOUNCEMENT]
    assert captured["play_dialtone"] is False
    assert captured["before_refer_bounded"] is False

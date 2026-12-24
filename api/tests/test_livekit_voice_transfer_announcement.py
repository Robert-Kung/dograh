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
from pipecat.frames.frames import (
    TTSSpeakFrame,
    VADUserStartedSpeakingFrame,
)

from api.services.pipecat.livekit_failure_exits import OUTPUT_DRAIN_SECONDS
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

    out = types.SimpleNamespace(calls=[], call=None)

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

    async def nothing(*args, **kwargs):
        pass

    monkeypatch.setattr(livekit_cold_transfer, "cold_transfer_to_human", cold_transfer)
    monkeypatch.setattr(call_outcome, "record_call_outcome", nothing)
    return out


def _config(**kwargs):
    return {
        "destination": FALLBACK,
        "messageType": "custom",
        "customMessage": ANNOUNCEMENT,
        **kwargs,
    }


async def _build(refer, workflow, *, text="", tts=None):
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


async def test_speech_still_to_come_is_not_taken_for_the_announcement(
    refer, three_node_workflow_no_variable_extraction
):
    """An earlier sentence is still being synthesized when the tool runs: its
    start must not count as the announcement's."""
    earlier = "這句話還沒播完"
    tts = ScriptedTTS(marker=earlier, first_audio_delay=0.3, duration_ms=480)
    call = await _build(refer, three_node_workflow_no_variable_extraction, tts=tts)
    queue_frame = call.task.queue_frame

    async def handle_after_earlier(config, *args, **kwargs):
        await queue_frame(TTSSpeakFrame(earlier))
        return await original(config, *args, **kwargs)

    original = custom_tools.execute_cold_transfer
    # Without the drain, the REFER follows the last utterance waited for.
    call.failure_exits.state.output_drain = 0.0
    with patch.object(custom_tools, "execute_cold_transfer", handle_after_earlier):
        await _transfer(call, _config())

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


async def test_after_hours_alternate_queue_gets_the_tone_without_announcement(
    refer, three_node_workflow_no_variable_extraction
):
    call = await _build(refer, three_node_workflow_no_variable_extraction)
    await _transfer(
        call,
        _config(
            schedule=CLOSED,
            afterHoursAction="alternate_queue",
            alternateDestination=NIGHT,
        ),
    )

    [sent] = refer.calls
    assert (sent.to, sent.dialtone) == (NIGHT, True)
    assert ANNOUNCEMENT not in call.tts.received_texts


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

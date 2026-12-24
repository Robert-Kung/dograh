"""Recorded prompts on a call whose TTS is down (livekit-silent-gaps 3.2–3.4, 3.6).

The playback cases run the idle harness's pipeline (real aggregators, engine,
watchdog) into the real LiveKit output transport; ``PlayoutSource`` says what
the caller had heard by when, the source's one-second queue included.
"""

import asyncio
import contextlib
import time
import types
import wave
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
from loguru import logger
from pipecat.frames.frames import (
    InterruptionFrame,
    TTSAudioRawFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameProcessor

from api.services.pipecat import livekit_answer as la
from api.services.pipecat import livekit_recorded_prompts as rp
from api.services.pipecat import livekit_safetynet as sn
from api.services.pipecat.livekit_failure_exits import OUTPUT_DRAIN_SECONDS
from api.tests.support.idle_pipeline import (
    GREETING,
    ROOM,
    ScriptedTTS,
    build_idle_call,
    run_idle_call,
    scripted_llm,
    seen,
)
from api.tests.support.livekit_failure_fakes import FALLBACK, until
from api.tests.support.livekit_playout import RATE, PlayoutTransport
from api.tests.support.silence_budget import SILENCE_BUDGET, safetynet_prompt_silence

pytestmark = pytest.mark.usefixtures(
    "reset_safetynet_latch", "no_leaked_background_tasks"
)

PROMPT_SECONDS = 0.6
START_TIMEOUT = 0.5
GAP_TIMEOUT = 0.4
SLACK = 0.25


def _tone(freq: int, seconds: float = PROMPT_SECONDS, rate: int = la.SAMPLE_RATE):
    """Loud to the last sample: a cut tail shows."""
    t = np.arange(int(rate * seconds)) / rate
    return (12000 * np.cos(2 * np.pi * freq * t)).astype(np.int16).tobytes()


@pytest.fixture(autouse=True)
def _no_db():
    with patch(
        "api.db:db_client.get_organization_id_by_workflow_run_id",
        new_callable=AsyncMock,
        return_value=1,
    ):
        yield


@pytest.fixture
def recordings(monkeypatch):
    monkeypatch.setattr(la, "_recordings", {"transfer": _tone(700), "end": _tone(900)})
    monkeypatch.setattr(la, "_resampled", {})
    monkeypatch.setattr(la, "_disabled_reason", None)


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
    yield lines
    logger.remove(sink)


def _prompt_logs(logs):
    return [line for line in logs if line.startswith("recorded prompt")]


def _pcm(name):
    return la.recorded_prompt(name, RATE)


@pytest.fixture
def exits(monkeypatch):
    """The server-side ends of the call, in order, with what the caller had
    heard at that point."""
    from api.services.observability import call_outcome
    from api.services.pipecat import livekit_call_events, livekit_cold_transfer

    out = types.SimpleNamespace(
        log=[],
        heard={},
        call=None,
        refer={"status": "failed", "reason": "busy"},
        on_refer=lambda: None,
    )

    def note(kind, **fields):
        out.log.append((kind, fields))
        out.heard[kind] = out.call.transport.source.heard()

    async def cold_transfer(room_name, destination, **kwargs):
        note("refer", at=time.monotonic(), **kwargs)
        out.on_refer()
        return out.refer

    async def delete_room(room_name, workflow_run_id, lk=None):
        note("bye")

    async def nothing(*args, **kwargs):
        pass

    monkeypatch.setattr(livekit_cold_transfer, "cold_transfer_to_human", cold_transfer)
    monkeypatch.setattr(livekit_call_events, "delete_room_at_run_end", delete_room)
    monkeypatch.setattr(sn, "record_call_outcome", nothing)
    monkeypatch.setattr(call_outcome, "record_call_outcome", nothing)
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", FALLBACK)
    return out


async def _live_call(workflow, *, tts=None, upstream=None):
    call = await build_idle_call(
        workflow,
        scripted_llm(GREETING),
        tts=tts,
        idle_timeout=60,
        upstream=upstream,
        transport=PlayoutTransport(),
    )
    state = call.failure_exits.state
    state.playback_start_timeout = START_TIMEOUT
    state.playback_gap_timeout = GAP_TIMEOUT
    return call


async def _after_greeting(call, script):
    """Run ``script`` once the greeting is over, then end the call."""

    async def run(call):
        await seen(call, "bot_stopped")
        # So that the caller is not muted while a prompt plays.
        call.engine._current_node.allow_interrupt = True
        await script(call)
        if not call.engine.is_call_disposed():
            await call.engine.end_call_with_reason("test", abort_immediately=True)

    await run_idle_call(call, script=run)


async def _play(call, name="transfer"):
    """Play a prompt; (played, seconds it took, what was heard by then)."""
    t0 = time.monotonic()
    played = await rp.play_recorded_prompt(
        call.engine, call.failure_exits.state, name, room_name=ROOM
    )
    t1 = time.monotonic()
    return types.SimpleNamespace(
        played=played, seconds=t1 - t0, heard=call.transport.source.heard(t1)
    )


# --- 3.2: one loader for both players ----------------------------------------


@pytest.fixture
def asset_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVEKIT_URL", "ws://x")
    monkeypatch.setenv("ANSWER_AUDIO_DIR", str(tmp_path))
    for name in ("_prompts", "_recordings", "_resampled"):
        monkeypatch.setattr(la, name, {})
    monkeypatch.setattr(la, "_disabled_reason", "not_validated")
    for name, filename in la.PROMPT_FILES.items():
        with wave.open(str(tmp_path / filename), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(la.SAMPLE_RATE)
            w.writeframes(_tone(700, 1.2345 if name == "end" else 0.5))
    return tmp_path


@pytest.mark.parametrize("rate", [8000, 16000, 24000, 48000])
def test_resampled_prompts_keep_their_length_and_have_no_lead(asset_dir, rate):
    la.validate_answer_assets()

    for name, seconds in (("transfer", 0.5), ("end", 1.2345)):
        pcm = la.recorded_prompt(name, rate)
        assert len(pcm) / 2 / rate == pytest.approx(seconds, abs=1 / rate)
        # The answering participant's 0.3 s of lead silence is not in it.
        assert np.abs(np.frombuffer(pcm, np.int16)[: rate // 50]).max() > 6000
        assert la.recorded_prompt(name, rate) is pcm  # cached


@pytest.mark.parametrize("missing", la.PROMPT_FILES.values())
def test_one_missing_file_makes_both_prompts_unavailable(
    asset_dir, monkeypatch, missing
):
    monkeypatch.setattr(la.call_events, "emit", lambda *a, **k: None)
    la.validate_answer_assets()
    assert la.recorded_prompt("transfer", RATE)

    (asset_dir / missing).unlink()
    la.validate_answer_assets()

    assert la.recorded_prompt("transfer", RATE) is None
    assert la.recorded_prompt("end", RATE) is None
    assert missing in la.disabled_reason()


# --- 3.3: bounded playback -----------------------------------------------------


async def test_prompt_is_heard_to_the_last_sample_before_it_counts_as_played(
    recordings, logs, three_node_workflow_no_variable_extraction
):
    call = await _live_call(three_node_workflow_no_variable_extraction)
    got = []

    async def script(call):
        got.append(await _play(call))

    await _after_greeting(call, script)

    [result] = got
    assert result.played
    assert _pcm("transfer") in result.heard
    assert result.seconds < PROMPT_SECONDS + OUTPUT_DRAIN_SECONDS + SLACK
    assert _prompt_logs(logs) == [f"recorded prompt transfer: played room={ROOM}"]
    assert not call.failure_exits.state.tts_unavailable


class _SlowInterruptions(FrameProcessor):
    """Holds interruptions back on their way to the output transport."""

    def __init__(self, delay):
        super().__init__()
        self.delay = delay

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, InterruptionFrame):
            await asyncio.sleep(self.delay)
        await self.push_frame(frame, direction)


@pytest.mark.parametrize("delay, plays", [(0.3, 1), (0.8, 2)])
async def test_late_interruption_does_not_cost_the_prompt_its_beginning(
    recordings, three_node_workflow_no_variable_extraction, delay, plays
):
    """Within the 0.5 s the prompt waits for it; past that it cuts the first
    try short and the prompt is played again, whole."""
    call = await _live_call(
        three_node_workflow_no_variable_extraction,
        upstream=[_SlowInterruptions(delay)],
    )
    got = []

    async def script(call):
        got.append(await _play(call))

    await _after_greeting(call, script)

    [result] = got
    assert result.played
    assert _pcm("transfer") in result.heard
    opening = _pcm("transfer")[: RATE // 50 * 2]  # its first 20 ms
    assert result.heard.count(opening) == plays


async def test_prompt_is_not_sent_before_the_transport_has_cleared(
    recordings, three_node_workflow_no_variable_extraction
):
    """The transport pushes the interruption on before it clears its queues, so
    seeing it go by is not enough."""
    call = await _live_call(three_node_workflow_no_variable_extraction)
    got, order = [], []

    async def script(call):
        output = call.transport.output()
        sender = output._media_senders[None]
        clear, queue_frame = sender.handle_interruptions, output.queue_frame

        async def slow_clear(frame):
            await asyncio.sleep(0.2)
            await clear(frame)
            order.append("cleared")

        async def noted_queue_frame(frame, *args, **kwargs):
            if isinstance(frame, TTSAudioRawFrame) and not args:
                order.append("prompt")
            await queue_frame(frame, *args, **kwargs)

        sender.handle_interruptions = slow_clear
        output.queue_frame = noted_queue_frame
        got.append(await _play(call))

    await _after_greeting(call, script)

    [result] = got
    assert result.played and _pcm("transfer") in result.heard
    assert order == ["cleared", "prompt"]


async def test_muted_caller_does_not_keep_the_prompt_from_playing(
    recordings, three_node_workflow_no_variable_extraction
):
    call = await _live_call(three_node_workflow_no_variable_extraction)
    got = []

    async def script(call):
        call.engine.set_mute_pipeline(True)  # interruptions stop at the aggregator
        await call.caller.push_frame(VADUserStartedSpeakingFrame())
        got.append(await _play(call))

    await _after_greeting(call, script)

    [result] = got
    assert result.played and _pcm("transfer") in result.heard
    assert result.seconds >= rp.INTERRUPTION_SETTLE_SECONDS


@pytest.mark.parametrize("blocks_after, result", [(0, "start_timeout"), (3, "stalled")])
async def test_stuck_playback_is_given_up_and_says_nothing_about_tts(
    recordings, logs, three_node_workflow_no_variable_extraction, blocks_after, result
):
    call = await _live_call(three_node_workflow_no_variable_extraction)
    got = []

    async def script(call):
        if blocks_after == 0:
            # No audio reaches the transport's sender at all.
            call.transport.output()._media_senders[
                None
            ].handle_audio_frame = AsyncMock()
        call.output_blocks_after = blocks_after
        got.append(await _play(call))

    await _after_greeting(call, script)

    [stuck] = got
    assert not stuck.played
    bound = rp.RECORDED_START_TIMEOUT_SECONDS if blocks_after == 0 else GAP_TIMEOUT
    assert bound <= stuck.seconds < bound + rp.INTERRUPTION_SETTLE_SECONDS + SLACK
    assert _prompt_logs(logs) == [f"recorded prompt transfer: {result} room={ROOM}"]
    assert not call.failure_exits.state.tts_unavailable


@pytest.mark.parametrize("during", ["playback", "drain"])
@pytest.mark.parametrize("times", [1, 2])
async def test_interrupted_prompt_is_not_played_and_is_replayed_once(
    recordings, logs, three_node_workflow_no_variable_extraction, times, during
):
    """``drain``: the transport is done, the caller is not — an interruption
    still takes the tail away."""
    call = await _live_call(three_node_workflow_no_variable_extraction)
    got = []

    async def script(call):
        tracker = call.failure_exits.state.playback
        stopped = tracker.stopped

        async def interrupt():
            for n in range(times):
                if during == "playback":
                    await seen(call, "bot_started", 2 + n)
                    await asyncio.sleep(0.1)
                else:
                    await until(lambda: tracker.stopped >= stopped + 2 * (n + 1))
                await call.transport.output().queue_frame(InterruptionFrame())

        interrupting = asyncio.create_task(interrupt())
        got.append(await _play(call))
        interrupting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await interrupting

    await _after_greeting(call, script)

    [result] = got
    whole = _pcm("transfer") in result.heard
    assert (result.played, whole) == ((True, True) if times == 1 else (False, False))
    outcome = "played" if times == 1 else "interrupted"
    assert _prompt_logs(logs) == [f"recorded prompt transfer: {outcome} room={ROOM}"]


# --- 3.4: the safetynet's two prompts --------------------------------------------


async def _tts_429(call):
    await call.tts.push_error("429 RESOURCE_EXHAUSTED")


async def test_tts_429_transfer_recording_refer_end_recording_bye(
    recordings, exits, logs, three_node_workflow_no_variable_extraction
):
    call = exits.call = await _live_call(three_node_workflow_no_variable_extraction)

    async def script(call):
        await _tts_429(call)
        await until(lambda: exits.log and exits.log[-1][0] == "bye", timeout=10)

    await _after_greeting(call, script)

    assert [kind for kind, _ in exits.log] == ["refer", "bye"]
    assert exits.log[0][1]["play_dialtone"] is True
    # Each heard out before the next step, in this order.
    assert _pcm("transfer") in exits.heard["refer"]
    assert _pcm("end") not in exits.heard["refer"]
    assert exits.heard["bye"].index(_pcm("end")) > exits.heard["bye"].index(
        _pcm("transfer")
    )
    assert call.recording.kinds("speak") == []  # nothing went to the dead TTS
    lines = _prompt_logs(logs)
    assert lines == [
        f"recorded prompt transfer: played room={ROOM}",
        f"recorded prompt end: played room={ROOM}",
    ]
    assert not any(text in line for line in lines for text in rp.PROMPT_TEXTS.values())


async def test_unplayed_transfer_recording_still_gets_the_end_recording(
    recordings, exits, three_node_workflow_no_variable_extraction
):
    call = exits.call = await _live_call(three_node_workflow_no_variable_extraction)

    async def script(call):
        sender = call.transport.output()._media_senders[None]
        handle = sender.handle_audio_frame
        sender.handle_audio_frame = AsyncMock()  # the transfer prompt never starts
        exits.on_refer = lambda: setattr(sender, "handle_audio_frame", handle)
        await _tts_429(call)
        await until(lambda: exits.log and exits.log[-1][0] == "bye", timeout=10)

    await _after_greeting(call, script)

    assert [kind for kind, _ in exits.log] == ["refer", "bye"]
    assert _pcm("transfer") not in exits.heard["bye"]
    assert _pcm("end") in exits.heard["bye"]


@pytest.mark.parametrize("over", ["caller-left", "ended"])
async def test_call_over_during_the_transfer_recording(
    recordings, exits, monkeypatch, three_node_workflow_no_variable_extraction, over
):
    """No REFER and no end prompt. A call something else ended is still on record
    as the safetynet's, not as completed by the AI."""
    from api.services.observability import call_outcome

    outcomes = []

    async def record(*args, outcome, **kwargs):
        outcomes.append(outcome)

    monkeypatch.setattr(call_outcome, "record_call_outcome", record)
    monkeypatch.setattr(sn, "record_call_outcome", record)
    call = exits.call = await _live_call(three_node_workflow_no_variable_extraction)
    events = []
    log_event = sn.log_event

    def noted(event, **fields):
        events.append(event)
        log_event(event, **fields)

    monkeypatch.setattr(sn, "log_event", noted)
    bounded = []

    async def force_end(*args):
        bounded.append(args)

    monkeypatch.setattr(sn, "_force_end_after_deadline", force_end)

    async def script(call):
        await _tts_429(call)
        await seen(call, "bot_started", 2)
        if over == "caller-left":
            call.engine._livekit_caller_left = True  # as the hangup handler does
        else:
            await call.engine.end_call_with_reason("call_duration_exceeded")
        await until(lambda: not call.engine._livekit_transfer_in_progress, timeout=5)
        await asyncio.sleep(0.2)

    await _after_greeting(call, script)

    assert exits.log == []
    ours = [o for o in outcomes if "transfer" in o or "safetynet" in o]
    if over == "caller-left":
        assert events == ["safetynet.triggered"]
        assert ours == ["transfer_failed:safetynet"]
    else:
        assert events == ["safetynet.triggered", "safetynet.terminated"]
        assert ours == ["transfer_failed:safetynet", "safetynet_terminated"]
    [reason, *_] = [e[2] for e in call.recording.events if e[0] == "end_call"]
    assert reason == (
        "user_hangup" if over == "caller-left" else "call_duration_exceeded"
    )
    # A graceful end somebody else started is bounded, as when it came first.
    assert len(bounded) == (0 if over == "caller-left" else 1)


async def test_unavailable_recordings_leave_the_exit_as_it_was(
    exits, logs, monkeypatch, three_node_workflow_no_variable_extraction
):
    monkeypatch.setattr(la, "_recordings", {})
    monkeypatch.setattr(la, "_disabled_reason", "answer_end.wav: FileNotFoundError")
    call = exits.call = await _live_call(three_node_workflow_no_variable_extraction)
    t0 = []

    async def script(call):
        t0.append(time.monotonic())
        await _tts_429(call)
        await until(lambda: exits.log and exits.log[-1][0] == "bye", timeout=10)

    await _after_greeting(call, script)

    assert [kind for kind, _ in exits.log] == ["refer", "bye"]
    assert exits.log[0][1]["at"] - t0[0] < SLACK  # nothing to wait for
    assert _prompt_logs(logs) == [
        f"recorded prompt {name}: unavailable "
        f"(answer_end.wav: FileNotFoundError) room={ROOM}"
        for name in ("transfer", "end")
    ]


@pytest.mark.parametrize(
    "error_after, started, recorded",
    [(0.05, False, True), (0.4, False, False), (0.4, True, True)],
    ids=["early", "late", "after-some-audio"],
)
async def test_tts_error_while_the_spoken_prompt_is_awaited(
    monkeypatch, error_after, started, recorded
):
    """Only an early error leaves room for the recording in the 20 s budget;
    once some of the prompt was heard, the silence starts over."""
    from pipecat.frames.frames import BotStartedSpeakingFrame

    from api.services.pipecat.livekit_failure_exits import CallFailureState

    monkeypatch.setattr(sn, "LATE_TTS_ERROR_SECONDS", 0.2)
    played = []

    async def play(engine, state, name, *, room_name):
        played.append(name)
        return True

    monkeypatch.setattr(sn, "play_recorded_prompt", play)
    state = CallFailureState(playback_start_timeout=2.0, playback_gap_timeout=2.0)

    async def queue_frame(frame, *direction):
        pass

    engine = types.SimpleNamespace(task=types.SimpleNamespace(queue_frame=queue_frame))

    async def fail():
        if started:
            state.playback.note_started(BotStartedSpeakingFrame())
        await asyncio.sleep(error_after)
        state.mark_tts_unavailable("TTS error")

    await asyncio.gather(sn._announce_transfer(engine, state, ROOM), fail())

    assert played == (["transfer"] if recorded else [])


async def test_spoken_prompt_that_never_starts_goes_straight_to_the_refer(
    recordings, exits, logs, three_node_workflow_no_variable_extraction
):
    """No recording on top (the idle path would exceed 20 s); the failed REFER
    is still followed by the recorded end prompt."""
    tts = ScriptedTTS(marker=sn._ANNOUNCE_MESSAGE[:5], mode="hang")
    call = exits.call = await _live_call(
        three_node_workflow_no_variable_extraction, tts=tts
    )

    async def script(call):
        await call.llm.push_error("LLM down")
        await until(lambda: exits.log and exits.log[-1][0] == "bye", timeout=10)

    await _after_greeting(call, script)

    assert [kind for kind, _ in exits.log] == ["refer", "bye"]
    assert call.failure_exits.state.tts_unavailable
    assert _prompt_logs(logs) == [f"recorded prompt end: played room={ROOM}"]
    assert _pcm("end") in exits.heard["bye"]


async def test_realtime_call_keeps_its_exit_without_recordings(
    recordings, exits, logs, three_node_workflow_no_variable_extraction
):
    call = exits.call = await build_idle_call(
        three_node_workflow_no_variable_extraction,
        scripted_llm(GREETING),
        tts=ScriptedTTS(marker=sn._ANNOUNCE_MESSAGE[:5], mode="hang"),
        idle_timeout=60,
        is_realtime=True,
        transport=PlayoutTransport(),
    )
    state = call.failure_exits.watchdog.state
    state.playback_start_timeout = START_TIMEOUT

    async def script(call):
        await call.llm.push_error("LLM down")
        await until(lambda: exits.log and exits.log[-1][0] == "bye", timeout=10)

    await _after_greeting(call, script)

    assert [kind for kind, _ in exits.log] == ["refer", "bye"]
    assert _prompt_logs(logs) == []


def test_every_way_to_the_transfer_prompt_fits_the_silence_budget():
    """The sums of design D6, from the code's constants."""
    silence = safetynet_prompt_silence()

    assert silence == pytest.approx(
        {
            "spoken_start_timeout": 19.85,
            "recorded": 18.35,
            "spoken_error_then_recorded": 19.85,
            "tts_stalled_then_recorded": 18.85,
        }
    )
    assert max(silence.values()) <= SILENCE_BUDGET

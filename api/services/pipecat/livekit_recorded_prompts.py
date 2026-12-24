"""The two recorded prompts on a live call whose TTS is down (livekit-silent-gaps D6).

``livekit_answer`` plays them into rooms without an agent; here the running
agent plays the same recordings ("transfer" ahead of the safetynet's REFER,
"end" after a failed one) straight into its output transport: no TTS, no LLM.

Whatever holds the floor is interrupted first, and the prompt goes out only
once the transport has *finished* with that interruption: it pushes the
interruption on before it clears its queues, so a barrier frame sent after it
has to come out as well. A caller who is muted (opening, tool call) keeps the
interruption from reaching the transport at all; the wait is then given up and
the prompt plays regardless.

A prompt an interruption clears is not "played": it is played once more. What
bounds it — start timeout, gap timeout — is its own and says nothing about TTS.
"""

import time
from dataclasses import dataclass

from loguru import logger

from api.services.pipecat import livekit_answer
from api.services.pipecat.audio_playback import play_audio
from api.services.pipecat.livekit_failure_exits import (
    CallFailureState,
    PlaybackOutcome,
    cut_current_turn,
)
from pipecat.frames.frames import InterruptionFrame, SystemFrame, TTSStoppedFrame

# Waiting for the interruption to clear the output transport.
INTERRUPTION_SETTLE_SECONDS = 0.5
# Nothing to synthesize, so the first audio is due at once.
RECORDED_START_TIMEOUT_SECONDS = 1.0

# What the recordings say (deploy/audio-platform/README.md), for the call log.
PROMPT_TEXTS = {
    "transfer": "為您轉接專員，請稍候。",
    "end": "目前無法為您服務，請稍後再撥，謝謝。",
}


@dataclass
class OutputBarrierFrame(SystemFrame):
    """Sent to the output transport itself. System frames are handled one at a
    time, so it comes out once an interruption ahead of it is done clearing."""


async def play_recorded_prompt(
    engine, state: CallFailureState, name: str, *, room_name: str
) -> bool:
    """Play the ``transfer`` or ``end`` recording out to the caller.

    True once the caller has heard all of it (the output buffer included).
    False: not available, did not start, stalled, or interrupted twice — the
    caller of this moves on. Never raises.
    """
    try:
        result = await _play(engine, state, name)
    except Exception as e:
        result = f"failed ({type(e).__name__})"
    logger.info(f"recorded prompt {name}: {result} room={room_name}")
    return result == PlaybackOutcome.PLAYED.value


async def _play(engine, state: CallFailureState, name: str) -> str:
    output = getattr(engine, "_transport_output", None)
    rate = output.sample_rate if output is not None else 0
    pcm = livekit_answer.recorded_prompt(name, rate) if rate else None
    if pcm is None:
        # Still nothing else may hold the floor on the way out.
        await cut_current_turn(engine)
        return f"unavailable ({livekit_answer.disabled_reason() or 'no output'})"
    # The transport drops a remainder shorter than its chunk.
    pcm += b"\x00" * (-len(pcm) % output.audio_chunk_size)
    tracker = state.playback
    cut = InterruptionFrame()
    tracker.expect(cut)
    await cut_current_turn(engine, cut)

    async def barrier(limit: float) -> None:
        frame = OutputBarrierFrame()
        tracker.expect(frame)
        await output.queue_frame(frame)
        await tracker.wait_output(frame, limit)

    settle_by = time.monotonic() + INTERRUPTION_SETTLE_SECONDS
    if await tracker.wait_output(cut, INTERRUPTION_SETTLE_SECONDS):
        await barrier(settle_by - time.monotonic())
    # Not cleared (the caller is muted): let the speech under way finish.
    await tracker.wait_quiet(state.playback_gap_timeout)
    if tracker.speaking:
        # Its end was never reported; without one, ours is not a new start.
        await output.queue_frame(TTSStoppedFrame())

    start_by = time.monotonic() + RECORDED_START_TIMEOUT_SECONDS
    for last_try in (False, True):
        started_mark, interrupt_mark = tracker.started, tracker.interrupted
        await play_audio(
            pcm,
            sample_rate=rate,
            queue_frame=output.queue_frame,
            transcript=PROMPT_TEXTS[name],
            persist_to_logs=True,
        )
        outcome = await tracker.wait_played(
            started_mark=started_mark,
            user_mark=None,
            start_timeout=start_by - time.monotonic(),
            gap_timeout=state.playback_gap_timeout,
            abort=lambda: False,
            interrupt_mark=interrupt_mark,
        )
        if outcome is PlaybackOutcome.PLAYED and not await tracker.wait_drained(
            state.output_drain, interrupt_mark=interrupt_mark
        ):
            outcome = PlaybackOutcome.INTERRUPTED
        started = tracker.started > started_mark
        if outcome is not PlaybackOutcome.INTERRUPTED or last_try:
            break
        # An interruption before any audio does not extend the silence; after
        # some, the caller's wait starts over.
        if started:
            start_by = time.monotonic() + RECORDED_START_TIMEOUT_SECONDS
        await barrier(start_by - time.monotonic())
    if outcome is PlaybackOutcome.TIMED_OUT:
        return "stalled" if started else "start_timeout"
    return outcome.value

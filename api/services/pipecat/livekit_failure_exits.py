"""Per-call state for the voice-service failure exits (la-only-go-live D9).

Every non-fatal ErrorFrame on a LIVEKIT call gets a defined exit instead of the
immediate cancel ``on_pipeline_error`` used to apply to all of them:

- **STT**: ``STT_ERROR_THRESHOLD`` failures inside ``STT_ERROR_WINDOW_SECONDS``
  → transfer. The window covers the slowest failure shape, a Gemini session
  setup that hangs until its 5 s timeout and retries a second later; errors
  closer together than ``STT_ERROR_MERGE_SECONDS`` are one failure (Cloud STT
  reports a mid-stream failure twice). A transcription, or an error after a
  connection that stayed up ``STT_STABLE_CONNECTION_SECONDS``, starts the
  count over — so a single blip (a Gemini Live session ending without
  ``go_away``) never transfers, but a key that fails right after each
  successful setup still does.
- **TTS**: the call is marked TTS-unavailable and transferred behind the
  recorded transfer prompt; a failed REFER then ends the call behind the
  recorded end prompt (livekit_recorded_prompts, livekit-silent-gaps D6).
- **LLM** and **unclassified** sources: transferred at once, no retry — the
  shared key means a 429 is a project-wide quota state, not a blip.

The transfer itself is :func:`livekit_safetynet.midcall_safetynet`; this
module holds what it needs to read and drive: whether TTS is still usable,
playback progress as the output transport reports it, and the switches that
stop the LLM and STT.
"""

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import NamedTuple, Optional

from loguru import logger

from api.services.pipecat.livekit_owed_reply import OwedReply
from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    CancelFrame,
    ControlFrame,
    ErrorFrame,
    Frame,
    InterruptionFrame,
    LLMContextFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import LLMService
from pipecat.services.stt_service import STTService
from pipecat.services.tts_service import TTSService

STT_ERROR_THRESHOLD = 3
# Gemini STT: 5 s setup timeout + 1 s retry interval → a hung setup fails
# every ~6 s; three of those span 12 s.
STT_ERROR_WINDOW_SECONDS = 15.0
STT_ERROR_MERGE_SECONDS = 0.5
STT_STABLE_CONNECTION_SECONDS = 5.0

# Playback is judged at the output transport (BotStarted/BotSpeaking/
# BotStoppedSpeaking), never at the TTS output: a one-shot TTS hands over the
# whole utterance at once and then goes quiet while the transport is still
# playing it. The transport emits BotSpeakingFrame every 0.2 s while audio
# goes out, so a 2 s gap is ten missed heartbeats.
PLAYBACK_START_TIMEOUT_SECONDS = 3.0
PLAYBACK_GAP_TIMEOUT_SECONDS = 2.0

# livekit-silent-gaps D7: "bot stopped" says the last audio went into the
# LiveKit source, whose queue the caller is still hearing (measured: up to
# 1.115 s, evidence/1.3.md). A REFER or room delete waits this long after it.
OUTPUT_DRAIN_SECONDS = 1.2

# ccp idle-hangup-farewell: what a silent caller hears before the idle hangup.
# Fixed text, never the LLM — see livekit_idle_farewell.
IDLE_FAREWELL_TEXT = (
    "因為沒有聽到您的聲音，這通電話先為您結束，如有需要歡迎再來電，謝謝。"
)


class ErrorSource(str, Enum):
    STT = "stt"
    TTS = "tts"
    LLM = "llm"
    UNCLASSIFIED = "unclassified"


def classify_error_source(frame: ErrorFrame) -> ErrorSource:
    """Which voice service pushed ``frame`` (``push_error`` stamps ``processor``)."""
    processor = frame.processor
    if isinstance(processor, STTService):
        return ErrorSource.STT
    if isinstance(processor, TTSService):
        return ErrorSource.TTS
    if isinstance(processor, LLMService):
        return ErrorSource.LLM
    return ErrorSource.UNCLASSIFIED


class SttErrorWindow:
    """Counts STT failures in a sliding window; True once the threshold is met."""

    def __init__(
        self,
        *,
        threshold: int = STT_ERROR_THRESHOLD,
        window_seconds: float = STT_ERROR_WINDOW_SECONDS,
        merge_seconds: float = STT_ERROR_MERGE_SECONDS,
        stable_seconds: float = STT_STABLE_CONNECTION_SECONDS,
    ):
        self._threshold = threshold
        self._window = window_seconds
        self._merge = merge_seconds
        self._stable = stable_seconds
        self._times: deque[float] = deque()
        self._connected_at: Optional[float] = None

    def record(self, now: float) -> bool:
        if self._connected_at is not None:
            if now - self._connected_at >= self._stable:
                self._times.clear()
            self._connected_at = None
        if self._times and now - self._times[-1] < self._merge:
            return False
        self._times.append(now)
        while self._times and now - self._times[0] > self._window:
            self._times.popleft()
        return len(self._times) >= self._threshold

    def connected(self, now: float) -> None:
        self._connected_at = now

    def reset(self) -> None:
        self._times.clear()
        self._connected_at = None


class PlaybackOutcome(str, Enum):
    PLAYED = "played"
    TIMED_OUT = "timed_out"
    # The caller spoke before it started, or (when watched for) an
    # interruption reached the output transport and cleared it.
    INTERRUPTED = "interrupted"
    ABORTED = "aborted"  # TTS reported an error meanwhile


class PromptResult(NamedTuple):
    """How a spoken prompt went.

    ``outcome`` is None when it was never queued; ``waited`` is the time from
    queueing it to the outcome.
    """

    outcome: Optional[PlaybackOutcome]
    started: bool = False
    waited: float = 0.0


@dataclass
class SpeechMarkFrame(ControlFrame):
    """Comes out of the output transport once everything queued ahead of it
    has been spoken: it keeps its place behind the LLM's text, in the TTS and
    in the transport's audio queue."""


async def cut_current_turn(engine, frame: Optional[InterruptionFrame] = None) -> None:
    """Interrupt whatever holds the floor, ahead of the next frame queued.

    Straight into the pipeline, so that a frame queued after this call enters
    behind the interruption. ``livekit_safetynet._interrupt_stalled_turn``
    sends it by way of the worker's upstream queue instead, and it then lands
    after a ``TTSSpeakFrame`` queued right behind it — cutting the prompt
    itself (measured in test_idle_hangup_farewell's harness). Best effort:
    never raises.
    """
    try:
        await engine.task._pipeline.queue_frame(frame or InterruptionFrame())
    except Exception as e:
        logger.warning(f"pipeline interruption skipped: {e}")


class PlaybackTracker:
    """Output-transport playback progress, for bounded failure-path prompts.

    Frames are observed once per processor hop and delivered through the
    observer queue, so a frame counts once per id (the transport's upstream
    and downstream copies are two ids — both counters move in step) and
    progress is read as counts, not clock comparisons.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._seen: deque = deque(maxlen=64)
        self.speaking = False
        self.started = 0
        self.stopped = 0
        # stopped count at each start, so a short prompt whose start and end
        # both land before the waiter looks is still seen to have finished
        self._stopped_at_start: list[int] = []
        self.user_spoke = 0
        # interruptions the output transport has handled or is handling
        self.interrupted = 0
        # an interruption took back what the caller had not heard yet
        self._cleared = False
        self._last_audio = clock()
        self._last_stopped: Optional[float] = None
        # frames someone waits to see leave the output transport: id -> seen
        self._expected: dict[int, bool] = {}
        self._changed = asyncio.Event()

    def _first_sight(self, frame: Frame) -> bool:
        if frame.id in self._seen:
            return False
        self._seen.append(frame.id)
        return True

    def _audio(self) -> None:
        self.speaking = True
        self._last_audio = self._clock()
        self._changed.set()

    def note_started(self, frame: Frame) -> None:
        if self._first_sight(frame):
            self._stopped_at_start.append(self.stopped)
            self.started += 1
            self._cleared = False
            self._audio()

    def note_audio(self, frame: Frame) -> None:
        if self._first_sight(frame):
            self._audio()

    def note_stopped(self, frame: Frame) -> None:
        if self._first_sight(frame):
            self.stopped += 1
            self.speaking = False
            self._last_stopped = self._clock()
            self._changed.set()

    def note_user_speech(self, frame: Frame) -> None:
        if self._first_sight(frame):
            self.user_spoke += 1
            self._changed.set()

    def note_output(self, frame: Frame) -> None:
        """A frame left the output transport.

        The transport pushes an interruption on before it clears its own
        queue, so ``interrupted`` counts ahead of the bot-stopped it causes.
        """
        if isinstance(frame, InterruptionFrame) and self._first_sight(frame):
            self.interrupted += 1
            self._cleared = True
            self._changed.set()
        if frame.id in self._expected:
            self._expected[frame.id] = True
            self._changed.set()

    def expect(self, frame: Frame) -> None:
        """Watch for ``frame`` leaving the output transport; call before
        queueing it, then :meth:`wait_output`."""
        self._expected[frame.id] = False

    async def wait_output(
        self, frame: Frame, timeout: float, *, while_speaking: bool = False
    ) -> bool:
        """Until an expected frame left the output transport, or ``timeout``.

        ``while_speaking``: the time counts from the last audio, so speech
        ahead of the frame is waited out however long it is.
        """
        began = self._clock()
        try:
            while not self._expected[frame.id]:
                since = max(began, self._last_audio) if while_speaking else began
                remaining = since + timeout - self._clock()
                if remaining <= 0:
                    return False
                await self._wait_change(remaining)
            return True
        finally:
            self._expected.pop(frame.id, None)

    async def wait_quiet(self, gap_timeout: float) -> None:
        """Until the bot has finished speaking, however long that takes, or
        its audio stopped arriving for ``gap_timeout``."""
        while self.speaking:
            remaining = self._last_audio + gap_timeout - self._clock()
            if remaining <= 0:
                return
            await self._wait_change(remaining)

    async def wait_drained(
        self, seconds: float, *, interrupt_mark: Optional[int] = None
    ) -> bool:
        """Until the caller has heard the last speech out: ``seconds`` after
        the bot stopped (at once if that is long ago, or an interruption left
        nothing to hear). False when that interruption is one past
        ``interrupt_mark``."""
        while True:
            if interrupt_mark is not None and self.interrupted > interrupt_mark:
                return False
            if self._last_stopped is None or self._cleared:
                return True
            remaining = self._last_stopped + seconds - self._clock()
            if remaining <= 0:
                return True
            await self._wait_change(remaining)

    def poke(self) -> None:
        """Wake waiters so they re-check their abort condition."""
        self._changed.set()

    async def _wait_change(self, remaining: float) -> None:
        self._changed.clear()
        try:
            await asyncio.wait_for(self._changed.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            pass

    async def wait_idle(self, timeout: float) -> None:
        """Until the bot is not speaking (an interruption just went out)."""
        deadline = self._clock() + timeout
        while self.speaking:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            await self._wait_change(remaining)

    async def wait_played(
        self,
        *,
        started_mark: int,
        user_mark: Optional[int],
        start_timeout: float,
        gap_timeout: float,
        abort: Callable[[], bool],
        interrupt_mark: Optional[int] = None,
    ) -> PlaybackOutcome:
        """How a prompt queued when the counters stood at the marks played out.

        Played once a bot speech that started after the mark has stopped.
        Timed out when nothing starts within ``start_timeout``, or audio stops
        arriving for ``gap_timeout`` without the transport reporting the end;
        healthy long prompts keep producing heartbeats and are never cut by
        their length. ``user_mark`` None: the caller speaking does not call it
        off. ``interrupt_mark``: an interruption past it that reached the
        transport ends the wait as interrupted, at any point.
        """
        queued_at = self._clock()
        stopped_at_start: Optional[int] = None
        while True:
            if abort():
                return PlaybackOutcome.ABORTED
            if interrupt_mark is not None and self.interrupted > interrupt_mark:
                return PlaybackOutcome.INTERRUPTED
            if stopped_at_start is None:
                if self.started > started_mark:
                    stopped_at_start = self._stopped_at_start[started_mark]
                    continue
                if user_mark is not None and self.user_spoke > user_mark:
                    return PlaybackOutcome.INTERRUPTED
                limit = queued_at + start_timeout
            else:
                if self.stopped > stopped_at_start:
                    return PlaybackOutcome.PLAYED
                limit = self._last_audio + gap_timeout
            remaining = limit - self._clock()
            if remaining <= 0:
                return PlaybackOutcome.TIMED_OUT
            await self._wait_change(remaining)


class CallFailureState:
    """What the failure exits know about one call."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        playback_start_timeout: float = PLAYBACK_START_TIMEOUT_SECONDS,
        playback_gap_timeout: float = PLAYBACK_GAP_TIMEOUT_SECONDS,
        output_drain: float = OUTPUT_DRAIN_SECONDS,
        realtime: bool = False,
    ):
        self.stt_errors = SttErrorWindow()
        self.playback = PlaybackTracker(clock)
        # The reply the caller is waiting for (livekit-silent-gaps D2).
        self.reply = OwedReply()
        # Set where a wordless turn's lost reply is made up for: not when the
        # STT decides on turns itself (livekit_owed_reply).
        self.answers_again = False
        self.playback_start_timeout = playback_start_timeout
        self.playback_gap_timeout = playback_gap_timeout
        self.output_drain = output_drain
        # No TTS in the pipeline; its exits stay as they were before the
        # recorded prompts (livekit-silent-gaps scope).
        self.realtime = realtime
        self.tts_unavailable = False
        self.llm_gate_closed = False
        # The idle hangup is saying goodbye or ending the call
        # (livekit_idle_farewell): the watchdog drops its triggers meanwhile.
        self.idle_end_in_progress = False
        # The closed-hours play-then-hang-up owns the exit while its text
        # plays (closed_greeting, r3b-closed-greeting E5). Its own flag: the
        # idle hangup reads idle_end_in_progress as "my goodbye is running".
        self.closed_end_in_progress = False
        self._stt: Optional[STTService] = None

    def attach_stt(self, stt: Optional[STTService]) -> None:
        self._stt = stt

    def mark_tts_unavailable(self, why: str) -> None:
        if not self.tts_unavailable:
            logger.warning(f"TTS marked unavailable for this call: {why}")
        self.tts_unavailable = True
        self.playback.poke()

    async def play_bounded(self, engine, text: str) -> bool:
        """Whether :meth:`speak_prompt` played the prompt out."""
        result = await self.speak_prompt(engine, text)
        return result.outcome is PlaybackOutcome.PLAYED

    async def speak_prompt(self, engine, text: str) -> PromptResult:
        """Speak a fixed prompt, bounded by the playback timeout (D9).

        Skipped when TTS is already unavailable. Waits for the bot to fall
        silent first, so the tail of an interrupted utterance is not taken
        for this prompt. A timeout marks TTS unavailable unless the prompt
        never started and the caller spoke since it was asked for (their
        speech may have held it back); only speech after that wait calls the prompt off before it
        starts, so a healthy prompt still plays after the caller spoke while
        the bot finished (review round 2 R2). Either way the caller moves on.
        Fixed text through ``TTSSpeakFrame`` — never the LLM.
        """
        if self.tts_unavailable:
            return PromptResult(None)
        tracker = self.playback
        asked_mark = tracker.user_spoke
        await tracker.wait_idle(self.playback_gap_timeout)
        started_mark, user_mark = tracker.started, tracker.user_spoke
        queued_at = time.monotonic()
        try:
            await engine.task.queue_frame(TTSSpeakFrame(text, persist_to_logs=True))
        except Exception as e:
            self.mark_tts_unavailable(f"prompt not queued: {e}")
            return PromptResult(None)
        outcome = await tracker.wait_played(
            started_mark=started_mark,
            user_mark=user_mark,
            start_timeout=self.playback_start_timeout,
            gap_timeout=self.playback_gap_timeout,
            abort=lambda: self.tts_unavailable,
        )
        if outcome is PlaybackOutcome.TIMED_OUT:
            if tracker.user_spoke > asked_mark and tracker.started == started_mark:
                logger.info("prompt did not start; the caller spoke over it")
            else:
                self.mark_tts_unavailable("prompt playback timed out")
        return PromptResult(
            outcome,
            started=tracker.started > started_mark,
            waited=time.monotonic() - queued_at,
        )

    async def _spoken_out(self, engine) -> bool:
        """Whatever the bot is still saying (or about to) has gone out; False
        when it is stuck, i.e. no audio for the playback start timeout."""
        mark = SpeechMarkFrame()
        self.playback.expect(mark)
        await engine.task.queue_frame(mark)
        return await self.playback.wait_output(
            mark, self.playback_start_timeout, while_speaking=True
        )

    async def finish_speaking(self, engine) -> None:
        """Wait until the caller has heard out what the bot is saying: a REFER
        without an announcement of its own (the after-hours alternate queue)
        would cover it with the dial tone. Never raises."""
        try:
            if not await self._spoken_out(engine):
                logger.warning("speech ahead of the REFER is stuck; REFER now")
        except Exception as e:
            logger.warning(f"wait before REFER skipped: {type(e).__name__}: {e}")
        await self.playback.wait_drained(self.output_drain)

    async def announce_before_refer(
        self,
        engine,
        queue_prompt: Callable[[], Awaitable[bool]],
        *,
        synthesized: bool,
    ) -> None:
        """The voice tool's transfer announcement, played out before the REFER
        (livekit-silent-gaps D5).

        ``queue_prompt`` queues the configured text or recording and returns
        whether there was one. Whatever the bot is still saying is waited out
        first, so it is not taken for the announcement (nor covered by the
        REFER's dial tone when there is no announcement); if that is stuck, a
        synthesized announcement behind it is given up too. ``synthesized``: it
        needs the TTS, so a TTS error before it starts gives it up at once; a
        recording goes straight to the output and is played in either case. Bounded by the
        playback timeouts only: the caller speaking does not call it off —
        the tool call mutes them, but their VAD frames still reach the
        tracker. Unlike :meth:`speak_prompt` a timeout does not condemn TTS:
        if the REFER fails, the AI goes on talking. Never raises.
        """
        tracker = self.playback
        try:
            spoken_out = await self._spoken_out(engine)
            started_mark = tracker.started

            def tts_failed() -> bool:
                return (
                    synthesized
                    and self.tts_unavailable
                    and tracker.started == started_mark
                )

            if (synthesized and not spoken_out) or tts_failed():
                why = "TTS error" if spoken_out else "speech ahead of it is stuck"
                logger.warning(f"transfer announcement given up ({why}); REFER now")
            # A recording is fetched first; that must not hold the REFER.
            elif await asyncio.wait_for(queue_prompt(), self.playback_start_timeout):
                outcome = await tracker.wait_played(
                    started_mark=started_mark,
                    user_mark=None,
                    start_timeout=self.playback_start_timeout,
                    gap_timeout=self.playback_gap_timeout,
                    abort=tts_failed,
                )
                if outcome is not PlaybackOutcome.PLAYED:
                    logger.warning(f"transfer announcement {outcome.value}; REFER now")
        except Exception as e:
            logger.warning(f"transfer announcement skipped: {type(e).__name__}: {e}")
        await tracker.wait_drained(self.output_drain)

    async def stop_stt(self) -> None:
        """From the REFER on, STT must not reconnect (one failed request each).

        Cancelling the STT service tears its connection down and, for both
        Google STT flavours, ends the reconnect loop; the pipeline's own
        CancelFrame/EndFrame later finds it already disconnected.
        """
        stt, self._stt = self._stt, None
        if stt is None:
            return
        try:
            await stt.cancel(CancelFrame(reason="safetynet_refer"))
        except Exception as e:
            logger.warning(f"STT stop before REFER failed: {e}")


class SafetynetLLMGate(FrameProcessor):
    """Keeps the LLM from running while the call is being transferred.

    Placed directly before and directly after the LLM. Closed, it drops LLM
    context frames in both directions, and the upstream BotStoppedSpeakingFrame
    an LLM uses to release function calls it deferred until the bot finished
    speaking.
    """

    def __init__(self, state: CallFailureState, **kwargs):
        super().__init__(**kwargs)
        self._state = state

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if self._state.llm_gate_closed and (
            isinstance(frame, LLMContextFrame)
            or (
                isinstance(frame, BotStoppedSpeakingFrame)
                and direction is FrameDirection.UPSTREAM
            )
        ):
            return
        await self.push_frame(frame, direction)

"""The assistant's closed-hours opening on LIVEKIT calls (r3b-closed-greeting).

Before the opening plays, a LIVEKIT call asks whether it is open right now —
主控台公休 > 主控台例外日 > the transfer tool's weekly schedule, the same
verdict the transfer gate reaches (``livekit_transfer_flow.scheduled_open``) —
and, when closed, opens with the start node's closed-hours settings instead:

- ``closed_greeting`` (optional, ≤200 code points, spoken verbatim — no
  ``{{variable}}`` rendering) replaces the opening; unset, the fixed
  :data:`DEFAULT_CLOSED_GREETING` plays first and the usual opening follows
  once it has played.
- ``closed_action``: ``answer`` (go on with the workflow) or ``hangup`` (end the
  call once the text itself has played — :func:`play_closed_and_hang_up`).

Design E3–E5. The check reuses the transfer config resolved once at call setup
(no second lookup, no second event) and shares the console lookup's cache and
single flight with the transfer gate. Waiting for it is bounded
(:func:`opening_wait_budget`); stopping the wait never cancels the lookup.

C4: every failure here degrades to the open-hours opening or to "answer as
usual" — nothing in this module ends a call without the closed text having
played. C6: the settings are read as untrusted (:func:`opening_settings`), and
no event, log line or exception carries the closed text.

Waiting for the recording notice to play (:func:`wait_notice_played`) is
shared with the open-hours AI first turn (:func:`notice_waiter`,
opening-greeting-intro D2): an LLM first turn goes straight to the LLM and
would otherwise overtake the notice still on its way down the pipeline.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Optional

from loguru import logger

from api.services.observability import call_events
from api.services.pipecat.livekit_failure_exits import PlaybackOutcome
from api.services.workflow.dto import CLOSED_ACTIONS, CLOSED_GREETING_MAX_CHARS
from api.utils.background import spawn

if TYPE_CHECKING:
    from api.services.workflow.pipecat_engine import FirstTurn

DEFAULT_CLOSED_GREETING = "目前為非營業時間。"

ACTION_ANSWER, ACTION_HANGUP = CLOSED_ACTIONS

# Opening wait = the lookup's own timeout + this margin, never above the cap.
OPENING_WAIT_MARGIN_SECONDS = 0.5
OPENING_WAIT_CAP_SECONDS = 2.5

# Play-then-hang-up: from the closed text being queued until it must have
# played (healthy long text keeps producing heartbeats well within this).
CLOSED_PLAYBACK_LIMIT_SECONDS = 60.0
# From the decision to end until the call must be over (same bound as the
# idle hangup's end; see livekit_idle_farewell.end_call_bounded).
CLOSED_END_DEADLINE_SECONDS = 5.0

APPLIED_EVENT = "greeting.closed_applied"
UNPLAYED_EVENT = "greeting.closed_unplayed"
SYNTH_FAILED_EVENT = "greeting.closed_synth_failed"

# A caller-speech mark that is never passed: speech while the closed text
# plays is muted and must not count as an interruption.
_NEVER = float("inf")


@dataclass(frozen=True)
class OpeningSettings:
    """The start node's closed-hours settings, as the runtime may use them."""

    text: Optional[str]  # None: not set (the default sentence plays)
    action: str  # ACTION_ANSWER | ACTION_HANGUP


def opening_settings(start_node) -> OpeningSettings:
    """Read the closed-hours settings as untrusted (spec〈打烊設定值的執行期防護〉).

    A text that is not a string, blank, or longer than
    :data:`CLOSED_GREETING_MAX_CHARS` code points counts as not set; an
    unknown or missing action is ``answer``; without a text the action is
    always ``answer`` (nothing to play before hanging up). Never raises and
    never renders the text.
    """
    data = getattr(start_node, "data", None)
    raw_text = getattr(data, "closed_greeting", None)
    raw_action = getattr(data, "closed_action", None)
    text = None
    if (
        isinstance(raw_text, str)
        and raw_text.strip()
        and len(raw_text) <= CLOSED_GREETING_MAX_CHARS
    ):
        text = raw_text.strip()
    action = raw_action if raw_action in CLOSED_ACTIONS else ACTION_ANSWER
    if text is None:
        action = ACTION_ANSWER
    return OpeningSettings(text=text, action=action)


def opening_wait_budget(health: dict | None) -> float:
    """How long the opening waits for the verdict (design E3 第 5 點).

    The timeout of the health config this lookup actually uses, plus
    :data:`OPENING_WAIT_MARGIN_SECONDS`, capped at
    :data:`OPENING_WAIT_CAP_SECONDS`.
    """
    from api.services.pipecat.queue_health import (
        DEFAULT_TIMEOUT_SECONDS,
        MAX_TIMEOUT_SECONDS,
        _bounded_seconds,
    )

    timeout = _bounded_seconds(
        (health or {}).get("queueHealthTimeoutSeconds"),
        DEFAULT_TIMEOUT_SECONDS,
        MAX_TIMEOUT_SECONDS,
    )
    return min(timeout + OPENING_WAIT_MARGIN_SECONDS, OPENING_WAIT_CAP_SECONDS)


def _verdict_inputs(engine) -> tuple[dict | None, dict]:
    """``(schedule, health config)`` for the opening's verdict (E3 第 3 點).

    A transfer config from call setup gives both; without one (no transfer
    tool, or its lookup failed) there is no schedule and the health keys come
    from the deployment layer alone.
    """
    from api.services.pipecat.transfer_call_config import deployment_health_config

    config, _lookup_failed = engine.setup_transfer_config()
    if config:
        return config.get("schedule"), config
    return None, deployment_health_config()


async def decide_closed(
    engine,
    schedule: dict | None,
    health: dict,
    now: Optional[datetime] = None,
) -> bool:
    """True when the call is out of hours right now (spec〈開場時的營業判斷〉).

    Console lookup failures mean "no opinion" (``console_override`` returns
    None and reports the failure itself), so the schedule decides; no
    schedule is open.
    """
    from api.services.pipecat.hours_override import console_override
    from api.services.pipecat.livekit_transfer_flow import scheduled_open

    override = await console_override(health, room_name=engine._room_name or "")
    return not scheduled_open(schedule, now or datetime.now(UTC), override)


class OpeningCheck:
    """The opening's business-hours verdict, started at connect (E3 第 5 點).

    Construct it as soon as the caller is connected; :meth:`closed` waits at
    most :attr:`budget` for the answer. Stopping the wait does not cancel the
    lookup: it runs to its end in the background, so the console answer is
    still cached and any transfer verdict sharing the lookup still gets it.
    """

    def __init__(self, engine, *, now: Optional[datetime] = None):
        self._room_name = getattr(engine, "_room_name", None) or ""
        try:
            schedule, health = _verdict_inputs(engine)
        except Exception as e:  # noqa: BLE001 - never raises (C4)
            logger.warning(
                f"closed-hours check not started: {type(e).__name__}; "
                "opening as in hours"
            )
            self.budget = 0.0
            self._task = None
            return
        self.budget = opening_wait_budget(health)
        self._task = spawn(self._decide(engine, schedule, health, now))

    async def _decide(self, engine, schedule, health, now) -> Optional[bool]:
        try:
            return await decide_closed(engine, schedule, health, now)
        except Exception as e:  # noqa: BLE001 - never raises (C4)
            logger.warning(
                f"closed-hours check failed: {type(e).__name__}; opening as in hours"
            )
            return None

    async def closed(self) -> bool:
        """The verdict, or False (open) when it is late or failed."""
        if self._task is None:
            return False
        done, _ = await asyncio.wait({self._task}, timeout=self.budget)
        if not done:
            logger.warning(
                f"closed-hours check still running after {self.budget:.1f}s "
                f"for {self._room_name}; opening as in hours"
            )
            return False
        if self._task.cancelled():
            return False
        return self._task.result() is True


@dataclass(frozen=True)
class NoticeMark:
    """Whether the recording notice was queued, the bot-speech count before
    it was (``PlaybackTracker.started``), and whether it opens with a
    greeting word (then the opening after it drops its own)."""

    queued: bool = False
    started_mark: Optional[int] = None
    greets: bool = False


def emit_event(event: str, engine, reason: str, **fields) -> None:
    """One ``greeting.closed_*`` event; never the text, never the caller."""
    try:
        call_events.emit(
            event,
            room_name=getattr(engine, "_room_name", None) or "",
            reason=reason,
            workflow_run_id=getattr(engine, "_workflow_run_id", None),
            **fields,
        )
    except Exception as e:  # noqa: BLE001 - observability never breaks C4
        logger.warning(f"{event} emit failed: {type(e).__name__}")


def _transfer_in_progress(engine) -> bool:
    return getattr(engine, "_livekit_transfer_in_progress", False) is True


def _transfer_attempts(engine) -> int:
    return getattr(engine, "_transfer_attempts", 0)


def _yield_check(engine) -> Callable[[], bool]:
    """True once a transfer started after this call, or the call is ending."""
    attempts = _transfer_attempts(engine)

    def yielded() -> bool:
        return (
            _transfer_attempts(engine) != attempts
            or _transfer_in_progress(engine)
            or engine.is_call_disposed()
        )

    return yielded


class _Played:
    """How one ``speak_and_wait`` went."""

    PLAYED = "played"
    YIELDED = "yielded"  # a transfer started, or the call is ending
    NOTICE_UNCONFIRMED = "notice_unconfirmed"
    TTS_UNAVAILABLE = "tts_unavailable"
    START_TIMEOUT = "start_timeout"
    PLAYBACK_STALLED = "playback_stalled"


async def wait_notice_played(
    state, notice: NoticeMark, *, yielded: Callable[[], bool]
) -> str:
    """Wait until the queued recording notice itself has played.

    :attr:`_Played.PLAYED` when it played, or when no notice was queued
    (nothing to wait for); :attr:`_Played.YIELDED` when a transfer started or
    the call is ending (``yielded`` is checked on every wake-up);
    :attr:`_Played.TTS_UNAVAILABLE` when TTS went down meanwhile (the
    safetynet already owns the call); :attr:`_Played.NOTICE_UNCONFIRMED` when
    it did not start or stalled within the safetynet's playback bounds.
    """
    if not notice.queued or notice.started_mark is None:
        return _Played.PLAYED

    def abort() -> bool:
        return state.tts_unavailable or yielded()

    outcome = await state.playback.wait_played(
        started_mark=notice.started_mark,
        user_mark=_NEVER,
        start_timeout=state.playback_start_timeout,
        gap_timeout=state.playback_gap_timeout,
        abort=abort,
    )
    if yielded():
        return _Played.YIELDED
    if outcome is PlaybackOutcome.ABORTED and state.tts_unavailable:
        return _Played.TTS_UNAVAILABLE
    if outcome is not PlaybackOutcome.PLAYED:
        return _Played.NOTICE_UNCONFIRMED
    return _Played.PLAYED


async def speak_and_wait(
    engine,
    state,
    text: str,
    notice: NoticeMark,
    *,
    yielded: Callable[[], bool],
    limit_seconds: Optional[float] = None,
) -> str:
    """Speak ``text`` and wait until that sentence itself has played (E5 R2).

    With the recording notice queued first, the notice is waited for before
    the text is queued (:func:`wait_notice_played`), so the two are two
    separate bot utterances and the notice finishing is never taken for the
    text. A notice that is not confirmed played returns
    :attr:`_Played.NOTICE_UNCONFIRMED` before anything is queued; TTS going
    down during the notice returns :attr:`_Played.TTS_UNAVAILABLE` (the text
    would not play either). No interruption is sent (there is no turn to cut
    at the opening). ``yielded`` is checked on every wake-up: a transfer
    started or the call ending stops the wait. ``limit_seconds`` bounds the
    wait from the text being queued (timeouts count as a stall).
    """
    tracker = state.playback

    def abort() -> bool:
        return state.tts_unavailable or yielded()

    ahead = await wait_notice_played(state, notice, yielded=yielded)
    if ahead != _Played.PLAYED:
        return ahead

    from pipecat.frames.frames import TTSSpeakFrame

    started_mark = tracker.started
    await engine.task.queue_frame(TTSSpeakFrame(text, append_to_context=True))
    wait = tracker.wait_played(
        started_mark=started_mark,
        user_mark=_NEVER,
        start_timeout=state.playback_start_timeout,
        gap_timeout=state.playback_gap_timeout,
        abort=abort,
    )
    try:
        outcome = await asyncio.wait_for(wait, timeout=limit_seconds)
    except asyncio.TimeoutError:
        return _Played.YIELDED if yielded() else _Played.PLAYBACK_STALLED
    if yielded():
        return _Played.YIELDED
    if outcome is PlaybackOutcome.PLAYED:
        return _Played.PLAYED
    if outcome is PlaybackOutcome.ABORTED:
        return _Played.TTS_UNAVAILABLE
    started = tracker.started > started_mark
    return _Played.PLAYBACK_STALLED if started else _Played.START_TIMEOUT


def _can_confirm_playback(exits) -> bool:
    """Streaming LIVEKIT call whose watchdog feeds the playback tracker."""
    return (
        exits is not None
        and getattr(exits, "state", None) is not None
        and getattr(exits, "watchdog", None) is not None
    )


def notice_waiter(
    engine, exits, notice: NoticeMark
) -> Optional[Callable[[], Awaitable["FirstTurn"]]]:
    """What an open-hours AI first turn waits on (opening-greeting-intro D2).

    The returned callable waits for the recording notice to play and says how
    the first turn is queued: straight to the LLM once it played; from the
    pipeline head, behind the notice, when playback is not confirmed within
    the safetynet's bounds (C4: late rather than silent — and the notice may
    still be held upstream of the LLM, so it must not be overtaken); not at
    all when a transfer started or the call is ending (that path owns what
    comes next) or when TTS went down meanwhile (the safetynet already took
    the call — a first turn would race it for the exit).

    None — no wait — when no notice was queued (the opening is unchanged) or
    the call cannot confirm playback (no safetynet watchdog: a deployment
    defect, outside the ordering guarantee; logged).
    """
    if not notice.queued:
        return None
    if not _can_confirm_playback(exits) or notice.started_mark is None:
        logger.info(
            "recording notice queued but this call has no safetynet watchdog; "
            "the AI first turn is not held for it"
        )
        return None
    from api.services.workflow.pipecat_engine import FirstTurn

    yielded = _yield_check(engine)

    async def wait() -> FirstTurn:
        try:
            ahead = await wait_notice_played(exits.state, notice, yielded=yielded)
        except Exception as e:  # noqa: BLE001 - the opening must still come (C4)
            logger.warning(
                f"waiting for the recording notice failed: {type(e).__name__}"
            )
            return FirstTurn.BEHIND_QUEUED_SPEECH
        if ahead == _Played.PLAYED:
            return FirstTurn.NOW
        if ahead == _Played.NOTICE_UNCONFIRMED:
            logger.info(
                "recording notice not confirmed played; AI first turn queued behind it"
            )
            return FirstTurn.BEHIND_QUEUED_SPEECH
        logger.info(f"AI first turn not queued: {ahead} while the notice played")
        return FirstTurn.SKIP

    return wait


async def queue_closed_opening(
    engine,
    settings: OpeningSettings,
    *,
    exits=None,
    notice: NoticeMark = NoticeMark(),
) -> None:
    """Open a streaming LIVEKIT call out of hours (design E4).

    ``exits`` is the call's ``LiveKitFailureExits``; when it cannot confirm
    playback (no watchdog) the table's last row applies.
    """
    confirm = _can_confirm_playback(exits)
    action = settings.action if confirm else ACTION_ANSWER
    if settings.action == ACTION_HANGUP and not confirm:
        logger.info(
            "closed-hours hang-up needs playback confirmation; this call has "
            "no safetynet watchdog, answering as usual"
        )
    emit_event(
        APPLIED_EVENT,
        engine,
        "closed_hours",
        action=action,
        text="custom" if settings.text is not None else "default",
    )

    if settings.text is not None:
        # opening-no-barge-in: the closed text replaces the opening (or ends
        # the call); the opening lock does not cover it.
        engine.disarm_opening_lock("closed_text")
        if action == ACTION_HANGUP:
            await play_closed_and_hang_up(engine, exits, settings.text, notice)
            return
        await _queue_text(engine, settings.text)
        return

    await _default_then_opening(engine, exits if confirm else None, notice)


async def _queue_text(engine, text: str) -> None:
    from pipecat.frames.frames import TTSSpeakFrame

    # append_to_context: the LLM must know what was said, or it would greet
    # again on its first turn (same as a text greeting).
    await engine.task.queue_frame(TTSSpeakFrame(text, append_to_context=True))


async def _original_opening(
    engine, *, after_greeting: bool = False, opening_speech_ahead: Optional[int] = None
) -> None:
    await engine.queue_node_opening(
        node_id=engine.workflow.start_node_id,
        previous_node_id=None,
        generate_if_no_greeting=True,
        after_greeting=after_greeting,
        opening_speech_ahead=opening_speech_ahead,
    )


async def _default_then_opening(engine, exits, notice: NoticeMark) -> None:
    """The default sentence, played out, then the usual opening (E4 row 2).

    A recorded greeting goes straight to the transport and an LLM first turn
    straight to the LLM — neither waits behind a TTS sentence on its own, so
    the opening starts only once the sentence has played. The caller is
    muted meanwhile. Without playback confirmation the sentence is only
    played ahead of a text greeting (same TTS queue, so ordered).

    The opening lock (opening-no-barge-in D3) is told how many sentences
    precede the opening only when that count is sure: the sentence confirmed
    played on the first try. Otherwise a sentence without audio would never
    stop, so the lock goes before the opening is queued.
    """
    notice_ahead = 1 if notice.queued else 0
    if exits is None:
        greeting = engine.get_start_greeting()
        if greeting is not None and greeting[0] == "text":
            await _queue_text(engine, DEFAULT_CLOSED_GREETING)
            await _original_opening(
                engine,
                after_greeting=notice.greets,
                opening_speech_ahead=notice_ahead + 1,
            )
            return
        await _original_opening(
            engine, after_greeting=notice.greets, opening_speech_ahead=notice_ahead
        )
        return

    yielded = _yield_check(engine)

    first = None
    engine.set_mute_pipeline(True)
    try:
        played = first = await speak_and_wait(
            engine, exits.state, DEFAULT_CLOSED_GREETING, notice, yielded=yielded
        )
        if played == _Played.NOTICE_UNCONFIRMED:
            # The notice may still be playing; the marks can no longer tell
            # the two apart. Play the sentence and wait as best we can.
            played = await speak_and_wait(
                engine,
                exits.state,
                DEFAULT_CLOSED_GREETING,
                NoticeMark(),
                yielded=yielded,
            )
    except Exception as e:  # noqa: BLE001 - the opening must still come (C4)
        logger.warning(f"closed-hours default sentence failed: {type(e).__name__}")
        played = _Played.PLAYBACK_STALLED
    finally:
        if not engine.is_call_disposed():
            # A call already ending stays muted: nobody is left to answer.
            engine.set_mute_pipeline(False)
    if played == _Played.YIELDED:
        # Pressed 0 (or the call is ending): that path owns what comes next.
        return
    if played != _Played.PLAYED:
        logger.info(f"closed-hours default sentence {played}; opening follows")
    speech_ahead = None
    if first == _Played.PLAYED:
        speech_ahead = notice_ahead + 1
    else:
        engine.disarm_opening_lock("closed_unconfirmed")
    # The opening drops its leading greeting only when system speech ahead
    # of it already greeted (livekit-pipeline 〈開場不重複問候〉). The default
    # sentence 「目前為非營業時間。」 does not greet (pinned by a test), so
    # only a greeting notice counts.
    await _original_opening(
        engine, after_greeting=notice.greets, opening_speech_ahead=speech_ahead
    )


async def play_closed_and_hang_up(
    engine, exits, text: str, notice: NoticeMark = NoticeMark()
) -> None:
    """Speak the closed text, then end the call — only once it has played (E5).

    While it runs the closed opening owns the call's exit: the watchdog holds
    every trigger back (``CallFailureState.closed_end_in_progress``) and the
    caller is muted. It yields for good — unmuting and handing held-back
    triggers to the watchdog — when a transfer starts or the call is already
    ending. A text that did not play is reported and the call goes on: TTS
    errors, a start timeout and a stalled playback go to the safetynet (TTS
    counts as down); a flow error, or a notice that could not be confirmed,
    answers as usual. No path here ends the call without the text having
    played.
    """
    state = exits.state
    watchdog = exits.watchdog
    started = time.monotonic()
    yielded = _yield_check(engine)

    def give_back() -> None:
        state.closed_end_in_progress = False
        engine.set_mute_pipeline(False)
        watchdog.replay_dropped_trigger()

    def let_go_on_cancel() -> None:
        # The handler is being cancelled (the run is shutting down): no
        # trigger is handed back to a call that is over.
        state.closed_end_in_progress = False
        if not engine.is_call_disposed():
            engine.set_mute_pipeline(False)

    watchdog.begin_idle_end()
    state.closed_end_in_progress = True
    engine.set_mute_pipeline(True)
    try:
        played = await speak_and_wait(
            engine,
            state,
            text,
            notice,
            yielded=yielded,
            limit_seconds=CLOSED_PLAYBACK_LIMIT_SECONDS,
        )
    except Exception as e:  # noqa: BLE001 - never a silent end (C4)
        logger.warning(f"closed-hours hang-up flow failed: {type(e).__name__}")
        played = "flow_error"
    except BaseException:
        let_go_on_cancel()
        raise

    # From here to the end below nothing may await before the decision.
    if played == _Played.YIELDED or yielded():
        if engine.is_call_disposed():
            state.closed_end_in_progress = False
            return
        give_back()
        return

    if played != _Played.PLAYED:
        reason = (
            _Played.PLAYBACK_STALLED if played == _Played.NOTICE_UNCONFIRMED else played
        )
        emit_event(
            UNPLAYED_EVENT,
            engine,
            reason,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
        give_back()
        if played in (_Played.START_TIMEOUT, _Played.PLAYBACK_STALLED):
            # A text that did not start or stalled means TTS is down: the
            # caller would hear nothing from "answer as usual". Hand the call
            # to the safetynet the way a fixed prompt's timeout does
            # (CallFailureState.play_bounded, the idle farewell) — C4.
            watchdog.report_tts_unavailable(f"closed greeting {played}")
        elif played == _Played.NOTICE_UNCONFIRMED:
            # The text was never queued: say it, then answer as usual.
            await _queue_text(engine, text)
        return

    from api.services.observability.call_outcome import spawn_call_fact
    from api.services.pipecat.livekit_idle_farewell import end_call_bounded
    from pipecat.utils.enums import EndTaskReason

    # line-missed-call-push D3: played, now hanging up -- the digest's
    # "打烊來電". Background and never awaited: the hangup is not delayed.
    spawn_call_fact(
        room_name=watchdog.room_name,
        workflow_run_id=watchdog.workflow_run_id,
        fact="after_hours_hangup",
    )
    await end_call_bounded(
        engine,
        EndTaskReason.END_CALL_TOOL_REASON.value,
        room_name=watchdog.room_name,
        workflow_run_id=watchdog.workflow_run_id,
        stalled_reason="closed_end_stalled",
        deadline=CLOSED_END_DEADLINE_SECONDS,
    )

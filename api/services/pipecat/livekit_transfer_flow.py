"""Shared cold-transfer preamble (S-L3-PRESS0).

Single funnel for both cold-transfer triggers — the LLM voice tool and the
press-0 DTMF gate — so the business-hours gate, after-hours behavior, and the
double-REFER guard are defined once instead of per trigger.

Split into:

- :func:`plan_transfer` — a pure decision (open → REFER, else the configured
  after-hours action with unknown values falling back to the default). Fully
  unit-testable without an engine.
- :func:`execute_cold_transfer` — the engine-side executor that runs the plan:
  idempotency guard, the optional pre-REFER announcement, the SIP REFER, or the
  after-hours announcement/hangup. Every path returns a structured result and
  never raises (C4).

The idempotency guard lives here, at the shared entry both triggers pass
through, rather than inside ``cold_transfer_to_human`` (which stays a clean SIP
primitive): this is exactly where a near-simultaneous voice + press-0 race
would otherwise issue two REFERs.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from api.services.pipecat.business_hours import is_open

logger = logging.getLogger(__name__)

# Upper bound on a cold transfer's in-flight window (livekit-event-wiring
# 設計 B). The REFER call itself is bounded by the LiveKit client: it stays
# open through the destination's ring window (30 s) plus a 2 s margin
# (livekit-api ``dial_timeout``). This must outlast that, or a transfer that
# is still ringing gets cut by our own timeout (la-only-go-live D9).
TRANSFER_SETTLE_TIMEOUT_SECONDS = 40.0
TRANSFER_UNKNOWN_REASON = "transfer_unknown"
# Result reason only, never an event or outcome: the call was over by the time
# the bot had been heard out, so no REFER went out.
CALL_OVER_REASON = "call_over"

# The pipecat frame / enum and the SIP REFER primitive are imported lazily inside
# the executor so the pure decision logic (plan_transfer / valid_destination)
# stays importable — and unit-testable — without the pipecat + livekit runtime.

# Config-driven destination: tel:+E164 or sip:user@host. Never caller input (C6).
# ASCII character class, not ``\w``: ``\w`` is Unicode-aware in Python ``str``
# patterns, so it accepted homoglyph and full-width hosts (``sip:queue@pbx.examplе``
# with a Cyrillic ``е`` reads as the real host but resolves elsewhere). ``\Z`` not
# ``$``: ``$`` also matches before a single trailing newline, so
# ``"tel:+886223456789\n"`` passed and flowed unmodified into the REFER.
#
# **Exactly one ``@``** (review B-5). This is the *fourth* place a REFER
# destination gets shape-checked, and W2a only converged the other three onto
# ``deploy/bin/sip_uri.py``: the deployment-time gate, the write-path validator
# and the call-time re-read. Those three cover destinations that live in a
# workflow row. They do not cover the ones that arrive as **env**
# (``SAFETYNET_FALLBACK_QUEUE``, ``CAPACITY_OVERFLOW_TRANSFER_TO``), and for
# those this regex is the only runtime gate there is — ``validate_capacity_config``
# and ``validate_safetynet_config`` both shape-check through here. While the
# class contained ``@``, ``sip:a@b@evil.com`` passed all of them: the operator
# reads ``b``, the SIP stack dials ``evil.com``, and R-E's "multiple ``@`` is
# gone, so ``allowed_hosts`` can now be filled safely" was true of three places
# out of four.
#
# Tightening is safe in the direction the subset invariant runs
# (``deploy/bin/sip_uri.py`` SHALL accept a subset of what this accepts): the
# parser already refuses a second ``@``, and every accepted vector in
# ``deploy/bin/testdata/uri/vectors.json`` still matches. It is deliberately
# *not* narrowed to the parser's exact rule — ``sip:user:password@host`` and
# a trailing-dot host still match here and are refused by the parser, which is
# the invariant working as intended, and a dial path is the wrong layer to
# start rejecting values a write path already vetted.
_DESTINATION_RE = re.compile(
    r"^(tel:\+[1-9][0-9]{1,14}|sip:[A-Za-z0-9._:-]+@[A-Za-z0-9._:-]+)\Z"
)

DEFAULT_AFTER_HOURS_ACTION = "back_to_ai"
_SUPPORTED_AFTER_HOURS = {"back_to_ai", "announce_and_hangup", "alternate_queue"}
_DEFAULT_AFTER_HOURS_MESSAGE = "目前為非營運時間，將由 AI 繼續為您服務。"
_DEFAULT_UNAVAILABLE_MESSAGE = "轉接服務暫時不可用，將由 AI 繼續為您服務。"
_DEFAULT_UNAVAILABLE_HANGUP_MESSAGE = "轉接服務暫時不可用，請稍後再撥，感謝您的來電。"
DEFAULT_UNAVAILABLE_ANNOUNCE_LIMIT = 2


class TransferDecision(str, Enum):
    """Resolved branch for a transfer trigger."""

    REFER = "refer"
    AFTER_HOURS_BACK_TO_AI = "back_to_ai"
    AFTER_HOURS_HANGUP = "announce_and_hangup"
    AFTER_HOURS_ALTERNATE = "alternate_queue"
    # Queue service unhealthy (S-L5-QUEUE): distinct from after-hours — the
    # schedule says open, but REFERring would land the caller in a dead queue.
    UNAVAILABLE = "transfer_unavailable"


def valid_destination(destination: str | None) -> bool:
    """True if ``destination`` is a well-formed, config-shaped REFER target."""
    return bool(destination and _DESTINATION_RE.match(destination.strip()))


async def resolve_transfer_decision(
    schedule: dict | None,
    after_hours_action: str | None,
    now: datetime,
    queue_health_config: dict | None = None,
    *,
    room_name: str = "",
    consult_hours_override: bool = True,
) -> TransferDecision:
    """The composed transfer gate: 排程 ∧ 隊列健康, in one place.

    Shared by ``execute_cold_transfer`` and the capacity overflow chain
    (S-L9-SCALE F7) so the two verdicts can never drift. The schedule
    dimension is 主控台公休 > 主控台例外日 > 週表 (r3b-open-close-toggle): the
    console override is fetched first (from the queue the health source points
    at; any failure means "no opinion" and the weekly schedule decides), then
    folded into :func:`plan_transfer`. The closed branches never read queue
    health, so a closed-hours call must not pay the probe latency (review M1).

    ``consult_hours_override=False`` is the explicit bypass for callers that
    REFER regardless of hours (the safetynet): no console lookup, no event.
    ``room_name`` only labels the lookup-failure event.
    """
    from api.services.pipecat.hours_override import console_override
    from api.services.pipecat.queue_health import queue_is_healthy

    override = None
    if consult_hours_override:
        override = await console_override(queue_health_config, room_name=room_name)
    decision = plan_transfer(schedule, after_hours_action, now, override=override)
    if decision is TransferDecision.REFER and not await queue_is_healthy(
        queue_health_config
    ):
        decision = TransferDecision.UNAVAILABLE
    return decision


def scheduled_open(
    schedule: dict | None,
    now: datetime,
    override: Literal["open", "closed"] | None = None,
) -> bool:
    """The schedule dimension alone: 主控台公休／例外日 > 週表 (pure).

    Shared by the transfer gate (:func:`plan_transfer`) and the opening's
    business-hours check (``closed_greeting``, r3b-closed-greeting E2), so the
    two can never read the same inputs differently. ``override`` is the
    console's verdict; ``None`` leaves the weekly ``schedule`` to decide, and
    an absent schedule is open (:func:`business_hours.is_open`).
    """
    if override == "closed":
        return False
    if override == "open":
        return True
    return is_open(schedule, now)


def note_transfer_attempt(engine) -> None:
    """Count one transfer attempt on ``engine`` (monotonic, never reset).

    ``_livekit_transfer_in_progress`` is cleared in the flow's ``finally``,
    so it cannot say "a transfer happened while I was waiting"; the closed
    opening's play-then-hang-up compares this count before and after its
    prompt and yields for good when it moved (r3b-closed-greeting E5).
    """
    engine._transfer_attempts = getattr(engine, "_transfer_attempts", 0) + 1


def plan_transfer(
    schedule: dict | None,
    after_hours_action: str | None,
    now: datetime,
    queue_healthy: bool = True,
    override: Literal["open", "closed"] | None = None,
) -> TransferDecision:
    """Decide the transfer branch: 排程 ∧ 隊列健康 (S-L5-QUEUE).

    Out of hours -> the configured after-hours action (unchanged; unknown values
    fall back to the default, C4). In hours but queue unhealthy -> UNAVAILABLE
    (independent handling, not after-hours). Staffing is deliberately not an
    input — zero-agent calls REFER and hit the queue's immediate overflow.

    ``override`` is the console's verdict (``open``/``closed``) and replaces the
    weekly schedule when given; ``None`` (no override, lookup failed or not
    consulted) leaves the behavior exactly as before r3b-open-close-toggle.
    """
    if scheduled_open(schedule, now, override):
        return TransferDecision.REFER if queue_healthy else TransferDecision.UNAVAILABLE

    action = (
        after_hours_action
        if after_hours_action in _SUPPORTED_AFTER_HOURS
        else (DEFAULT_AFTER_HOURS_ACTION)
    )
    return {
        "back_to_ai": TransferDecision.AFTER_HOURS_BACK_TO_AI,
        "announce_and_hangup": TransferDecision.AFTER_HOURS_HANGUP,
        "alternate_queue": TransferDecision.AFTER_HOURS_ALTERNATE,
    }[action]


async def _do_refer(
    engine,
    room_name: str,
    destination: str,
    lk,
    transfer_reason: str = "unknown",
    play_dialtone: bool = False,
) -> dict:
    """Issue the SIP REFER; on success end the call, on failure stay structured (C4, §3.5).

    S-L4 handoff wraps the REFER here: ticket id into the REFER headers,
    skeleton write in the background before it, summary job enqueued after
    the outcome is known. An unconfigured or failing handoff changes nothing
    about the transfer itself (C4/D5).
    """
    from api.services.observability.call_events import emit
    from api.services.observability.call_outcome import record_call_outcome
    from api.services.pipecat.livekit_cold_transfer import cold_transfer_to_human
    from api.services.pipecat.transfer_context_handoff import (
        finalize_transfer_handoff,
        prepare_transfer_handoff,
    )
    from pipecat.utils.enums import EndTaskReason
    from pipecat.utils.run_context import get_current_run_id

    plan = await prepare_transfer_handoff(
        engine, room_name=room_name, transfer_reason=transfer_reason, lk=lk
    )

    result = await cold_transfer_to_human(
        room_name,
        destination,
        play_dialtone=play_dialtone,
        headers=plan.refer_headers if plan else None,
        lk=lk,
    )
    if plan is not None:
        await finalize_transfer_handoff(plan, result.get("status", "failed"))

    # S-L7-OBS: every cold transfer — voice tool, press-0, safetynet — funnels
    # through here, so this is the single emission point for transfer events
    # and the call-outcome tag.
    try:
        run_id = get_current_run_id()
        workflow_run_id = int(run_id) if run_id is not None else None
    except (TypeError, ValueError):
        workflow_run_id = None
    succeeded = result.get("status") == "success"
    emit(
        "transfer.ok" if succeeded else "transfer.failed",
        room_name=room_name,
        reason=transfer_reason if succeeded else result.get("reason", "unknown"),
        workflow_run_id=workflow_run_id,
        transfer_reason=transfer_reason,
    )
    await record_call_outcome(
        engine,
        workflow_run_id,
        outcome=(
            f"transferred:{transfer_reason}"
            if succeeded
            else f"transfer_failed:{transfer_reason}"
        ),
        transfer_reason=transfer_reason,
    )

    if succeeded:
        await engine.end_call_with_reason(
            EndTaskReason.TRANSFER_CALL.value, abort_immediately=False
        )
    # REFER failure: no auto-retry — caller hands the structured result back to
    # the LLM and announces a fallback.
    return result


async def _announce_unavailable(
    engine,
    message: str | None,
    limit: int | None,
    *,
    room_name: str,
    transfer_reason: str,
) -> dict:
    """Queue unhealthy: explicit message back to the AI, bounded per call.

    The per-call announcement counter lives on the engine (like the REFER
    idempotency flag); once past the limit the call ends explicitly so a
    persistent outage can't loop the caller AI ↔ gate forever (C4).
    """
    from api.services.observability.call_events import emit
    from api.services.observability.call_outcome import spawn_call_fact
    from pipecat.frames.frames import TTSSpeakFrame
    from pipecat.utils.enums import EndTaskReason
    from pipecat.utils.run_context import get_current_run_id

    try:
        cap = DEFAULT_UNAVAILABLE_ANNOUNCE_LIMIT if limit is None else int(limit)
    except (TypeError, ValueError):
        # free-form tool config: a junk limit must degrade, never raise (H1)
        cap = DEFAULT_UNAVAILABLE_ANNOUNCE_LIMIT
    count = getattr(engine, "_transfer_unavailable_announcements", 0) + 1
    engine._transfer_unavailable_announcements = count

    # a queue outage is an incident, not a schedule state — it must be
    # visible to ops, not only in loguru (review M3, S-L7-OBS)
    try:
        run_id = get_current_run_id()
        workflow_run_id = int(run_id) if run_id is not None else None
    except (TypeError, ValueError):
        workflow_run_id = None
    # line-missed-call-push D3: the persistent marker the missed-call digest
    # reads ("轉真人失敗"); background, so it never delays the prompt below.
    spawn_call_fact(
        room_name=room_name,
        workflow_run_id=workflow_run_id,
        fact="transfer_unavailable",
    )
    emit(
        "transfer.unavailable",
        room_name=room_name,
        reason="queue_unhealthy",
        workflow_run_id=workflow_run_id,
        transfer_reason=transfer_reason,
    )

    if count > cap:
        await engine.task.queue_frame(
            TTSSpeakFrame(_DEFAULT_UNAVAILABLE_HANGUP_MESSAGE, persist_to_logs=True)
        )
        await engine.end_call_with_reason(
            EndTaskReason.END_CALL_TOOL_REASON.value, abort_immediately=False
        )
        return {"status": "unavailable", "action": "announced_hangup"}

    await engine.task.queue_frame(
        TTSSpeakFrame(message or _DEFAULT_UNAVAILABLE_MESSAGE, persist_to_logs=True)
    )
    return {"status": "unavailable", "action": "back_to_ai"}


async def execute_cold_transfer(
    engine,
    *,
    room_name: str,
    destination: str,
    schedule: dict | None = None,
    after_hours_action: str | None = None,
    alternate_destination: str | None = None,
    after_hours_message: str | None = None,
    before_refer: Callable[[], Awaitable[None]] | None = None,
    now: datetime | None = None,
    lk=None,
    transfer_reason: str = "unknown",
    queue_health_config: dict | None = None,
    unavailable_message: str | None = None,
    unavailable_announce_limit: int | None = None,
    play_dialtone: bool = False,
    before_refer_bounded: bool = False,
    consult_hours_override: bool = True,
) -> dict:
    """Run the shared cold-transfer flow and return a structured result (never raises).

    Args:
        engine: Pipecat engine; uses ``task.queue_frame``, ``end_call_with_reason``,
            and an ``_livekit_transfer_in_progress`` idempotency flag.
        room_name: LiveKit room of the live call.
        destination: Primary (business-hours) REFER target, config-validated.
        schedule: Weekly business-hours schedule (see :mod:`business_hours`).
        after_hours_action: ``back_to_ai`` (default) | ``announce_and_hangup`` |
            ``alternate_queue``; unknown values fall back to the default.
        alternate_destination: Night/voicemail queue for ``alternate_queue``.
        after_hours_message: Spoken when not transferring; a default is used if unset.
        before_refer: Optional announcement awaited just before a REFER (the voice
            path plays its configured transfer message here).
        now: Evaluation instant; defaults to current UTC.
        lk: Optional injected LiveKitAPI (tests).
        transfer_reason: Trigger label recorded on the handoff ticket
            ("voice_tool" | "press0"); never caller-derived.
        queue_health_config: Tool-config dict holding the queue-health keys
            (see :mod:`queue_health`). None/unset -> no health check (behavior
            identical to before S-L5-QUEUE). The safetynet path deliberately
            never passes this — it REFERs regardless (documented interaction).
        unavailable_message: Spoken when the queue is unhealthy (back-to-AI).
        unavailable_announce_limit: Per-call cap on unavailable announcements;
            once exceeded the call is ended explicitly instead of looping
            AI ↔ gate forever (C4, default 2).
        play_dialtone: Have LiveKit play a dial tone to the caller while the
            REFER is pending (the safetynet path: no Google TTS needed).
        before_refer_bounded: ``before_refer`` bounds itself (the safetynet's
            playback-timed prompt); the settle bound then pauses while it runs,
            so a prompt cannot eat into the REFER's ring window.
        consult_hours_override: Ask the console for its suspension / exception
            verdict (see :mod:`hours_override`). The safetynet passes ``False``
            explicitly — it REFERs regardless of hours.
    """
    note_transfer_attempt(engine)
    if not valid_destination(destination):
        # Pre-flight failure never reaches _do_refer — emit here so a config
        # typo still alerts and tags the call (S-L7-OBS H2).
        from api.services.observability.call_events import emit
        from api.services.observability.call_outcome import record_call_outcome
        from pipecat.utils.run_context import get_current_run_id

        try:
            run_id = get_current_run_id()
            workflow_run_id = int(run_id) if run_id is not None else None
        except (TypeError, ValueError):
            workflow_run_id = None
        emit(
            "transfer.failed",
            room_name=room_name,
            reason="invalid_destination",
            workflow_run_id=workflow_run_id,
            transfer_reason=transfer_reason,
        )
        await record_call_outcome(
            engine,
            workflow_run_id,
            outcome=f"transfer_failed:{transfer_reason}",
            transfer_reason=transfer_reason,
        )
        return {
            "status": "failed",
            "action": "transfer_failed",
            "reason": "invalid_destination",
        }

    if getattr(engine, "_livekit_transfer_in_progress", False):
        return {
            "status": "failed",
            "action": "transfer_failed",
            "reason": "already_transferring",
        }
    engine._livekit_transfer_in_progress = True
    settle_watchdog = asyncio.create_task(
        _transfer_settle_watchdog(engine, room_name, transfer_reason)
    )

    async def still_on_after(
        wait: Callable[[], Awaitable[None]], *, bounded: bool
    ) -> bool:
        """Run what comes ahead of the REFER; False when the caller left or the
        call was ended meanwhile."""
        nonlocal settle_watchdog
        ending = getattr(engine, "_call_disposed", False) is True
        if bounded:
            settle_watchdog.cancel()
        await wait()
        if bounded:
            settle_watchdog = asyncio.create_task(
                _transfer_settle_watchdog(engine, room_name, transfer_reason)
            )
        ended = getattr(engine, "_call_disposed", False) is True and not ending
        return not ended and getattr(engine, "_livekit_caller_left", False) is not True

    try:
        decision = await resolve_transfer_decision(
            schedule,
            after_hours_action,
            now or datetime.now(timezone.utc),
            queue_health_config,
            room_name=room_name,
            consult_hours_override=consult_hours_override,
        )

        if decision is TransferDecision.UNAVAILABLE:
            return await _announce_unavailable(
                engine,
                unavailable_message,
                unavailable_announce_limit,
                room_name=room_name,
                transfer_reason=transfer_reason,
            )

        if decision is TransferDecision.AFTER_HOURS_ALTERNATE:
            if valid_destination(alternate_destination):
                # A night queue is still a human pickup — same handoff. Strip
                # like every other dial path: valid_destination() strips only to
                # judge, so the raw value would otherwise reach transfer_to.
                # The caller's REFER wait gets the same dial tone as the
                # business-hours branch (5.1 review R3; design D9) — once they
                # have heard out what the AI said with its tool call. Not for
                # press-0: the caller cut the bot off, or would have to sit
                # through a sentence that cannot be interrupted. Realtime calls
                # track no playback.
                state = getattr(engine, "_failure_state", None)
                wait = state is not None and transfer_reason == "voice_tool"
                if wait and not await still_on_after(
                    lambda: state.finish_speaking(engine), bounded=True
                ):
                    return await _call_over(engine, room_name, transfer_reason)
                return await _do_refer(
                    engine,
                    room_name,
                    alternate_destination.strip(),
                    lk,
                    transfer_reason,
                    play_dialtone,
                )
            # Configured for alternate queue but no valid target — fall back to
            # keeping the caller with the AI rather than dropping them (C4).
            #
            # **This is a deployment defect, not a workflow choice** (platform
            # review gate F-5), and it used to leave nothing but this one
            # logger.warning: no emit, no outcome marker. After the config
            # layering split, ``afterHoursAction`` lives in the prompt layer
            # (seed-once, in the definition) while ``alternateDestination`` lives
            # in the deployment layer and is *optional* -- so "alternate_queue
            # selected, deployment supplied no alternate destination" is a state
            # **no execution point sees**: preflight skips it (optional), boot
            # validation skips it explicitly, and here it degraded silently.
            # The symptom is the whole after-hours route to a human disappearing
            # while the reports read as a pile of clean AI-completed calls.
            # Emit **and** record the outcome (Codex review on PR #26, and the
            # platform gate2 note that F-5 "only added the emit"): ``emit()``
            # does not touch ``engine._call_outcome``, and the pipeline records
            # ``ai_completed`` whenever nothing was recorded -- so without the
            # marker these deployment failures still read as clean completions
            # in the reports, which is the exact symptom described above.
            from api.services.observability.call_events import emit
            from api.services.observability.call_outcome import record_call_outcome
            from pipecat.utils.run_context import get_current_run_id

            try:
                run_id = get_current_run_id()
                workflow_run_id = int(run_id) if run_id is not None else None
            except (TypeError, ValueError):
                workflow_run_id = None
            emit(
                "transfer.failed",
                room_name=room_name,
                reason="alternate_queue_without_destination",
                workflow_run_id=workflow_run_id,
                transfer_reason=transfer_reason,
            )
            await record_call_outcome(
                engine,
                workflow_run_id,
                outcome=f"transfer_failed:{transfer_reason}",
                transfer_reason=transfer_reason,
            )
            logger.warning(
                "alternate_queue selected but alternate_destination invalid; back_to_ai"
            )
            decision = TransferDecision.AFTER_HOURS_BACK_TO_AI

        if decision is TransferDecision.REFER:
            if before_refer is not None and not await still_on_after(
                before_refer, bounded=before_refer_bounded
            ):
                return await _call_over(engine, room_name, transfer_reason)
            return await _do_refer(
                engine, room_name, destination, lk, transfer_reason, play_dialtone
            )

        # After-hours announce branches.
        from api.services.observability.call_outcome import spawn_call_fact
        from pipecat.frames.frames import TTSSpeakFrame
        from pipecat.utils.enums import EndTaskReason
        from pipecat.utils.run_context import get_current_run_id

        # line-missed-call-push D3: the gate judged the call closed (both
        # announce branches, and an alternate queue without a valid
        # destination falling back to the AI). The marker makes an
        # ``ai_completed`` call the digest's "打烊來電"; the alternate-queue
        # fallback above already recorded ``transfer_failed:*``, which outranks
        # the marker, so that call is listed as "轉真人失敗".
        # Spawned before the prompt is queued and never awaited.
        try:
            run_id = get_current_run_id()
            workflow_run_id = int(run_id) if run_id is not None else None
        except (TypeError, ValueError):
            workflow_run_id = None
        spawn_call_fact(
            room_name=room_name,
            workflow_run_id=workflow_run_id,
            fact="after_hours_transfer",
        )

        await engine.task.queue_frame(
            TTSSpeakFrame(
                after_hours_message or _DEFAULT_AFTER_HOURS_MESSAGE,
                persist_to_logs=True,
            )
        )
        if decision is TransferDecision.AFTER_HOURS_HANGUP:
            await engine.end_call_with_reason(
                EndTaskReason.END_CALL_TOOL_REASON.value, abort_immediately=False
            )
            return {"status": "after_hours", "action": "announced_hangup"}
        return {"status": "after_hours", "action": "back_to_ai"}
    finally:
        try:
            settle_watchdog.cancel()
            await _settle_after_transfer(engine)
        except Exception as e:  # never-raises contract (C4); the flag must clear
            logger.warning(f"transfer settle failed: {e}")
        finally:
            engine._livekit_transfer_in_progress = False


async def _call_over(engine, room_name: str, transfer_reason: str) -> dict:
    """Nobody left to transfer: no REFER and no alert. The outcome is recorded
    all the same — the caller was on their way to a human and got none, and an
    unmarked call would read as completed by the AI and drop off the missed-call
    list. :func:`_settle_after_transfer` ends the call if the caller left."""
    from api.services.observability.call_outcome import record_call_outcome
    from pipecat.utils.run_context import get_current_run_id

    logger.info(f"call over before the REFER for {room_name}; not transferring")
    try:
        run_id = get_current_run_id()
        workflow_run_id = int(run_id) if run_id is not None else None
    except (TypeError, ValueError):
        workflow_run_id = None
    await record_call_outcome(
        engine,
        workflow_run_id,
        outcome=f"transfer_failed:{transfer_reason}",
        transfer_reason=transfer_reason,
    )
    return {
        "status": "failed",
        "action": "transfer_failed",
        "reason": CALL_OVER_REASON,
    }


async def _settle_after_transfer(engine) -> None:
    """End the call now if the caller left while the transfer was in flight.

    The LiveKit hangup handler defers to this flow while
    ``_livekit_transfer_in_progress`` is set (livekit-event-wiring 設計 B): a
    successful REFER has already ended the call with TRANSFER_CALL, so this
    only acts when the transfer did not end it (REFER failed, after-hours
    back-to-AI) — and then the AI must not talk to, or call tools in, an empty
    room. ``abort_immediately=False`` keeps the final extraction.
    """
    if getattr(engine, "_livekit_caller_left", False) is not True:
        return
    if engine.is_call_disposed():
        return
    from pipecat.utils.enums import EndTaskReason

    logger.info("caller left during transfer; ending call as user hangup")
    await engine.end_call_with_reason(
        EndTaskReason.USER_HANGUP.value, abort_immediately=False
    )


async def _transfer_settle_watchdog(engine, room_name: str, transfer_reason: str):
    """Bound the transfer window (設計 B): past it, record ``transfer_unknown``.

    Longer than the LiveKit client's REFER timeout, so it only fires when the
    flow is stuck somewhere unbounded. The outcome is unknown — the REFER
    may or may not have landed — so it is recorded as such, never as success.
    """
    await asyncio.sleep(TRANSFER_SETTLE_TIMEOUT_SECONDS)
    if engine.is_call_disposed():
        return
    from api.services.observability.call_events import emit
    from api.services.observability.call_outcome import record_call_outcome
    from pipecat.utils.run_context import get_current_run_id

    try:
        run_id = get_current_run_id()
        workflow_run_id = int(run_id) if run_id is not None else None
    except (TypeError, ValueError):
        workflow_run_id = None
    logger.warning(
        f"transfer still in progress after {TRANSFER_SETTLE_TIMEOUT_SECONDS:.0f}s "
        f"for room {room_name}; ending call with outcome transfer_unknown"
    )
    emit(
        "transfer.failed",
        room_name=room_name,
        reason="transfer_timeout",
        workflow_run_id=workflow_run_id,
        transfer_reason=transfer_reason,
    )
    await record_call_outcome(
        engine,
        workflow_run_id,
        outcome="transfer_unknown",
        transfer_reason=transfer_reason,
    )
    # Shielded: the transfer flow's finally cancels this task when it finally
    # returns, which would otherwise land between "_call_disposed=True" and the
    # frame push inside end_call_with_reason — a disposed call with no end
    # frame, every later ending a no-op (review D-01). CancelFrame, not
    # EndFrame: whatever stalled the flow may also be holding the pipeline.
    ending = asyncio.ensure_future(
        engine.end_call_with_reason(TRANSFER_UNKNOWN_REASON, abort_immediately=True)
    )
    await asyncio.shield(ending)

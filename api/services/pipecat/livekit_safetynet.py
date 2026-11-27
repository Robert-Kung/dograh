"""LiveKit failure safetynet (S-L3-SAFETYNET).

C4 (never dead air) for the infrastructure failure faces the voice-tool and
press-0 transfers don't cover:

- **Dispatch failures** (``no_did`` / ``unmapped_did`` / ``launch_failed``) and
  **pipeline crashes**: no (working) agent is in the room, so
  :func:`server_side_safetynet` has the L-0 answering participant answer the
  still-ringing call and say why (answer-before-refer: livekit-sip cannot
  REFER an unanswered call), then REFERs to the fallback human queue — no
  engine involved. Unset fallback or a failed REFER: the end prompt, then the
  room is deleted so the caller hears a BYE, never a silent room.
- **Mid-call fatal conditions** (fatal pipeline errors, voice-service errors
  that call for an exit — see :mod:`livekit_failure_exits` — and the bot
  owing a reply and staying silent past the threshold): :class:`SafetynetWatchdog` observes
  the pipeline and :func:`midcall_safetynet` runs the shared cold-transfer
  flow with ``schedule=None`` — the business-hours gate is deliberately
  bypassed, because ``back_to_ai`` with a dead pipeline *is* dead air.

The safetynet fires at most once per call. The latch is keyed by
``workflow_run_id``, not the room name: rules are required to randomize
room names (``cs-_<dialed>_<random>``), but a room-name key would poison a
phone number after its first incident the day one does not. Pre-run failures
(``no_did``/``unmapped_did``) have no run id and skip the latch; their
redelivery is absorbed upstream by the dispatcher's per-call dedup. The latch is per-process by design: every
trigger path for a given run (watchdog, crash catch-all, task done callback)
executes in the process that launched the pipeline. It must NOT reuse
``_livekit_transfer_in_progress`` — that flag is an in-progress guard that
resets in ``finally``, which would allow a retry loop after a failed transfer.

Structured ``safetynet.*`` events are the S-L7-OBS subscription contract.
"""

import asyncio
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, NamedTuple, Optional

from loguru import logger

from api.services.observability import call_events
from api.services.observability.call_outcome import (
    record_call_fact,
    record_call_outcome,
)
from api.services.pipecat.livekit_dispatcher import DEFAULT_ROOM_PREFIX
from api.services.pipecat.livekit_failure_exits import (
    CallFailureState,
    ErrorSource,
    classify_error_source,
)
from api.utils.background import (
    spawn,  # noqa: F401 — re-export; callers import from here
)
from api.utils.secret_redaction import redact_secrets
from pipecat.frames.frames import (
    BotSpeakingFrame,
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    ClientConnectedFrame,
    ErrorFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    InterimTranscriptionFrame,
    LLMMessagesAppendFrame,
    TranscriptionFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver

if TYPE_CHECKING:
    from api.services.ccp.tenant_settings import TenantSettings
    from api.services.pipecat.livekit_dispatcher import Closing

_DEFAULT_MAX_SILENCE_SECONDS = 8.0
_ANNOUNCE_MESSAGE = "為您轉接專員，請稍候。"
_FAILURE_MESSAGE = "系統發生問題無法繼續服務，請稍後再撥，謝謝。"

_MAX_FIRED = 1024

# mt-s1-tenant-settings D8: a suspended tenant's call. ``stage`` tells the
# alerting whether the caller hears the prompt (log-only) or the room is
# deleted unanswered (immediate).
TENANT_SUSPENDED_CALL_EVENT = "tenant.suspended_call"
SUSPENDED_STAGE_ANSWER = "answer"
SUSPENDED_STAGE_UNAVAILABLE = "prompt_unavailable"
_fired_runs: set[int] = set()
_fired_order: deque = deque()


def env_fallback_queue() -> Optional[str]:
    """The first tenant's env default fallback queue (None when unset/blank).

    Read by boot validation and the first tenant's env snapshot only; calls
    use :func:`fallback_queue` on their tenant snapshot (mt-s1-tenant-settings
    D7) — another tenant never inherits this value.
    """
    value = (os.environ.get("SAFETYNET_FALLBACK_QUEUE") or "").strip()
    return value or None


def fallback_queue(settings: "TenantSettings | None") -> Optional[str]:
    """The call tenant's fallback human queue; None without a snapshot or when
    the tenant has none (the caller then plays the end prompt)."""
    return settings.fallback_queue() if settings is not None else None


def max_silence_seconds() -> float:
    return float(
        os.environ.get("SAFETYNET_MAX_SILENCE_SECONDS", _DEFAULT_MAX_SILENCE_SECONDS)
    )


def validate_safetynet_config() -> None:
    """Fail loudly at startup on malformed safetynet config (C6).

    The dispatch face has no engine and no call-time validation hook, so a bad
    fallback destination must stop the app from booting, not surface on the
    first failed call. Shape *and* premium-rate are both checked here: this is
    the only enforcement point that sees ``SAFETYNET_FALLBACK_QUEUE`` itself
    rather than whatever ``env_overflow_transfer_to()`` resolves to.
    """
    queue = env_fallback_queue()
    if queue is not None:
        # Shape *and* premium-rate on the fallback queue itself, not only on
        # the capacity-overflow target. ``validate_capacity_config`` checks the
        # *effective* overflow destination, and ``overflow_transfer_to()``
        # returns the explicit value verbatim when it is set — so with
        # CAPACITY_OVERFLOW_TRANSFER_TO configured, this value never reached
        # any premium check at any enforcement point, while the dispatch-face
        # safetynet auto-REFERs every caller to it with nobody watching.
        # ``destination_problem`` lives in capacity_gate so the prefix list,
        # its normalisation and the write-time tenant settings check stay
        # single-sourced; local import keeps the import graph one-directional.
        from api.services.pipecat.capacity_gate import (
            PREMIUM_RATE_PREFIXES,
            destination_problem,
        )

        problem = destination_problem(queue)
        if problem == "shape":
            raise RuntimeError(
                f"SAFETYNET_FALLBACK_QUEUE {queue!r} is not tel:+E164 or sip:user@host"
            )
        if problem == "premium":
            raise RuntimeError(
                f"SAFETYNET_FALLBACK_QUEUE {queue!r} matches a premium-rate "
                f"prefix {PREMIUM_RATE_PREFIXES}; refusing to boot"
            )
    try:
        seconds = max_silence_seconds()
    except ValueError as e:
        raise RuntimeError(f"SAFETYNET_MAX_SILENCE_SECONDS is not a number: {e}") from e
    if seconds <= 0:
        raise RuntimeError(f"SAFETYNET_MAX_SILENCE_SECONDS must be > 0, got {seconds}")


def log_event(
    event: str,
    *,
    room_name: str,
    reason: str,
    workflow_run_id: Optional[int] = None,
    elapsed_ms: Optional[int] = None,
) -> None:
    """Emit one structured ``safetynet.*`` event (S-L7-OBS contract).

    Event names and fields are the published contract; delivery goes through
    the unified call-event path (structured log + alerting).
    """
    call_events.emit(
        event,
        room_name=room_name,
        reason=reason,
        workflow_run_id=workflow_run_id,
        elapsed_ms=elapsed_ms,
        safetynet_event=event,  # published bind key from S-L3-SAFETYNET — keep
    )


def claim(workflow_run_id: Optional[int]) -> bool:
    """Claim the run's single safetynet shot; False if already fired.

    ``None`` (pre-run dispatch failures) always claims: those paths have no
    concurrent second trigger, and latching by room name would poison the DID
    for later calls.
    """
    if workflow_run_id is None:
        return True
    if workflow_run_id in _fired_runs:
        return False
    if len(_fired_order) >= _MAX_FIRED:
        _fired_runs.discard(_fired_order.popleft())
    _fired_runs.add(workflow_run_id)
    _fired_order.append(workflow_run_id)
    return True


def release(workflow_run_id: Optional[int]) -> None:
    """Undo a claim so another safetynet path can take over the same run."""
    if workflow_run_id is not None:
        _fired_runs.discard(workflow_run_id)


async def delete_room(
    room_name: str, lk, *, workflow_run_id: Optional[int] = None
) -> None:
    """Delete the room so the caller hears a hangup, never a silent room (C4).

    A failure pages (``livekit.room_delete_failed``, answer-before-refer D6):
    once the call was answered, an undeleted room is a caller on a silent SIP
    leg until the trunk's ``max_call_duration``, and nothing else will notice —
    the dispatch dedup is committed, so the reconciler skips the call.
    ``not_found`` counts as deleted. Never raises. The single delete path for
    the safetynet, overflow and run-end exits.
    """
    from livekit.protocol.room import DeleteRoomRequest

    from api.services.pipecat.livekit_call_events import ROOM_DELETE_FAILED_EVENT

    try:
        await lk.room.delete_room(DeleteRoomRequest(room=room_name))
    except Exception as e:
        code = getattr(e, "code", None)
        if code == "not_found":
            return
        logger.error(f"room delete failed for {room_name}: {type(e).__name__}: {e}")
        call_events.emit(
            ROOM_DELETE_FAILED_EVENT,
            room_name=room_name,
            reason=code or type(e).__name__,
            workflow_run_id=workflow_run_id,
        )


class AnswerExit(NamedTuple):
    """How :func:`answer_then_exit` ended the call.

    ``kind``: ``transferred`` / ``ended`` (end prompt, room deleted) /
    ``refer_failed`` (transfer prompt, failed REFER, end prompt, room deleted)
    / ``answer_failed`` (room deleted; ``stage`` says where) / ``caller_left``.
    ``refer_reason`` is set whenever a REFER was attempted and failed, even if
    the end prompt then failed too.
    """

    kind: str
    stage: Optional[str] = None
    refer_reason: Optional[str] = None


async def answer_then_exit(
    room_name: str,
    *,
    client,
    identity: str,
    destination: Optional[str],
    reason: str,
    workflow_run_id: Optional[int] = None,
    closing_prompt: str = "end",
) -> AnswerExit:
    """Answer the ringing caller, say why, then REFER or end (answer-before-refer).

    The one exit shared by the dispatch-face safetynet and capacity overflow
    (design D6), so the rule below cannot drift between two copies:

    **Once answering has been entered, every outcome except a successful REFER
    deletes the room** — failures, unexpected exceptions and cancellation
    included. The delete runs before the answering participant disconnects
    (the delete kicks it anyway, so the exit never waits on a stuck
    disconnect) and is shielded from the cancel that brought us here. Leaving
    the room does not end the SIP leg (task 0.5), the dedup is committed so
    the reconciler will not come back, and the trunk's 3600 s cap is the only
    other backstop. Entering covers "may have been answered": deleting a room
    that never got answered is a 486, an explicit end all the same.

    ``destination`` None → ``closing_prompt`` only (the end prompt, or
    "suspended" for a suspended tenant's call). Otherwise transfer prompt, the
    unchanged ``cold_transfer_to_human`` (R-AV.10: no headers here — there is
    no ticket to sign), and the end prompt if the REFER fails. Never raises
    except ``CancelledError``.
    """
    from api.services.pipecat import livekit_answer
    from api.services.pipecat.livekit_cold_transfer import cold_transfer_to_human

    transferred = False
    deleted = False
    refer_reason: Optional[str] = None

    async def _delete() -> None:
        nonlocal deleted
        if not deleted:
            deleted = True
            await asyncio.shield(
                delete_room(room_name, client, workflow_run_id=workflow_run_id)
            )

    async def _delete_unless_transferred() -> None:
        if not transferred:
            await _delete()

    try:
        async with livekit_answer.answering(
            room_name,
            reason=reason,
            workflow_run_id=workflow_run_id,
            # Runs before the participant disconnects on every exit after the
            # join attempt, the failed join included (review M1).
            before_disconnect=_delete_unless_transferred,
        ) as ans:
            if destination is None:
                await ans.play(closing_prompt)
                return AnswerExit("ended")
            await ans.play("transfer")
            result = await cold_transfer_to_human(
                room_name,
                destination,
                lk=client,
                participant_identity=identity,
                play_dialtone=True,  # LiveKit-made tone: no Google service needed
            )
            if result.get("status") == "success":
                transferred = True
                return AnswerExit("transferred")
            refer_reason = result.get("reason", "unknown")
            await ans.play("end")
            return AnswerExit("refer_failed", refer_reason=refer_reason)
    except livekit_answer.AnswerFailed as e:
        kind = "caller_left" if e.stage == "caller_left" else "answer_failed"
        return AnswerExit(kind, stage=e.stage, refer_reason=refer_reason)
    except Exception as e:
        logger.exception(f"answered exit failed for {room_name}: {e}")
        return AnswerExit("answer_failed", stage="error", refer_reason=refer_reason)
    finally:
        # Never joined (room / disabled / saturated): nothing answered, the
        # delete is the explicit end (486).
        await _delete_unless_transferred()


async def server_side_safetynet(
    room_name: str,
    reason: str,
    workflow_run_id: Optional[int] = None,
    lk=None,
    *,
    settings: "TenantSettings | None",
    closing: Optional["Closing"] = None,
) -> None:
    """Engine-free safetynet: answer, say why, REFER to the fallback queue.

    ``settings``: the call tenant's snapshot — the REFER target is its
    fallback queue (mt-s1-tenant-settings D7); required so no caller can fall
    back to another tenant's queue by omission. None, or a tenant without a
    fallback queue → the end prompt.

    ``closing``: no REFER (``livekit_dispatcher.closing_for``) — ``"end"``
    (another organization's unmapped number): answer, play the end prompt and
    end; ``"suspended"``: :func:`_suspended_exit`.

    Used when no working agent is in the room — dispatch failures, the
    undispatched-room reconciler, pipeline crashes and a failed mid-call
    safetynet. The exit is :func:`answer_then_exit`; no SIP caller → the room
    is deleted without answering (nobody to tell). Only ``cs-`` rooms are
    touched: every other room on the LiveKit project (tests, future outbound)
    is logged and left alone. Never raises.
    """
    if not room_name or not room_name.startswith(DEFAULT_ROOM_PREFIX):
        logger.warning(
            f"LiveKit dispatch fallback (non-{DEFAULT_ROOM_PREFIX} room, ignoring) "
            f"room={room_name} reason={reason}"
        )
        return
    if not claim(workflow_run_id):
        logger.info(
            f"safetynet already fired for run {workflow_run_id}; skipping {reason}"
        )
        return

    if closing == "suspended":
        await _suspended_exit(room_name, reason, lk)
        return
    end_only = closing == "end"

    started = time.monotonic()

    def _elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    try:
        log_event(
            "safetynet.triggered",
            room_name=room_name,
            reason=reason,
            workflow_run_id=workflow_run_id,
        )
        from api.services.pipecat.livekit_cold_transfer import (
            livekit_api,
            wait_for_sip_participant,
        )

        async with livekit_api(lk) as client:
            destination = None if end_only else fallback_queue(settings)
            if destination is None and not end_only:
                logger.warning(
                    "no fallback queue for this call's tenant "
                    f"(organization={getattr(settings, 'organization_id', None)}); "
                    "ending call with the end prompt"
                )
            # Bounded wait for the SIP caller (the reconciler and crash paths
            # do not start from its join event); the identity goes straight to
            # the REFER (no second list, no TOCTOU).
            identity = await wait_for_sip_participant(room_name, lk=client)
            if identity is None:
                if destination is not None:
                    log_event(
                        "safetynet.transfer_failed",
                        room_name=room_name,
                        reason="no_sip_caller",
                        workflow_run_id=workflow_run_id,
                        elapsed_ms=_elapsed(),
                    )
                await delete_room(room_name, client, workflow_run_id=workflow_run_id)
            else:
                exit_ = await answer_then_exit(
                    room_name,
                    client=client,
                    identity=identity,
                    destination=destination,
                    reason=reason,
                    workflow_run_id=workflow_run_id,
                )
                if exit_.kind == "transferred":
                    log_event(
                        "safetynet.transfer_ok",
                        room_name=room_name,
                        reason=reason,
                        workflow_run_id=workflow_run_id,
                        elapsed_ms=_elapsed(),
                    )
                    await record_call_outcome(
                        None,
                        workflow_run_id,
                        outcome="transferred:safetynet",
                        transfer_reason="safetynet",
                    )
                    return
                if exit_.kind == "caller_left":
                    # The caller hung up during the prompt: not a failed
                    # transfer, not a safetynet termination (AC13).
                    logger.info(
                        f"safetynet: caller left during the prompt in {room_name}"
                    )
                    return
                if destination is not None:
                    log_event(
                        "safetynet.transfer_failed",
                        room_name=room_name,
                        reason=exit_.refer_reason or f"answer_{exit_.stage}",
                        workflow_run_id=workflow_run_id,
                        elapsed_ms=_elapsed(),
                    )
        log_event(
            "safetynet.terminated",
            room_name=room_name,
            reason=reason,
            workflow_run_id=workflow_run_id,
            elapsed_ms=_elapsed(),
        )
        await record_call_outcome(
            None,
            workflow_run_id,
            outcome="safetynet_terminated",
            transfer_reason="safetynet",
        )
    except Exception as e:
        # Last resort: the safetynet itself must never take the process down —
        # and must still end the call explicitly rather than leave the room
        # (design D6; it used to only log).
        logger.exception(f"server-side safetynet failed for {room_name}: {e}")
        log_event(
            "safetynet.transfer_failed",
            room_name=room_name,
            reason="safetynet_error",
            workflow_run_id=workflow_run_id,
            elapsed_ms=_elapsed(),
        )
        try:
            from api.services.pipecat.livekit_cold_transfer import livekit_api

            async with livekit_api(lk) as client:
                await delete_room(room_name, client, workflow_run_id=workflow_run_id)
        except Exception as e2:
            logger.error(f"safetynet last-resort delete failed for {room_name}: {e2}")


async def dispatch_safetynet(
    room_name: str,
    reason: str,
    workflow_run_id: Optional[int],
    resolved,
    *,
    closing: Optional["Closing"] = None,
    lk=None,
) -> None:
    """The dispatcher's ``Fallback``: :func:`server_side_safetynet` with the
    snapshot of the tenant the DID resolved to (D7) — the number row's
    organization whether or not it mapped (never env for another tenant);
    ``resolved`` None (no number row, no DID) → the first tenant;
    ``UNRESOLVED`` (re-resolution failed) → D6's order for an unknown
    organization (tenant-count memory, else the end prompt). ``closing`` set
    → no snapshot (nothing to REFER to). A suspended tenant's call emits
    ``tenant.suspended_call`` here — the one place the dispatcher and the
    reconciler share. Never raises.
    """
    from api.services.pipecat.livekit_dispatcher import UNRESOLVED

    if closing == "suspended" and room_name.startswith(DEFAULT_ROOM_PREFIX):
        from api.services.pipecat import livekit_answer

        # No caller number (livekit-dispatch〈停用租戶的來電〉). Log-only when
        # the prompt can play; paged when the call will be deleted unanswered.
        call_events.emit(
            TENANT_SUSPENDED_CALL_EVENT,
            room_name=room_name,
            reason=reason,
            organization_id=getattr(resolved, "organization_id", None),
            stage=(
                SUSPENDED_STAGE_ANSWER
                if livekit_answer.prompt_available(livekit_answer.SUSPENDED_PROMPT)
                else SUSPENDED_STAGE_UNAVAILABLE
            ),
        )
    settings = None
    if closing is None:
        from api.services.ccp.tenant_settings import (
            settings_for_resolved,
            snapshot_for_unresolved,
        )

        try:
            if resolved is UNRESOLVED:
                settings = await snapshot_for_unresolved(None)
            else:
                settings = await settings_for_resolved(resolved)
        except Exception as e:  # noqa: BLE001 - C4: end explicitly, never silently
            logger.exception(f"safetynet settings lookup failed for {room_name}: {e}")
    await server_side_safetynet(
        room_name,
        reason,
        workflow_run_id,
        lk,
        settings=settings,
        closing=closing,
    )


async def _suspended_exit(room_name: str, reason: str, lk) -> None:
    """A suspended tenant's call (mt-s1-tenant-settings D8): answer, play the
    "service suspended" prompt, delete the room. No run exists, so no
    safetynet events and no call outcome — ``tenant.suspended_call`` is the
    record. Prompt or answering participant unavailable → the room is deleted
    unanswered (486), an explicit end all the same (C4). Never raises."""
    from api.services.pipecat import livekit_answer
    from api.services.pipecat.livekit_cold_transfer import (
        livekit_api,
        wait_for_sip_participant,
    )

    try:
        async with livekit_api(lk) as client:
            identity = None
            if livekit_answer.prompt_available(livekit_answer.SUSPENDED_PROMPT):
                identity = await wait_for_sip_participant(room_name, lk=client)
            if identity is None:
                await delete_room(room_name, client)
                return
            exit_ = await answer_then_exit(
                room_name,
                client=client,
                identity=identity,
                destination=None,
                reason=reason,
                closing_prompt=livekit_answer.SUSPENDED_PROMPT,
            )
            if exit_.kind not in ("ended", "caller_left"):
                logger.warning(
                    f"suspended prompt not played in {room_name} "
                    f"(stage={exit_.stage}); room deleted"
                )
    except Exception as e:
        logger.exception(f"suspended-tenant exit failed for {room_name}: {e}")
        try:
            async with livekit_api(lk) as client:
                await delete_room(room_name, client)
        except Exception as e2:
            logger.error(f"suspended exit last-resort delete failed: {e2}")


async def midcall_safetynet(
    engine,
    *,
    room_name: str,
    reason: str,
    workflow_run_id: Optional[int] = None,
    state: CallFailureState,
) -> Optional[str]:
    """Fatal-condition transfer while the agent is (partially) alive.

    Runs the shared cold-transfer flow with ``schedule=None`` so the transfer
    happens regardless of business hours. Exits follow la-only-go-live D9:

    - once the transfer flow owns the call (``before_refer``), the LLM is
      gated off and whatever holds the floor is interrupted;
    - the transfer prompt plays only while TTS is usable, bounded by the
      playback timeout (a timeout marks TTS unavailable and moves on);
    - STT stops as the REFER goes out, so a dead key stops costing a failed
      request per second;
    - a failed REFER ends the call: after the bounded end prompt when the
      transfer prompt got through, otherwise (TTS unavailable, or the
      transfer prompt never played out) the room is deleted straight away.

    On a call that is already ending, only makes sure the end happens within
    a bound. Returns ``"yielded"`` when a voice/press-0 transfer is in
    flight: that transfer owns the exit, nothing here has touched the call,
    and if it fails the call is back with the AI, so the caller must re-arm.

    If the engine is too broken for any of this (``execute_cold_transfer``'s
    never-raises contract doesn't survive a half-dead engine), falls back to
    the server-side path. Never raises.
    """
    if engine.is_call_disposed():
        # No transfer on top of an ending call (e.g. the goodbye's TTS
        # failed) — but the ending itself can stall, e.g. the final variable
        # extraction on the same dead LLM; bound it.
        logger.info(f"call already ending; safetynet only bounds it ({reason})")
        spawn(_force_end_after_deadline(engine, room_name, workflow_run_id))
        return None
    if getattr(engine, "_livekit_transfer_in_progress", False):
        logger.info(f"safetynet yielded to in-flight transfer for {room_name}")
        return "yielded"
    if not claim(workflow_run_id):
        logger.info(
            f"safetynet already fired for run {workflow_run_id}; skipping {reason}"
        )
        return None

    started = time.monotonic()

    def _elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    # None: no transfer prompt was attempted (no REFER, e.g. a refused
    # destination); otherwise whether it played out.
    announced: Optional[bool] = None

    async def _before_refer() -> None:
        nonlocal announced
        state.llm_gate_closed = True
        await _interrupt_stalled_turn(engine)
        announced = await state.play_bounded(engine, _ANNOUNCE_MESSAGE)
        await state.stop_stt()

    try:
        log_event(
            "safetynet.triggered",
            room_name=room_name,
            reason=reason,
            workflow_run_id=workflow_run_id,
        )

        from api.services.pipecat.livekit_transfer_flow import execute_cold_transfer

        # A stalled LLM stream would hold the prompt and the REFER back.
        await _interrupt_stalled_turn(engine)

        destination = fallback_queue(await engine.get_tenant_settings())
        if destination is None:
            # The resolver never raises (ccp#7 D4) — a failed lookup comes
            # back as None, already reported, and the blank destination below
            # makes execute_cold_transfer report the refused transfer.
            config = await engine.resolve_transfer_call_config()
            destination = ((config or {}).get("destination") or "").strip()

        result = await execute_cold_transfer(
            engine,
            room_name=room_name,
            destination=destination,
            schedule=None,  # bypass the business-hours gate: back_to_ai is dead air here
            before_refer=_before_refer,
            before_refer_bounded=True,  # play_bounded carries its own bound
            transfer_reason="safetynet",
            play_dialtone=True,  # LiveKit-made tone: no Google service needed
        )
        if result.get("status") == "success":
            log_event(
                "safetynet.transfer_ok",
                room_name=room_name,
                reason=reason,
                workflow_run_id=workflow_run_id,
                elapsed_ms=_elapsed(),
            )
            return None
        if result.get("reason") == "already_transferring":
            # A voice/press-0 transfer started since the check above; it owns
            # the call's exit. _before_refer never ran, so nothing to undo.
            logger.info(f"safetynet yielded to in-flight transfer for {room_name}")
            release(workflow_run_id)
            return "yielded"
        if getattr(engine, "_livekit_caller_left", False) is True:
            # The caller left during the transfer and the flow already ended
            # the call (livekit-event-wiring 設計 B): nobody to announce to,
            # and not a safetynet termination (review D-09).
            logger.info(f"safetynet transfer ended by caller hangup for {room_name}")
            return None
        log_event(
            "safetynet.transfer_failed",
            room_name=room_name,
            reason=result.get("reason", "unknown"),
            workflow_run_id=workflow_run_id,
            elapsed_ms=_elapsed(),
        )
        # The call is ending; STT is already stopped unless no REFER went out
        # (e.g. an invalid destination).
        await state.stop_stt()
        from pipecat.utils.enums import EndTaskReason

        # The end prompt only when there is reason to think it will be heard:
        # if the transfer prompt did not get through, the EndFrame would only
        # queue behind the same stuck or cut-off TTS (D9 SEC-35).
        ended_with_prompt = announced is not False and await state.play_bounded(
            engine, _FAILURE_MESSAGE
        )
        if not ended_with_prompt:
            await engine.end_call_with_reason(
                EndTaskReason.PIPELINE_ERROR.value, abort_immediately=True
            )
            from api.services.pipecat.livekit_call_events import (
                delete_room_at_run_end,
            )

            await delete_room_at_run_end(room_name, workflow_run_id)
        else:
            await engine.end_call_with_reason(
                EndTaskReason.PIPELINE_ERROR.value, abort_immediately=False
            )
            # The EndFrame enters at the pipeline source and can queue behind
            # whatever stalled the bot (measured in livekit-event-wiring 5.3:
            # a hung LLM stream held it for 30 s). Bound it: past the deadline
            # the room is deleted server-side (the SIP leg gets its BYE) and
            # the pipeline cancelled.
            spawn(_force_end_after_deadline(engine, room_name, workflow_run_id))
        log_event(
            "safetynet.terminated",
            room_name=room_name,
            reason=reason,
            workflow_run_id=workflow_run_id,
            elapsed_ms=_elapsed(),
        )
        await record_call_outcome(
            engine,
            workflow_run_id,
            outcome="safetynet_terminated",
            transfer_reason="safetynet",
        )
    except Exception as e:
        logger.exception(f"mid-call safetynet failed for {room_name}: {e}")
        # The engine is too broken to end the call itself — server-side exit.
        release(workflow_run_id)
        await server_side_safetynet(
            room_name,
            "midcall_safetynet_error",
            workflow_run_id,
            settings=await _engine_settings(engine),
        )
    return None


async def _engine_settings(engine) -> "TenantSettings | None":
    """The engine's call snapshot for a last-resort exit; None (end prompt)
    when even that fails — the engine is already known to be broken."""
    try:
        return await engine.get_tenant_settings()
    except Exception as e:  # noqa: BLE001 - never raises
        logger.warning(f"engine tenant snapshot unavailable: {e!r}")
        return None


async def _interrupt_stalled_turn(engine) -> None:
    """Cut whatever holds the floor before the safetynet speaks.

    The announcements are TTSSpeakFrames queued at the pipeline source; a
    stalled LLM stream (the usual cause of ``bot_silence``) blocks them in its
    processor. An upstream ``InterruptionWorkerFrame`` bypasses the push
    queue and becomes an ``InterruptionFrame`` inside the pipeline, which
    cancels the in-flight generation. Best effort: never raises.
    """
    try:
        from pipecat.frames.frames import InterruptionWorkerFrame
        from pipecat.processors.frame_processor import FrameDirection

        await engine.task.queue_frame(
            InterruptionWorkerFrame(), FrameDirection.UPSTREAM
        )
    except Exception as e:
        logger.warning(f"safetynet interruption skipped: {e}")


SAFETYNET_END_DEADLINE_SECONDS = 10.0
SAFETYNET_END_FORCED_EVENT = "safetynet.end_forced"


async def _force_end_after_deadline(
    engine, room_name: str, workflow_run_id: Optional[int]
) -> None:
    """Explicit end within a bound when the graceful end is stuck (C4)."""
    await asyncio.sleep(SAFETYNET_END_DEADLINE_SECONDS)
    task = getattr(engine, "task", None)
    if task is None or task.has_finished():
        return
    log_event(
        SAFETYNET_END_FORCED_EVENT,
        room_name=room_name,
        reason="graceful_end_stalled",
        workflow_run_id=workflow_run_id,
    )
    from api.services.pipecat.livekit_call_events import delete_room_at_run_end

    await delete_room_at_run_end(room_name, workflow_run_id)
    try:
        # Not task.cancel(): that queues CancelFrame on the worker's push
        # queue, which is exactly what the stuck EndFrame is blocking
        # (re-review F1, reproduced). Straight into the pipeline, the way
        # the worker itself delivers InterruptionWorkerFrame.
        from pipecat.frames.frames import CancelFrame

        await task._pipeline.queue_frame(CancelFrame(reason="safetynet_end_deadline"))
    except Exception as e:
        logger.warning(f"safetynet forced cancel failed for {room_name}: {e}")


class SafetynetWatchdog(BaseObserver):
    """Pipeline observer detecting mid-call fatal conditions (S-L3-SAFETYNET).

    Fires ``on_fatal(reason)`` once per arming when any of:

    - a fatal ``ErrorFrame`` passes through the pipeline — **best effort**
      (5.1 review R7): pipecat's worker queues a ``CancelFrame`` after every
      fatal error and ``on_pipeline_error`` still ends the call with
      ``abort_immediately=True``, racing this exit. If the call is disposed
      first, ``midcall_safetynet`` only arms the forced end; if this exit gets
      there first, the cancel can cut the transfer prompt and the room
      deletion races the REFER. Either way the call ends explicitly (C4), but
      a transfer is not guaranteed. The la-only Gemini services push no fatal
      errors (design D9);
    - a non-fatal ``ErrorFrame`` calls for an exit (la-only-go-live D9): the
      STT error threshold is met, or any TTS, LLM or unclassified error —
      ``on_pipeline_error`` no longer cancels the call on these, so this is
      their only exit;
    - the bot owes a reply (a user turn ended, the call just connected and
      the greeting is due, or the idle-timeout prompt asked the LLM to speak)
      and produces no speech within the threshold.

    None of them fires while the idle hangup is in progress
    (``CallFailureState.idle_end_in_progress``, livekit_idle_farewell).

    It is re-armed (:meth:`rearm_after_transfer`) only when the safetynet
    yielded to a voice/press-0 transfer that then left the call with the AI.

    It also feeds the call's :class:`CallFailureState`: TTS errors mark TTS
    unavailable (also after firing — a prompt may be playing), the transport's
    bot-speaking frames and the caller's speech drive the bounded prompt
    playback, and transcriptions reset the STT error count.

    The silence clock only runs while a reply is owed: it arms on
    ``UserStoppedSpeakingFrame`` / ``ClientConnectedFrame`` / an
    ``LLMMessagesAppendFrame`` that runs the LLM (the idle prompt), disarms on
    ``BotStartedSpeakingFrame`` or when the user starts speaking again, and is
    suspended while a function call is in flight — an MCP ticket lookup may
    legitimately hold the floor longer than the threshold (healthy calls must
    not be transferred).

    The silence clock is idempotent across the processor hops a frame is
    observed at; error counting and playback progress dedup by frame id.
    ``on_fatal`` runs in a background task: observers are
    awaited inline on the frame path, and the safetynet does announce + SIP
    REFER network I/O that must not stall frame processing.
    """

    def __init__(
        self,
        *,
        on_fatal: Callable[[str], Awaitable[None]],
        threshold_seconds: Optional[float] = None,
        poll_seconds: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
        room_name: Optional[str] = None,
        workflow_run_id: Optional[int] = None,
        state: Optional[CallFailureState] = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._on_fatal = on_fatal
        self.state = state if state is not None else CallFailureState()
        self._room_name = room_name
        self._workflow_run_id = workflow_run_id
        # An ErrorFrame is observed once per processor hop; dedup by frame id
        # so one provider error counts once in the alert window (S-L7-OBS).
        self._seen_errors: deque = deque(maxlen=100)
        self._threshold = (
            threshold_seconds
            if threshold_seconds is not None
            else max_silence_seconds()
        )
        self._poll_seconds = poll_seconds
        self._clock = clock

        self._deadline: Optional[float] = None
        self._reply_owed = False  # survives tool-call suspension
        # Reasons dropped during the current idle hangup, in arrival order
        # (logged once each; replayed if the hangup is called off).
        self._dropped_logged: list[str] = []
        self._tool_calls: set[str] = set()
        self._fired = False
        self._stopped = False
        # Raw asyncio task on purpose: observers added via add_observer never
        # get setup(), so BaseObject.create_task has no task manager here.
        self._monitor: Optional[asyncio.Task] = None

    async def on_push_frame(self, data) -> None:
        frame = data.frame

        if self._monitor is None:
            self._monitor = asyncio.create_task(self._run_monitor())

        # ErrorFrame travels upstream; everything else we care about is downstream.
        if isinstance(frame, ErrorFrame):
            if frame.fatal:
                self._fire("fatal_error")
            elif frame.id not in self._seen_errors:
                self._seen_errors.append(frame.id)
                call_events.emit(
                    "provider.error",
                    room_name=self._room_name or "",
                    # Redact before truncating: a key cut at the limit would
                    # no longer match the redaction pattern.
                    reason=redact_secrets(str(frame.error))[:200],
                    workflow_run_id=self._workflow_run_id,
                )
                self._on_nonfatal_error(frame)
            return

        playback = self.state.playback
        if isinstance(frame, BotStartedSpeakingFrame):
            playback.note_started(frame)
        elif isinstance(frame, BotSpeakingFrame):
            playback.note_audio(frame)
        elif isinstance(frame, BotStoppedSpeakingFrame):
            playback.note_stopped(frame)
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            playback.note_user_speech(frame)
        elif isinstance(frame, (TranscriptionFrame, InterimTranscriptionFrame)):
            self.state.stt_errors.reset()

        if isinstance(frame, (ClientConnectedFrame, UserStoppedSpeakingFrame)):
            self._arm()
        elif isinstance(frame, LLMMessagesAppendFrame) and frame.run_llm:
            # The idle-timeout prompt (UserIdleHandler): the caller said
            # nothing, so no UserStoppedSpeakingFrame arms this turn, yet the
            # bot owes a reply all the same (5.1 fix review R2).
            self._arm()
        elif isinstance(frame, (BotStartedSpeakingFrame, VADUserStartedSpeakingFrame)):
            self._disarm()
        elif isinstance(frame, FunctionCallInProgressFrame):
            self._tool_calls.add(frame.tool_call_id)
            self._deadline = None  # suspended, but the reply is still owed
        elif isinstance(frame, FunctionCallResultFrame):
            self._tool_calls.discard(frame.tool_call_id)
            if not self._tool_calls and self._reply_owed:
                self._deadline = self._clock() + self._threshold

    def _on_nonfatal_error(self, frame: ErrorFrame) -> None:
        source = classify_error_source(frame)
        if source is ErrorSource.STT:
            if self.state.stt_errors.record(self._clock()):
                self._fire("stt_errors")
        elif source is ErrorSource.TTS:
            self.state.mark_tts_unavailable("TTS error")
            self._fire("tts_error")
        elif source is ErrorSource.LLM:
            self._fire("llm_error")
        else:
            self._fire("unclassified_error")

    def note_stt_connected(self) -> None:
        """An STT (re)connect; it ends a run of errors once it stays up."""
        self.state.stt_errors.connected(self._clock())

    async def rearm_after_transfer(self, engine) -> None:
        """Watch again once the transfer the safetynet yielded to has settled.

        A failed voice/press-0 transfer hands the call back to the AI; with
        the watchdog spent, a still-broken STT/LLM would then have no exit
        at all. The wait ends when the flow clears its flag or the call ends
        — a flow stuck past its settle bound ends the call itself
        (``transfer_unknown``). The AI owes the caller a word about the failed
        transfer, so the silence clock starts afresh.
        """
        while getattr(engine, "_livekit_transfer_in_progress", False):
            if self._stopped or engine.is_call_disposed():
                return
            await asyncio.sleep(self._poll_seconds)
        if self._stopped or engine.is_call_disposed():
            return
        self.state.stt_errors.reset()
        self._fired = False
        self._arm()
        if self._monitor is not None:
            self._monitor.cancel()
        self._monitor = asyncio.create_task(self._run_monitor())

    def _arm(self) -> None:
        self._reply_owed = True
        if not self._tool_calls:
            self._deadline = self._clock() + self._threshold

    def _disarm(self) -> None:
        self._reply_owed = False
        self._deadline = None

    def due(self, now: float) -> bool:
        """True when the armed silence deadline has passed (test seam)."""
        return (
            not self._fired
            and self._deadline is not None
            and not self._tool_calls
            and now >= self._deadline
        )

    @property
    def room_name(self) -> Optional[str]:
        return self._room_name

    @property
    def workflow_run_id(self) -> Optional[int]:
        return self._workflow_run_id

    def _fire(self, reason: str) -> None:
        if self._fired:
            return
        if self.state.idle_end_in_progress:
            # ccp idle-hangup-farewell D4: the idle hangup owns the call's
            # exit and bounds it itself. Dropped before ``_fired`` so the
            # watchdog is still armed if the caller speaks up and the call
            # goes on; nobody spoke, so there is no one to transfer.
            # Once per reason: the silence monitor comes back every tick.
            if reason not in self._dropped_logged:
                self._dropped_logged.append(reason)
                logger.info(f"safetynet trigger dropped during idle hangup: {reason}")
            return
        self._fired = True
        self._disarm()

        async def _run() -> None:
            try:
                await self._on_fatal(reason)
            except Exception as e:
                logger.exception(f"safetynet watchdog callback failed: {e}")

        spawn(_run())

    def begin_idle_end(self) -> None:
        """An idle hangup starts: forget triggers dropped during an earlier
        one (review round 2 R3). A hangup that a press-0 transfer took over
        never replays what it dropped, and that must not fire when a later,
        unrelated hangup is called off."""
        self._dropped_logged.clear()

    def replay_dropped_trigger(self) -> None:
        """The idle hangup was called off and the call goes on: fire once for
        an error trigger dropped meanwhile (review gate R25).

        An error is reported once and does not come again, so without this a
        call would go on with a provider that already failed (C4). The silence
        trigger is not replayed: the monitor re-evaluates it on its own.
        """
        pending = [r for r in self._dropped_logged if r != "bot_silence"]
        self._dropped_logged.clear()
        if pending:
            self._fire(pending[0])

    async def _run_monitor(self) -> None:
        while not self._fired:
            await asyncio.sleep(self._poll_seconds)
            if self.due(self._clock()):
                self._fire("bot_silence")

    async def stop(self) -> None:
        self._stopped = True
        self._fired = True
        if self._monitor is not None:
            self._monitor.cancel()
            try:
                await self._monitor
            except asyncio.CancelledError:
                pass
            self._monitor = None


async def resolve_safetynet_watchdog(
    engine, workflow_run, state: Optional[CallFailureState] = None
) -> "SafetynetWatchdog | None":
    """Build the mid-call watchdog for a LIVEKIT run, or say why it could not be.

    Split out of ``_run_pipeline_impl`` for the same reason as
    ``resolve_press0_gate``: the not-installed branch must be reachable in a
    test, and everything around the install point needs a full transport/LLM
    build to reach.

    The watchdog is C4's last line — fatal ErrorFrames and owed-reply silence
    have nothing else behind them — so "it did not install" is a fact that has
    to be visible per call (ccp#7 D3). It used to be an ``if safetynet_room:``
    with no else: no log, no event, no outcome. It is recorded here as a fact,
    not raised as an error: a LIVEKIT run without ``room_name`` is a defect in
    how the run was created (the dispatcher always writes one), the call
    itself still proceeds, and the annotation is what lets "this call had no
    safety net" be counted and traced back.

    Recorded as a **fact**, not as the call outcome (review gate #1): press-0
    hits the same condition on the same engine moments earlier and takes the
    rank-1 ``call_outcome`` slot, so a second rank-1 write here was dropped
    whenever the workflow had a transfer tool — the marker landed only on
    workflows *without* one. ``safetynet_installed=false`` under its own key
    lands unconditionally and survives whatever outcome the call then has
    (``ai_completed`` included: the call did complete, it just ran without a
    net). Key absent means installed; the normal path writes nothing.
    """
    from api.enums import WorkflowRunMode

    if not workflow_run or workflow_run.mode != WorkflowRunMode.LIVEKIT.value:
        return None

    room_name = (workflow_run.initial_context or {}).get("room_name")
    if not room_name:
        call_events.emit(
            "transfer.failed",
            room_name="",
            reason="safetynet_not_installed",
            workflow_run_id=workflow_run.id,
            transfer_reason="safetynet",
        )
        await record_call_fact(
            workflow_run.id,
            safetynet_installed=False,
            safetynet_not_installed_reason="no_room",
        )
        logger.warning(
            f"safetynet watchdog not installed: LIVEKIT run {workflow_run.id} has "
            f"no room_name in initial_context (deployment defect); the call runs "
            f"without the fatal-error / silence fallback"
        )
        return None

    async def _on_fatal(reason: str) -> None:
        outcome = await midcall_safetynet(
            engine,
            room_name=room_name,
            reason=reason,
            workflow_run_id=workflow_run.id,
            state=watchdog.state,
        )
        if outcome == "yielded":
            await watchdog.rearm_after_transfer(engine)

    watchdog = SafetynetWatchdog(
        on_fatal=_on_fatal,
        room_name=room_name,
        workflow_run_id=workflow_run.id,
        state=state,
    )
    return watchdog


class LiveKitFailureExits:
    """The la-only-go-live D9 failure exits of one call, from pipeline build to end.

    Split out of ``_run_pipeline_impl`` (5.1 review R4): the watchdog, the LLM
    gates and the STT stop must share one ``CallFailureState``, the watchdog
    must hear the STT's ``on_connected``, and ``register_event_handlers`` must
    get the watchdog (without it ``on_pipeline_error`` cancels the call on
    every ErrorFrame). Inline in ``_run_pipeline_impl`` none of this was
    reachable by a test; ``test_livekit_failure_wiring`` tests this class and
    reads ``_run_pipeline_impl``'s source to pin the two hand-offs left there
    (the gates get ``state``, the event handlers get ``watchdog``).

    Two steps, because the pipeline setup has what each needs at different
    points:

    - construction (before the pipeline is built): on a LIVEKIT, non-realtime
      run, build ``state`` and attach the STT, for ``build_pipeline``'s gates.
      Realtime pipelines have no STT to stop and no gate slot: ``state`` is
      None and the watchdog keeps a state of its own.
    - :meth:`install_watchdog` (once the task exists): build the watchdog on
      the same ``state``, add it as a task observer, and register the STT's
      ``on_connected``.
    """

    def __init__(self, workflow_run, stt, *, is_realtime: bool):
        from api.enums import WorkflowRunMode

        self._workflow_run = workflow_run
        self._stt = stt
        self.state: Optional[CallFailureState] = None
        self.watchdog: Optional[SafetynetWatchdog] = None
        if (
            workflow_run
            and workflow_run.mode == WorkflowRunMode.LIVEKIT.value
            and not is_realtime
        ):
            self.state = CallFailureState()
            self.state.attach_stt(stt)

    async def install_watchdog(self, engine, task) -> Optional[SafetynetWatchdog]:
        """Build the watchdog and wire it into the task, or return None.

        Not installed (not LIVEKIT, no ``room_name``): the reason is recorded by
        :func:`resolve_safetynet_watchdog`, and nothing is added to the task or
        registered on the STT.
        """
        watchdog = await resolve_safetynet_watchdog(
            engine, self._workflow_run, self.state
        )
        if watchdog is None:
            return None
        self.watchdog = watchdog
        task.add_observer(watchdog)
        if self._stt is not None:

            @self._stt.event_handler("on_connected")
            async def _on_stt_connected(*_args):
                watchdog.note_stt_connected()

        return watchdog


# --- reconciliation of undispatched rooms (livekit-event-wiring 設計 C) -----

RECONCILE_INTERVAL_SECONDS = 30.0
RECONCILE_MIN_AGE_SECONDS = 15.0
RECONCILE_FAILED_EVENT = "livekit.reconcile_failed"


async def reconcile_undispatched_rooms(
    lk=None, *, now: float | None = None, dedup=None, resolver=None
) -> int:
    """Hand every ``cs-`` room whose SIP caller waits with no agent to the safetynet.

    Covers a lost dispatch webhook — dograh restarting or down when the caller
    joined, a path-secret or key mismatch, a rejected signature — which would
    otherwise leave the caller in a silent room (C4). A room qualifies when it
    has a SIP participant, no ``agent-*`` participant, the caller joined more
    than ``RECONCILE_MIN_AGE_SECONDS`` ago, and the call is not claimed by the
    dispatcher (in flight or done). Claimed here before the safetynet runs, so
    a late webhook cannot dispatch the same call concurrently. One room's
    error (e.g. deleted between the two listings) skips that room only, and
    the hand-offs run concurrently so N stranded callers do not queue behind
    each other's REFER (review D-04/D-06). Returns how many rooms were handed
    off; a failed room listing propagates to the loop.
    """
    from livekit.protocol.room import ListParticipantsRequest, ListRoomsRequest

    from api.services.pipecat import livekit_dispatcher
    from api.services.pipecat.livekit_cold_transfer import SIP_KIND, livekit_api

    dedup = dedup or livekit_dispatcher.dispatch_dedup
    resolver = resolver or livekit_dispatcher.resolve_inbound_did
    now = time.time() if now is None else now

    async def _hand_off(client, room_name: str, key: str, attributes: dict) -> bool:
        try:
            # No dispatch ran, so nothing is known about the call's tenant:
            # resolve the DID again (mt-s1-tenant-settings D7).
            resolved = await livekit_dispatcher.reresolve_did(
                room_name, attributes, resolver
            )
            closing = livekit_dispatcher.closing_for(resolved)
            await dispatch_safetynet(
                room_name,
                "undispatched",
                None,
                resolved,
                closing=closing[1] if closing else None,
                lk=client,
            )
        except BaseException:
            dedup.release(key)
            raise
        dedup.commit(key)
        return True

    async with livekit_api(lk) as client:
        rooms = (await client.room.list_rooms(ListRoomsRequest())).rooms
        jobs = []
        for room in rooms:
            if not room.name.startswith(DEFAULT_ROOM_PREFIX):
                continue
            try:
                participants = (
                    await client.room.list_participants(
                        ListParticipantsRequest(room=room.name)
                    )
                ).participants
            except Exception as e:
                if getattr(e, "code", None) == "not_found":
                    continue  # the call ended between the two listings
                call_events.emit(
                    RECONCILE_FAILED_EVENT,
                    room_name=room.name,
                    reason=type(e).__name__,
                )
                continue
            if any(p.identity.startswith("agent-") for p in participants):
                continue
            caller = next((p for p in participants if p.kind == SIP_KIND), None)
            if caller is None or now - caller.joined_at < RECONCILE_MIN_AGE_SECONDS:
                continue
            key = livekit_dispatcher.dispatch_key(caller)
            if not dedup.claim(key):
                continue
            jobs.append(_hand_off(client, room.name, key, dict(caller.attributes)))
        results = await asyncio.gather(*jobs, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            logger.warning(f"reconcile hand-off failed: {type(r).__name__}: {r}")
    return sum(1 for r in results if r is True)


async def run_reconciler(interval_seconds: float = RECONCILE_INTERVAL_SECONDS) -> None:
    """Reconcile at startup and every ``interval_seconds``; never raises.

    A failed listing affects neither dispatch nor live calls: it is reported
    as an event and the next round tries again.
    """
    while True:
        try:
            await reconcile_undispatched_rooms()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            call_events.emit(
                RECONCILE_FAILED_EVENT, room_name="", reason=type(e).__name__
            )
        await asyncio.sleep(interval_seconds)


def start_reconciler() -> Optional[asyncio.Task]:
    """Start the loop in the process that receives the webhooks.

    The dispatch dedup is per process and LiveKit only posts to :8000, so a
    reconciler in another uvicorn worker could not see in-flight dispatches.
    No LiveKit configured → nothing to reconcile.
    """
    import sys

    if not os.environ.get("LIVEKIT_URL"):
        return None
    port = _uvicorn_port(sys.argv)
    webhook_port = os.environ.get("LIVEKIT_WEBHOOK_PORT", "8000")
    if port is not None and port != webhook_port:
        logger.info(
            f"undispatched-room reconciler not started on :{port} "
            f"(webhooks go to :{webhook_port})"
        )
        return None
    return spawn(run_reconciler())


def _uvicorn_port(argv: list[str]) -> str | None:
    """The ``--port`` uvicorn was started with (``--port N`` or ``--port=N``)."""
    for i, arg in enumerate(argv):
        if arg == "--port" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--port="):
            return arg.split("=", 1)[1]
    return None

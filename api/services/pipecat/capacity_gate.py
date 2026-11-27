"""AI-concurrency capacity gate (S-L9-SCALE, first vertical slice).

Admission for LIVEKIT inbound calls: the dispatcher makes a synchronous
check-and-reserve decision (primitives in :mod:`active_calls`) before creating
any run, and hands full-capacity calls to :func:`capacity_overflow` — a
background action chain that answers the caller with the L-0 answering
participant, says why, and REFERs to the human queue or ends the call
explicitly (C4, never dead air; answer-before-refer).

Config is env-only (C6 — callers can never influence the target) and
validated at startup via :func:`validate_capacity_config`, wired into the
``app.py`` lifespan next to ``validate_safetynet_config``: a malformed
overflow target must stop boot, not surface on the first full-capacity call.
"""

import asyncio
import os
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from loguru import logger

from api.services.observability import call_events
from api.services.pipecat.livekit_transfer_flow import (
    TransferDecision,
    resolve_transfer_decision,
    valid_destination,
)

if TYPE_CHECKING:
    from api.services.ccp.tenant_settings import TenantSettings

DEFAULT_MAX_CONCURRENT_CALLS = 6
# Flood valve (security F4): beyond this many in-flight overflow actions the
# chain skips polling/REFER and deletes the room outright, bounding the
# fan-out of poll + REFER work a burst can pin on the process.
DEFAULT_MAX_INFLIGHT_OVERFLOW = 8

# Premium-rate destination prefixes rejected at startup (C6). The overflow
# target auto-REFERs every caller while the gate is full, so a poisoned or
# fat-fingered value has toll-fraud blast radius beyond what shape validation
# catches. A guard, not an allowlist: 1-900/1-976 (NANP premium) and 886-204
# (Taiwan premium voice). Digit form, compared after stripping any leading
# ``+``, so a sip user expressing the number without ``+`` is caught too —
# the cost is that a bare PBX extension like ``sip:1900@pbx`` is refused at
# boot and needs renaming, a loud and cheap failure next to silent toll fraud.
#
# This list is duplicated in the platform repo's ``deploy/preflight.sh`` §7c
# (deployment-time check on the same two env vars). There is no shared carrier
# across the repo boundary, and the drift is asymmetric: a prefix added here
# but not there leaves preflight green while this module refuses to boot, and
# the entrypoint script aborts with "dograh-api not ready in time" with the
# real reason buried in the container log. Adding a prefix there but not here
# only over-blocks. **Add new prefixes to both, in the same change.**
PREMIUM_RATE_PREFIXES = ("1900", "1976", "886204")

# Stage bounds the overflow chain's wall-clock limit is derived from
# (answer-before-refer D5). REFER: livekit-api 1.2.1 treats a transfer as a
# dial — client timeout = 30 s ring + 2 s; task 0.4 measured the server's 408
# for an unresponsive REFER target at 30.0 s. Delete: the API's 10 s total.
OVERFLOW_GATE_PROBE_SECONDS = 2.0
OVERFLOW_POLL_SECONDS = 3.0
OVERFLOW_REFER_SECONDS = 32.0
OVERFLOW_DELETE_SECONDS = 10.0


def overflow_action_timeout() -> float:
    """Wall-clock bound on one overflow action chain: gate probe + poll + the
    answering participant's hard cap (both prompts included) + REFER + delete.

    A hung LiveKit call must not pin its room in the guard set and its
    flood-valve slot forever — but the bound must not undercut the stages it
    covers either, or an answered call is cut mid-prompt by our own timer.
    """
    from api.services.pipecat.livekit_answer import hard_cap_seconds

    return (
        OVERFLOW_GATE_PROBE_SECONDS
        + OVERFLOW_POLL_SECONDS
        + hard_cap_seconds()
        + OVERFLOW_REFER_SECONDS
        + OVERFLOW_DELETE_SECONDS
    )


# Rooms with an overflow action currently in flight. An in-progress guard, NOT
# a permanent fired-set (security F1): room names used to repeat across calls
# (``cs-{call.to}``); they are randomized now (``cs-_<dialed>_<random>``,
# livekit-event-wiring), but a permanent latch would still be wrong if a rule
# ever drops the randomness — preflight rejects that, this guard does not rely
# on it. Safe
# here because the chain always terminates in transferred-or-deleted — there
# is no failure-retry loop to guard against. Naturally bounded by the number
# of concurrent overflows.
_overflow_in_progress: set[str] = set()


def max_concurrent_calls() -> int:
    """The LIVEKIT admission limit; 0 disables the gate."""
    raw = (os.environ.get("LIVEKIT_MAX_CONCURRENT_CALLS") or "").strip()
    return int(raw) if raw else DEFAULT_MAX_CONCURRENT_CALLS


def max_inflight_overflow() -> int:
    raw = (os.environ.get("CAPACITY_OVERFLOW_MAX_INFLIGHT") or "").strip()
    return int(raw) if raw else DEFAULT_MAX_INFLIGHT_OVERFLOW


def env_overflow_transfer_to() -> str | None:
    """The first tenant's env default overflow target, for boot validation.

    ``CAPACITY_OVERFLOW_TRANSFER_TO`` when set, else the env fallback queue —
    the two nearly always point at the same human queue, and reusing it
    avoids a second env var that silently drifts. Calls never read this: they
    use :func:`overflow_transfer_to` on the call's tenant snapshot, whose env
    layer (first tenant only) carries the same values (mt-s1-tenant-settings
    D7).
    """
    value = (os.environ.get("CAPACITY_OVERFLOW_TRANSFER_TO") or "").strip()
    if value:
        return value
    from api.services.pipecat.livekit_safetynet import env_fallback_queue

    return env_fallback_queue()


def overflow_transfer_to(settings: "TenantSettings | None") -> str | None:
    """The call tenant's overflow REFER target: its explicit overflow value,
    else the same tenant's fallback queue; None without a snapshot (D7)."""
    return settings.overflow_transfer_to() if settings is not None else None


def _legacy_premium_candidates(destination: str) -> tuple[str, ...]:
    """Parser-free candidates: **every** ``@``-separated part, scheme stripped.

    The fallback for both cases where ``parse_refer_uri`` gives us nothing —
    parser unmounted, or parser mounted and the value unparseable. See
    ``_premium_rate``.

    The pre-W2a version of this took the ``sip:`` **user part only**
    (``split("@", 1)[0]``), which is issue #4. Review M-4 caught that keeping
    it verbatim opened two holes at once on the same input: a value with a
    second ``@`` is exactly what the shared parser refuses, so
    ``sip:queue@x@886204.example`` fell through to a check that then looked at
    ``queue`` and shrugged at the premium host behind it.

    Splitting on every ``@`` needs no parser and is strictly more blocking
    than what it replaces, which is the only safe direction for a guard: the
    cost of a false positive is a loud boot refusal on a renameable value,
    the cost of a false negative is toll fraud on every overflowed call. Ports
    and URI cruft do not interfere — the comparison is ``startswith`` against
    digit prefixes.
    """
    value = destination.strip()
    for scheme in ("tel:", "sip:", "sips:"):
        if value.lower().startswith(scheme):
            value = value[len(scheme) :]
            break
    return tuple(part.lstrip("+") for part in value.split("@") if part) or ("",)


def _premium_rate(destination: str) -> bool:
    """True if ``destination`` matches a premium-rate prefix (toll-fraud guard).

    The candidates come from the shared parser (W2a): for ``sip:`` that is the
    user part **and the host**. The old logic only looked at the user part, so
    ``sip:queue@886204.example`` was unguarded — and the host is what actually
    gets dialled (issue #4).

    **Falls back to a parser-free scan when the parser is not mounted**, with a
    high-signal log. That fallback checks every ``@``-separated part rather
    than the pre-W2a user part alone, so it is strictly *more* blocking than
    what shipped before W2a — never less. Raising instead would take
    ``validate_capacity_config`` down at startup, i.e. a missing ``-v`` would
    stop the platform answering the phone at all. The narrower failure is the
    right one here; the write path (``TransferCallConfig.validate_destination``)
    makes the opposite choice for the opposite reason. Both are registered as
    residual R-O.
    """
    from api.services.platform_scope import (
        PlatformArtifactMissing,
        log_artifact_missing,
        parse_refer_uri,
    )

    try:
        parsed = parse_refer_uri(destination)
    except PlatformArtifactMissing as exc:
        log_artifact_missing("capacity_gate._premium_rate", exc)
        logger.error(
            "premium-rate guard degraded to a parser-free scan of every "
            "@-separated part; host normalisation and the shape rule are NOT "
            "applied until the mount is restored"
        )
        candidates = _legacy_premium_candidates(destination)
    else:
        # Unparseable values still get scanned rather than given a free pass:
        # shape rejection happens elsewhere, and this guard must not be the
        # layer that under-blocks. Review M-4: the unparseable set is not
        # random, it is precisely the shapes the parser refuses — multiple
        # ``@`` among them — so a fallback that stopped at the first ``@``
        # here was under-blocking exactly where the shape was most suspect.
        candidates = (
            parsed.premium_candidates()
            if parsed.ok
            else _legacy_premium_candidates(destination)
        )
    return any(c.startswith(PREMIUM_RATE_PREFIXES) for c in candidates)


def destination_problem(value: str) -> str | None:
    """Shape then premium-rate check for an auto-REFER target; None == usable.

    Returns ``"shape"`` (not ``tel:+E164``/``sip:user@host``) or ``"premium"``
    (matches ``PREMIUM_RATE_PREFIXES``). The boot validators for the safetynet
    fallback queue and the overflow target and the write-time tenant settings
    validator (mt-s1-tenant-settings 2.3) all call this one function, so the
    two enforcement points cannot drift. Returns a code, never the value.
    """
    if not valid_destination(value):
        return "shape"
    if _premium_rate(value):
        return "premium"
    return None


def validate_capacity_config() -> None:
    """Fail loudly at startup on malformed capacity config (security F8).

    Mirrors ``validate_safetynet_config``: the overflow path has no engine and
    no call-time validation hook, so a bad limit or target must stop boot.
    """
    raw_limit = (os.environ.get("LIVEKIT_MAX_CONCURRENT_CALLS") or "").strip()
    if raw_limit:
        try:
            limit = int(raw_limit)
        except ValueError as e:
            raise RuntimeError(
                f"LIVEKIT_MAX_CONCURRENT_CALLS is not an integer: {raw_limit!r}"
            ) from e
        if limit < 0:
            raise RuntimeError(
                f"LIVEKIT_MAX_CONCURRENT_CALLS must be >= 0, got {limit}"
            )
        if limit == 0:
            logger.info(
                "LIVEKIT_MAX_CONCURRENT_CALLS=0; capacity gate disabled "
                "(dispatch behaves exactly as before the gate)"
            )

    raw_inflight = (os.environ.get("CAPACITY_OVERFLOW_MAX_INFLIGHT") or "").strip()
    if raw_inflight:
        try:
            inflight = int(raw_inflight)
        except ValueError as e:
            raise RuntimeError(
                f"CAPACITY_OVERFLOW_MAX_INFLIGHT is not an integer: {raw_inflight!r}"
            ) from e
        if inflight <= 0:
            raise RuntimeError(
                f"CAPACITY_OVERFLOW_MAX_INFLIGHT must be > 0, got {inflight}"
            )

    explicit = (os.environ.get("CAPACITY_OVERFLOW_TRANSFER_TO") or "").strip()
    if explicit and destination_problem(explicit) == "shape":
        raise RuntimeError(
            f"CAPACITY_OVERFLOW_TRANSFER_TO {explicit!r} is not tel:+E164 or "
            "sip:user@host"
        )
    # Guard the *effective* target: the safetynet fallback carries the same
    # auto-REFER blast radius when it is what overflow will actually dial.
    effective = env_overflow_transfer_to()
    if effective is not None and _premium_rate(effective):
        raise RuntimeError(
            f"capacity overflow target {effective!r} matches a premium-rate "
            f"prefix {PREMIUM_RATE_PREFIXES}; refusing to boot"
        )
    if effective is None:
        logger.warning(
            "Neither CAPACITY_OVERFLOW_TRANSFER_TO nor SAFETYNET_FALLBACK_QUEUE "
            "is set; full-capacity calls will be ended explicitly (room delete)"
        )


def _workflow_graph(workflow):
    """The node graph a run of ``workflow`` would execute, for the tool lookup.

    ``find_transfer_call_config`` walks ``graph.nodes``; the DB ``WorkflowModel``
    has no such attribute. Passing the model made every lookup raise
    ``AttributeError`` and degrade to "unconfigured" — hours open, health
    unchecked — since S-L9 (answer-before-refer review H1). Harmless while an
    unanswered overflow REFER could never succeed; not once it can. Same
    definition choice as run creation: released, else current, else the
    legacy column.
    """
    from api.services.workflow.dto import ReactFlowDTO
    from api.services.workflow.workflow_graph import WorkflowGraph

    definition = workflow.released_definition or workflow.current_definition
    workflow_json = (
        definition.workflow_json
        if definition is not None
        else workflow.workflow_definition
    )
    return WorkflowGraph(
        ReactFlowDTO.model_validate(workflow_json),
        skip_instance_constraints_for={"trigger"},
    )


async def _gate_allows(
    workflow_id: int, organization_id: int, now: datetime, *, settings=None
) -> bool:
    """營運中 ∧ 隊列健康 — the same composed verdict ``execute_cold_transfer``
    uses (``resolve_transfer_decision``, single truth, security F7).

    Inputs come from the workflow's ``transfer_call`` tool config (shared
    lookup). A failed lookup degrades to "unconfigured" — open hours, health
    unchecked — matching the in-call gate's unset semantics.

    **Two corrections from the platform review gate (2026-09-04):**

    *L-23 — "the tool row is gone" no longer lands here.* The finding was that
    removing ``transfer_call`` from the node graph made the lookup return
    ``None``, so ``config or {}`` reached ``queue_is_healthy({})`` and its
    ``if not url: return True`` **fail-open** REFERed every capacity-rejected
    caller into a possibly dead queue with the schedule gate off as well.
    Since F-11 the lookup returns the deployment-layer config whenever the
    deployment declares a destination, so that path now arrives here *with*
    the health keys and the gate actually runs.

    *The warning was not an ops signal.* ``logger.warning`` is a shape, not a
    route (the same mistake F-12 fixed for the config events). What remains
    reachable here is a genuine lookup failure — DB down, ORM error — and it
    still degrades open, which is the right call for a background overflow
    path. It now says so through the alert dispatcher instead of only loguru.
    """
    from api.db import db_client
    from api.services.pipecat.transfer_call_config import (
        find_transfer_call_config,
        transfer_config_defective,
        transfer_tool_absent,
    )

    config: dict | None = None
    # Why the lookup produced nothing, when it did — so the log below never
    # calls an unresolved lookup a workflow choice (review gate #3): a missing
    # workflow row or a workflow without an organization is a defect on the
    # path that REFERs capacity-rejected callers, not "no transfer tool".
    unresolved: str | None = None
    try:
        workflow = await db_client.get_workflow(
            workflow_id, organization_id=organization_id
        )
        if workflow is None:
            unresolved = (
                f"workflow {workflow_id} not found in organization {organization_id}"
            )
        elif not workflow.organization_id:
            unresolved = f"workflow {workflow_id} has no organization"
        else:
            # The deployment layer is the dispatch-resolved tenant's
            # (mt-s1-tenant-settings D3 ④): ``settings`` is the snapshot the
            # overflow chain loaded for ``ResolvedDid.organization_id``.
            config = await find_transfer_call_config(
                _workflow_graph(workflow), workflow.organization_id, settings=settings
            )
    except Exception as e:
        unresolved = f"lookup failed ({type(e).__name__})"
    if unresolved is not None:
        # All three sources emit, not just the exception (round-2 M5): a
        # log-only branch is indistinguishable from "all is well" on the
        # subscription surface, and every one of these degrades the gate open.
        from api.services.pipecat.transfer_call_config import _config_event

        _config_event(
            "transfer.config_unvalidatable",
            f"transfer.config_unvalidatable: capacity gate config unresolved "
            f"({unresolved}); degrading to unconfigured — hours open, "
            f"queue health unchecked, overflow will REFER (platform review L-23)",
            field="schedule",
        )
    # ccp#7 D5: ``None`` (no transfer tool, no deployment destination) and a
    # defective dict (tool present, destination blanked by the lookup) both
    # gate on whatever schedule / health keys exist — destination is not an
    # input here, overflow dials the env target — but they are not the same
    # fact and must not share a log line. The defective case already emitted
    # ``transfer.config_rejected`` inside the lookup; the failed-lookup case
    # emitted above.
    if unresolved is not None:
        logger.warning(
            f"capacity gate: transfer config unresolved ({unresolved}); degrading "
            f"to unconfigured (hours open, health unchecked) — defect, not a choice"
        )
    elif transfer_tool_absent(config):
        logger.info(
            "capacity gate: workflow has no transfer_call tool; unconfigured "
            "(hours open, health unchecked) — workflow choice, not a defect"
        )
    elif transfer_config_defective(config):
        logger.info(
            "capacity gate: transfer_call config present but destination invalid "
            "(deployment defect, already reported); gating on schedule/health only"
        )
    config = config or {}

    decision = await resolve_transfer_decision(
        config.get("schedule"), None, now, config
    )
    return decision is TransferDecision.REFER


async def capacity_overflow(
    room_name: str,
    *,
    active: int,
    limit: int,
    workflow_id: int,
    organization_id: int,
    lk=None,
    now: datetime | None = None,
) -> None:
    """Background action chain for a capacity-rejected call. Never raises.

    guard → flood valve → target → 營運中 ∧ 隊列健康 gate → wait for the SIP
    caller → :func:`answer_then_exit` (transfer prompt + REFER when the target
    is set and the gate passes, end prompt otherwise). The flood valve and a
    missing caller delete the room without answering. Emits exactly one
    ``capacity.rejected`` per rejection with the final outcome; a redelivered
    dispatch trigger (the SIP caller's ``participant_joined``) blocked by the
    guard emits nothing.
    """
    if room_name in _overflow_in_progress:
        logger.info(
            f"capacity overflow already in flight for {room_name}; "
            "skipping redelivered trigger"
        )
        return
    flood = len(_overflow_in_progress) >= max_inflight_overflow()
    _overflow_in_progress.add(room_name)

    outcome = "terminated"
    reason = "unknown"

    async def _act() -> tuple[str, str]:
        from api.services.pipecat.livekit_cold_transfer import (
            livekit_api,
            wait_for_sip_participant,
        )
        from api.services.pipecat.livekit_safetynet import (
            answer_then_exit,
            delete_room,
        )

        async with livekit_api(lk) as client:
            if flood:
                # Not answered: the valve exists to stop adding load, and the
                # answering participant is load (one PeerConnection).
                await delete_room(room_name, client)
                return "terminated", "overflow_flood"
            from api.services.ccp.tenant_settings import load_tenant_settings

            # One snapshot for this rejected call (D6), for the tenant the
            # dispatcher resolved from the DID (``ResolvedDid.organization_id``).
            settings = await load_tenant_settings(organization_id)
            destination = overflow_transfer_to(settings)
            end_reason = None
            if destination is None:
                end_reason = "no_target"
            elif not await _gate_allows(
                workflow_id,
                organization_id,
                now or datetime.now(timezone.utc),
                settings=settings,
            ):
                destination, end_reason = None, "gate_closed"
            identity = await wait_for_sip_participant(room_name, lk=client)
            if identity is None:
                await delete_room(room_name, client)
                return "terminated", "no_sip_caller"
            exit_ = await answer_then_exit(
                room_name,
                client=client,
                identity=identity,
                destination=destination,
                reason="capacity_overflow",
            )
            if exit_.kind == "transferred":
                return "transferred", "capacity"
            if exit_.kind == "caller_left":
                return "terminated", "caller_left"
            if exit_.refer_reason is not None:
                return "terminated", exit_.refer_reason
            if exit_.kind == "answer_failed":
                return "terminated", f"answer_{exit_.stage}"
            return "terminated", end_reason

    try:
        # A hung LiveKit call must not pin this room's guard entry and its
        # flood-valve slot forever — bound the whole chain, then take the
        # recovery-delete leg like any other failure. An answered call was
        # already deleted by answer_then_exit's shielded finally when the
        # timeout cancelled it; this delete covers the pre-answer stages and
        # sees ``not_found`` otherwise.
        outcome, reason = await asyncio.wait_for(
            _act(), timeout=overflow_action_timeout()
        )
    except Exception as e:
        logger.exception(f"capacity overflow failed for {room_name}: {e}")
        reason = (
            "overflow_timeout"
            if isinstance(e, asyncio.TimeoutError)
            else "overflow_error"
        )
        try:
            from api.services.pipecat.livekit_cold_transfer import livekit_api
            from api.services.pipecat.livekit_safetynet import delete_room

            async with livekit_api(lk) as client:
                await delete_room(room_name, client)
        except Exception:
            logger.warning(f"capacity overflow could not delete room {room_name}")
    finally:
        _overflow_in_progress.discard(room_name)
        call_events.emit(
            "capacity.rejected",
            room_name=room_name,
            reason=reason,
            active=active,
            limit=limit,
            outcome=outcome,
        )

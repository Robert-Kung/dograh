"""Key-event alerting over a configurable webhook (S-L7-OBS).

Immediate events fire one alert each; ``provider.error`` is aggregated in a
Redis sliding window so a flapping provider produces one summary instead of a
storm. Delivery is fire-and-forget: a broken webhook must never affect call
handling (C4 spirit). With ``OBS_ALERT_WEBHOOK_URL`` unset, alerting is
silently disabled — events still land in the structured log.

The payload is Slack incoming-webhook shaped (``{"text": ...}``), which most
webhook receivers accept.
"""

import os

from loguru import logger

from api.services.ccp import smoke
from api.utils.background import spawn

IMMEDIATE_EVENTS = {
    "safetynet.triggered",
    "safetynet.transfer_failed",
    "safetynet.terminated",
    # The graceful end after a failed safetynet transfer was stuck past its
    # deadline (hung LLM); the room was deleted server-side.
    "safetynet.end_forced",
    # The idle hangup's goodbye did not play: a silent hangup (C4). The
    # watchdog stands down during the idle hangup, so no safetynet.triggered
    # accompanies it — this is the only signal.
    "safetynet.idle_farewell_unplayed",
    "transfer.failed",
    # The run ended but its room could not be deleted: the caller may be left
    # on a silent SIP leg until the trunk's max_call_duration (C4).
    "livekit.room_delete_failed",
    # A signature failure on the dograh webhook path: the path secret was
    # right, so calls are not being dispatched (key drift) or someone inside
    # the deployment is forging. Already folded to one per minute at source.
    "livekit.webhook_rejected",
    # The deployment-config verdict (platform review gate F-12). It was
    # previously only ``logger.bind(call_event=...)`` -- which is the event's
    # *shape*, not its *path*: nothing outside IMMEDIATE/WINDOWED ever reaches
    # notify(), so "we log loudly" meant "loudly, to a container log nobody is
    # grepping". That is load-bearing: ``deploy_config_unverified`` is the whole
    # compensation for not blocking boot when the canon cannot be read.
    #
    # **It is not boot-only** (platform gate2 H-4 / F-42 -- the earlier comment
    # here said "fire once per process start, so immediate cannot storm", and
    # the same batch of commits made that false): the call-time revalidation
    # re-derives the verdict on **every call, per transfer tool**, and
    # ``load_feature_scope`` has no negative cache for a missing file. One
    # forgotten ``-v`` -> boot deliberately continues (D-A5) -> one IMMEDIATE
    # alert per call -> the webhook rate-limits -> ``safetynet.triggered`` and
    # ``transfer.failed`` are dropped along with it. So it stays immediate
    # (the first occurrence must page) but is deduplicated per process per
    # text: see IMMEDIATE_ONCE_PER_PROCESS.
    "transfer.deploy_config_unverified",
    # answer-before-refer D7: the answering participant failed at a stage
    # (except caller_left -- see IMMEDIATE_EXEMPT), or its prompts failed boot
    # validation and every engine-free exit is back to an unexplained hangup.
    "answer.failed",
    "answer.disabled",
    # r3b-open-close-toggle: the console business-hours lookup URL cannot be
    # derived from the queue health URL (unset, or path not ``…/internal/health``)
    # — a deployment defect, emitted once per process at source, so a sliding
    # window would never reach its threshold. Once-per-process here as well.
    "hours.override_unconfigured",
}

# (event, stage) pairs that stay log-only although the event is immediate:
# the caller hanging up during the prompt is not an incident.
IMMEDIATE_EXEMPT = {("answer.failed", "caller_left")}

# Immediate events whose text is re-derived on a per-call path and would
# otherwise repeat identically for every call: send each distinct text once
# per process. The boot-time verdict and the call-time verdict have different
# texts, so both still page once; a *new* problem pages again; the same
# problem does not storm. A process restart (the only thing that changes the
# mounts) resets the set naturally.
IMMEDIATE_ONCE_PER_PROCESS = {
    "transfer.deploy_config_unverified",
    "hours.override_unconfigured",
}
_sent_once: set[str] = set()


def reset_once_per_process() -> None:
    """Forget which once-per-process texts were sent. Tests only."""
    _sent_once.clear()


# trust.violation is windowed, not immediate: one occurrence may be a benign
# LLM formatting slip; repetition is the attack signal (S-L8-TRUST).
# transfer.unavailable is windowed too: a queue outage emits once per call,
# so an outage should page as one summary, not a storm (S-L5-QUEUE M3).
# capacity.rejected: full-capacity rejections arrive in batches by nature,
# so per-call alerts would storm (S-L9-SCALE D4).
# transfer.config_rejected is windowed, not immediate: a bad deployment value
# is re-detected on *every* call, so per-call alerts would storm exactly when
# the operator is least able to read them (platform review gate F-12).
# transfer.config_unvalidatable is windowed for the same reason (gate2 H-4):
# every emit point is per call -- the shared parser missing at call time, the
# capacity gate's DB lookup failing (platform review L-23) -- and a Postgres
# blip during a burst would otherwise page once per capacity check.
WINDOWED_EVENTS = {
    "provider.error",
    "trust.violation",
    "transfer.unavailable",
    "capacity.rejected",
    "transfer.config_rejected",
    "transfer.config_unvalidatable",
    # The undispatched-room reconciler retries every 30 s; a LiveKit outage
    # should page as one summary, not every round.
    "livekit.reconcile_failed",
    # Concurrency limit of the answering participant: a burst of unmapped-DID
    # calls or a reconcile sweep after a restart arrives in batches.
    "answer.saturated",
    # kb-service D4: an mcp tool refused by the fixed-definition check. It is
    # re-detected on every call, so windowed like transfer.config_rejected.
    "scope.restricted_tool_denied",
    # r3b-open-close-toggle: the console business-hours lookup failed and the
    # gate fell back to the weekly schedule. Failures are cached one TTL, so a
    # queue outage emits once per TTL — one summary, not one page per call.
    "hours.override_unavailable",
    # r3b-closed-greeting E7: the closed-hours text did not play, or the
    # Gemini Live synthesis was unavailable. Neither ends the call (it answers
    # as usual, or the safetynet takes a TTS error), so one occurrence is not
    # an unexplained hangup; repetition is the signal. greeting.closed_applied
    # is in neither set: a structured log line only.
    "greeting.closed_unplayed",
    "greeting.closed_synth_failed",
    # line-missed-call-push D3: a background call-marker write timed out or
    # failed. A DB outage fails it once per call, so per-call alerts would
    # storm; the lost markers are what the summary reports.
    "call_fact.write_failed",
}

_redis = None


def webhook_url() -> str | None:
    return (os.environ.get("OBS_ALERT_WEBHOOK_URL") or "").strip() or None


def window_seconds() -> int:
    return int(os.environ.get("OBS_ERROR_WINDOW_SECONDS", 300))


def threshold() -> int:
    return int(os.environ.get("OBS_ERROR_THRESHOLD", 3))


def log_alert_startup_status() -> None:
    if webhook_url() is None:
        logger.info(
            "OBS_ALERT_WEBHOOK_URL not set; call alerting disabled "
            "(structured events still logged)"
        )


def notify(event: str, fields: dict) -> None:
    """Route one structured event to the alert channel; cheap and never raises."""
    url = webhook_url()
    if url is None:
        return
    if event in IMMEDIATE_EVENTS:
        if (event, fields.get("stage")) in IMMEDIATE_EXEMPT:
            return
        if _suppressed_for_smoke(event, fields):
            return
        text = _format(event, fields)
        if event in IMMEDIATE_ONCE_PER_PROCESS:
            if text in _sent_once:
                return
            _sent_once.add(text)
        spawn(_send(url, text))
    elif event in WINDOWED_EVENTS:
        if _suppressed_for_smoke(event, fields):
            return
        spawn(_count_and_alert(url, event, fields))


def _suppressed_for_smoke(event: str, fields: dict) -> bool:
    """Smoke-call events stay log-only (local-deploy-sip-smoke D8): never sent,
    never counted, never recorded as sent-once.

    Recognised by the room name the smoke dispatch rule gives (D2 r2).
    """
    room_name = fields.get("room_name")
    if not smoke.is_smoke_room(room_name):
        return False
    logger.bind(call_event=event, smoke=True, room_name=room_name).info(
        f"alert suppressed for smoke room: {event} room={room_name}"
    )
    return True


def _format(event: str, fields: dict) -> str:
    parts = [f"[{event}]"]
    for key in (
        "room_name",
        "field",
        "reason",
        "stage",
        "transfer_reason",
        "workflow_run_id",
        "elapsed_ms",
        "tool_name",
        "param",
        "active",
        "limit",
        "outcome",
        # host:port of the queue a lookup failed against (hours.override_*)
        "target",
        # the marker whose write failed (call_fact.write_failed)
        "fact",
    ):
        value = fields.get(key)
        if value is not None:
            parts.append(f"{key}={value}")
    return " ".join(parts)


async def _send(url: str, text: str) -> None:
    try:
        import httpx

        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(url, json={"text": text})
    except Exception as e:
        logger.warning(f"alert webhook send failed: {e}")


async def _get_redis():
    global _redis
    if _redis is None:
        import redis.asyncio as aioredis

        _redis = aioredis.from_url(os.environ["REDIS_URL"])
    return _redis


async def _count_and_alert(url: str, event: str, fields: dict) -> None:
    try:
        r = await _get_redis()
        key = f"obs:alert:{event}"
        count = await r.incr(key)
        if count == 1:
            await r.expire(key, window_seconds())
        if count == threshold():
            # Exactly-at-threshold: INCR is atomic, so precisely one concurrent
            # caller sees this value — no duplicate summaries. Reset so the
            # next burst starts a fresh window.
            await r.delete(key)
            await _send(
                url,
                f"[{event}] {count} occurrences within {window_seconds()}s "
                f"(latest: {_format(event, fields)})",
            )
    except Exception as e:
        logger.warning(f"alert window counting failed: {e}")

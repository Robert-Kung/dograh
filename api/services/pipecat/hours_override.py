"""Console business-hours override lookup for the transfer gate (r3b-open-close-toggle).

The platform console (queue service) holds a deployment-wide suspension and
per-date exceptions; this module asks it, once per transfer verdict, whether
either currently says open or closed. The weekly schedule stays in the tool
config — the queue does not know it, so it answers three values:

- ``open`` / ``closed`` -> the schedule dimension follows the console;
- ``none`` -> no override, the weekly schedule decides (unchanged behavior).

Semantics (spec ``livekit-cold-transfer`` 〈營運時間閘門（共用）〉, design E4):

- The URL is **derived** from ``queueHealthUrl`` (already through the deploy-time
  scheme/host allowlist): its path must end with ``/internal/health``, which is
  replaced by ``/internal/business-hours``; query and fragment are dropped. No
  new env, no new allowlisted value that could send the token elsewhere.
- Same credential, timeout and TTL keys as the health probe, with the same
  hard caps (``queue_health._bounded_seconds``); ``asyncio.wait_for`` makes the
  timeout a total budget.
- The answer is untrusted input: redirects are not followed, the body is read
  as a stream and abandoned past :data:`MAX_BODY_BYTES`, and anything but a
  200 JSON object with a known ``state`` is a failure. Only ``state`` is read;
  ``source``/``until`` never reach a log line.
- **Any failure means "no opinion"** (``None``): the weekly schedule decides
  (D3 — a console outage must neither block nor open every transfer). The
  failure emits ``hours.override_unavailable`` and, like a success, is cached
  for one TTL, so an outage costs one probe and one event per TTL, not per call.
- Never raises.
"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

from loguru import logger

from api.services.pipecat.queue_health import (
    DEFAULT_CACHE_TTL_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_CACHE_TTL_SECONDS,
    MAX_TIMEOUT_SECONDS,
    _bounded_seconds,
    _log_target,
    _text,
)

HEALTH_PATH = "/internal/health"
OVERRIDE_PATH = "/internal/business-hours"
# The real answer is ~80 bytes; anything near this is not the queue talking.
MAX_BODY_BYTES = 4096

_STATES = {"open", "closed", "none"}

# derived url -> (expires_at_monotonic, verdict); verdict None == no opinion
_cache: dict[str, tuple[float, str | None]] = {}
# derived url -> the in-flight lookup's future (single-flight): concurrent
# verdicts on a cache miss share one probe and one failure event.
_inflight: dict[str, asyncio.Future] = {}
# hours.override_unconfigured is a deployment defect: one event per process
# per reason (``unconfigured`` and ``path_mismatch`` are different defects).
_unconfigured_sent: set[str] = set()


class OverrideProbeFailed(Exception):
    """A classified probe failure; ``reason`` is the event's reason code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def derive_url(health_url: str) -> str | None:
    """``…/internal/health`` -> ``…/internal/business-hours``; None if the path
    does not fit. Query and fragment are dropped. Never raises."""
    try:
        parts = urlsplit(health_url)
    except ValueError:
        return None
    if not parts.path.endswith(HEALTH_PATH):
        return None
    path = parts.path[: -len(HEALTH_PATH)] + OVERRIDE_PATH
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def parse_body(body: bytes) -> str:
    """Strict shape check of the queue's answer; returns ``state``."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise OverrideProbeFailed("bad_response") from None
    if not isinstance(data, dict):
        raise OverrideProbeFailed("bad_response")
    state = data.get("state")
    if not isinstance(state, str) or state not in _STATES:
        raise OverrideProbeFailed("bad_response")
    return state


async def _http_probe(url: str, token: str, timeout: float, *, transport=None) -> str:
    """GET the derived URL; returns ``open``/``closed``/``none`` or raises
    :class:`OverrideProbeFailed`. ``transport`` is a test seam."""
    import httpx

    # identity only: a compressed answer would be inflated past the byte cap
    # by the client before we could count it, so it is refused instead.
    headers = {"Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with (
            httpx.AsyncClient(
                timeout=timeout, follow_redirects=False, transport=transport
            ) as client,
            client.stream("GET", url, headers=headers) as response,
        ):
            # 3xx included: a redirect is never followed (design E4).
            if response.status_code != 200:
                raise OverrideProbeFailed("http_status")
            content_type = response.headers.get("content-type", "").lower()
            if "application/json" not in content_type:
                raise OverrideProbeFailed("bad_response")
            encoding = response.headers.get("content-encoding", "").strip().lower()
            if encoding and encoding != "identity":
                raise OverrideProbeFailed("bad_response")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BODY_BYTES:
                    # Abandon the stream: never buffer an unbounded answer.
                    raise OverrideProbeFailed("bad_response")
    except httpx.TimeoutException:
        raise OverrideProbeFailed("timeout") from None
    except httpx.HTTPError:
        raise OverrideProbeFailed("unreachable") from None
    return parse_body(bytes(body))


# Indirection the test suite's autouse fixture replaces (no network by default).
_default_probe: Callable[[str, str, float], Awaitable[str]] = _http_probe


def _classify(exc: BaseException) -> str:
    if isinstance(exc, OverrideProbeFailed):
        return exc.reason
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    return "unreachable"


def _emit(event: str, room_name: str, reason: str, **extra) -> None:
    try:
        from api.services.observability import call_events

        call_events.emit(event, room_name=room_name, reason=reason, **extra)
    except Exception as e:  # noqa: BLE001 - observability never breaks C4
        logger.warning(f"{event} emit failed: {type(e).__name__}")


def _report_unconfigured(reason: str) -> None:
    """Deployment defect: structured event + alert, once per process.

    Not through ``call_events.emit``: like the other config-layer events
    (``transfer_call_config._config_event``) this is a fact about the
    deployment, not about the call that happened to notice it first — a room
    name would make the once-per-process alert text say which call, which is
    noise. ``room_name`` stays None so the alert text is stable.
    """
    if reason in _unconfigured_sent:
        return
    _unconfigured_sent.add(reason)
    event = "hours.override_unconfigured"
    fields = {"room_name": None, "reason": reason}
    logger.bind(call_event=event, **fields).error(
        f"{event} reason={reason}: console business-hours lookup URL cannot be "
        "derived from queueHealthUrl; suspension / exception days are ignored, "
        "the weekly schedule alone decides"
    )
    try:
        from api.services.observability import alerts

        alerts.notify(event, fields)
    except Exception as e:  # noqa: BLE001 - alerting never breaks C4
        logger.warning(f"{event} alert dispatch failed: {type(e).__name__}")


async def console_override(
    config: dict | None,
    *,
    room_name: str = "",
    probe: Callable[[str, str, float], Awaitable[str]] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> str | None:
    """``"open"`` / ``"closed"`` from the console, else ``None`` (no opinion).

    ``config`` is the effective transfer config (deployment-layer health keys
    already merged). An empty config — no transfer tool, or a lookup that
    failed and was reported elsewhere — is not a deployment defect here: no
    lookup, no event. A config without a usable ``queueHealthUrl`` is: no
    lookup, and ``hours.override_unconfigured`` once per process.
    """
    if not config:
        return None
    health_url = _text(config.get("queueHealthUrl"))
    if not health_url:
        _report_unconfigured("unconfigured")
        return None
    url = derive_url(health_url)
    if url is None:
        _report_unconfigured("path_mismatch")
        return None

    timeout = _bounded_seconds(
        config.get("queueHealthTimeoutSeconds"),
        DEFAULT_TIMEOUT_SECONDS,
        MAX_TIMEOUT_SECONDS,
    )
    ttl = _bounded_seconds(
        config.get("queueHealthCacheTtlSeconds"),
        DEFAULT_CACHE_TTL_SECONDS,
        MAX_CACHE_TTL_SECONDS,
    )
    token = _text(config.get("queueHealthToken"))

    now = monotonic()
    cached = _cache.get(url)
    if cached is not None and cached[0] > now:
        return cached[1]

    pending = _inflight.get(url)
    if pending is not None and not pending.done():
        # Someone is already asking: share that answer (one probe, one event).
        return await asyncio.shield(pending)
    leader = asyncio.get_running_loop().create_future()
    _inflight[url] = leader
    verdict: str | None = None
    try:
        verdict = await _lookup(url, token, timeout, ttl, now, room_name, probe)
        return verdict
    finally:
        # A cancelled leader still releases its followers (no opinion).
        if not leader.done():
            leader.set_result(verdict)
        if _inflight.get(url) is leader:
            del _inflight[url]


async def _lookup(
    url: str,
    token: str,
    timeout: float,
    ttl: float,
    now: float,
    room_name: str,
    probe: Callable[[str, str, float], Awaitable[str]] | None,
) -> str | None:
    # host:port only — never the path, query or anything before an ``@``.
    where = _log_target(url)
    verdict: str | None
    try:
        state = await asyncio.wait_for(
            (probe or _default_probe)(url, token, timeout), timeout=timeout
        )
        if state not in _STATES:
            raise OverrideProbeFailed("bad_response")
        verdict = None if state == "none" else state
        logger.debug(f"console business-hours override ({where}): {state}")
    except Exception as e:  # noqa: BLE001 - never raises (C4)
        reason = _classify(e)
        logger.warning(
            f"console business-hours lookup failed ({where}): {reason}; "
            "falling back to the weekly schedule"
        )
        _emit("hours.override_unavailable", room_name, reason, target=where)
        verdict = None
    _cache[url] = (now + ttl, verdict)
    return verdict


def reset_cache() -> None:
    """Test hook: forget cached verdicts, in-flight lookups and the
    once-per-process flags."""
    _cache.clear()
    _inflight.clear()
    _unconfigured_sent.clear()

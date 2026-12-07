"""Console business-hours override lookup (r3b-open-close-toggle tasks 3.1–3.2).

The probe is injected (or the real ``_http_probe`` runs over an
``httpx.MockTransport``) — no network. Covers URL derivation, failure
classification, the untrusted-response checks, caching of success and
failure, the timeout / TTL caps, and the two events with their alert routing.
"""

import asyncio
import json

import httpx
import pytest

from api.services.observability import alerts, call_events
from api.services.pipecat import hours_override as ho

HEALTH = "http://queue:8080/internal/health"
DERIVED = "http://queue:8080/internal/business-hours"
TOKEN = "s3cret-health-token"


def _config(**extra):
    return {"queueHealthUrl": HEALTH, "queueHealthToken": TOKEN, **extra}


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def events(monkeypatch):
    captured = []
    monkeypatch.setattr(
        call_events, "emit", lambda event, **fields: captured.append((event, fields))
    )
    return captured


@pytest.fixture
def notified(monkeypatch):
    captured = []
    monkeypatch.setattr(
        alerts, "notify", lambda event, fields: captured.append((event, fields))
    )
    return captured


def _probe_returning(state, calls=None):
    async def probe(url, token, timeout):
        if calls is not None:
            calls.append((url, token, timeout))
        return state

    return probe


def _probe_raising(exc):
    async def probe(url, token, timeout):
        raise exc

    return probe


# --- URL derivation -----------------------------------------------------------


def test_derive_replaces_health_path():
    assert ho.derive_url(HEALTH) == DERIVED


def test_derive_keeps_prefix_and_drops_query_and_fragment():
    assert (
        ho.derive_url("https://q.internal:9/svc/internal/health?x=1&token=abc#frag")
        == "https://q.internal:9/svc/internal/business-hours"
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://queue:8080/health",
        "http://queue:8080/internal/health/",
        "http://queue:8080/internal/healthz",
        "http://queue:8080/",
        "http://[bad/internal/health",
    ],
)
def test_derive_refuses_other_paths(url):
    assert ho.derive_url(url) is None


async def test_lookup_uses_derived_url_token_and_timeout():
    calls = []
    verdict = await ho.console_override(
        _config(), probe=_probe_returning("closed", calls)
    )
    assert verdict == "closed"
    assert calls == [(DERIVED, TOKEN, 0.5)]


async def test_query_on_health_url_is_not_forwarded():
    calls = []
    await ho.console_override(
        {"queueHealthUrl": HEALTH + "?token=abc"},
        probe=_probe_returning("none", calls),
    )
    assert calls[0][0] == DERIVED


# --- verdicts -----------------------------------------------------------------


@pytest.mark.parametrize(
    "state,verdict", [("open", "open"), ("closed", "closed"), ("none", None)]
)
async def test_three_states(state, verdict, events):
    assert (
        await ho.console_override(_config(), probe=_probe_returning(state)) == verdict
    )
    assert events == []


async def test_empty_config_neither_queries_nor_reports(events, notified):
    calls = []
    for config in (None, {}):
        assert (
            await ho.console_override(config, probe=_probe_returning("closed", calls))
            is None
        )
    assert calls == []
    assert events == [] and notified == []


# --- failure classification ---------------------------------------------------


@pytest.mark.parametrize(
    "exc,reason",
    [
        (TimeoutError(), "timeout"),
        (ho.OverrideProbeFailed("timeout"), "timeout"),
        (ho.OverrideProbeFailed("unreachable"), "unreachable"),
        (ConnectionRefusedError(), "unreachable"),
        (ho.OverrideProbeFailed("http_status"), "http_status"),
        (ho.OverrideProbeFailed("bad_response"), "bad_response"),
    ],
)
async def test_failures_are_classified_and_fall_back(exc, reason, events):
    verdict = await ho.console_override(
        _config(), room_name="cs-room", probe=_probe_raising(exc)
    )
    assert verdict is None
    assert events == [
        (
            "hours.override_unavailable",
            {"room_name": "cs-room", "reason": reason, "target": "queue:8080"},
        )
    ]


async def test_unknown_state_from_probe_is_bad_response(events):
    assert await ho.console_override(_config(), probe=_probe_returning("maybe")) is None
    assert events[0][1]["reason"] == "bad_response"


async def test_wall_clock_budget_enforced(events):
    async def slow(url, token, timeout):
        await asyncio.sleep(5)
        return "closed"

    loop = asyncio.get_running_loop()
    start = loop.time()
    verdict = await ho.console_override(
        _config(queueHealthTimeoutSeconds=0.05), probe=slow
    )
    assert verdict is None
    assert loop.time() - start < 1.0
    assert events[0][1]["reason"] == "timeout"


async def test_cancellation_is_not_swallowed():
    async def hang(url, token, timeout):
        await asyncio.sleep(5)

    task = asyncio.ensure_future(
        ho.console_override(_config(queueHealthTimeoutSeconds=2), probe=hang)
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_event_carries_no_path_query_or_token(events):
    await ho.console_override(
        {
            "queueHealthUrl": "http://queue:8080/p/internal/health?k=QUERYSECRET",
            "queueHealthToken": TOKEN,
        },
        probe=_probe_raising(ho.OverrideProbeFailed("http_status")),
    )
    rendered = json.dumps(events)
    assert "QUERYSECRET" not in rendered
    assert TOKEN not in rendered
    assert "/internal" not in rendered and "/p" not in rendered
    assert events[0][1]["target"] == "queue:8080"


async def test_userinfo_url_never_reaches_event_or_log(events, monkeypatch):
    logged = []
    monkeypatch.setattr(ho.logger, "warning", lambda msg: logged.append(msg))
    await ho.console_override(
        {"queueHealthUrl": "http://user:PASSWORD@queue:8080/internal/health"},
        probe=_probe_raising(ho.OverrideProbeFailed("unreachable")),
    )
    rendered = json.dumps(events) + " ".join(logged)
    assert "PASSWORD" not in rendered and "user" not in rendered
    assert events[0][1]["target"] == "queue:8080"


# --- cache and caps -----------------------------------------------------------


async def test_cache_hit_skips_probe():
    calls, clock = [], _Clock()
    probe = _probe_returning("closed", calls)
    assert (
        await ho.console_override(_config(), probe=probe, monotonic=clock) == "closed"
    )
    clock.t += 4.9
    assert (
        await ho.console_override(_config(), probe=probe, monotonic=clock) == "closed"
    )
    assert len(calls) == 1
    clock.t += 0.2  # past the 5 s default TTL
    await ho.console_override(_config(), probe=probe, monotonic=clock)
    assert len(calls) == 2


async def test_failure_is_cached_and_not_re_emitted(events):
    calls, clock = [], _Clock()

    async def failing(url, token, timeout):
        calls.append(url)
        raise ho.OverrideProbeFailed("unreachable")

    for _ in range(3):
        assert (
            await ho.console_override(
                _config(), room_name="r", probe=failing, monotonic=clock
            )
            is None
        )
    assert len(calls) == 1
    assert [e for e, _ in events] == ["hours.override_unavailable"]
    clock.t += 5.1
    await ho.console_override(_config(), room_name="r", probe=failing, monotonic=clock)
    assert len(calls) == 2
    assert len(events) == 2


async def test_ttl_zero_disables_cache():
    calls, clock = [], _Clock()
    probe = _probe_returning("open", calls)
    for _ in range(3):
        await ho.console_override(
            _config(queueHealthCacheTtlSeconds=0), probe=probe, monotonic=clock
        )
    assert len(calls) == 3


async def test_timeout_and_ttl_are_capped():
    calls, clock = [], _Clock()
    probe = _probe_returning("closed", calls)
    config = _config(queueHealthTimeoutSeconds=99, queueHealthCacheTtlSeconds=9999)
    await ho.console_override(config, probe=probe, monotonic=clock)
    assert calls[0][2] == 2.0  # MAX_TIMEOUT_SECONDS
    clock.t += 59.9
    await ho.console_override(config, probe=probe, monotonic=clock)
    assert len(calls) == 1
    clock.t += 0.2  # past MAX_CACHE_TTL_SECONDS (60)
    await ho.console_override(config, probe=probe, monotonic=clock)
    assert len(calls) == 2


async def test_junk_timeout_degrades_to_default():
    calls = []
    await ho.console_override(
        _config(queueHealthTimeoutSeconds="fast"), probe=_probe_returning("none", calls)
    )
    assert calls[0][2] == 0.5


# --- hours.override_unconfigured (3.2) ----------------------------------------


async def test_unconfigured_reported_once_per_process(events, notified):
    calls = []
    config = {"destination": "tel:+886277001234", "schedule": None}
    for _ in range(3):
        assert (
            await ho.console_override(config, probe=_probe_returning("closed", calls))
            is None
        )
    assert calls == []
    assert notified == [
        ("hours.override_unconfigured", {"room_name": None, "reason": "unconfigured"})
    ]
    assert events == []  # never the per-call emit path


async def test_path_mismatch_reported_once(notified):
    calls = []
    config = {"queueHealthUrl": "http://queue:8080/health", "queueHealthToken": TOKEN}
    await ho.console_override(config, probe=_probe_returning("closed", calls))
    await ho.console_override(config, probe=_probe_returning("closed", calls))
    assert calls == []
    assert notified == [
        ("hours.override_unconfigured", {"room_name": None, "reason": "path_mismatch"})
    ]
    assert TOKEN not in json.dumps(notified)


async def test_reset_cache_rearms_unconfigured(notified):
    await ho.console_override({"destination": "x"})
    ho.reset_cache()
    await ho.console_override({"destination": "x"})
    assert len(notified) == 2


# --- alert routing (3.2) ------------------------------------------------------


class _FakeRedis:
    def __init__(self):
        self.counts = {}

    async def incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key, seconds):
        pass

    async def delete(self, key):
        self.counts.pop(key, None)


@pytest.fixture
def sent(monkeypatch):
    captured = []

    async def fake_send(url, text):
        captured.append(text)

    monkeypatch.setenv("OBS_ALERT_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setenv("OBS_ERROR_THRESHOLD", "3")
    monkeypatch.setattr(alerts, "_send", fake_send)
    monkeypatch.setattr(alerts, "_redis", _FakeRedis())
    alerts.reset_once_per_process()
    yield captured
    alerts.reset_once_per_process()


async def _drain():
    for _ in range(5):
        await asyncio.sleep(0)


def test_event_classification():
    assert "hours.override_unavailable" in alerts.WINDOWED_EVENTS
    assert "hours.override_unavailable" not in alerts.IMMEDIATE_EVENTS
    assert "hours.override_unconfigured" in alerts.IMMEDIATE_EVENTS
    assert "hours.override_unconfigured" in alerts.IMMEDIATE_ONCE_PER_PROCESS


async def test_unavailable_summarised_on_third_occurrence(sent):
    fields = {"room_name": "cs-1", "reason": "timeout", "target": "queue:8080"}
    alerts.notify("hours.override_unavailable", fields)
    await _drain()
    assert sent == []  # a single failure is log-only
    alerts.notify("hours.override_unavailable", fields)
    await _drain()
    assert sent == []
    alerts.notify("hours.override_unavailable", fields)
    await _drain()
    assert len(sent) == 1
    assert "3 occurrences" in sent[0]
    assert "target=queue:8080" in sent[0]


async def test_unconfigured_alerts_immediately_once(sent):
    await ho.console_override({"destination": "tel:+886277001234"})
    await _drain()
    assert len(sent) == 1
    assert "[hours.override_unconfigured]" in sent[0]
    assert "reason=unconfigured" in sent[0]
    # a later notice in the same process (even after the module flag re-arms)
    # is deduplicated by the alert side as well
    ho.reset_cache()
    await ho.console_override({"destination": "tel:+886277001234"})
    await _drain()
    assert len(sent) == 1


# --- the real HTTP probe over a mock transport --------------------------------


def _transport(handler):
    return httpx.MockTransport(handler)


def _json_response(payload, status=200, content_type="application/json"):
    return httpx.Response(
        status,
        content=json.dumps(payload).encode(),
        headers={"content-type": content_type},
    )


async def test_http_probe_happy_path_sends_bearer():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        seen["url"] = str(request.url)
        return _json_response({"state": "closed", "source": "suspension", "until": "x"})

    state = await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
    assert state == "closed"
    assert seen == {"auth": f"Bearer {TOKEN}", "url": DERIVED}


async def test_http_probe_redirect_not_followed():
    hits = []

    def handler(request):
        hits.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://evil.example/steal"})

    with pytest.raises(ho.OverrideProbeFailed) as e:
        await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
    assert e.value.reason == "http_status"
    assert hits == [DERIVED]  # the Location was never requested


@pytest.mark.parametrize("status", [401, 403, 404, 500, 503])
async def test_http_probe_non_200(status):
    def handler(request):
        return _json_response({"state": "none"}, status=status)

    with pytest.raises(ho.OverrideProbeFailed) as e:
        await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
    assert e.value.reason == "http_status"


@pytest.mark.parametrize(
    "body,content_type",
    [
        (b'{"state":"open"}', "text/plain"),
        (b"not json", "application/json"),
        (b'["open"]', "application/json"),
        (b'{"state":"OPEN"}', "application/json"),
        (b'{"state":true}', "application/json"),
        (b'{"source":"exception"}', "application/json"),
    ],
)
async def test_http_probe_bad_shapes(body, content_type):
    def handler(request):
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    with pytest.raises(ho.OverrideProbeFailed) as e:
        await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
    assert e.value.reason == "bad_response"


async def test_http_probe_aborts_oversized_body_mid_stream():
    produced = []

    async def endless():
        for i in range(1000):
            produced.append(i)
            yield b" " * 1024

    def handler(request):
        return httpx.Response(
            200, content=endless(), headers={"content-type": "application/json"}
        )

    with pytest.raises(ho.OverrideProbeFailed) as e:
        await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
    assert e.value.reason == "bad_response"
    # stopped right after crossing 4096 bytes, not after reading everything
    assert len(produced) <= 6


async def test_http_probe_connect_error_is_unreachable():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ho.OverrideProbeFailed) as e:
        await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
    assert e.value.reason == "unreachable"


async def test_http_probe_read_timeout_is_timeout():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ho.OverrideProbeFailed) as e:
        await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
    assert e.value.reason == "timeout"


async def test_redirect_through_lookup_falls_back_with_event(events):
    def handler(request):
        return httpx.Response(307, headers={"location": "http://elsewhere/"})

    async def probe(url, token, timeout):
        return await ho._http_probe(url, token, timeout, transport=_transport(handler))

    assert await ho.console_override(_config(), room_name="r", probe=probe) is None
    assert events[0][1]["reason"] == "http_status"


# --- review round 2: encoding, single-flight, per-reason flag -----------------


async def test_http_probe_asks_for_identity_encoding():
    seen = {}

    def handler(request):
        seen["accept_encoding"] = request.headers.get("accept-encoding")
        return _json_response({"state": "none"})

    assert (
        await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
        == "none"
    )
    assert seen["accept_encoding"] == "identity"


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "x-unknown"])
async def test_http_probe_refuses_encoded_body(encoding):
    import gzip
    import zlib

    raw = json.dumps({"state": "closed"}).encode()
    # a validly encoded body: the refusal is the header check, not a decode error
    body = {"gzip": gzip.compress, "deflate": zlib.compress}.get(encoding, bytes)(raw)

    def handler(request):
        return httpx.Response(
            200,
            content=body,
            headers={"content-type": "application/json", "content-encoding": encoding},
        )

    with pytest.raises(ho.OverrideProbeFailed) as e:
        await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
    assert e.value.reason == "bad_response"


async def test_http_probe_accepts_explicit_identity_encoding():
    def handler(request):
        return httpx.Response(
            200,
            content=json.dumps({"state": "open"}).encode(),
            headers={
                "content-type": "application/json",
                "content-encoding": "identity",
            },
        )

    assert (
        await ho._http_probe(DERIVED, TOKEN, 0.5, transport=_transport(handler))
        == "open"
    )


async def test_concurrent_lookups_share_one_probe():
    calls = []
    gate = asyncio.Event()

    async def slow(url, token, timeout):
        calls.append(url)
        await gate.wait()
        return "closed"

    tasks = [
        asyncio.create_task(
            ho.console_override(_config(), room_name=f"r{i}", probe=slow)
        )
        for i in range(5)
    ]
    for _ in range(5):
        await asyncio.sleep(0)
    gate.set()
    assert await asyncio.gather(*tasks) == ["closed"] * 5
    assert calls == [DERIVED]


async def test_concurrent_failures_emit_one_event(events):
    calls = []
    gate = asyncio.Event()

    async def failing(url, token, timeout):
        calls.append(url)
        await gate.wait()
        raise ho.OverrideProbeFailed("http_status")

    tasks = [
        asyncio.create_task(
            ho.console_override(_config(), room_name=f"r{i}", probe=failing)
        )
        for i in range(4)
    ]
    for _ in range(5):
        await asyncio.sleep(0)
    gate.set()
    assert await asyncio.gather(*tasks) == [None] * 4
    assert calls == [DERIVED]
    assert [e for e, _ in events] == ["hours.override_unavailable"]


async def test_cancelled_leader_releases_followers():
    gate = asyncio.Event()

    async def stuck(url, token, timeout):
        await gate.wait()
        return "closed"

    leader = asyncio.create_task(ho.console_override(_config(), probe=stuck))
    await asyncio.sleep(0)
    follower = asyncio.create_task(ho.console_override(_config(), probe=stuck))
    await asyncio.sleep(0)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert await asyncio.wait_for(follower, 1) is None
    assert ho._inflight == {}


async def test_unconfigured_flag_is_per_reason(notified):
    await ho.console_override({"destination": "x"})
    await ho.console_override({"queueHealthUrl": "http://queue:8080/health"})
    await ho.console_override({"destination": "x"})
    await ho.console_override({"queueHealthUrl": "http://queue:8080/health"})
    assert [f["reason"] for _, f in notified] == ["unconfigured", "path_mismatch"]

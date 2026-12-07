"""The closed-hours opening's verdict, its inputs and its events
(r3b-closed-greeting tasks 1.1–1.5).

- 1.1 the schedule dimension shared with the transfer gate and the transfer
  attempt count the play-then-hang-up yields on;
- 1.2 the deployment-only health config and the reuse of the call-setup
  transfer config (no second lookup, no second event);
- 1.3 the settings read as untrusted and the verdict (spec〈開場時的營業判斷〉);
- 1.4 the bounded wait that never cancels the console lookup;
- 1.5 the events' alert routing and fields.
"""

import asyncio
import types
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from loguru import logger

from api.services.observability import alerts, call_events
from api.services.pipecat import closed_greeting as cg
from api.services.pipecat import hours_override as ho
from api.services.pipecat import transfer_call_config as tcc
from api.services.pipecat.livekit_transfer_flow import (
    execute_cold_transfer,
    note_transfer_attempt,
    scheduled_open,
)
from api.services.workflow.dto import StartCallNodeData
from api.tests.support.platform_artifacts import SUPPORT_DIR

TPE = ZoneInfo("Asia/Taipei")
SCHED = {"tz": "Asia/Taipei", "mon": [["09:00", "18:00"]]}
IN_HOURS = datetime(2026, 6, 29, 10, 0, tzinfo=TPE)  # Monday
AFTER_HOURS = datetime(2026, 6, 29, 20, 0, tzinfo=TPE)
HEALTH_URL = "http://queue:8080/internal/health"
OVERRIDE_URL = "http://queue:8080/internal/business-hours"
HEALTH_URL_SCOPE = SUPPORT_DIR / "feature_scope_health_url.json"
SECRET_TEXT = "本中心今日休館，明早九點再撥"


@pytest.fixture(autouse=True)
def _fresh_canon(monkeypatch):
    from api.services import platform_scope

    monkeypatch.setenv("PLATFORM_FEATURE_SCOPE", str(HEALTH_URL_SCOPE))
    for _key, env_name in tcc._DEPLOYMENT_ENV_KEYS:
        monkeypatch.delenv(env_name, raising=False)
    platform_scope.reset_cache()
    yield
    platform_scope.reset_cache()


@pytest.fixture
def console(monkeypatch):
    """What the console answers (or raises, or how long it takes)."""
    state = types.SimpleNamespace(answer="none", calls=[], delay=0.0, hang=False)

    async def probe(url, token, timeout):
        state.calls.append(url)
        if state.hang:
            await asyncio.Event().wait()
        if state.delay:
            await asyncio.sleep(state.delay)
        if isinstance(state.answer, BaseException):
            raise state.answer
        return state.answer

    monkeypatch.setattr(ho, "_default_probe", probe)
    return state


@pytest.fixture
def events(monkeypatch):
    captured = []
    monkeypatch.setattr(
        call_events, "emit", lambda event, **fields: captured.append((event, fields))
    )
    return captured


@pytest.fixture
def config_events(monkeypatch):
    """transfer_call_config's deployment-fact events (no room, own path)."""
    captured = []
    real = tcc._config_event

    def capture(event, message, *, field=None, level="error"):
        captured.append((event, field))
        real(event, message, field=field, level=level)

    monkeypatch.setattr(tcc, "_config_event", capture)
    return captured


def _engine(config=None, *, failed=False, noted=True):
    engine = types.SimpleNamespace(
        _room_name="cs-_+886277001234_x",
        _workflow_run_id=77,
        _setup_transfer_config=(config, failed) if noted else None,
    )
    from api.services.workflow.pipecat_engine import PipecatEngine

    engine.setup_transfer_config = types.MethodType(
        PipecatEngine.setup_transfer_config, engine
    )
    return engine


def _tool_config(schedule=SCHED, **extra):
    return {
        "destination": "tel:+886912345678",
        "schedule": schedule,
        "queueHealthUrl": HEALTH_URL,
        "queueHealthToken": "tok",
        **extra,
    }


async def _closed(engine, now) -> bool:
    return await cg.OpeningCheck(engine, now=now).closed()


# ── 1.1 the shared schedule dimension and the transfer count ─────────────


@pytest.mark.parametrize(
    ("override", "now", "expected"),
    [
        ("closed", IN_HOURS, False),
        ("closed", AFTER_HOURS, False),
        ("open", IN_HOURS, True),
        ("open", AFTER_HOURS, True),
        (None, IN_HOURS, True),
        (None, AFTER_HOURS, False),
    ],
)
def test_scheduled_open_truth_table(override, now, expected):
    assert scheduled_open(SCHED, now, override) is expected


@pytest.mark.parametrize("override", [None, "open"])
def test_no_schedule_is_open_unless_the_console_closes(override):
    assert scheduled_open(None, AFTER_HOURS, override) is True
    assert scheduled_open(None, AFTER_HOURS, "closed") is False


def test_transfer_count_is_monotonic_and_starts_on_a_bare_engine():
    engine = types.SimpleNamespace()
    note_transfer_attempt(engine)
    note_transfer_attempt(engine)
    assert engine._transfer_attempts == 2


async def test_transfer_count_survives_the_flow_clearing_its_flag(console):
    """The in-progress flag is cleared in the flow's finally; the count is not."""
    frames = []

    async def queue_frame(frame):
        frames.append(frame)

    engine = types.SimpleNamespace(
        task=types.SimpleNamespace(queue_frame=queue_frame),
        _transfer_attempts=0,
    )
    result = await execute_cold_transfer(
        engine,
        room_name="cs-x",
        destination="tel:+886912345678",
        schedule=SCHED,
        after_hours_action="back_to_ai",
        now=AFTER_HOURS,
    )
    assert result == {"status": "after_hours", "action": "back_to_ai"}
    assert engine._livekit_transfer_in_progress is False
    assert engine._transfer_attempts == 1


async def test_press0_counts_the_attempt_before_its_interruption(monkeypatch):
    """N4: the interruption's BotStopped must not read as "the text played"."""
    from pipecat.audio.dtmf.types import KeypadEntry
    from pipecat.frames.frames import InputDTMFFrame
    from pipecat.processors.frame_processor import FrameDirection

    from api.services.pipecat import press0_gate as mod

    engine = types.SimpleNamespace(_transfer_attempts=0)
    gate = mod.Press0Gate(
        engine=engine,
        room_name="cs-x",
        config={"destination": "tel:+886912345678"},
        monotonic=lambda: 1000.0,
    )
    seen_at_interruption = []

    async def push(frame, direction):
        pass

    async def interrupt():
        seen_at_interruption.append(engine._transfer_attempts)

    gate.push_frame = push
    gate.broadcast_interruption = interrupt
    gate.create_task = lambda coro, name=None: coro.close()

    await gate.process_frame(
        InputDTMFFrame(button=KeypadEntry.ZERO), FrameDirection.DOWNSTREAM
    )
    assert seen_at_interruption == [1]


# ── 1.2 deployment-only health config and the setup config reuse ────────


def test_deployment_health_config_without_url_is_empty(monkeypatch, config_events):
    monkeypatch.setenv("QUEUE_HEALTH_TOKEN", "tok")
    assert tcc.deployment_health_config() == {}
    assert config_events == []


def test_deployment_health_config_keeps_only_the_health_keys(monkeypatch):
    monkeypatch.setenv("DOGRAH_TRANSFER_DESTINATION", "tel:+886912345678")
    monkeypatch.setenv("QUEUE_HEALTH_URL", HEALTH_URL)
    monkeypatch.setenv("QUEUE_HEALTH_TOKEN", "tok")
    monkeypatch.setenv("QUEUE_HEALTH_TIMEOUT_SECONDS", "1.5")
    assert tcc.deployment_health_config() == {
        "queueHealthUrl": HEALTH_URL,
        "queueHealthToken": "tok",
        "queueHealthTimeoutSeconds": 1.5,
    }


def test_deployment_health_config_drops_a_host_off_the_allowlist(
    monkeypatch, config_events
):
    """The same gate as the transfer path: the token never leaves for it."""
    monkeypatch.setenv("QUEUE_HEALTH_URL", "http://evil.example:8080/internal/health")
    monkeypatch.setenv("QUEUE_HEALTH_TOKEN", "tok")
    assert tcc.deployment_health_config() == {}
    assert ("transfer.config_rejected", "queueHealthUrl") in config_events
    assert all(field != "destination" for _event, field in config_events)


async def test_opening_does_not_report_the_missing_tool_a_second_time(
    monkeypatch, config_events, console
):
    """No transfer tool, deployment destination declared: call setup reports
    ``transfer.failed field=tool_uuids`` once; the opening reuses that result."""
    from api.services.pipecat.press0_gate import resolve_press0_gate
    from api.services.workflow.pipecat_engine import PipecatEngine
    from api.tests.support.idle_pipeline import livekit_run

    monkeypatch.setenv("DOGRAH_TRANSFER_DESTINATION", "tel:+886912345678")
    monkeypatch.setenv("QUEUE_HEALTH_URL", HEALTH_URL)
    monkeypatch.setenv("QUEUE_HEALTH_TOKEN", "tok")

    async def org_id(_run_id):
        return 1

    async def no_outcome(*args, **kwargs):
        pass

    monkeypatch.setattr(
        "api.db.db_client.get_organization_id_by_workflow_run_id", org_id
    )
    monkeypatch.setattr(
        "api.services.observability.call_outcome.record_call_outcome", no_outcome
    )
    workflow = types.SimpleNamespace(
        nodes={"start": types.SimpleNamespace(tool_uuids=None)},
        start_node_id="start",
    )
    engine = PipecatEngine(
        workflow=workflow,
        call_context_vars={},
        workflow_run_id=77,
        workflow_run_mode="livekit",
        room_name="cs-x",
    )
    await resolve_press0_gate(engine, livekit_run(room_name="cs-x"))
    reported = [e for e in config_events if e == ("transfer.failed", "tool_uuids")]
    assert len(reported) == 1

    console.answer = "closed"
    assert await _closed(engine, IN_HOURS) is True
    reported = [e for e in config_events if e == ("transfer.failed", "tool_uuids")]
    assert len(reported) == 1


def test_setup_transfer_config_not_noted_reads_as_failed():
    assert _engine(noted=False).setup_transfer_config() == (None, True)


# ── 1.3 settings and the verdict ──────────────────────────────────────────


def _node(**data):
    return types.SimpleNamespace(data=StartCallNodeData(name="S", prompt="p", **data))


@pytest.mark.parametrize(
    ("data", "text", "action"),
    [
        ({}, None, "answer"),
        ({"closed_greeting": "今日公休"}, "今日公休", "answer"),
        (
            {"closed_greeting": "今日公休", "closed_action": "hangup"},
            "今日公休",
            "hangup",
        ),
        ({"closed_greeting": "  今日公休 \n"}, "今日公休", "answer"),
        ({"closed_greeting": "   "}, None, "answer"),
        ({"closed_greeting": "字" * 200}, "字" * 200, "answer"),
        ({"closed_greeting": "字" * 201}, None, "answer"),
        ({"closed_greeting": "字" * 500, "closed_action": "hangup"}, None, "answer"),
        (
            {"closed_greeting": "今日公休", "closed_action": "explode"},
            "今日公休",
            "answer",
        ),
        ({"closed_action": "hangup"}, None, "answer"),
    ],
)
def test_opening_settings_are_read_as_untrusted(data, text, action):
    assert cg.opening_settings(_node(**data)) == cg.OpeningSettings(text, action)


def test_opening_settings_tolerate_a_non_string_text():
    node = types.SimpleNamespace(
        data=types.SimpleNamespace(closed_greeting=123, closed_action=["hangup"])
    )
    assert cg.opening_settings(node) == cg.OpeningSettings(None, "answer")


def test_opening_settings_never_render_template_variables():
    node = _node(closed_greeting="{{first_name}} 您好，今日公休")
    assert cg.opening_settings(node).text == "{{first_name}} 您好，今日公休"


async def test_console_suspension_closes_an_in_hours_schedule(console):
    console.answer = "closed"
    assert await _closed(_engine(_tool_config()), IN_HOURS) is True


async def test_console_special_hours_open_an_after_hours_schedule(console):
    console.answer = "open"
    assert await _closed(_engine(_tool_config()), AFTER_HOURS) is False


async def test_no_tool_follows_a_console_closed_day(monkeypatch, console):
    monkeypatch.setenv("QUEUE_HEALTH_URL", HEALTH_URL)
    monkeypatch.setenv("QUEUE_HEALTH_TOKEN", "tok")
    console.answer = "closed"
    assert await _closed(_engine(None), IN_HOURS) is True
    assert console.calls == [OVERRIDE_URL]


async def test_no_tool_and_no_console_opinion_is_open(monkeypatch, console):
    monkeypatch.setenv("QUEUE_HEALTH_URL", HEALTH_URL)
    monkeypatch.setenv("QUEUE_HEALTH_TOKEN", "tok")
    console.answer = "none"
    assert await _closed(_engine(None), AFTER_HOURS) is False


async def test_console_timeout_falls_back_to_the_schedule(console, events):
    console.answer = asyncio.TimeoutError()
    assert await _closed(_engine(_tool_config()), AFTER_HOURS) is True
    assert [e for e, _ in events] == ["hours.override_unavailable"]
    assert events[0][1]["reason"] == "timeout"


async def test_a_failed_setup_lookup_uses_the_deployment_health_source(
    monkeypatch, console
):
    monkeypatch.setenv("QUEUE_HEALTH_URL", HEALTH_URL)
    monkeypatch.setenv("QUEUE_HEALTH_TOKEN", "tok")
    console.answer = "closed"
    assert await _closed(_engine(None, failed=True), IN_HOURS) is True


async def test_no_health_source_asks_nobody_and_reports_nothing(
    console, events, monkeypatch
):
    sent = []
    monkeypatch.setattr(alerts, "notify", lambda event, fields: sent.append(event))
    assert await _closed(_engine(None), AFTER_HOURS) is False
    assert console.calls == []
    assert events == []
    assert sent == []


async def test_the_verdict_logs_no_closed_text(console, monkeypatch):
    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        node = _node(closed_greeting=SECRET_TEXT, closed_action="hangup")
        cg.opening_settings(node)
        console.answer = "closed"
        await _closed(_engine(_tool_config()), IN_HOURS)
    finally:
        logger.remove(sink)
    assert not any(SECRET_TEXT in line for line in lines)


# ── 1.4 the bounded wait ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("timeout", "budget"),
    [(None, 1.0), (0.3, 0.8), (2.0, 2.5), (9.0, 2.5)],
)
def test_the_wait_budget_follows_the_lookup_timeout(timeout, budget):
    health = {} if timeout is None else {"queueHealthTimeoutSeconds": timeout}
    assert cg.opening_wait_budget(health) == pytest.approx(budget)


async def test_a_stuck_lookup_does_not_hold_the_opening(monkeypatch):
    async def stuck(config, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(ho, "console_override", stuck)
    check = cg.OpeningCheck(
        _engine(_tool_config(queueHealthTimeoutSeconds=0.3)), now=AFTER_HOURS
    )
    assert check.budget == pytest.approx(0.8)
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await check.closed() is False
    assert loop.time() - started < check.budget + 0.2
    check._task.cancel()


async def test_a_cancelled_lookup_reads_as_open(monkeypatch):
    """review IR12: result() of a cancelled task raises CancelledError."""

    async def stuck(config, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(ho, "console_override", stuck)
    check = cg.OpeningCheck(_engine(_tool_config()), now=AFTER_HOURS)
    check._task.cancel()
    await asyncio.sleep(0)
    assert check._task.cancelled()
    assert await check.closed() is False


async def test_stopping_the_wait_leaves_the_shared_lookup_running(monkeypatch, console):
    """The transfer verdict sharing the lookup still gets the late "closed"."""
    monkeypatch.setattr(cg, "opening_wait_budget", lambda health: 0.05)
    console.answer = "closed"
    console.delay = 0.3
    config = _tool_config()
    check = cg.OpeningCheck(_engine(config), now=IN_HOURS)
    await asyncio.sleep(0)  # the opening's lookup is the leader
    transfer_verdict = asyncio.create_task(ho.console_override(config))

    assert await check.closed() is False  # gave up waiting, opened as usual
    assert await transfer_verdict == "closed"
    assert ho._cache[OVERRIDE_URL][1] == "closed"
    assert console.calls == [OVERRIDE_URL]
    await check._task


async def test_one_lookup_per_ttl(console):
    config = _tool_config(queueHealthCacheTtlSeconds=30)
    console.answer = "closed"
    assert await _closed(_engine(config), IN_HOURS) is True
    assert await _closed(_engine(config), IN_HOURS) is True
    assert console.calls == [OVERRIDE_URL]


async def test_ttl_zero_asks_every_time(console):
    config = _tool_config(queueHealthCacheTtlSeconds=0)
    console.answer = "closed"
    await _closed(_engine(config), IN_HOURS)
    await _closed(_engine(config), IN_HOURS)
    assert console.calls == [OVERRIDE_URL, OVERRIDE_URL]


async def test_concurrent_calls_share_one_lookup(console):
    config = _tool_config(queueHealthCacheTtlSeconds=0)
    console.answer = "closed"
    console.delay = 0.05
    results = await asyncio.gather(
        _closed(_engine(config), IN_HOURS), _closed(_engine(config), IN_HOURS)
    )
    assert results == [True, True]
    assert console.calls == [OVERRIDE_URL]


async def test_a_transfer_after_the_opening_reuses_the_cached_verdict(console):
    """Spec〈開場後轉接沿用快取〉: same TTL, no second lookup."""
    from api.services.pipecat.livekit_transfer_flow import resolve_transfer_decision

    config = _tool_config(queueHealthCacheTtlSeconds=30)
    console.answer = "closed"
    assert await _closed(_engine(config), IN_HOURS) is True
    decision = await resolve_transfer_decision(
        config["schedule"], "back_to_ai", IN_HOURS, config
    )
    assert decision.value == "back_to_ai"
    assert console.calls == [OVERRIDE_URL]


# ── 1.5 events and their alert routing ────────────────────────────────────


@pytest.fixture
def sent(monkeypatch):
    captured = []

    async def fake_send(url, text):
        captured.append(text)

    monkeypatch.setattr(alerts, "_send", fake_send)
    monkeypatch.setenv("OBS_ALERT_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setenv("OBS_ERROR_THRESHOLD", "3")
    return captured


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


async def _drain():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize(
    "event", ["greeting.closed_unplayed", "greeting.closed_synth_failed"]
)
async def test_unplayed_and_synth_failed_alert_on_the_third(monkeypatch, sent, event):
    monkeypatch.setattr(alerts, "_redis", _FakeRedis())
    fields = {"room_name": "cs-x", "reason": "start_timeout", "workflow_run_id": 7}
    for i in range(3):
        alerts.notify(event, fields)
        await _drain()
        assert len(sent) == (1 if i == 2 else 0)
    assert "3 occurrences" in sent[0]
    assert "room_name=cs-x" in sent[0]
    assert "reason=start_timeout" in sent[0]
    alerts.notify(event, fields)
    await _drain()
    assert len(sent) == 1  # the window started over


async def test_applied_is_never_sent(monkeypatch, sent):
    monkeypatch.setattr(alerts, "_redis", _FakeRedis())
    for _ in range(5):
        alerts.notify("greeting.closed_applied", {"room_name": "cs-x"})
        await _drain()
    assert sent == []


def test_event_fields_carry_no_text_and_no_caller(events):
    engine = _engine()
    cg.emit_event(
        cg.APPLIED_EVENT, engine, "closed_hours", action="answer", text="custom"
    )
    cg.emit_event(cg.UNPLAYED_EVENT, engine, "tts_unavailable", elapsed_ms=120)
    (applied, a_fields), (unplayed, u_fields) = events
    assert applied == "greeting.closed_applied"
    assert a_fields == {
        "room_name": "cs-_+886277001234_x",
        "reason": "closed_hours",
        "workflow_run_id": 77,
        "action": "answer",
        "text": "custom",
    }
    assert unplayed == "greeting.closed_unplayed"
    assert u_fields["elapsed_ms"] == 120
    assert set(u_fields) == {"room_name", "reason", "workflow_run_id", "elapsed_ms"}

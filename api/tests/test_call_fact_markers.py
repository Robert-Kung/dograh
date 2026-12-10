"""Persistent call markers for the missed-call digest (line-missed-call-push 2.1/2.2).

Three markers go under their own ``annotations`` keys, never the outcome slot:
``after_hours_transfer`` (the transfer gate judged the call closed),
``after_hours_hangup`` (the closed opening played and hung up) and
``transfer_unavailable`` (the gate found the queue unhealthy). Each is written
in the background (``spawn_call_fact``), bounded by
``CALL_FACT_WRITE_TIMEOUT_S``; a timeout or failure is logged and emitted as
``call_fact.write_failed`` and never touches the call.

Failure paths are driven through a ``db_client.update_workflow_run`` double,
not by replacing the write function itself, so the real ``write_call_fact``
and its bounded wrapper are what runs.
"""

import asyncio
import contextlib
import types
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from loguru import logger

from api.services.observability import alerts, call_events, call_outcome

pytestmark = [
    pytest.mark.usefixtures("no_leaked_background_tasks"),
    pytest.mark.real_call_fact_write,
]

TPE = ZoneInfo("Asia/Taipei")
SCHED = {"tz": "Asia/Taipei", "mon": [["09:00", "18:00"]]}
OPEN = datetime(2026, 6, 29, 10, 0, tzinfo=TPE)
CLOSED = datetime(2026, 6, 29, 20, 0, tzinfo=TPE)
RUN_ID = 4242
ROOM = "cs-room"
SENTINEL = "SENTINEL-0912345678-password"

try:
    import pipecat.frames.frames  # noqa: F401

    PIPECAT = True
except ImportError:
    PIPECAT = False

needs_pipecat = pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")


@contextlib.contextmanager
def _run_context(run_id=RUN_ID):
    from pipecat.utils.run_context import run_id_var

    token = run_id_var.set(str(run_id) if run_id is not None else None)
    try:
        yield
    finally:
        run_id_var.reset(token)


class _Writes:
    """``db_client.update_workflow_run`` double: records, stalls or raises."""

    def __init__(self):
        self.calls = []
        self.mode = "ok"

    async def __call__(self, run_id, **kwargs):
        self.calls.append((run_id, kwargs))
        if self.mode == "stuck":
            await asyncio.Event().wait()
        if self.mode == "error":
            raise RuntimeError(SENTINEL)

    def facts(self):
        return [
            (run_id, key)
            for run_id, kwargs in self.calls
            for key in (kwargs.get("annotations") or {})
            if key != "call_outcome" and key != "transfer_reason"
        ]


@pytest.fixture
def writes(monkeypatch):
    w = _Writes()
    monkeypatch.setattr("api.db.db_client.update_workflow_run", w)
    return w


@pytest.fixture
def events(monkeypatch):
    captured = []

    def capture(event, **fields):
        captured.append((event, fields))

    monkeypatch.setattr(call_events, "emit", capture)
    return captured


@pytest.fixture
def log_lines():
    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    yield lines
    logger.remove(sink)


async def _settle(rounds=20):
    for _ in range(rounds):
        await asyncio.sleep(0)


def _fake_engine():
    frames = []
    ended = []

    async def queue_frame(frame):
        frames.append(frame)

    async def end_call_with_reason(reason, abort_immediately=False):
        ended.append(reason)

    return types.SimpleNamespace(
        task=types.SimpleNamespace(queue_frame=queue_frame),
        end_call_with_reason=end_call_with_reason,
        is_call_disposed=lambda: False,
        _frames=frames,
        _ended=ended,
    )


def _fake_lk(*, raise_on_transfer=False):
    from api.services.pipecat.livekit_cold_transfer import SIP_KIND

    participants = [types.SimpleNamespace(kind=SIP_KIND, identity="sip_caller")]

    async def list_participants(req):
        return types.SimpleNamespace(participants=participants)

    async def transfer(req):
        if raise_on_transfer:
            raise RuntimeError("provider rejected")

    async def aclose():
        pass

    return types.SimpleNamespace(
        room=types.SimpleNamespace(list_participants=list_participants),
        sip=types.SimpleNamespace(transfer_sip_participant=transfer),
        aclose=aclose,
    )


@pytest.fixture
def no_handoff(monkeypatch):
    from api.services.pipecat import transfer_context_handoff

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(transfer_context_handoff, "prepare_transfer_handoff", nothing)


async def _transfer(engine, now, **kwargs):
    from api.services.pipecat.livekit_transfer_flow import execute_cold_transfer

    kwargs.setdefault("destination", "tel:+886277001234")
    kwargs.setdefault("schedule", SCHED)
    return await execute_cold_transfer(engine, room_name=ROOM, now=now, **kwargs)


# ── write_call_fact / record_call_fact ─────────────────────────────────────


async def test_write_call_fact_merges_annotations_and_raises(writes):
    await call_outcome.write_call_fact(RUN_ID, after_hours_hangup=True)
    assert writes.calls == [(RUN_ID, {"annotations": {"after_hours_hangup": True}})]

    writes.mode = "error"
    with pytest.raises(RuntimeError):
        await call_outcome.write_call_fact(RUN_ID, after_hours_hangup=True)


async def test_record_call_fact_still_never_raises(writes):
    """The safetynet relies on record_call_fact swallowing failures."""
    writes.mode = "error"
    await call_outcome.record_call_fact(RUN_ID, safetynet_installed=False)
    assert writes.calls  # it tried, and did not raise


async def test_a_call_without_a_run_writes_nothing(writes, events):
    call_outcome.spawn_call_fact(room_name=ROOM, workflow_run_id=None, fact="x")
    await _settle()
    assert writes.calls == [] and events == []


# ── 2.1 the transfer gate ──────────────────────────────────────────────────


@needs_pipecat
@pytest.mark.parametrize("action", ["back_to_ai", "announce_and_hangup"])
async def test_gate_judged_closed_writes_the_marker(writes, events, action):
    """〈打烊來電的落錄〉轉接閘門判打烊（回 AI 與播完掛斷兩個 after-hours 分支）."""
    engine = _fake_engine()
    with _run_context():
        res = await _transfer(engine, CLOSED, after_hours_action=action)
    await _settle()
    assert res["status"] == "after_hours"
    assert writes.facts() == [(RUN_ID, "after_hours_transfer")]
    assert getattr(engine, "_call_outcome", None) is None  # outcome slot untouched
    assert [e for e, _ in events] == []


@needs_pipecat
async def test_suspension_with_press0_writes_the_marker(writes, events, monkeypatch):
    """〈打烊來電的落錄〉公休中要求轉真人：主控台公休 → 閘門回 AI，帶標記."""
    from api.services.pipecat import hours_override as ho

    async def suspended(config, **kw):
        return "closed"

    monkeypatch.setattr(ho, "console_override", suspended)
    engine = _fake_engine()
    with _run_context():
        res = await _transfer(
            engine,
            OPEN,  # in weekly hours: only the console suspension closes it
            after_hours_action="back_to_ai",
            queue_health_config={"queueHealthUrl": "http://q/internal/health"},
            transfer_reason="press0",
        )
    await _settle()
    assert res == {"status": "after_hours", "action": "back_to_ai"}
    assert writes.facts() == [(RUN_ID, "after_hours_transfer")]


@needs_pipecat
async def test_alternate_without_destination_writes_the_marker(writes, events):
    """替代隊列目的地無效退回 AI 照寫標記（結局另記 transfer_failed:*）."""
    engine = _fake_engine()
    with _run_context():
        res = await _transfer(
            engine,
            CLOSED,
            after_hours_action="alternate_queue",
            alternate_destination=None,
        )
    await _settle()
    assert res == {"status": "after_hours", "action": "back_to_ai"}
    assert (RUN_ID, "after_hours_transfer") in writes.facts()
    assert str(engine._call_outcome).startswith("transfer_failed:")


@needs_pipecat
@pytest.mark.parametrize(
    ("raise_on_transfer", "outcome_prefix"),
    [(False, "transferred:"), (True, "transfer_failed:")],
    ids=["refer-ok", "refer-failed"],
)
async def test_alternate_with_valid_destination_writes_no_marker(
    writes, events, no_handoff, raise_on_transfer, outcome_prefix
):
    """替代隊列有效目的地 REFER 時不帶標記；結局照 REFER 結果."""
    engine = _fake_engine()
    with _run_context():
        await _transfer(
            engine,
            CLOSED,
            after_hours_action="alternate_queue",
            alternate_destination="sip:night@pbx.example",
            lk=_fake_lk(raise_on_transfer=raise_on_transfer),
            transfer_reason="voice_tool",
        )
    await _settle()
    assert writes.facts() == []
    assert str(engine._call_outcome).startswith(outcome_prefix)


@needs_pipecat
async def test_open_hours_writes_no_marker(writes, events, no_handoff):
    """〈打烊來電的落錄〉營業中不寫."""
    engine = _fake_engine()
    with _run_context():
        res = await _transfer(engine, OPEN, lk=_fake_lk(), transfer_reason="voice_tool")
    await _settle()
    assert res["status"] == "success"
    assert writes.facts() == []


@needs_pipecat
async def test_a_stuck_marker_write_does_not_delay_the_after_hours_prompt(
    writes, events
):
    """〈打烊落錄不影響通話〉寫入卡住不延後話術."""
    writes.mode = "stuck"
    engine = _fake_engine()
    loop = asyncio.get_running_loop()
    with _run_context():
        started = loop.time()
        res = await asyncio.wait_for(
            _transfer(engine, CLOSED, after_hours_action="announce_and_hangup"), 1.0
        )
        elapsed = loop.time() - started
    assert res == {"status": "after_hours", "action": "announced_hangup"}
    assert engine._frames and engine._ended  # prompt queued, call ended
    assert elapsed < 0.5
    await _settle()
    assert writes.facts() == [(RUN_ID, "after_hours_transfer")]  # still pending


# ── 2.1/2.2 failure reporting ─────────────────────────────────────────────


@needs_pipecat
async def test_marker_write_timeout_reports_timeout(
    writes, events, log_lines, monkeypatch
):
    monkeypatch.setattr(call_outcome, "CALL_FACT_WRITE_TIMEOUT_S", 0.05)
    writes.mode = "stuck"
    engine = _fake_engine()
    with _run_context():
        await _transfer(engine, CLOSED, after_hours_action="back_to_ai")
    await asyncio.sleep(0.2)
    (failed,) = [f for e, f in events if e == "call_fact.write_failed"]
    assert failed == {
        "room_name": ROOM,
        "reason": "timeout",
        "workflow_run_id": RUN_ID,
        "fact": "after_hours_transfer",
    }
    (line,) = [m for m in log_lines if "call fact write failed" in m]
    assert "TimeoutError" in line and "reason=timeout" in line
    assert "fact=after_hours_transfer" in line and f"workflow_run_id={RUN_ID}" in line


@needs_pipecat
async def test_marker_write_error_reports_error_without_the_message(
    writes, events, log_lines
):
    """〈打烊落錄不影響通話〉寫入失敗：通話照常，事件與 log 不含例外訊息."""
    writes.mode = "error"
    engine = _fake_engine()
    with _run_context():
        res = await _transfer(engine, CLOSED, after_hours_action="back_to_ai")
    await _settle()
    assert res == {"status": "after_hours", "action": "back_to_ai"}
    assert engine._frames and not engine._ended
    assert getattr(engine, "_call_outcome", None) is None
    (failed,) = [f for e, f in events if e == "call_fact.write_failed"]
    assert failed["reason"] == "error"
    assert failed["fact"] == "after_hours_transfer"
    assert set(failed) == {"room_name", "reason", "workflow_run_id", "fact"}
    assert SENTINEL not in repr(events)
    (line,) = [m for m in log_lines if "call fact write failed" in m]
    assert "RuntimeError" in line and "reason=error" in line
    assert not any(SENTINEL in m for m in log_lines)


async def test_the_emitted_event_carries_no_caller_and_no_message(
    writes, log_lines, monkeypatch
):
    """Through the real ``emit``: the structured line and the alert fields."""
    notified = []
    monkeypatch.setattr(alerts, "notify", lambda e, f: notified.append((e, f)))
    writes.mode = "error"
    call_outcome.spawn_call_fact(
        room_name=ROOM, workflow_run_id=RUN_ID, fact="transfer_unavailable"
    )
    await _settle()
    ((event, fields),) = notified
    assert event == "call_fact.write_failed"
    assert fields == {
        "room_name": ROOM,
        "reason": "error",
        "workflow_run_id": RUN_ID,
        "elapsed_ms": None,
        "fact": "transfer_unavailable",
    }
    assert not any(SENTINEL in m for m in log_lines)


# ── 2.2 queue unhealthy ────────────────────────────────────────────────────


async def _always_unhealthy(config, **kw):
    return False


@needs_pipecat
async def test_queue_unhealthy_writes_the_marker(writes, events, monkeypatch):
    """〈轉接時隊列不健康的落錄〉隊列不健康：帶標記，結局欄不變."""
    from api.services.pipecat import queue_health as qh

    monkeypatch.setattr(qh, "queue_is_healthy", _always_unhealthy)
    engine = _fake_engine()
    with _run_context():
        res = await _transfer(
            engine, OPEN, queue_health_config={"queueHealthUrl": "http://q/h"}
        )
    await _settle()
    assert res == {"status": "unavailable", "action": "back_to_ai"}
    assert writes.facts() == [(RUN_ID, "transfer_unavailable")]
    assert getattr(engine, "_call_outcome", None) is None
    assert [e for e, _ in events] == ["transfer.unavailable"]


@needs_pipecat
@pytest.mark.parametrize("over_limit", [False, True], ids=["prompt", "over-limit"])
async def test_a_stuck_unavailable_marker_does_not_delay_prompt_or_hangup(
    writes, events, monkeypatch, over_limit
):
    """〈轉接時隊列不健康的落錄〉寫入卡住不延後話術（含超過上限的掛斷）."""
    from api.services.pipecat import queue_health as qh

    monkeypatch.setattr(qh, "queue_is_healthy", _always_unhealthy)
    writes.mode = "stuck"
    engine = _fake_engine()
    if over_limit:
        engine._transfer_unavailable_announcements = 2  # next one is past the cap
    loop = asyncio.get_running_loop()
    with _run_context():
        started = loop.time()
        res = await asyncio.wait_for(
            _transfer(engine, OPEN, queue_health_config={"queueHealthUrl": "h"}), 1.0
        )
        elapsed = loop.time() - started
    assert elapsed < 0.5
    assert engine._frames
    if over_limit:
        assert res == {"status": "unavailable", "action": "announced_hangup"}
        assert engine._ended
    else:
        assert res == {"status": "unavailable", "action": "back_to_ai"}
        assert not engine._ended


@needs_pipecat
async def test_unavailable_marker_failure_reports_and_the_prompt_plays(
    writes, events, log_lines, monkeypatch
):
    """〈轉接時隊列不健康的落錄〉標記寫入失敗：話術照播，fact transfer_unavailable."""
    from api.services.pipecat import queue_health as qh

    monkeypatch.setattr(qh, "queue_is_healthy", _always_unhealthy)
    writes.mode = "error"
    engine = _fake_engine()
    with _run_context():
        await _transfer(engine, OPEN, queue_health_config={"queueHealthUrl": "h"})
    await _settle()
    assert engine._frames
    (failed,) = [f for e, f in events if e == "call_fact.write_failed"]
    assert failed["reason"] == "error" and failed["fact"] == "transfer_unavailable"
    assert not any(SENTINEL in m for m in log_lines)


@needs_pipecat
async def test_unavailable_marker_timeout(writes, events, monkeypatch):
    from api.services.pipecat import queue_health as qh

    monkeypatch.setattr(qh, "queue_is_healthy", _always_unhealthy)
    monkeypatch.setattr(call_outcome, "CALL_FACT_WRITE_TIMEOUT_S", 0.05)
    writes.mode = "stuck"
    with _run_context():
        await _transfer(
            _fake_engine(), OPEN, queue_health_config={"queueHealthUrl": "h"}
        )
    await asyncio.sleep(0.2)
    (failed,) = [f for e, f in events if e == "call_fact.write_failed"]
    assert failed["reason"] == "timeout" and failed["fact"] == "transfer_unavailable"


# ── call_fact.write_failed alert routing ───────────────────────────────────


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


def test_write_failed_is_windowed_not_immediate():
    assert "call_fact.write_failed" in alerts.WINDOWED_EVENTS
    assert "call_fact.write_failed" not in alerts.IMMEDIATE_EVENTS


async def test_three_write_failures_send_one_summary_with_the_fact(monkeypatch):
    """〈通話標記寫入失敗事件〉資料庫故障時彙總告警：第 3 次恰一則，含 fact=."""
    sent = []

    async def fake_send(url, text):
        sent.append(text)

    monkeypatch.setattr(alerts, "_send", fake_send)
    monkeypatch.setattr(alerts, "_redis", _FakeRedis())
    monkeypatch.setenv("OBS_ALERT_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.setenv("OBS_ERROR_THRESHOLD", "3")
    fields = {
        "room_name": ROOM,
        "reason": "timeout",
        "workflow_run_id": RUN_ID,
        "fact": "after_hours_hangup",
    }
    for i in range(3):
        alerts.notify("call_fact.write_failed", fields)
        await _settle(5)
        assert len(sent) == (1 if i == 2 else 0)
    assert "3 occurrences" in sent[0]
    assert "fact=after_hours_hangup" in sent[0]
    assert "reason=timeout" in sent[0]

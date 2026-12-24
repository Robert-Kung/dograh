"""Press-0 gate tests (S-L3-PRESS0 §4.4).

debounce_ok is pure and runs anywhere. The frame-routing tests instantiate the
real Press0Gate (needs the pipecat FrameProcessor base) and are skipped where
pipecat is not installed; they run in CI/Docker.
"""

import types

import pytest

try:
    # press0_gate imports the pipecat runtime + loguru at module load.
    from api.services.pipecat.press0_gate import debounce_ok

    PIPECAT = True
except ImportError:
    PIPECAT = False

pytestmark = pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")


# --- debounce (pure) ------------------------------------------------------


def test_first_press_always_triggers():
    assert debounce_ok(float("-inf"), 100.0, 0.5) is True


def test_repeat_within_window_blocked():
    assert debounce_ok(100.0, 100.3, 0.5) is False


def test_repeat_after_window_allowed():
    assert debounce_ok(100.0, 100.6, 0.5) is True


def test_window_boundary_inclusive():
    assert debounce_ok(100.0, 100.5, 0.5) is True


# --- gate frame routing (needs pipecat) -----------------------------------


def _make_gate(monkeypatch, *, now_values, execute_result=None):
    """Build a Press0Gate with a fake engine/clock and a recording execute().

    The transfer runs via self.create_task; the fake create_task collects the
    coroutine so tests can await it deterministically via ``drain``.
    """
    from api.services.pipecat import press0_gate as mod
    from api.services.pipecat.press0_gate import Press0Gate

    result = execute_result or {"status": "success", "action": "transferred"}
    calls = {"execute": [], "pushed": [], "interrupts": 0, "queued": [], "tasks": []}

    async def fake_execute(engine, **kwargs):
        calls["execute"].append(kwargs)
        return result

    monkeypatch.setattr(mod, "execute_cold_transfer", fake_execute)

    async def queue_frame(frame):
        calls["queued"].append(frame)

    engine = types.SimpleNamespace(task=types.SimpleNamespace(queue_frame=queue_frame))

    clock = iter(now_values)
    gate = Press0Gate(
        engine=engine,
        room_name="room1",
        config={"destination": "tel:+886912345678", "schedule": None},
        debounce_seconds=0.5,
        monotonic=lambda: next(clock),
    )

    async def fake_push(frame, direction):
        calls["pushed"].append(frame)

    async def fake_interrupt():
        calls["interrupts"] += 1

    def fake_create_task(coro, name=None):
        calls["tasks"].append(coro)
        return None

    gate.push_frame = fake_push
    gate.broadcast_interruption = fake_interrupt
    gate.create_task = fake_create_task

    async def drain():
        for coro in calls["tasks"]:
            await coro
        calls["tasks"].clear()

    calls["drain"] = drain
    return gate, calls


def _dtmf(digit):
    from pipecat.audio.dtmf.types import KeypadEntry
    from pipecat.frames.frames import InputDTMFFrame

    return InputDTMFFrame(button=KeypadEntry(digit))


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_press_zero_transfers_and_is_swallowed(monkeypatch):
    from pipecat.processors.frame_processor import FrameDirection

    gate, calls = _make_gate(monkeypatch, now_values=[1000.0])
    await gate.process_frame(_dtmf("0"), FrameDirection.DOWNSTREAM)
    from api.services.pipecat.empty_llm_turn_fallback import CallerBargeInFrame

    assert calls["interrupts"] == 1  # barge-in fires inline, before the task
    # 0 swallowed, not forwarded; only the barge-in marker goes downstream
    assert [type(f) for f in calls["pushed"]] == [CallerBargeInFrame]
    await calls["drain"]()  # transfer runs off the frame loop

    assert len(calls["execute"]) == 1
    assert calls["execute"][0]["destination"] == "tel:+886912345678"
    # D9 REFER waiting period: LiveKit dial tone, no Google service needed
    assert calls["execute"][0]["play_dialtone"] is True
    assert calls["queued"] == []  # success → no fallback announcement


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_non_zero_key_passes_through(monkeypatch):
    from pipecat.processors.frame_processor import FrameDirection

    gate, calls = _make_gate(monkeypatch, now_values=[1000.0])
    frame = _dtmf("5")
    await gate.process_frame(frame, FrameDirection.DOWNSTREAM)

    assert calls["execute"] == []  # no transfer
    assert calls["pushed"] == [frame]  # forwarded untouched


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_non_dtmf_frame_passes_through(monkeypatch):
    from pipecat.frames.frames import Frame
    from pipecat.processors.frame_processor import FrameDirection

    gate, calls = _make_gate(monkeypatch, now_values=[1000.0])
    frame = Frame()
    await gate.process_frame(frame, FrameDirection.DOWNSTREAM)

    assert calls["execute"] == []
    assert calls["pushed"] == [frame]


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_rapid_repeat_triggers_once(monkeypatch):
    from pipecat.processors.frame_processor import FrameDirection

    # Two presses 0.2s apart — second is inside the 0.5s debounce window.
    gate, calls = _make_gate(monkeypatch, now_values=[1000.0, 1000.2])
    await gate.process_frame(_dtmf("0"), FrameDirection.DOWNSTREAM)
    await gate.process_frame(_dtmf("0"), FrameDirection.DOWNSTREAM)
    await calls["drain"]()

    from api.services.pipecat.empty_llm_turn_fallback import CallerBargeInFrame

    assert len(calls["execute"]) == 1  # only one transfer
    # both 0s swallowed; one barge-in marker for the one trigger
    assert [type(f) for f in calls["pushed"]] == [CallerBargeInFrame]


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_repeat_after_window_triggers_again(monkeypatch):
    from pipecat.processors.frame_processor import FrameDirection

    gate, calls = _make_gate(monkeypatch, now_values=[1000.0, 1000.7])
    await gate.process_frame(_dtmf("0"), FrameDirection.DOWNSTREAM)
    await gate.process_frame(_dtmf("0"), FrameDirection.DOWNSTREAM)
    await calls["drain"]()

    assert len(calls["execute"]) == 2  # outside window → triggers again


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_refer_failure_announces_fallback(monkeypatch):
    from pipecat.frames.frames import TTSSpeakFrame
    from pipecat.processors.frame_processor import FrameDirection

    from api.services.pipecat.press0_gate import _DEFAULT_FAILURE_MESSAGE

    gate, calls = _make_gate(
        monkeypatch,
        now_values=[1000.0],
        execute_result={
            "status": "failed",
            "action": "transfer_failed",
            "reason": "sip_refer_error",
        },
    )
    await gate.process_frame(_dtmf("0"), FrameDirection.DOWNSTREAM)
    await calls["drain"]()

    # Caller is never left silent on failure (C4): a fallback is spoken.
    assert len(calls["queued"]) == 1
    frame = calls["queued"][0]
    assert isinstance(frame, TTSSpeakFrame)
    assert frame.text == _DEFAULT_FAILURE_MESSAGE


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
@pytest.mark.parametrize("reason", ["already_transferring", "call_over"])
async def test_already_transferring_is_silent(monkeypatch, reason):
    from pipecat.processors.frame_processor import FrameDirection

    # The concurrent trigger owns the transfer; the loser must not double-announce.
    # A call that ended before the REFER has nobody left to tell.
    gate, calls = _make_gate(
        monkeypatch,
        now_values=[1000.0],
        execute_result={
            "status": "failed",
            "action": "transfer_failed",
            "reason": reason,
        },
    )
    await gate.process_frame(_dtmf("0"), FrameDirection.DOWNSTREAM)
    await calls["drain"]()

    assert calls["queued"] == []  # no announcement


@pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")
async def test_transfer_crash_still_announces_fallback(monkeypatch):
    """C4 belt: if the executor ever raises (e.g. malformed config leaking
    through), the off-loop task must announce the failure, not die silently
    inside the TaskManager (PR #8 review H1)."""
    from pipecat.processors.frame_processor import FrameDirection

    from api.services.pipecat import press0_gate as mod

    gate, calls = _make_gate(monkeypatch, now_values=[1000.0])

    async def exploding_execute(engine, **kwargs):
        raise ValueError("malformed config leaked")

    monkeypatch.setattr(mod, "execute_cold_transfer", exploding_execute)
    await gate.process_frame(_dtmf("0"), FrameDirection.DOWNSTREAM)
    await calls["drain"]()

    texts = [getattr(f, "text", "") for f in calls["queued"]]
    assert len(texts) == 1 and texts[0]  # spoken fallback, no dead silence


# --- install decision (S-L7-OBS: a gate that cannot install must say so) ---


def _run(mode=None, room_name="cs-+886912345678", destination="tel:+886912345678"):
    """A workflow_run/engine pair for resolve_press0_gate.

    mode is the enum's *value*, not its name — resolve_press0_gate compares
    against WorkflowRunMode.LIVEKIT.value, and a literal "LIVEKIT" here would
    make every assertion pass vacuously down the not-installed path.
    """
    from api.enums import WorkflowRunMode

    run = types.SimpleNamespace(
        id=42,
        mode=WorkflowRunMode.LIVEKIT.value if mode is None else mode,
        initial_context={"room_name": room_name} if room_name else {},
    )

    async def resolve_transfer_call_config():
        return {"destination": destination} if destination is not None else None

    engine = types.SimpleNamespace(
        _call_outcome=None,
        resolve_transfer_call_config=resolve_transfer_call_config,
    )
    return engine, run


@pytest.fixture
def observability(monkeypatch):
    """Capture both observability sinks the install decision writes to."""
    from api.services.observability import call_events, call_outcome

    events, outcomes = [], []
    monkeypatch.setattr(
        call_events, "emit", lambda event, **fields: events.append((event, fields))
    )

    async def fake_record(engine, workflow_run_id, *, outcome, transfer_reason=None):
        outcomes.append((workflow_run_id, outcome, transfer_reason))

    monkeypatch.setattr(call_outcome, "record_call_outcome", fake_record)
    return events, outcomes


@pytest.mark.asyncio
async def test_malformed_destination_records_outcome_not_just_an_event(observability):
    """The event alerts; the annotation is what stays queryable.

    Without the outcome write the run falls through to the unconditional
    ai_completed at the end of the pipeline, so an entire misconfigured
    deployment reads back as clean AI completions (Codex review, PR #13).
    """
    from api.services.pipecat.press0_gate import resolve_press0_gate

    events, outcomes = observability
    engine, run = _run(destination="SIP/human-queue@10.0.0.1")

    assert await resolve_press0_gate(engine, run) is None
    assert [e[0] for e in events] == ["transfer.failed"]
    assert events[0][1]["reason"] == "press0_gate_not_installed"
    # Deliberately NOT "transfer_failed:press0" — that is what a real refused
    # REFER writes, and the whole argument for this write is that annotations
    # stay distinguishable without opening a trace.
    assert outcomes == [(42, "transfer_failed:press0_not_installed", "press0")]


@pytest.mark.asyncio
async def test_valid_destination_installs_the_gate_quietly(observability):
    from api.services.pipecat.press0_gate import resolve_press0_gate

    events, outcomes = observability
    engine, run = _run()

    assert await resolve_press0_gate(engine, run) is not None
    assert events == [] and outcomes == []


@pytest.mark.asyncio
async def test_no_transfer_tool_stays_silent(observability):
    """No transfer_call tool is a workflow choice, not a defect — nothing to alert."""
    from api.services.pipecat.press0_gate import resolve_press0_gate

    events, outcomes = observability
    engine, run = _run(destination=None)

    assert await resolve_press0_gate(engine, run) is None
    assert events == [] and outcomes == []


@pytest.mark.asyncio
async def test_non_livekit_mode_is_untouched(observability):
    from api.services.pipecat.press0_gate import resolve_press0_gate

    events, outcomes = observability
    from api.enums import WorkflowRunMode

    engine, run = _run(
        mode=WorkflowRunMode.WEBRTC.value, destination="SIP/human-queue@10.0.0.1"
    )

    assert await resolve_press0_gate(engine, run) is None
    assert events == [] and outcomes == []


# --- ccp#7: the only quiet branch is "no transfer tool" (D1/D5) ---


def _capture_log():
    """Collect loguru messages so the not-installed wording can be asserted."""
    from loguru import logger

    messages: list[str] = []
    handle = logger.add(
        lambda m: messages.append(m.record["message"]), level="INFO", format="{message}"
    )
    yield messages
    logger.remove(handle)


@pytest.fixture
def log_lines():
    yield from _capture_log()


@pytest.mark.asyncio
async def test_missing_room_name_is_a_defect_not_a_choice(observability):
    """A LIVEKIT run without room_name used to share the quiet info line with
    "no transfer tool". It is the voice-tool template's ``no_room`` case
    (pipecat_engine_custom_tools): emit + outcome, call proceeds."""
    from api.services.pipecat.press0_gate import resolve_press0_gate

    events, outcomes = observability
    engine, run = _run(room_name=None)

    assert await resolve_press0_gate(engine, run) is None
    assert [e[0] for e in events] == ["transfer.failed"]
    assert events[0][1]["reason"] == "no_room"
    assert events[0][1]["transfer_reason"] == "press0"
    assert events[0][1]["workflow_run_id"] == 42
    assert outcomes == [(42, "transfer_failed:press0_not_installed", "press0")]


@pytest.mark.asyncio
async def test_empty_tool_config_is_a_defect(observability):
    """``{}`` never reaches consumers any more — the lookup blanks the
    destination (W2a) — so the shape a tool with an empty config actually
    arrives in is ``{"destination": ""}``. That is a defect, not "no tool"."""
    from api.services.pipecat.press0_gate import resolve_press0_gate

    events, outcomes = observability
    engine, run = _run(destination="")

    assert await resolve_press0_gate(engine, run) is None
    assert [e[0] for e in events] == ["transfer.failed"]
    assert events[0][1]["reason"] == "press0_gate_not_installed"
    assert outcomes == [(42, "transfer_failed:press0_not_installed", "press0")]


@pytest.mark.asyncio
async def test_log_distinguishes_no_room_from_no_tool(observability, log_lines):
    """AC5: the message itself says which case it is."""
    from api.services.pipecat.press0_gate import resolve_press0_gate

    engine, run = _run(destination=None)
    await resolve_press0_gate(engine, run)
    no_tool = [m for m in log_lines if "press-0 gate not installed" in m]
    assert len(no_tool) == 1
    assert "no transfer_call tool" in no_tool[0]
    assert "room_name" not in no_tool[0]

    log_lines.clear()
    engine, run = _run(room_name=None)
    await resolve_press0_gate(engine, run)
    no_room = [m for m in log_lines if "press-0 gate not installed" in m]
    assert len(no_room) == 1
    assert "room_name" in no_room[0]
    assert "no transfer_call tool" not in no_room[0]


# --- ccp#7 D4: the resolver never raises; a DB blip is not dead air ---


def _engine_with_failing_lookup(exc=None, organization_id=None):
    """A stand-in engine carrying the **real** resolver and the **real**
    ``transfer_config_lookup_failed`` property, bound to a minimal self.

    Not a SimpleNamespace with hand-copied attributes (round-2 M1/L6): the
    contract press-0 relies on is the property *name* on PipecatEngine, and a
    rename must fail here, not default silently to False via getattr.
    """
    from api.services.workflow.pipecat_engine import PipecatEngine

    class _Engine:
        resolve_transfer_call_config = PipecatEngine.resolve_transfer_call_config
        _transfer_config_unresolved = PipecatEngine._transfer_config_unresolved
        transfer_config_lookup_failed = PipecatEngine.transfer_config_lookup_failed

        def __init__(self):
            self._room_name = "cs-+886912345678"
            self._workflow_run_id = 42
            self._call_outcome = None
            self._transfer_config_lookup_failed = False
            self.workflow = None

        async def _get_organization_id(self):
            if exc is not None:
                raise exc
            return organization_id

    return _Engine()


@pytest.mark.asyncio
async def test_resolver_db_failure_degrades_to_none_with_event_and_outcome(
    observability,
):
    from api.services.workflow.pipecat_engine import PipecatEngine

    events, outcomes = observability
    engine = _engine_with_failing_lookup(ConnectionError("postgres blip"))

    result = await PipecatEngine.resolve_transfer_call_config(engine)

    assert result is None  # "no transfer gate", the same value the quiet branch returns
    assert engine.transfer_config_lookup_failed is True
    assert [e[0] for e in events] == ["transfer.config_unvalidatable"]
    assert "ConnectionError" in events[0][1]["reason"]
    assert events[0][1]["room_name"] == "cs-+886912345678"
    assert events[0][1]["workflow_run_id"] == 42
    assert outcomes == [(42, "transfer_failed:config_unresolvable", None)]


@pytest.mark.asyncio
async def test_press0_setup_survives_resolver_failure(observability, log_lines):
    """C4 regression: the unguarded call site was ``resolve_press0_gate`` —
    the exception left pipeline setup and the caller got silence. With the
    guard in the resolver the gate simply does not install — and says it was
    the lookup, not a workflow choice (review gate #2)."""
    from api.services.pipecat.press0_gate import resolve_press0_gate

    events, outcomes = observability
    # The engine handed to resolve_press0_gate *is* the one whose resolver
    # fails: the flag press-0 reads is set by the real resolver on the same
    # object, through the real property name (round-2 M1).
    engine = _engine_with_failing_lookup(RuntimeError("orm error"))
    _, run = _run()

    assert await resolve_press0_gate(engine, run) is None  # did not raise
    assert [e[0] for e in events] == ["transfer.config_unvalidatable"]
    assert [o[1] for o in outcomes] == ["transfer_failed:config_unresolvable"]
    line = [m for m in log_lines if "press-0 gate not installed" in m]
    assert len(line) == 1 and "lookup failed" in line[0]
    assert "workflow choice" not in line[0]


@pytest.mark.asyncio
async def test_orgless_run_is_unresolved_not_a_choice(observability, log_lines):
    """Round-2 M3: the engine path used to return None quietly for a run with
    no organization while the capacity gate called the same state a defect.
    One verdict on both paths: unresolved."""
    from api.services.pipecat.press0_gate import resolve_press0_gate

    events, outcomes = observability
    engine = _engine_with_failing_lookup(organization_id=None)
    _, run = _run()

    assert await resolve_press0_gate(engine, run) is None
    assert [e[0] for e in events] == ["transfer.config_unvalidatable"]
    assert "no organization" in events[0][1]["reason"]
    assert [o[1] for o in outcomes] == ["transfer_failed:config_unresolvable"]
    line = [m for m in log_lines if "press-0 gate not installed" in m]
    assert len(line) == 1 and "lookup failed" in line[0]
    assert "workflow choice" not in line[0]

"""The engine's opening lock, without a pipeline (opening-no-barge-in 2.1).

Frames are fed to ``should_mute_user`` the way the user aggregator feeds
every frame through it; time comes from an injected clock. The lock on a real
pipeline: ``test_opening_no_barge_in``.
"""

import types
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InterruptionFrame,
    LLMContextFrame,
    TTSSpeakFrame,
    UserSpeakingFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.utils.enums import EndTaskReason

from api.services.workflow import pipecat_engine
from api.services.workflow.dto import (
    Position,
    ReactFlowDTO,
    RFNodeDTO,
    StartCallNodeData,
)
from api.services.workflow.pipecat_engine import (
    OPENING_LOCK_BACKSTOP_SECONDS,
    OPENING_PLAY_LIMIT_SECONDS,
    FirstTurn,
    PipecatEngine,
)
from api.services.workflow.workflow_graph import WorkflowGraph

GREETING = "我是 AI 智慧客服，請問今天有什麼需要？"


def _engine(**start) -> PipecatEngine:
    """A real engine around a recording task and LLM queue and a fake clock
    (``engine.now``: seconds, move it with ``engine.now[0] += ...``)."""
    start.setdefault("allow_interrupt", True)
    workflow = WorkflowGraph(
        ReactFlowDTO(
            nodes=[
                RFNodeDTO(
                    id="start",
                    type="startCall",
                    position=Position(x=0, y=0),
                    data=StartCallNodeData(
                        name="Start Call",
                        prompt="Start",
                        add_global_prompt=False,
                        extraction_enabled=False,
                        **start,
                    ),
                )
            ],
            edges=[],
        )
    )
    queued = []

    async def task_queue(frame):
        queued.append(("task", frame))

    async def llm_queue(frame, *args):
        queued.append(("llm", frame))

    engine = PipecatEngine(
        llm=types.SimpleNamespace(queue_frame=llm_queue),
        context=LLMContext(),
        workflow=workflow,
        call_context_vars={},
    )
    engine.task = types.SimpleNamespace(queue_frame=task_queue)
    engine.queued = queued
    engine.now = [100.0]
    engine._opening_clock = lambda: engine.now[0]
    engine._current_node = workflow.nodes["start"]
    return engine


async def _frame(engine, frame=None) -> bool:
    return await engine.should_mute_user(frame or UserSpeakingFrame())


async def _speech(engine, count: int = 1) -> None:
    """``count`` bot utterances, start to stop."""
    for _ in range(count):
        await _frame(engine, BotStartedSpeakingFrame())
        await _frame(engine, BotStoppedSpeakingFrame())


def _interruptions(engine) -> list:
    return [f for where, f in engine.queued if isinstance(f, InterruptionFrame)]


# ── the stop count ────────────────────────────────────────────────────────


async def test_unarmed_the_engine_mutes_as_before():
    engine = _engine()
    assert await _frame(engine) is False
    await _frame(engine, BotStartedSpeakingFrame())
    assert await _frame(engine) is False  # the node allows interruption


async def test_stops_do_not_release_the_lock_before_the_opening_is_queued():
    engine = _engine()
    assert engine.arm_opening_lock() is True

    await _speech(engine, 5)

    assert await _frame(engine) is True
    assert engine.opening_lock_armed


@pytest.mark.parametrize("ahead", [0, 1])
async def test_the_lock_goes_once_the_opening_itself_has_stopped(ahead):
    engine = _engine()
    engine.arm_opening_lock()
    engine.set_opening_speech_ahead(ahead)

    for _ in range(ahead):
        await _speech(engine)  # the notice
        assert await _frame(engine) is True
    await _frame(engine, BotStartedSpeakingFrame())  # the opening
    assert await _frame(engine) is True
    await _frame(engine, BotStoppedSpeakingFrame())

    assert engine.opening_lock_armed is False
    assert await _frame(engine) is False


async def test_stops_before_the_opening_is_queued_count_from_arming():
    engine = _engine()
    await _speech(engine, 2)  # before the call's opening sequence
    engine.arm_opening_lock()
    await _speech(engine)  # the notice, played before the opening is queued
    engine.set_opening_speech_ahead(1)
    assert await _frame(engine) is True

    await _speech(engine)  # the opening

    assert engine.opening_lock_armed is False


async def test_stops_while_the_pipeline_is_muted_are_counted():
    engine = _engine()
    engine.arm_opening_lock()
    engine.set_opening_speech_ahead(1)
    engine.set_mute_pipeline(True)  # the closed default sentence plays muted
    await _speech(engine)
    engine.set_mute_pipeline(False)

    await _speech(engine)

    assert engine.opening_lock_armed is False


async def test_the_speech_ahead_is_set_once():
    engine = _engine()
    engine.arm_opening_lock()
    engine.set_opening_speech_ahead(1)
    engine.set_opening_speech_ahead(0)

    await _speech(engine)

    assert engine.opening_lock_armed  # still 1 ahead: the notice


# ── arming ────────────────────────────────────────────────────────────────


async def test_arming_is_a_one_shot_latch():
    engine = _engine()
    assert engine.arm_opening_lock() is True
    engine.now[0] += 5
    assert engine.arm_opening_lock() is False  # already armed: nothing moves
    engine.set_opening_speech_ahead(0)
    await _speech(engine)
    assert engine.opening_lock_armed is False

    assert engine.arm_opening_lock() is False
    assert engine.opening_lock_armed is False


@pytest.mark.parametrize(
    "setup",
    [
        lambda e: setattr(e, "_livekit_transfer_in_progress", True),
        lambda e: setattr(e, "_transfer_attempts", 1),
        lambda e: setattr(e, "_call_disposed", True),
    ],
    ids=["transfer-in-progress", "pressed-0-during-the-ringer", "call-disposed"],
)
async def test_not_armed_once_a_transfer_started_or_the_call_is_over(setup):
    engine = _engine()
    setup(engine)

    assert engine.arm_opening_lock() is False
    assert engine.opening_lock_armed is False
    engine.__dict__.pop("_livekit_transfer_in_progress", None)
    engine._transfer_attempts = 0
    engine._call_disposed = False
    assert engine.arm_opening_lock() is False  # the latch is spent


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        ({"greeting_type": "text", "greeting": GREETING}, True),
        ({"greeting_type": "text", "greeting": "{{caller_name}}"}, True),  # as set
        ({"greeting_type": "audio", "greeting_recording_id": "7"}, True),
        ({"greeting_type": "audio", "greeting": GREETING}, True),  # no id: the text
        ({"greeting_type": "audio"}, False),
        ({}, False),
    ],
)
async def test_whether_the_node_has_a_greeting_follows_get_node_greeting(
    start, expected
):
    engine = _engine(**start)
    assert engine.node_has_greeting("start") is expected
    assert engine.node_has_greeting("missing") is False


# ── a transfer ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("ahead", [0, 1])
async def test_a_transfer_during_the_opening_releases_and_interrupts(ahead):
    engine = _engine()
    engine.arm_opening_lock()
    engine.set_opening_speech_ahead(ahead)
    await _speech(engine, ahead)
    await _frame(engine, BotStartedSpeakingFrame())  # the opening plays

    engine._transfer_attempts += 1  # pressed 0 / the safetynet
    assert await _frame(engine) is False

    assert engine.opening_lock_armed is False
    assert len(_interruptions(engine)) == 1
    assert [where for where, _ in engine.queued] == ["llm"]


@pytest.mark.parametrize("ahead", [None, 1])
async def test_a_transfer_before_the_speech_ahead_played_does_not_interrupt(ahead):
    engine = _engine()
    engine.arm_opening_lock()
    if ahead is not None:
        engine.set_opening_speech_ahead(ahead)
    await _frame(engine, BotStartedSpeakingFrame())  # the notice plays

    engine._transfer_attempts += 1
    await _frame(engine)

    assert engine.opening_lock_armed is False
    assert _interruptions(engine) == []


# ── the deadlines ─────────────────────────────────────────────────────────


async def test_the_play_limit_runs_from_the_openings_turn():
    engine = _engine()
    engine.arm_opening_lock()
    engine.set_opening_speech_ahead(1)
    engine.now[0] += 30  # the notice is long: the limit has not started
    await _speech(engine)  # the notice stopped: the opening's turn
    engine.now[0] += OPENING_PLAY_LIMIT_SECONDS - 0.1
    assert await _frame(engine) is True

    engine.now[0] += 0.1
    assert await _frame(engine) is False
    assert engine.opening_lock_armed is False


async def test_the_play_limit_runs_from_queueing_with_nothing_ahead():
    engine = _engine()
    engine.arm_opening_lock()
    engine.now[0] += 2
    engine.set_opening_speech_ahead(0)
    engine.now[0] += OPENING_PLAY_LIMIT_SECONDS
    assert await _frame(engine) is False


async def test_the_backstop_runs_from_arming_whatever_the_progress():
    engine = _engine()
    engine.arm_opening_lock()
    engine.now[0] += OPENING_LOCK_BACKSTOP_SECONDS - 0.1
    assert await _frame(engine) is True  # nothing ever stopped

    engine.now[0] += 0.1
    assert await _frame(engine) is False
    assert engine.opening_lock_armed is False


# ── the opening queued, or not ────────────────────────────────────────────


async def _open(engine, **kwargs):
    return await engine.queue_node_opening(
        node_id="start", generate_if_no_greeting=True, **kwargs
    )


async def test_a_text_greeting_sets_the_speech_ahead():
    engine = _engine(greeting_type="text", greeting=GREETING)
    engine.arm_opening_lock()

    assert await _open(engine, opening_speech_ahead=1) == "greeting"

    assert engine._opening_speech_ahead == 1
    assert [type(f) for _, f in engine.queued] == [TTSSpeakFrame]


async def test_a_recorded_greeting_sets_the_speech_ahead(monkeypatch):
    monkeypatch.setattr(pipecat_engine, "play_audio", AsyncMock())
    engine = _engine(greeting_type="audio", greeting_recording_id="7")
    engine.set_fetch_recording_audio(
        AsyncMock(return_value=types.SimpleNamespace(audio=b"\x01\x00", transcript="t"))
    )
    engine.set_transport_output(types.SimpleNamespace(queue_frame=AsyncMock()))
    engine.arm_opening_lock()

    assert await _open(engine, opening_speech_ahead=0) == "greeting"
    assert engine._opening_speech_ahead == 0


def _failed_fetch(engine):
    engine.set_fetch_recording_audio(AsyncMock(return_value=None))
    engine.set_transport_output(types.SimpleNamespace(queue_frame=AsyncMock()))


@pytest.mark.parametrize(
    ("start", "setup"),
    [
        ({}, None),
        ({"greeting_type": "text", "greeting": "{{caller_name}}"}, None),
        ({"greeting_type": "audio", "greeting_recording_id": "7"}, _failed_fetch),
    ],
    ids=["no-greeting", "renders-empty", "recording-fetch-failed"],
)
async def test_falling_to_the_ai_first_turn_releases_before_waiting(start, setup):
    engine = _engine(**start)
    if setup:
        setup(engine)
    engine.arm_opening_lock()
    armed_while_waiting = []

    async def waiter():
        armed_while_waiting.append(engine.opening_lock_armed)
        return FirstTurn.NOW

    assert (
        await _open(engine, opening_speech_ahead=1, wait_before_generation=waiter)
        == "llm"
    )
    assert armed_while_waiting == [False]
    assert [type(f) for _, f in engine.queued] == [LLMContextFrame]


async def test_an_opening_queued_without_the_argument_leaves_the_lock_alone():
    """Text chat and node transitions never pass ``opening_speech_ahead``."""
    engine = _engine()
    engine.arm_opening_lock()

    await _open(engine, wait_before_generation=AsyncMock(return_value=FirstTurn.NOW))

    assert engine.opening_lock_armed
    assert engine._opening_speech_ahead is None


async def test_ending_the_call_releases_the_lock():
    engine = _engine()
    engine.arm_opening_lock()

    await engine.end_call_with_reason(EndTaskReason.PIPELINE_ERROR.value)

    assert engine.opening_lock_armed is False
    assert await _frame(engine) is True  # muted as the call ends, as before

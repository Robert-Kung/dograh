"""The opening after system speech, without a pipeline
(opening-greeting-intro tasks 2.2, 2.3, 2.4).

- 2.3: a text greeting following system speech drops its leading greeting
  word (design D3); recordings and LLM first turns are left alone;
- 2.2: the LLM first turn awaits its waiter, and only that branch does;
  :func:`closed_greeting.notice_waiter` decides when there is anything to
  wait for;
- 2.4: text-chat never passes either.

The order on a real pipeline: ``test_opening_order_pipeline``.
"""

import inspect
import types
from unittest.mock import AsyncMock, MagicMock

import pytest
from pipecat.frames.frames import LLMContextFrame, LLMRunFrame, TTSSpeakFrame
from pipecat.processors.aggregators.llm_context import LLMContext

from api.services.pipecat import closed_greeting as cg
from api.services.pipecat.livekit_failure_exits import CallFailureState
from api.services.workflow import pipecat_engine
from api.services.workflow.dto import (
    Position,
    ReactFlowDTO,
    RFNodeDTO,
    StartCallNodeData,
)
from api.services.workflow.pipecat_engine import (
    FirstTurn,
    PipecatEngine,
    starts_with_greeting,
    strip_leading_greeting,
)
from api.services.workflow.workflow_graph import WorkflowGraph

# ── 2.3 the greeting word ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("您好，我是 AI 客服。", "我是 AI 客服。"),
        ("你好 我是 AI 客服。", "我是 AI 客服。"),
        ("  您好！請問有什麼需要？", "請問有什麼需要？"),
        ("您好,我是客服", "我是客服"),
        ("您好。", "您好。"),  # nothing would remain: as written
        ("您好", "您好"),
        ("您好像是第一次來電，我是 AI 客服。", "您好像是第一次來電，我是 AI 客服。"),
        ("我是 AI 客服，您好。", "我是 AI 客服，您好。"),  # only a leading one
        ("哈囉，我是 AI 客服。", "哈囉，我是 AI 客服。"),  # closed set
    ],
)
def test_strip_leading_greeting(text, expected):
    assert strip_leading_greeting(text) == expected


def _engine(**start) -> tuple[PipecatEngine, list]:
    """A real engine around a recording task and LLM queue."""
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
    return engine, queued


async def _open(engine, **kwargs):
    return await engine.queue_node_opening(
        node_id="start", generate_if_no_greeting=True, **kwargs
    )


@pytest.mark.parametrize(
    ("after", "spoken"), [(True, "我是 AI 客服。"), (False, "您好，我是 AI 客服。")]
)
async def test_a_text_greeting_drops_its_greeting_word_only_after_a_system_greeting(
    after, spoken
):
    engine, queued = _engine(greeting_type="text", greeting="您好，我是 AI 客服。")
    waiter = AsyncMock(return_value=FirstTurn.NOW)

    assert (
        await _open(engine, after_greeting=after, wait_before_generation=waiter)
        == "greeting"
    )

    ((where, frame),) = queued
    assert where == "task" and isinstance(frame, TTSSpeakFrame)
    assert frame.text == spoken and frame.append_to_context is True
    waiter.assert_not_awaited()  # a text greeting rides the TTS queue already


async def test_a_recorded_greeting_is_left_alone(monkeypatch):
    played = []

    async def play_audio(audio, *, transcript, **kwargs):
        played.append(transcript)

    monkeypatch.setattr(pipecat_engine, "play_audio", play_audio)
    engine, queued = _engine(greeting_type="audio", greeting_recording_id="7")

    async def fetch(recording_pk):
        return types.SimpleNamespace(audio=b"\x01\x00", transcript="您好，錄音開場")

    engine.set_fetch_recording_audio(fetch)
    engine.set_transport_output(types.SimpleNamespace(queue_frame=AsyncMock()))
    waiter = AsyncMock(return_value=FirstTurn.NOW)

    assert (
        await _open(engine, after_greeting=True, wait_before_generation=waiter)
        == "greeting"
    )
    assert played == ["您好，錄音開場"]
    assert queued == []
    waiter.assert_not_awaited()


# ── 2.2 the LLM first turn's waiter ───────────────────────────────────────


@pytest.mark.parametrize(
    ("go_on", "result", "frames"),
    [(FirstTurn.NOW, "llm", 1), (FirstTurn.SKIP, "none", 0)],
)
async def test_the_llm_first_turn_awaits_its_waiter(go_on, result, frames):
    engine, queued = _engine()
    order = []

    async def waiter():
        order.append("waited")
        return go_on

    assert (
        await _open(engine, after_greeting=True, wait_before_generation=waiter)
        == result
    )
    assert order == ["waited"]
    assert len(queued) == frames
    if frames:
        ((where, frame),) = queued
        assert where == "llm" and isinstance(frame, LLMContextFrame)


async def test_an_unconfirmed_notice_queues_the_first_turn_from_the_pipeline_head():
    """Not confirmed played: the notice may still sit upstream of the LLM, so
    the first turn rides the same queue behind it instead of jumping in."""
    engine, queued = _engine()
    waiter = AsyncMock(return_value=FirstTurn.BEHIND_QUEUED_SPEECH)

    assert await _open(engine, wait_before_generation=waiter) == "llm"
    ((where, frame),) = queued
    assert where == "task" and isinstance(frame, LLMRunFrame)


async def test_a_greeting_rendering_empty_goes_to_the_llm_and_waits():
    engine, queued = _engine(greeting_type="text", greeting="{{caller_name}}")
    waiter = AsyncMock(return_value=FirstTurn.NOW)

    assert await _open(engine, wait_before_generation=waiter) == "llm"
    waiter.assert_awaited_once()
    assert [where for where, _ in queued] == ["llm"]


async def test_a_failed_recording_fetch_falls_to_the_llm_and_waits():
    engine, queued = _engine(greeting_type="audio", greeting_recording_id="7")
    engine.set_fetch_recording_audio(AsyncMock(return_value=None))
    engine.set_transport_output(types.SimpleNamespace(queue_frame=AsyncMock()))
    waiter = AsyncMock(return_value=FirstTurn.NOW)

    assert await _open(engine, wait_before_generation=waiter) == "llm"
    waiter.assert_awaited_once()


async def test_without_a_waiter_the_llm_first_turn_is_queued_at_once():
    engine, queued = _engine()
    assert await _open(engine) == "llm"
    assert [where for where, _ in queued] == ["llm"]


def _exits(*, watchdog=True):
    return types.SimpleNamespace(
        state=CallFailureState(), watchdog=MagicMock() if watchdog else None
    )


def _ending_engine():
    return types.SimpleNamespace(is_call_disposed=lambda: False, _transfer_attempts=0)


def test_no_notice_means_no_wait():
    assert (
        cg.notice_waiter(_ending_engine(), _exits(), cg.NoticeMark(queued=False))
        is None
    )


@pytest.mark.parametrize(
    "exits, mark",
    [(_exits(watchdog=False), 3), (None, 3), (_exits(), None)],
    ids=["no-watchdog", "no-exits", "no-mark"],
)
def test_a_call_that_cannot_confirm_playback_does_not_wait_and_says_so(
    monkeypatch, exits, mark
):
    logged = []
    monkeypatch.setattr(cg.logger, "info", logged.append)

    waiter = cg.notice_waiter(
        _ending_engine(), exits, cg.NoticeMark(queued=True, started_mark=mark)
    )

    assert waiter is None
    assert len(logged) == 1 and "no safetynet watchdog" in logged[0]


@pytest.mark.parametrize(
    ("ahead", "go_on"),
    [
        ("played", FirstTurn.NOW),
        # late rather than silent (C4), and still behind the queued notice
        ("notice_unconfirmed", FirstTurn.BEHIND_QUEUED_SPEECH),
        ("yielded", FirstTurn.SKIP),  # a transfer or the call's end owns what follows
        ("tts_unavailable", FirstTurn.SKIP),  # the safetynet already took the call
    ],
)
async def test_the_waiter_says_whether_the_first_turn_may_follow(
    monkeypatch, ahead, go_on
):
    seen = {}

    async def wait_notice_played(state, notice, *, yielded):
        seen["notice"] = notice
        return ahead

    monkeypatch.setattr(cg, "wait_notice_played", wait_notice_played)
    notice = cg.NoticeMark(queued=True, started_mark=3)
    waiter = cg.notice_waiter(_ending_engine(), _exits(), notice)

    assert await waiter() == go_on
    assert seen["notice"] == notice


async def test_a_failing_wait_still_lets_the_first_turn_follow(monkeypatch):
    async def wait_notice_played(state, notice, *, yielded):
        raise RuntimeError("tracker broke")

    monkeypatch.setattr(cg, "wait_notice_played", wait_notice_played)
    waiter = cg.notice_waiter(
        _ending_engine(), _exits(), cg.NoticeMark(queued=True, started_mark=3)
    )
    assert await waiter() == FirstTurn.BEHIND_QUEUED_SPEECH


@pytest.mark.parametrize(
    ("played", "queued", "greets", "drop"),
    [
        (cg._Played.PLAYBACK_STALLED, True, True, True),  # a greeting notice
        (cg._Played.PLAYED, True, True, True),
        (cg._Played.PLAYED, False, False, False),  # the default does not greet
        (cg._Played.PLAYED, True, False, False),  # nor does this notice
    ],
)
async def test_the_closed_opening_drops_its_greeting_word_only_after_a_system_greeting(
    monkeypatch, played, queued, greets, drop
):
    """livekit-pipeline 〈開場不重複問候〉: only system speech that itself
    greeted makes the opening drop its 您好."""
    opened = []

    async def speak_and_wait(*args, **kwargs):
        return played

    async def original_opening(engine, *, after_greeting=False, **_):
        opened.append(after_greeting)

    monkeypatch.setattr(cg, "speak_and_wait", speak_and_wait)
    monkeypatch.setattr(cg, "_original_opening", original_opening)
    engine = types.SimpleNamespace(
        is_call_disposed=lambda: False,
        _transfer_attempts=0,
        set_mute_pipeline=lambda _: None,
        disarm_opening_lock=lambda reason: None,
    )

    await cg._default_then_opening(
        engine,
        _exits(),
        cg.NoticeMark(queued=queued, started_mark=3 if queued else None, greets=greets),
    )

    assert opened == [drop]


# ── 2.4 who passes what ───────────────────────────────────────────────────


def test_text_chat_passes_neither():
    """text-chat opens through queue_node_opening with its own defaults."""
    from api.services.workflow import text_chat_runner

    source = inspect.getsource(text_chat_runner)
    assert "queue_node_opening" in source
    assert "after_greeting" not in source
    assert "wait_before_generation" not in source


def test_the_closed_default_sentence_does_not_greet():
    """The closed path counts only the notice as a greeting (design D3). If
    the default sentence ever greets, decide whether it should count."""
    assert not starts_with_greeting(cg.DEFAULT_CLOSED_GREETING)


@pytest.mark.parametrize("played", ["played", "start_timeout", "playback_stalled"])
@pytest.mark.parametrize("greets", [True, False])
async def test_the_closed_opening_follows_the_notice_greeting_whatever_the_default_did(
    monkeypatch, played, greets
):
    """design R3a: the default sentence's outcome does not change the call."""

    async def speak_and_wait(engine, state, text, notice, **kwargs):
        return played

    monkeypatch.setattr(cg, "speak_and_wait", speak_and_wait)
    opened = []

    async def queue_node_opening(**kwargs):
        opened.append(kwargs)

    engine = types.SimpleNamespace(
        workflow=types.SimpleNamespace(start_node_id="start"),
        queue_node_opening=queue_node_opening,
        set_mute_pipeline=lambda mute: None,
        is_call_disposed=lambda: False,
        _transfer_attempts=0,
        disarm_opening_lock=lambda reason: None,
    )

    await cg._default_then_opening(
        engine, _exits(), cg.NoticeMark(queued=True, started_mark=3, greets=greets)
    )

    ((kwargs,),) = [opened]
    assert kwargs["after_greeting"] is greets
    assert "wait_before_generation" not in kwargs  # it already waited itself

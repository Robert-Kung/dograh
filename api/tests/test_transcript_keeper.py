"""Final transcripts survive the interruption their own turn starts
(livekit-silent-gaps 2.6, design D9).

The pipeline is the production ``build_pipeline`` with the production turn and
mute strategies (``idle_pipeline`` with ``stt``); the caller is only heard
(``HeardCaller``).
"""

import asyncio
import dataclasses
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pipecat.frames.frames import (
    InterimTranscriptionFrame,
    TranscriptionFrame,
    UninterruptibleFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.transcriptions.language import Language

from api.services.pipecat.livekit_failure_exits import CallFailureState
from api.services.pipecat.pipeline_builder import (
    build_pipeline,
    build_realtime_pipeline,
)
from api.services.pipecat.realtime_feedback_observer import RealtimeFeedbackObserver
from api.tests.support.heard_caller import HeardCaller
from api.tests.support.idle_pipeline import (
    GREETING,
    FrameProcessorPassthrough,
    build_idle_call,
    run_idle_call,
    scripted_llm,
    seen,
)
from api.tests.support.livekit_failure_fakes import until

pytestmark = pytest.mark.usefixtures(
    "reset_safetynet_latch", "no_leaked_background_tasks"
)

WORDS = "掛斷。"
ANSWER = "好的，這就為您處理。"


@pytest.fixture(autouse=True)
def _no_db():
    with patch(
        "api.db:db_client.get_organization_id_by_workflow_run_id",
        new_callable=AsyncMock,
        return_value=1,
    ):
        yield


async def _call(workflow, *replies, script, **kwargs):
    caller = HeardCaller()
    call = await build_idle_call(
        workflow, scripted_llm(*replies), stt=caller, idle_timeout=60, **kwargs
    )
    call.stt = caller
    call.turns = []

    @call.user_aggregator.event_handler("on_user_turn_stopped")
    async def stopped(_aggregator, _strategy, message):
        call.turns.append(message.content)

    async def run(call):
        await script(call)
        await call.engine.end_call_with_reason("test", abort_immediately=True)

    await run_idle_call(call, script=run)
    return call


def _caller_said(call):
    return [
        m["content"]
        for m in call.engine.context.messages
        if m["role"] == "user" and m["content"] == WORDS
    ]


async def _open_for_interruptions(call):
    await until(lambda: not call.user_aggregator._user_is_muted)
    call.engine._current_node.allow_interrupt = True


@pytest.mark.parametrize("bot_talking", [True, False], ids=["bot-talking", "quiet"])
async def test_interim_and_final_in_the_same_instant_keep_the_words(
    three_node_workflow_no_variable_extraction, bot_talking
):
    """Run 336: VAD misses a quiet short sentence and the interim starts the
    turn; the interruption used to clear the final right behind it."""

    async def script(call):
        await seen(call, "bot_stopped")
        await _open_for_interruptions(call)
        if bot_talking:
            await call.stt.final("請問營業時間？")
            await seen(call, "bot_started", 2)
        await call.stt.quiet_words(WORDS)
        await until(lambda: WORDS in call.turns)
        await seen(call, "bot_stopped", 3 if bot_talking else 2)

    replies = [GREETING, *(["我們的營業時間是" * 20] if bot_talking else []), ANSWER]
    call = await _call(
        three_node_workflow_no_variable_extraction, *replies, script=script
    )

    assert _caller_said(call) == [WORDS]
    assert "" not in call.turns
    assert call.tts.received_texts[-1] == ANSWER


async def test_a_muted_caller_stays_muted(three_node_workflow_no_variable_extraction):
    """Before the greeting has played the mute strategies drop finals, kept
    or not."""

    async def script(call):
        await seen(call, "bot_started")
        await call.stt.quiet_words(WORDS)
        await seen(call, "bot_stopped")
        await asyncio.sleep(1.0)

    call = await _call(
        three_node_workflow_no_variable_extraction, GREETING, ANSWER, script=script
    )

    assert call.turns == []
    assert _caller_said(call) == []
    assert call.llm.get_current_step() == 1


async def test_words_are_kept_where_the_stt_decides_on_turns(
    three_node_workflow_no_variable_extraction,
):
    async def script(call):
        await seen(call, "bot_stopped")
        await _open_for_interruptions(call)
        await call.stt.push_frame(UserStartedSpeakingFrame())
        await call.stt.final(WORDS)
        await asyncio.sleep(0.2)
        await call.stt.push_frame(UserStoppedSpeakingFrame())
        await seen(call, "bot_stopped", 2)

    call = await _call(
        three_node_workflow_no_variable_extraction,
        GREETING,
        ANSWER,
        script=script,
        external_turns=True,
    )

    assert _caller_said(call) == [WORDS]


def _names(pipeline):
    return [type(p).__name__ for p in pipeline.processors]


def test_only_cascaded_livekit_pipelines_keep_finals():
    """Directly behind the STT where there is a failure state (cascaded
    LIVEKIT); web calls and realtime pipelines are as before."""
    transport = MagicMock()
    transport.input.side_effect = lambda: FrameProcessorPassthrough()
    transport.output.side_effect = lambda: FrameProcessorPassthrough()

    def build(state):
        stt = HeardCaller()
        rest = [FrameProcessorPassthrough() for _ in range(7)]
        return _names(build_pipeline(transport, stt, *rest, failure_state=state))

    livekit = build(CallFailureState())
    assert livekit[livekit.index("HeardCaller") + 1] == "TranscriptKeeper"
    assert livekit.count("TranscriptKeeper") == 1
    assert "TranscriptKeeper" not in build(None)

    rest = [FrameProcessorPassthrough() for _ in range(6)]
    assert "TranscriptKeeper" not in _names(build_realtime_pipeline(transport, *rest))


async def _through_keeper(frame):
    from api.services.pipecat.transcript_keeper import TranscriptKeeper

    keeper = TranscriptKeeper()
    out = []

    async def push(frame, direction=FrameDirection.DOWNSTREAM):
        out.append(frame)

    keeper.push_frame = push
    # Direct mode: pushed by the time queue_frame returns.
    await keeper.queue_frame(frame)
    [got] = out
    return got


async def test_every_field_is_carried_over():
    frame = TranscriptionFrame(
        WORDS, "caller", "t0", language=Language.ZH, result={"r": 1}, finalized=True
    )
    frame.includes_inter_frame_spaces = True
    frame.append_to_context = False
    frame.skip_tts = True
    frame.pts = 123
    frame.metadata = {"k": "v"}
    frame.transport_source = "in"
    frame.transport_destination = "out"
    frame.broadcast_sibling_id = 7

    kept = await _through_keeper(frame)

    assert isinstance(kept, TranscriptionFrame)
    assert isinstance(kept, UninterruptibleFrame)
    for field in dataclasses.fields(TranscriptionFrame):
        assert getattr(kept, field.name) == getattr(frame, field.name), field.name


async def test_interims_are_handed_on_as_they_are():
    frame = InterimTranscriptionFrame(WORDS, "caller", "t0")

    assert await _through_keeper(frame) is frame


async def test_a_kept_final_is_reported_once():
    """The live transcript shows the STT's frame and the kept one as one."""
    sent = []

    async def ws(message):
        sent.append(message)

    observer = RealtimeFeedbackObserver(ws_sender=ws, logs_buffer=None)
    frame = TranscriptionFrame(WORDS, "caller", "t0")
    for seen_frame in (frame, await _through_keeper(frame)):
        await observer.on_push_frame(
            types.SimpleNamespace(
                frame=seen_frame,
                direction=FrameDirection.DOWNSTREAM,
                source=None,
                destination=None,
            )
        )
    await observer.cleanup()

    assert len(sent) == 1

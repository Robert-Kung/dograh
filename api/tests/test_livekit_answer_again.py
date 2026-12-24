"""Calls on which sounds without words cut the AI off
(livekit-silent-gaps 2.1–2.3, 2.5, 3.6; design D2–D4, D9).

The production ``build_pipeline`` with the production turn and mute strategies,
a caller who is only heard (``HeardCaller``: nobody pushes turn boundaries) and
the real LiveKit output transport. The LLM and the TTS are mocks.
"""

import asyncio
import types
from unittest.mock import AsyncMock, patch

import pytest
from loguru import logger
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.frames.frames import InputDTMFFrame

from api.services.pipecat.empty_llm_turn_fallback import (
    EMPTY_LLM_TURN_FALLBACK_TEXT,
    EmptyLLMTurnFallbackProcessor,
)
from api.services.pipecat.livekit_owed_reply import ANSWER_AGAIN_PROMPT
from api.services.pipecat.transfer_context_handoff import snapshot_messages
from api.services.workflow.pipecat_engine_variable_extractor import (
    VariableExtractionManager,
)
from api.tests.support.heard_caller import HeardCaller
from api.tests.support.idle_pipeline import (
    GREETING,
    DelayedMockLLM,
    ScriptedTTS,
    build_idle_call,
    run_idle_call,
    seen,
)
from api.tests.support.livekit_failure_fakes import until
from api.tests.support.livekit_playout import PlayoutTransport
from pipecat.tests import MockLLMService

pytestmark = pytest.mark.usefixtures(
    "reset_safetynet_latch", "no_leaked_background_tasks"
)

QUESTION = "請問營業時間？"
FIRST = "我們的營業時間是早上九點。"
AGAIN = "早上九點到晚上六點。"
LATER = "地址在台北。"
WORDS = "掛斷。"


@pytest.fixture(autouse=True)
def _no_db():
    with patch(
        "api.db:db_client.get_organization_id_by_workflow_run_id",
        new_callable=AsyncMock,
        return_value=1,
    ):
        yield


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(
        lambda m: lines.append((m.record["level"].name, m.record["message"])),
        level="INFO",
    )
    yield lines
    logger.remove(sink)


def _reply_logs(logs):
    return [line for line in logs if line[1].startswith("reply lost")]


def _text(text):
    return MockLLMService.create_text_chunks(text)


def _tool(text=""):
    if text:
        return MockLLMService.create_mixed_chunks(text, "lookup", {})
    return MockLLMService.create_function_call_chunks("lookup", {})


class Call(types.SimpleNamespace):
    """A running call and what the caller hears of it."""

    async def noise(self, seconds=0.4):
        await self.stt.noise(seconds)

    async def heard_out(self, text, count=1):
        """Until ``text`` has been played to its end."""
        await until(lambda: self.replies().count(text) >= count, timeout=8)

    def replies(self):
        """Every sentence the bot finished saying, in order."""
        return [
            m["content"]
            for m in self.engine.context.messages
            if m["role"] == "assistant" and m.get("content")
        ]

    def asked_again(self):
        """Requests to the LLM that carried the prompt."""
        return sum(_prompted(messages) for messages in self.requests)

    def said(self, text):
        return sum(
            m["role"] == "user" and m.get("content") == text
            for m in self.engine.context.messages
        )


def _prompted(messages):
    return any(m.get("content") == ANSWER_AGAIN_PROMPT for m in messages)


async def _run(workflow, steps, script, *, delay=0.0, **kwargs):
    """Greet, let ``script`` go on from the end of the greeting, hang up.

    ``delay``: before each response's first word. One cancelled during it does
    not use up its step.
    """
    caller = HeardCaller()
    llm = DelayedMockLLM(
        mock_steps=[_text(GREETING), *steps], chunk_delay=0.001, response_delay=delay
    )
    kwargs.setdefault("idle_timeout", 60)
    idle = await build_idle_call(
        workflow, llm, stt=caller, transport=PlayoutTransport(), **kwargs
    )
    call = Call(**idle.__dict__, stt=caller, turns=[], fatal=[], requests=[])
    get_chat_completions = llm.get_chat_completions

    async def recording_request(context):
        call.requests.append(list(context.messages))
        return await get_chat_completions(context)

    llm.get_chat_completions = recording_request

    @call.user_aggregator.event_handler("on_user_turn_stopped")
    async def stopped(_aggregator, _strategy, message):
        call.turns.append(message.content)

    async def on_fatal(reason):
        call.fatal.append(reason)

    call.failure_exits.watchdog._on_fatal = on_fatal

    async def run(_):
        await seen(call, "bot_stopped")
        await until(lambda: not call.user_aggregator._user_is_muted)
        call.engine._current_node.allow_interrupt = True
        await script(call)
        await call.engine.end_call_with_reason("test", abort_immediately=True)

    await run_idle_call(idle, script=run, timeout=30)
    # Whatever happened, the prompt is not part of the conversation.
    assert not _prompted(call.engine.context.messages)
    return call


def _long(text):
    """Long enough to be cut in the middle: one mock utterance per sentence."""
    return text * 6


async def test_cut_off_before_the_first_word(
    three_node_workflow_no_variable_extraction, logs
):
    async def script(call):
        await call.stt.final(QUESTION)
        await until(lambda: call.failure_exits.state.reply.owed)
        await call.noise()
        await call.heard_out(AGAIN)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(AGAIN), _text(LATER)],
        script,
        delay=0.7,
    )

    assert call.turns == [QUESTION, ""]
    assert call.tts.received_texts == [GREETING, AGAIN]
    assert call.asked_again() == 1
    assert not call.failure_exits.state.reply.owed
    [(level, line)] = _reply_logs(logs)
    assert level == "INFO"
    for said in (QUESTION, FIRST, AGAIN, ANSWER_AGAIN_PROMPT):
        assert said not in line


async def test_cut_off_in_mid_sentence(three_node_workflow_no_variable_extraction):
    async def script(call):
        await call.stt.final(QUESTION)
        await seen(call, "bot_started", 2)
        await call.noise()
        await call.heard_out(AGAIN)
        await asyncio.sleep(0.5)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(_long(FIRST)), _text(AGAIN), _text(LATER)],
        script,
    )

    assert call.turns == [QUESTION, ""]
    assert call.replies()[-1] == AGAIN
    assert call.asked_again() == 1
    assert call.llm.get_current_step() == 3


async def test_noise_after_the_reply_asks_nothing(
    three_node_workflow_no_variable_extraction,
):
    """Real output transport: the context frame the assistant aggregator
    pushes after a reply is not a new request."""

    async def script(call):
        await call.stt.final(QUESTION)
        await call.heard_out(FIRST)
        assert not call.failure_exits.state.reply.owed
        await call.noise()
        await until(lambda: len(call.turns) == 2, timeout=5)
        await asyncio.sleep(0.3)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(FIRST), _text(AGAIN)],
        script,
    )

    assert call.turns == [QUESTION, ""]
    assert call.asked_again() == 0
    assert call.llm.get_current_step() == 2


async def test_the_stop_an_interruption_causes_is_not_the_end_of_the_reply(
    three_node_workflow_no_variable_extraction,
):
    """Real output transport: it reports the bot stopped while it clears."""

    async def script(call):
        reply = call.failure_exits.state.reply
        await call.stt.final(QUESTION)
        await seen(call, "bot_started", 2)
        noise = asyncio.create_task(call.noise())
        await seen(call, "bot_stopped", 2)
        await asyncio.sleep(0.1)
        call.after_stop = (reply.owed, reply.cut)
        await noise

    call = await _run(
        three_node_workflow_no_variable_extraction, [_text(_long(FIRST))], script
    )

    assert call.after_stop == (True, True)


async def test_cut_off_fallback_sentence_is_answered_again(
    three_node_workflow_no_variable_extraction,
):
    """Real output transport: an empty response's end passes ahead of the
    fallback sentence, which is then interrupted."""

    async def script(call):
        await call.stt.final(QUESTION)
        await seen(call, "bot_started", 2)
        call.owed_while_playing = call.failure_exits.state.reply.owed
        await call.noise()
        await call.heard_out(AGAIN)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(""), _text(AGAIN)],
        script,
        tts=ScriptedTTS(marker=EMPTY_LLM_TURN_FALLBACK_TEXT, duration_ms=2000),
    )

    assert call.owed_while_playing
    assert call.asked_again() == 1
    assert call.replies()[-1] == AGAIN


async def test_played_out_fallback_sentence_is_a_reply(
    three_node_workflow_no_variable_extraction,
):
    async def script(call):
        await call.stt.final(QUESTION)
        await seen(call, "bot_stopped", 2)
        await until(lambda: not call.failure_exits.state.reply.owed)

    await _run(three_node_workflow_no_variable_extraction, [_text("")], script)


async def test_punctuation_is_answered_once(three_node_workflow_no_variable_extraction):
    """pipecat sends it to the LLM like any other words."""

    async def script(call):
        await call.stt.final(QUESTION)
        await seen(call, "bot_started", 2)
        await call.stt.quiet_words("。")
        await call.heard_out(AGAIN)
        await asyncio.sleep(0.5)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(_long(FIRST)), _text(AGAIN), _text(LATER)],
        script,
    )

    assert call.turns == [QUESTION, "。"]
    assert call.asked_again() == 0
    assert call.llm.get_current_step() == 3


async def _with_tool(workflow, steps, script, *, seconds=0.0, result=None, **kwargs):
    runs = []

    async def lookup(params):
        runs.append(params.tool_call_id)
        await asyncio.sleep(seconds)
        await params.result_callback(result or {"hours": "09:00-18:00"})

    async def with_tool(call):
        call.llm.register_function("lookup", lookup)
        await script(call)

    call = await _run(workflow, steps, with_tool, **kwargs)
    call.runs = runs
    return call


async def test_cut_off_after_the_tool_result(
    three_node_workflow_no_variable_extraction,
):
    """The tool is not run again: its result is in the conversation."""

    async def script(call):
        await call.stt.final(QUESTION)
        await until(lambda: call.llm.get_current_step() == 2, timeout=5)
        await until(lambda: not call.failure_exits.state.reply.tools)
        await until(lambda: not call.user_aggregator._user_is_muted)
        await asyncio.sleep(0.1)
        await call.noise()
        await call.heard_out(AGAIN)

    call = await _with_tool(
        three_node_workflow_no_variable_extraction,
        [_tool(), _text(AGAIN)],
        script,
        delay=0.8,
    )

    assert call.turns == [QUESTION, ""]
    assert len(call.runs) == 1
    assert call.asked_again() == 1
    assert call.replies()[-1] == AGAIN
    results = [m for m in call.engine.context.messages if m["role"] == "tool"]
    assert ["09:00" in m["content"] for m in results] == [True]


async def test_noise_while_the_tool_runs_gets_one_answer(
    three_node_workflow_no_variable_extraction,
):
    async def script(call):
        await call.stt.final(QUESTION)
        await until(lambda: call.failure_exits.state.reply.tools, timeout=5)
        await call.noise()
        await call.heard_out(AGAIN)
        await asyncio.sleep(0.5)

    call = await _with_tool(
        three_node_workflow_no_variable_extraction,
        [_tool(), _text(AGAIN), _text(LATER)],
        script,
        seconds=1.5,
        user_turn_stop_timeout=0.8,
    )

    assert len(call.runs) == 1
    assert call.asked_again() == 0
    assert call.llm.get_current_step() == 3


async def test_cut_off_idle_prompt_is_given_again(
    three_node_workflow_no_variable_extraction,
):
    """What the AI says of its own accord counts as well."""

    async def script(call):
        await seen(call, "llm_asked")
        await until(lambda: call.failure_exits.state.reply.owed)
        await call.noise()
        await call.heard_out(AGAIN)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(AGAIN)],
        script,
        delay=0.7,
        idle_timeout=3,
        user_turn_stop_timeout=0.8,
    )

    assert call.asked_again() == 1


async def test_words_that_come_late_are_answered_instead(
    three_node_workflow_no_variable_extraction,
):
    async def script(call):
        await call.stt.final(QUESTION)
        await until(lambda: call.failure_exits.state.reply.owed)
        await call.noise()
        await until(call.asked_again, timeout=5)
        await call.stt.final(WORDS)
        await call.heard_out(LATER)
        await asyncio.sleep(0.5)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(LATER), _text(AGAIN)],
        script,
        delay=0.7,
    )

    assert call.turns == [QUESTION, "", WORDS]
    assert call.tts.received_texts == [GREETING, LATER]


# How far one side gets, in turns of the event loop, before the other starts.
@pytest.mark.parametrize("first", ["timeout", "words"])
@pytest.mark.parametrize("ticks", [0, 1, 2, 3, 5, 8, 13])
async def test_words_in_the_same_instant_as_the_timeout_get_one_answer(
    three_node_workflow_no_variable_extraction, first, ticks
):
    async def script(call):
        controller = call.user_aggregator._user_turn_controller
        stop = controller._trigger_user_turn_stop
        raced = []

        async def yielding():
            for _ in range(ticks):
                await asyncio.sleep(0)

        async def racing_stop(strategy, params):
            if strategy is not None or raced:
                return await stop(strategy, params)
            raced.append(True)

            async def words():
                if first == "timeout":
                    await yielding()
                await call.stt.final(WORDS)

            arriving = asyncio.create_task(words())
            if first == "words":
                await yielding()
            await stop(strategy, params)
            await arriving

        controller._trigger_user_turn_stop = racing_stop
        await call.stt.final(QUESTION)
        await until(lambda: call.failure_exits.state.reply.owed)
        await call.noise(0.3)
        await until(lambda: raced, timeout=5)
        reply = call.failure_exits.state.reply
        await until(lambda: call.said(WORDS) and not reply.owed, timeout=5)
        await asyncio.sleep(0.6)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(f"答覆{n}。") for n in range(1, 6)],
        script,
        delay=0.4,
        user_turn_stop_timeout=0.8,
    )

    assert call.said(WORDS) == 1
    # One reply, after the words, to the end — and no sentence beside it.
    assert call.tts.received_texts == [GREETING, "答覆1。"]
    assert not call.failure_exits.state.reply.owed
    messages = [m.get("content") for m in call.engine.context.messages]
    assert messages.index("答覆1。") > messages.index(WORDS)


async def test_three_noises_in_a_row_bring_in_a_human_once(
    three_node_workflow_no_variable_extraction, logs
):
    async def script(call):
        await call.stt.final(QUESTION)
        for n in range(3):
            await until(lambda: call.failure_exits.state.reply.owed, timeout=5)
            await until(lambda: not call.failure_exits.state.reply.cut, timeout=5)
            await call.noise(0.3)
            await until(lambda: len(call.turns) == n + 2, timeout=5)
        await until(lambda: call.fatal)
        await asyncio.sleep(0.5)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(f"答覆{n}。") for n in range(1, 6)],
        script,
        delay=0.9,
        user_turn_stop_timeout=0.8,
    )

    assert call.turns == [QUESTION, "", "", ""]
    assert call.asked_again() == 2
    assert call.fatal == ["bot_silence"]
    assert len(_reply_logs(logs)) == 3


# --- Text ahead of a tool call: the LLM holds the call back until the bot has
# stopped, and a noise stops it ------------------------------------------------

FILLER = "請稍候我查一下。"


def _filler_and(name):
    return MockLLMService.create_mixed_chunks(FILLER * 12, name, {})


async def _noise_over_the_filler(call):
    await call.stt.final(QUESTION)
    await seen(call, "bot_started", 2)
    await asyncio.sleep(0.2)
    await call.noise()


@pytest.mark.parametrize(
    "seconds",
    [None, 0, 0.001, 0.02, 1.5],
    ids=["at-once", "tick", "1ms", "20ms", "slow"],
)
async def test_noise_over_the_filler_gets_the_tool_answer_only(
    three_node_workflow_no_variable_extraction, seconds
):
    """The noise releases the tool call and ends its own turn; however soon the
    result is there, it brings the one reply."""

    async def lookup(params):
        if seconds is not None:
            await asyncio.sleep(seconds)
        await params.result_callback({"hours": "09:00-18:00"})

    async def script(call):
        call.llm.register_function("lookup", lookup)
        await _noise_over_the_filler(call)
        await call.heard_out(AGAIN)
        await asyncio.sleep(1.0)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_filler_and("lookup"), _text(AGAIN), _text(LATER)],
        script,
        delay=0.3,
    )

    assert call.turns == [QUESTION, ""]
    assert call.asked_again() == 0
    assert call.llm.get_current_step() == 3
    assert call.replies()[-1] == AGAIN


async def test_noise_over_the_filler_of_a_node_change_gets_one_answer(
    three_node_workflow_no_variable_extraction,
):
    """The real transition function: done in next to no time."""
    workflow = three_node_workflow_no_variable_extraction
    start = workflow.nodes[workflow.start_node_id]
    [edge] = start.out_edges

    async def script(call):
        await _noise_over_the_filler(call)
        await call.heard_out(AGAIN)
        await asyncio.sleep(1.0)
        call.node = call.engine._current_node.id

    call = await _run(
        workflow,
        [_filler_and(edge.get_function_name()), _text(AGAIN), _text(LATER)],
        script,
        delay=0.3,
    )

    assert call.node == edge.target
    assert call.turns == [QUESTION, ""]
    assert call.asked_again() == 0
    assert call.llm.get_current_step() == 3


async def test_tool_answer_cut_off_after_a_cut_off_filler_is_given_again(
    three_node_workflow_no_variable_extraction,
):
    async def script(call):
        call.llm.register_function("lookup", lookup)
        await _noise_over_the_filler(call)
        await seen(call, "bot_started", 3)
        await asyncio.sleep(0.2)
        await call.noise()
        await call.heard_out(AGAIN)

    async def lookup(params):
        await params.result_callback({"hours": "09:00-18:00"})

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_filler_and("lookup"), _text(FIRST * 12), _text(AGAIN), _text(LATER)],
        script,
        delay=0.3,
    )

    assert call.turns == [QUESTION, "", ""]
    assert call.asked_again() == 1
    assert call.replies()[-1] == AGAIN


# --- The prompt is for one request --------------------------------------------


async def test_the_prompt_is_not_part_of_the_conversation(
    three_node_workflow_no_variable_extraction,
):
    """Neither the hand-off snapshot nor the variable extraction nor any later
    request sees it; the reply it brought does stay."""

    async def script(call):
        await call.stt.final(QUESTION)
        await until(lambda: call.failure_exits.state.reply.owed)
        await call.noise()
        await call.heard_out(AGAIN)
        await call.stt.final(WORDS)
        await call.heard_out(LATER)
        context = call.engine.context
        call.snapshot = snapshot_messages(context)
        call.history = VariableExtractionManager(
            call.engine
        )._build_conversation_history()

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(AGAIN), _text(LATER)],
        script,
        delay=0.7,
    )

    assert [_prompted(messages) for messages in call.requests][-2:] == [True, False]
    assert call.asked_again() == 1
    contents = [m["content"] for m in call.snapshot]
    assert contents[-4:] == [QUESTION, AGAIN, WORDS, LATER]
    assert ANSWER_AGAIN_PROMPT not in contents
    assert ANSWER_AGAIN_PROMPT not in call.history
    assert AGAIN in call.history


async def test_words_after_a_superseded_request_do_not_see_its_prompt(
    three_node_workflow_no_variable_extraction,
):
    async def script(call):
        await call.stt.final(QUESTION)
        await until(lambda: call.failure_exits.state.reply.owed)
        await call.noise()
        await until(call.asked_again, timeout=5)
        await call.stt.final(WORDS)
        await call.heard_out(LATER)

    call = await _run(
        three_node_workflow_no_variable_extraction, [_text(LATER)], script, delay=0.7
    )

    assert call.requests[-1][-1]["content"] == WORDS
    assert not _prompted(call.requests[-1])


# --- Pressing 0, and calls without this ---------------------------------------


async def test_pressing_0_in_an_open_turn_drops_the_reply(
    three_node_workflow_no_variable_extraction,
):
    """The after-hours notice is what the caller hears; the turn then ends
    without words, and the old question is not answered on top of it."""
    notice = "目前為非營運時間。"

    async def script(call):
        await call.stt.final(QUESTION)
        await seen(call, "bot_started", 2)
        noise = asyncio.create_task(call.noise(1.0))
        await until(lambda: call.failure_exits.state.reply.cut)
        await call.transport.input().push_frame(InputDTMFFrame(button=KeypadEntry.ZERO))
        await noise
        await until(lambda: len(call.turns) == 2, timeout=5)
        await asyncio.sleep(1.0)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(FIRST * 12), _text(AGAIN)],
        script,
        press0_config={
            "destination": "tel:+886900000000",
            "schedule": {"tz": "Asia/Taipei"},
            "afterHoursMessage": notice,
        },
    )

    assert call.turns == [QUESTION, ""]
    assert notice in call.tts.received_texts
    assert call.asked_again() == 0
    assert AGAIN not in call.tts.received_texts


@pytest.mark.parametrize("external_turns", [False, True])
async def test_please_repeat_is_withheld_only_where_replies_are_made_up_for(
    three_node_workflow_no_variable_extraction, external_turns
):
    call = await build_idle_call(
        three_node_workflow_no_variable_extraction,
        DelayedMockLLM(mock_steps=[]),
        stt=HeardCaller(),
        external_turns=external_turns,
    )
    [fallback] = [
        p
        for pipeline in call.task._pipeline.processors
        for p in getattr(pipeline, "processors", [])
        if isinstance(p, EmptyLLMTurnFallbackProcessor)
    ]

    assert fallback._quiet_in_user_turn is not external_turns


# --- 2.5: the two ways a turn could end empty ---------------------------------


async def test_run_336_words_in_the_same_instant_as_their_interim(
    three_node_workflow_no_variable_extraction,
):
    """The empty turn of run 336 had words: they are answered, and nothing is
    asked again."""

    async def script(call):
        await call.stt.final(QUESTION)
        await seen(call, "bot_started", 2)
        await call.stt.quiet_words(WORDS)
        await call.heard_out(AGAIN)
        await asyncio.sleep(0.5)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(_long(FIRST)), _text(AGAIN), _text(LATER)],
        script,
    )

    assert call.turns == [QUESTION, WORDS]
    assert call.asked_again() == 0
    assert call.replies()[-1] == AGAIN
    assert call.llm.get_current_step() == 3


@pytest.mark.parametrize("interim", [False, True], ids=["noise", "interim-only"])
async def test_a_turn_that_really_has_no_words(
    three_node_workflow_no_variable_extraction, interim
):
    """Within 3 s of the end of the sound the reply is asked for again."""

    async def script(call):
        loop = asyncio.get_running_loop()
        await call.stt.final(QUESTION)
        await seen(call, "bot_started", 2)
        if interim:
            await call.stt.interim(WORDS)
        else:
            await call.stt.noise(0.4)  # and 0.3 s of quiet
        ended = loop.time() - (0 if interim else 0.3)
        await until(call.asked_again, timeout=5)
        call.waited = loop.time() - ended
        await call.heard_out(AGAIN)

    call = await _run(
        three_node_workflow_no_variable_extraction,
        [_text(_long(FIRST)), _text(AGAIN)],
        script,
    )

    assert call.turns == [QUESTION, ""]
    assert 1.9 < call.waited < 3.0
    assert call.replies()[-1] == AGAIN

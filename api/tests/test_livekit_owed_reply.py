"""A reply cancelled by a turn without words is given again
(livekit-silent-gaps 2.1–2.3, 3.6; design D2, D3).

The state itself, one test per row of D2's table, fed through the real
watchdog, and the decision at the end of a turn. Whole calls are in
``test_livekit_answer_again``.
"""

import types
from unittest.mock import AsyncMock, MagicMock

import pytest
from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    FunctionCallCancelFrame,
    FunctionCallFromLLM,
    FunctionCallResultFrame,
    FunctionCallResultProperties,
    FunctionCallsStartedFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMTextFrame,
    TTSStoppedFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.transports.base_output import BaseOutputTransport

from api.services.pipecat.empty_llm_turn_fallback import CallerBargeInFrame
from api.services.pipecat.livekit_failure_exits import CallFailureState
from api.services.pipecat.livekit_owed_reply import (
    ANSWER_AGAIN_PROMPT,
    AnswerAgainFrame,
    answer_again_after_empty_turns,
)
from api.services.pipecat.livekit_safetynet import SafetynetWatchdog
from api.tests.support.livekit_failure_fakes import until

pytestmark = pytest.mark.usefixtures(
    "reset_safetynet_latch", "no_leaked_background_tasks"
)

FIRST = "我們的營業時間是早上九點。"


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


# --- 2.1: the state, row by row ----------------------------------------------


class Wire:
    """The watchdog, fed the frames the call's processors would show it."""

    def __init__(self):
        self.llm = types.SimpleNamespace()
        self.output = MagicMock(spec=BaseOutputTransport)
        self.state = CallFailureState()
        self.fatal = []

        async def on_fatal(reason):
            self.fatal.append(reason)

        self.watchdog = SafetynetWatchdog(
            on_fatal=on_fatal, state=self.state, main_llm=self.llm, room_name="cs-r"
        )
        self.reply = self.state.reply

    async def takes(self, *frames, processor=None):
        for frame in frames:
            await self.watchdog.on_process_frame(
                types.SimpleNamespace(processor=processor or self.llm, frame=frame)
            )

    async def _pushed(self, source, *frames):
        for frame in frames:
            await self.watchdog.on_push_frame(
                types.SimpleNamespace(source=source, frame=frame)
            )

    async def says(self, *frames):
        await self._pushed(self.llm, *frames)

    async def plays(self, *frames):
        await self._pushed(self.output, *frames)

    async def asks(self):
        await self.takes(LLMContextFrame(LLMContext()))

    async def responds(self, text=FIRST, tool=None):
        """A whole response; its end frame."""
        if text:
            await self.says(LLMTextFrame(text))
        if tool:
            await self.says(_started(tool))
        end = LLMFullResponseEndFrame()
        await self.says(end)
        return end

    async def noise(self):
        """A user turn that interrupts, still open."""
        await self.takes(UserStartedSpeakingFrame(), InterruptionFrame())

    @property
    def now(self):
        return self.reply.owed, self.reply.cut


NOTHING = (False, False)
OWED = (True, False)
CUT = (True, True)


@pytest.fixture
async def wire():
    w = Wire()
    yield w
    await w.watchdog.stop()


def _started(tool_call_id="c1"):
    call = FunctionCallFromLLM(
        function_name="lookup", tool_call_id=tool_call_id, arguments={}, context=None
    )
    return FunctionCallsStartedFrame(function_calls=[call])


def _result(run_llm=None, tool_call_id="c1"):
    return FunctionCallResultFrame(
        function_name="lookup",
        tool_call_id=tool_call_id,
        arguments={},
        result={"ok": True},
        properties=FunctionCallResultProperties(run_llm=run_llm),
    )


async def test_a_request_to_the_main_llm_is_a_reply_owed(wire):
    assert wire.now == NOTHING
    # The assistant aggregator's own, or the voicemail detector's LLM.
    await wire.takes(LLMContextFrame(LLMContext()), processor=object())
    await wire.says(LLMContextFrame(LLMContext()))
    assert wire.now == NOTHING

    await wire.asks()
    assert wire.now == OWED


async def test_a_new_request_clears_the_cancelled_one(wire):
    await wire.asks()
    await wire.noise()
    assert wire.now == CUT

    await wire.asks()

    assert wire.now == OWED


async def test_played_once_its_end_leaves_the_output(wire):
    wire.reply.lost = 2
    await wire.asks()
    end = await wire.responds()
    await wire.plays(BotStartedSpeakingFrame(), BotStoppedSpeakingFrame())
    assert wire.now == OWED  # the bot stops when interrupted, too

    await wire.plays(end)

    assert wire.now == NOTHING
    assert wire.reply.lost == 0


async def test_an_earlier_responses_end_is_not_this_ones(wire):
    await wire.asks()
    first = await wire.responds()
    await wire.asks()
    second = await wire.responds()

    await wire.plays(first)
    assert wire.now == OWED
    await wire.plays(second)
    assert wire.now == NOTHING


async def test_end_replaced_by_a_word_timestamp_tts(wire):
    await wire.asks()
    await wire.says(LLMTextFrame(FIRST))
    await wire.plays(LLMFullResponseEndFrame())
    assert wire.now == OWED  # the response is still being written
    await wire.says(LLMFullResponseEndFrame())
    await wire.plays(LLMFullResponseEndFrame())

    assert wire.now == NOTHING


async def test_one_moment_please_is_not_the_reply(wire):
    """A response with a tool call: the answer is still to come."""
    wire.reply.lost = 1
    await wire.asks()
    end = await wire.responds("請稍候。", tool="c1")
    await wire.plays(end)
    assert wire.now == OWED
    assert wire.reply.lost == 1

    await wire.says(_result())
    assert wire.now == OWED
    await wire.noise()
    assert wire.now == CUT


async def test_a_tool_call_released_by_the_noise_brings_the_reply(wire):
    """The noise cut the text ahead of the call. The result may be there before
    the turn has ended, so the running tool alone does not tell."""
    _, aggregator = _hooked(wire)
    await wire.asks()
    await wire.says(LLMTextFrame("請稍候。"), LLMFullResponseEndFrame())
    await wire.noise()
    assert wire.now == CUT

    await wire.says(_started("c1"), _result())
    assert wire.now == OWED
    await aggregator.turn_ends()
    assert aggregator.asked == []

    # What comes of the result is a reply like any other.
    await wire.asks()
    await wire.noise()
    await aggregator.turn_ends()
    assert aggregator.asked == ASKED


async def test_empty_response_is_played_with_its_fallback(wire):
    await wire.asks()
    end = await wire.responds(text="…")
    await wire.plays(TTSStoppedFrame())  # some earlier sentence
    await wire.plays(end)
    assert wire.now == OWED

    await wire.plays(TTSStoppedFrame())

    assert wire.now == NOTHING


async def test_interrupted_fallback_is_still_owed(wire):
    await wire.asks()
    await wire.plays(await wire.responds(text=""))
    await wire.noise()
    await wire.plays(TTSStoppedFrame(), BotStoppedSpeakingFrame())

    assert wire.now == CUT


async def test_a_tool_that_already_told_the_caller_settles_it(wire):
    """Closed, or the transfer is not available: no LLM turn follows."""
    await wire.asks()
    await wire.responds(text="", tool="c1")
    assert wire.reply.tools == {"c1"}

    await wire.says(_result(run_llm=False))

    assert wire.now == NOTHING
    assert wire.reply.tools == set()


async def test_a_cancelled_tool_is_not_running(wire):
    await wire.asks()
    await wire.responds(text="", tool="c1")
    await wire.noise()
    await wire.says(FunctionCallCancelFrame(function_name="lookup", tool_call_id="c1"))

    assert wire.reply.tools == set()
    assert wire.now == CUT


async def test_what_plays_after_the_interruption_changes_nothing(wire):
    await wire.asks()
    end = await wire.responds()
    await wire.noise()

    await wire.plays(TTSStoppedFrame(), BotStoppedSpeakingFrame(), end)

    assert wire.now == CUT


async def test_nothing_owed_nothing_cancelled(wire):
    await wire.asks()
    await wire.plays(await wire.responds())
    await wire.noise()

    assert wire.now == NOTHING


async def test_interruption_outside_a_user_turn_is_somebody_elses(wire):
    """Pressed 0 or the safetynet: a later noise did not cancel that reply."""
    await wire.asks()
    await wire.takes(UserStartedSpeakingFrame(), UserStoppedSpeakingFrame())
    await wire.takes(InterruptionFrame())

    assert wire.now == NOTHING


async def test_pressing_0_settles_it_in_an_open_user_turn_too(wire):
    await wire.asks()
    await wire.takes(UserStartedSpeakingFrame(), InterruptionFrame())
    assert wire.now == CUT

    await wire.takes(CallerBargeInFrame(), InterruptionFrame())

    assert wire.now == NOTHING


@pytest.mark.parametrize("ours", [True, False])
async def test_our_request_overtaken_by_the_next_turn_is_stopped(wire, ours):
    """The turn's interruption passed it on the way to the LLM and stopped
    nothing. Requests of others are left as they were."""
    wire.llm.queue_frame = AsyncMock()
    await wire.asks()
    await wire.noise()
    request = AnswerAgainFrame if ours else LLMContextFrame

    await wire.takes(request(LLMContext()))

    stopped = [type(c.args[0]) for c in wire.llm.queue_frame.await_args_list]
    assert stopped == ([InterruptionFrame] if ours else [])


async def test_a_turn_with_words_clears_the_cancelled_reply(wire):
    wire.reply.lost = 2
    await wire.asks()
    await wire.noise()

    wire.reply.turn_had_words()

    assert wire.now == NOTHING
    assert wire.reply.lost == 0


async def test_a_turn_with_words_keeps_its_own_request(wire):
    """The request for the words reaches the LLM before or after the turn-end
    event does."""
    await wire.asks()
    wire.reply.turn_had_words()

    assert wire.now == OWED


# --- 2.2: when not to answer again (decided at the end of the turn) ----------


class FakeAggregator:
    def __init__(self):
        self.handlers = {}
        self.context = LLMContext([{"role": "user", "content": "請問營業時間？"}])
        self.asked = []
        self._user_turn_controller = types.SimpleNamespace(has_active_user_turn=False)

    def event_handler(self, name):
        return lambda handler: self.handlers.setdefault(name, handler)

    async def push_frame(self, frame):
        assert isinstance(frame, AnswerAgainFrame)
        # The conversation, and the prompt for this request only.
        assert frame.context.messages[:-1] == self.context.messages
        self.asked.append(frame.context.messages[-1])

    async def turn_ends(self, content=""):
        await self.handlers["on_user_turn_stopped"](
            self, None, types.SimpleNamespace(content=content)
        )


def _hooked(wire, *, external_turns=False):
    engine = types.SimpleNamespace(
        is_call_disposed=lambda: False, _livekit_transfer_in_progress=False
    )
    exits = types.SimpleNamespace(state=wire.state, watchdog=wire.watchdog)
    aggregator = FakeAggregator()
    answer_again_after_empty_turns(
        exits, engine, aggregator, external_turns=external_turns
    )
    return engine, aggregator


ASKED = [{"role": "user", "content": ANSWER_AGAIN_PROMPT}]


@pytest.mark.parametrize("content", ["", "  \n", None])
async def test_turn_without_words_asks_again(wire, content):
    _, aggregator = _hooked(wire)
    await wire.asks()
    await wire.noise()

    await aggregator.turn_ends(content)

    assert aggregator.asked == ASKED


@pytest.mark.parametrize(
    "busy",
    [
        "transfer",
        "disposed",
        "idle_goodbye",
        "closed_goodbye",
        "refer_under_way",
        "safetynet_fired",
    ],
)
async def test_whoever_ends_or_transfers_the_call_has_the_floor(wire, busy):
    engine, aggregator = _hooked(wire)
    await wire.asks()
    await wire.noise()
    if busy == "transfer":
        engine._livekit_transfer_in_progress = True
    elif busy == "disposed":
        engine.is_call_disposed = lambda: True
    elif busy == "idle_goodbye":
        wire.state.idle_end_in_progress = True
    elif busy == "closed_goodbye":
        wire.state.closed_end_in_progress = True
    elif busy == "refer_under_way":
        wire.state.llm_gate_closed = True
    else:
        wire.watchdog._fire("llm_error")

    await aggregator.turn_ends()

    assert aggregator.asked == []
    # Nor later: what plays next is not this reply.
    assert wire.now == NOTHING


async def test_running_tool_brings_its_own_reply(wire):
    _, aggregator = _hooked(wire)
    await wire.asks()
    await wire.responds(text="", tool="c1")
    await wire.noise()

    await aggregator.turn_ends()

    assert aggregator.asked == []


async def test_next_turn_already_on_decides(wire):
    _, aggregator = _hooked(wire)
    await wire.asks()
    await wire.noise()
    aggregator._user_turn_controller.has_active_user_turn = True
    await aggregator.turn_ends()
    assert aggregator.asked == []

    aggregator._user_turn_controller.has_active_user_turn = False
    await aggregator.turn_ends()

    assert aggregator.asked == ASKED


async def test_nothing_owed_nothing_asked(wire):
    _, aggregator = _hooked(wire)
    await wire.asks()
    await wire.plays(await wire.responds())
    await wire.noise()

    await aggregator.turn_ends()

    assert aggregator.asked == []


async def test_not_where_it_does_not_apply(wire):
    """An STT that decides on turns itself; realtime and web calls."""
    _, aggregator = _hooked(wire, external_turns=True)
    assert aggregator.handlers == {}

    exits = types.SimpleNamespace(state=None, watchdog=None)
    answer_again_after_empty_turns(exits, None, aggregator, external_turns=False)
    assert aggregator.handlers == {}


# --- 2.3, 3.6: the third in a row --------------------------------------------


async def test_third_reply_lost_in_a_row_goes_to_a_human(wire, logs):
    _, aggregator = _hooked(wire)
    for _ in range(2):
        await wire.asks()
        await wire.noise()
        await aggregator.turn_ends()
    assert aggregator.asked == ASKED * 2
    assert len(_reply_logs(logs)) == 2

    await wire.asks()
    await wire.noise()
    await aggregator.turn_ends()
    await aggregator.turn_ends()
    await until(lambda: wire.fatal)

    assert aggregator.asked == ASKED * 2
    assert wire.fatal == ["bot_silence"]
    lines = _reply_logs(logs)
    assert [level for level, _ in lines] == ["INFO"] * 3
    assert "(1/2)" in lines[0][1] and "(2/2)" in lines[1][1]
    assert "3 times in a row" in lines[2][1]


@pytest.mark.parametrize("between", ["played", "words"])
async def test_a_reply_or_words_in_between_start_the_count_over(wire, between):
    _, aggregator = _hooked(wire)
    for round_ in range(2):
        for _ in range(2):
            await wire.asks()
            await wire.noise()
            await aggregator.turn_ends()
        await wire.asks()
        if between == "played":
            await wire.plays(await wire.responds())
        else:
            await aggregator.turn_ends("好。")

    assert aggregator.asked == ASKED * 4
    assert wire.fatal == []

"""The reply the AI still owes the caller, and saying it again (livekit-silent-gaps D2, D3).

Any sound that starts a user turn cancels the reply under way. When that turn
then ends without a single word there is nothing to answer, and the cancelled
reply was never made up for: the caller heard silence. :class:`OwedReply`
follows the reply from the request to the LLM until its last audio has left
the output transport; :func:`answer_again_after_empty_turns` asks the LLM again
when a wordless turn cancelled it, and leaves the third one in a row to the
safetynet.

``OwedReply`` lives on the call's ``CallFailureState`` and is fed by the
safetynet watchdog, not by the aggregators: the turn strategies see neither the
idle prompt nor a tool result, and are reset with every turn. It is fed at two
points, where the order of frames is the order of events:

- what the **main LLM** takes in (requests, interruptions, turn boundaries) and
  puts out (text, tool calls, the end of a response);
- what leaves the **output transport**.

Not used: ``BotStoppedSpeakingFrame`` (also sent when the bot is interrupted or
its TTS stalls), and context frames that go anywhere but the main LLM (the
assistant aggregator pushes one after each reply, voicemail detection has an
LLM of its own).
"""

from collections import deque
from dataclasses import dataclass
from typing import Optional

from loguru import logger

from api.services.pipecat.empty_llm_turn_fallback import (
    CallerBargeInFrame,
    is_function_call,
)
from pipecat.frames.frames import (
    Frame,
    FunctionCallCancelFrame,
    FunctionCallResultFrame,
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
from pipecat.utils.text.alnum_utils import has_alnum

MAX_ANSWERS_AGAIN = 2

# Not "repeat your last sentence": that may be a "one moment please" the caller
# has already heard.
ANSWER_AGAIN_PROMPT = (
    "A sound without any words cut off your reply before the caller heard all of "
    "it. Give that reply now: answer the caller's last question or, if there is "
    "none, carry on from where the conversation is. Use the tool results already "
    "in this conversation instead of calling those tools again. Do not mention "
    "the interruption. Speak the language used so far."
)


@dataclass
class AnswerAgainFrame(LLMContextFrame):
    """Our own request to the LLM, told apart from everybody else's."""


def _with_prompt(context: LLMContext) -> LLMContext:
    """``context`` as it stands, plus the prompt: for one request only.

    The conversation itself never holds the prompt, so it reaches neither the
    hand-off snapshot nor the variable extraction, nor any later reply. What
    comes of the request is written to the conversation as usual: the
    aggregators keep their own context.
    """
    once = LLMContext(
        [*context.messages, {"role": "user", "content": ANSWER_AGAIN_PROMPT}],
        tools=context.tools,
        tool_choice=context.tool_choice,
    )
    once.set_otel_span_name(context.get_otel_span_name())
    return once


class OwedReply:
    """Whether the caller is still waiting for (the rest of) a reply."""

    def __init__(self):
        # Asked of the LLM and not played out yet.
        self.owed = False
        # Owed, and the user turn that is on (or just ended) cancelled it.
        self.cut = False
        # Replies in a row lost to turns without words.
        self.lost = 0
        self.tools: set[str] = set()
        self._user_turn = False
        self._reset_response()
        # Response ends the LLM pushed. A TTS with word timestamps may put out
        # a fresh end frame in place of one of these.
        self._ends: deque[int] = deque(maxlen=16)

    def _reset_response(self) -> None:
        self._text = ""
        self._called_tool = False
        self._end: Optional[int] = None
        self._awaiting_fallback = False

    def settle(self) -> None:
        """Nothing is owed any more: played, or somebody else has the floor."""
        self.owed = self.cut = False

    def _played(self) -> None:
        self.settle()
        self.lost = 0

    def turn_had_words(self) -> None:
        """The caller said something: that gets the next reply, whatever it
        cancelled."""
        if self.cut:
            self.settle()
        self.lost = 0

    def note_llm_in(self, frame: Frame) -> bool:
        """The main LLM starts on ``frame``. True: it must be stopped.

        That is our own request overtaken by the user turn it was sent just
        ahead of (interruptions are system frames and pass it on the way): left
        alone, it would be answered on top of what the caller is saying.
        """
        if isinstance(frame, LLMContextFrame):
            self.owed, self.cut = True, False
            self._reset_response()
            return self._user_turn and isinstance(frame, AnswerAgainFrame)
        elif isinstance(frame, UserStartedSpeakingFrame):
            self._user_turn = True
        elif isinstance(frame, UserStoppedSpeakingFrame):
            self._user_turn = False
        elif isinstance(frame, CallerBargeInFrame):
            # Pressed 0, just ahead of its interruption: the transfer speaks
            # next, even when the caller's turn is still open.
            self.settle()
        elif isinstance(frame, InterruptionFrame) and self.owed:
            if self._user_turn:
                self.cut = True
            else:
                # The safetynet, a goodbye: whoever cut it off speaks next.
                self.settle()
        return False

    def note_llm_out(self, frame: Frame) -> None:
        """The main LLM pushed ``frame``."""
        if isinstance(frame, LLMTextFrame):
            self._text += frame.text
        elif isinstance(frame, LLMFullResponseEndFrame):
            self._end = frame.id
            self._ends.append(frame.id)
        elif isinstance(frame, FunctionCallResultFrame):
            properties = frame.properties
            if properties is None or properties.is_final:
                self.tools.discard(frame.tool_call_id)
            run_llm = frame.run_llm
            if properties is not None and properties.run_llm is not None:
                run_llm = properties.run_llm
            if run_llm is False:
                # The tool has said what there is to say (closed, transfer
                # not available).
                self.settle()
        elif isinstance(frame, FunctionCallCancelFrame):
            self.tools.discard(frame.tool_call_id)
        elif is_function_call(frame):
            self._called_tool = True
            if isinstance(frame, FunctionCallsStartedFrame):
                self.tools.update(f.tool_call_id for f in frame.function_calls)
                # What the user turn cut off was the text ahead of this call
                # (the LLM holds the call back until the bot has stopped).
                # The reply comes with the result, however soon that is.
                self.cut = False

    def note_output(self, frame: Frame) -> None:
        """``frame`` left the output transport, behind all audio ahead of it."""
        if not self.owed or self.cut:
            return
        if isinstance(frame, LLMFullResponseEndFrame):
            if self._end is None or self._called_tool:
                return
            if frame.id != self._end and frame.id in self._ends:
                return  # an earlier response's
            if frame.id != self._end or has_alnum(self._text):
                self._played()
            else:
                # An empty response: its end overtakes the fallback sentence.
                self._awaiting_fallback = True
        elif isinstance(frame, TTSStoppedFrame) and self._awaiting_fallback:
            self._played()


def answer_again_after_empty_turns(
    exits, engine, user_aggregator, *, external_turns: bool
) -> None:
    """Register the handler that makes up for replies lost to wordless turns.

    ``exits``: the call's ``LiveKitFailureExits``. Cascaded LIVEKIT calls only,
    and not where the STT decides on turns itself.
    """
    if exits.state is None or external_turns:
        return
    state = exits.state
    state.answers_again = True
    reply: OwedReply = state.reply

    @user_aggregator.event_handler("on_user_turn_stopped")
    async def on_user_turn_stopped(aggregator, _strategy, message):
        if (message.content or "").strip():
            # Punctuation counts: pipecat has sent it to the LLM.
            reply.turn_had_words()
            return
        watchdog = exits.watchdog
        if watchdog is None or not reply.cut:
            return
        if (
            watchdog.fired
            or state.llm_gate_closed
            or state.idle_end_in_progress
            or state.closed_end_in_progress
            or engine.is_call_disposed()
            or getattr(engine, "_livekit_transfer_in_progress", False) is True
        ):
            # Being transferred or ended: that has the floor, and what the
            # caller hears next is not this reply.
            reply.settle()
            return
        if reply.tools:
            return  # the result brings its own reply
        if aggregator._user_turn_controller.has_active_user_turn:
            return  # still owed; the turn now on decides
        reply.lost += 1
        if reply.lost > MAX_ANSWERS_AGAIN:
            logger.info(
                f"reply lost to a wordless turn {reply.lost} times in a row: "
                f"handing over to a human, room={watchdog.room_name}"
            )
            reply.settle()
            watchdog.report_replies_lost()
            return
        logger.info(
            f"reply lost to a wordless turn: answering again "
            f"({reply.lost}/{MAX_ANSWERS_AGAIN}), room={watchdog.room_name}"
        )
        await aggregator.push_frame(AnswerAgainFrame(_with_prompt(aggregator.context)))

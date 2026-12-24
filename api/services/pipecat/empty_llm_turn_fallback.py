"""LLM 一輪結束卻沒有可說的文字、也沒有呼叫工具時，補一句固定話術（C4 永不死寂）。

實測（2026-10-15）：LM Studio 上的 gemma 拿到工具結果後會間歇只吐推理標記就 stop，
pipecat 不推任何 LLMTextFrame；TTS 也會丟掉純空白文字。結果電話上是一片沉默、
文字對話是空回覆。本處理器接在 LLM 之後（即時與文字兩條管線同一位置），在
LLMFullResponseEndFrame 之後推一個 TTSSpeakFrame，並寫入 context，讓下一輪的 LLM
看得到自己剛請對方再說一次。

**「有說話」以整輪文字判斷。** 只吐標點、空白或標記（SSML、`<function=…>…</function>`
函式標記）的一輪，TTS 前的 XMLFunctionTagFilter 與合成器都不會唸出任何字，等同空輪。
判斷用 pipecat 的 ``has_alnum``（與 LLM service 決定是否延後工具呼叫的是同一條規則），
並在 End 時對整輪累積的文字判斷：標記可能被切在多個 LLMTextFrame 之間。

**連續空輪只補第一次。** LLM 出錯（400、429、連不上）時各家 service 也是
push_error 後照推 End，看起來就是空輪；若每輪都補話，bot 會一直請對方再說一次，
而 LiveKit safetynet 的 bot_silence 計時被補話解除、永遠轉不到真人。第二個連續空輪
保持沉默，交回 safetynet 轉真人（livekit_safetynet.py）。有內容的一輪才重新計數。

**被插話取消的輪不補。** 只看 InterruptionFrame 擋不住首字前插話：LLM 的生成 task
被中斷取消時，finally 照推 LLMFullResponseEndFrame，而這個 End 比 LLM 隨後往下
轉送的 InterruptionFrame 先到這裡——兜底會在中斷抵達前送出、由 TTS 寫進脈絡，
逐字稿多一行沒播出的 AI 發言。因此在中斷之前先送一個 SystemFrame 標記插話；它經
LLM 的 input task 依序轉送，早於被取消那輪的 End 抵達。標記有兩種來源：
- 使用者開口：使用者聚合器（或 Flux STT）在 InterruptionFrame 之前先廣播
  UserStartedSpeakingFrame（pipecat LLMUserAggregator._on_user_turn_started）；
- 按 0 轉真人：Press0Gate 在 broadcast_interruption 之前先推 CallerBargeInFrame。
其他直接 broadcast_interruption、沒有先送標記的來源不在此保證內。LLM 自然結束後
對方才開口的空輪仍會補話（固有的競態窗口）。被插話的輪不改變連續空輪的計數。

**來電者發言中不請對方再說（會補答的 LIVEKIT 通話，``quiet_in_user_turn``）。** 上面的標記是
SystemFrame，會越過同一瞬間才送出的 LLMFullResponseStartFrame：標記先到、Start 後到，
被取消的那輪就又像空輪。因此另記來電者的發言是否進行中，進行中不補再提示、也不改變
計數；沒播出的回覆由 livekit_owed_reply 在發言結束後處理。結束節點的道別照補。其他
模式沒有那個處理，維持原行為。

**補什麼依通話狀態而定（end-node-no-reprompt）。** 建構時可注入 ``phase``，
在判定空輪的當下查一次，回傳三態之一：
- ``PHASE_CONVERSATION``（含未注入）：上述行為——補再提示，連續第二個空輪沉默。
- ``PHASE_END_NODE``：已在結束節點且已決定結束。補固定道別句（每個空輪都補、
  不改變連續空輪的計數）。結束已啟動，沉默不會交給 safetynet 轉真人，只會變成
  無聲掛斷；「請再說一次」接著掛斷則是誤導。
- ``PHASE_ENDING``：其他路徑已決定結束（轉接、打烊、閒置、時長上限等），結束
  話術由那條路徑負責，空輪不補任何話。
"""

from collections.abc import Callable

from loguru import logger

from pipecat.frames.frames import (
    Frame,
    FunctionCallInProgressFrame,
    FunctionCallsFromLLMInfoFrame,
    FunctionCallsStartedFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    SystemFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.text.alnum_utils import has_alnum

EMPTY_LLM_TURN_FALLBACK_TEXT = (
    "不好意思，我這邊剛剛沒有處理好，可以請您再說一次您的問題嗎？"
)
END_NODE_FAREWELL_TEXT = "感謝您的來電，祝您有美好的一天，再見。"

PHASE_CONVERSATION = "conversation"
PHASE_END_NODE = "end_node"
PHASE_ENDING = "ending"


class CallerBargeInFrame(SystemFrame):
    """來電者以非語音方式插話（按 0）的標記，送在 InterruptionFrame 之前。"""


def is_function_call(frame: Frame) -> bool:
    # 工具參數全部解析失敗時，OpenAI 相容 service 仍推 function_calls=[] 的 Info frame，
    # 實際上什麼都不會執行——那一輪仍算空輪。
    if isinstance(frame, (FunctionCallsFromLLMInfoFrame, FunctionCallsStartedFrame)):
        return bool(frame.function_calls)
    return isinstance(frame, FunctionCallInProgressFrame)


class EmptyLLMTurnFallbackProcessor(FrameProcessor):
    def __init__(
        self,
        fallback_text: str = EMPTY_LLM_TURN_FALLBACK_TEXT,
        *,
        phase: Callable[[], str] | None = None,
        quiet_in_user_turn: bool = False,
    ):
        super().__init__()
        self._fallback_text = fallback_text
        self._phase = phase
        self._quiet_in_user_turn = quiet_in_user_turn
        self._user_turn = False
        self._in_response = False
        self._called_function = False
        self._text = ""
        self._fell_back_last_turn = False

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, (UserStartedSpeakingFrame, UserStoppedSpeakingFrame)):
            self._user_turn = isinstance(frame, UserStartedSpeakingFrame)

        if isinstance(frame, LLMFullResponseStartFrame):
            self._in_response = True
            self._called_function = False
            self._text = ""
        elif isinstance(
            frame, (InterruptionFrame, UserStartedSpeakingFrame, CallerBargeInFrame)
        ):
            # 被插話打斷的那一輪不補話。
            self._in_response = False
        elif self._in_response and isinstance(frame, LLMTextFrame):
            self._text += frame.text
        elif self._in_response and is_function_call(frame):
            self._called_function = True

        await self.push_frame(frame, direction)

        if isinstance(frame, LLMFullResponseEndFrame) and self._in_response:
            self._in_response = False
            if self._called_function or has_alnum(self._text):
                self._fell_back_last_turn = False
                return
            phase = self._phase() if self._phase else PHASE_CONVERSATION
            if phase == PHASE_END_NODE:
                logger.info("empty LLM turn at the end node: saying the farewell")
                await self._say(END_NODE_FAREWELL_TEXT)
            elif phase == PHASE_ENDING:
                logger.info("empty LLM turn after the call was ended: adding nothing")
            elif self._quiet_in_user_turn and self._user_turn:
                logger.info("empty LLM turn while the caller has the turn: no fallback")
            elif not self._fell_back_last_turn:
                logger.info("empty LLM turn: asking the caller to repeat")
                self._fell_back_last_turn = True
                await self._say(self._fallback_text)
            else:
                logger.info("second empty LLM turn in a row: staying silent")

    async def _say(self, text: str) -> None:
        await self.push_frame(
            TTSSpeakFrame(text, append_to_context=True, persist_to_logs=True)
        )

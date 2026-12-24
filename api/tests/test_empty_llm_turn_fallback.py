"""空 LLM 輪兜底（C4）：沒文字也沒工具呼叫的一輪結束時補一句固定話術。"""

import pytest

try:
    from pipecat.frames.frames import (
        FunctionCallFromLLM,
        FunctionCallsFromLLMInfoFrame,
        InterruptionFrame,
        LLMContextFrame,
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        LLMTextFrame,
        TTSSpeakFrame,
        UserStartedSpeakingFrame,
        UserStoppedSpeakingFrame,
    )
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.frame_processor import FrameDirection
    from pipecat.tests.mock_llm_service import MockLLMService
    from pipecat.tests.utils import SleepFrame, run_test

    from api.services.pipecat.empty_llm_turn_fallback import (
        EMPTY_LLM_TURN_FALLBACK_TEXT,
        END_NODE_FAREWELL_TEXT,
        PHASE_CONVERSATION,
        PHASE_END_NODE,
        PHASE_ENDING,
        CallerBargeInFrame,
        EmptyLLMTurnFallbackProcessor,
    )

    PIPECAT = True
except ImportError:
    PIPECAT = False

pytestmark = pytest.mark.skipif(not PIPECAT, reason="pipecat runtime not installed")


def _processor(**kwargs):
    proc = EmptyLLMTurnFallbackProcessor(**kwargs)
    pushed = []

    async def fake_push(frame, direction=FrameDirection.DOWNSTREAM):
        pushed.append(frame)

    proc.push_frame = fake_push
    return proc, pushed


async def _feed(proc, *frames):
    for frame in frames:
        await proc.process_frame(frame, FrameDirection.DOWNSTREAM)


def _fallbacks(pushed):
    return [f for f in pushed if isinstance(f, TTSSpeakFrame)]


async def test_empty_turn_speaks_fallback_after_end():
    proc, pushed = _processor()
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())

    assert isinstance(pushed[-2], LLMFullResponseEndFrame)
    (fallback,) = _fallbacks(pushed)
    assert pushed[-1] is fallback
    assert fallback.text == EMPTY_LLM_TURN_FALLBACK_TEXT
    assert fallback.append_to_context is True


async def test_whitespace_only_text_counts_as_empty():
    proc, pushed = _processor()
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        LLMTextFrame(text="  "),
        LLMTextFrame(text="\n"),
        LLMFullResponseEndFrame(),
    )
    assert len(_fallbacks(pushed)) == 1


@pytest.mark.parametrize(
    "texts",
    [
        ["。"],
        ["……", "！"],
        ["<break/>"],
        # TTS 前的 XMLFunctionTagFilter 會把整段函式標記（含參數）刪掉，一個字都不唸。
        ['<function=transfer_call>{"reason":"x"}</function>'],
        ['<function=transfer_call>{"reason":', '"x"}</function>'],
    ],
)
async def test_unspeakable_text_counts_as_empty(texts):
    """整輪只吐標點或標記：TTS 沒東西可唸，跟空輪一樣要補話。"""
    proc, pushed = _processor()
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        *[LLMTextFrame(text=t) for t in texts],
        LLMFullResponseEndFrame(),
    )
    assert len(_fallbacks(pushed)) == 1


async def test_speakable_text_split_across_frames_is_left_alone():
    proc, pushed = _processor()
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        LLMTextFrame(text="。"),
        LLMTextFrame(text="好"),
        LLMFullResponseEndFrame(),
    )
    assert _fallbacks(pushed) == []


async def test_turn_with_text_is_left_alone():
    proc, pushed = _processor()
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        LLMTextFrame(text="廢機車可以領三百元。"),
        LLMFullResponseEndFrame(),
    )
    assert _fallbacks(pushed) == []


async def test_tool_call_turn_is_left_alone():
    proc, pushed = _processor()
    call = FunctionCallFromLLM(
        function_name="search_knowledge",
        tool_call_id="c1",
        arguments={"query": "廢機車"},
        context=LLMContext(),
    )
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        FunctionCallsFromLLMInfoFrame(function_calls=[call]),
        LLMFullResponseEndFrame(),
    )
    assert _fallbacks(pushed) == []


async def test_tool_call_frame_with_no_parsed_calls_counts_as_empty():
    proc, pushed = _processor()
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        FunctionCallsFromLLMInfoFrame(function_calls=[]),
        LLMFullResponseEndFrame(),
    )
    assert len(_fallbacks(pushed)) == 1


async def test_consecutive_empty_turns_fall_back_only_once():
    """持續出錯（每輪都空）時第二輪起保持沉默，交回 safetynet 轉真人。"""
    proc, pushed = _processor()
    for _ in range(3):
        await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    assert len(_fallbacks(pushed)) == 1

    # 有內容的一輪之後重新計數
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        LLMTextFrame(text="好的。"),
        LLMFullResponseEndFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    )
    assert len(_fallbacks(pushed)) == 2


async def test_interrupted_turn_is_left_alone():
    proc, pushed = _processor()
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        InterruptionFrame(),
        LLMFullResponseEndFrame(),
    )
    assert _fallbacks(pushed) == []


async def test_end_without_start_is_ignored_and_state_resets_per_turn():
    proc, pushed = _processor()
    await _feed(proc, LLMFullResponseEndFrame())
    assert _fallbacks(pushed) == []

    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        LLMTextFrame(text="第一輪有回答。"),
        LLMFullResponseEndFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    )
    assert len(_fallbacks(pushed)) == 1


async def test_all_frames_pass_through_in_order():
    proc, pushed = _processor()
    frames = [
        LLMContextFrame(context=LLMContext()),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    ]
    await _feed(proc, *frames)
    assert pushed[:3] == frames


async def test_user_started_speaking_before_end_suppresses_fallback():
    """插話時 UserStartedSpeakingFrame 先於被取消那輪的 End 到達，那一輪不補。"""
    proc, pushed = _processor()
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        UserStartedSpeakingFrame(),
        LLMFullResponseEndFrame(),
        InterruptionFrame(),
    )
    assert _fallbacks(pushed) == []


async def test_caller_barge_in_marker_before_end_suppresses_fallback():
    """按 0 轉真人：CallerBargeInFrame 先於被取消那輪的 End 到達，那一輪不補。"""
    proc, pushed = _processor()
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        CallerBargeInFrame(),
        LLMFullResponseEndFrame(),
        InterruptionFrame(),
    )
    assert _fallbacks(pushed) == []


async def test_missing_user_stopped_does_not_silence_later_empty_turns():
    """UserStopped 遺失（靜音不對稱、VAD 誤觸）不得讓之後的空輪永遠不補。"""
    proc, pushed = _processor()
    await _feed(
        proc,
        UserStartedSpeakingFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    )
    assert len(_fallbacks(pushed)) == 1


async def test_turn_with_content_resets_count_even_while_user_speaks():
    """空輪（補）→ 對方說話中出現有內容的一輪 → 再一個空輪：計數已重置，照補。"""
    proc, pushed = _processor()
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    await _feed(
        proc,
        UserStartedSpeakingFrame(),
        LLMFullResponseStartFrame(),
        LLMTextFrame("好的"),
        LLMFullResponseEndFrame(),
        UserStoppedSpeakingFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    )
    assert len(_fallbacks(pushed)) == 2


async def test_interrupted_turn_does_not_reset_consecutive_empty_count():
    """被插話打斷的輪不算有內容：前一輪已補過話，下一個空輪仍保持沉默交回 safetynet。"""
    proc, pushed = _processor()
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        UserStartedSpeakingFrame(),
        LLMFullResponseEndFrame(),
        UserStoppedSpeakingFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    )
    assert len(_fallbacks(pushed)) == 1


def _thinking_llm():
    # 首字前要「想」1 秒：插話落在 LLM 吐出任何文字之前。
    return MockLLMService(
        mock_chunks=MockLLMService.create_text_chunks("您好，廢機車可以領三百元。"),
        chunk_delay=1.0,
    )


async def test_barge_in_before_first_token_sends_no_fallback_through_real_pipeline():
    """M1：真實 pipecat 中斷流程下，首字前插話不得送出兜底（也就不會寫入脈絡）。

    LLM 的生成 task 被取消時，finally 照推 LLMFullResponseEndFrame，而且這個 End
    比 LLM 往下轉送的 InterruptionFrame 早到本處理器；只看 InterruptionFrame
    擋不住。使用者聚合器在 InterruptionFrame 之前先廣播 UserStartedSpeakingFrame
    （LLMUserAggregator._on_user_turn_started），本測試照同樣順序送。
    """
    down, _ = await run_test(
        Pipeline([_thinking_llm(), EmptyLLMTurnFallbackProcessor()]),
        frames_to_send=[
            LLMContextFrame(context=LLMContext()),
            SleepFrame(sleep=0.2),
            UserStartedSpeakingFrame(),
            InterruptionFrame(),
            SleepFrame(sleep=0.2),
        ],
    )
    assert [type(f) for f in down if isinstance(f, LLMFullResponseEndFrame)], (
        "前提：被取消的 LLM 輪仍推出 End"
    )
    assert _fallbacks(down) == []


async def test_empty_turn_through_real_pipeline_still_falls_back():
    down, _ = await run_test(
        Pipeline([MockLLMService(mock_chunks=[]), EmptyLLMTurnFallbackProcessor()]),
        frames_to_send=[LLMContextFrame(context=LLMContext()), SleepFrame(sleep=0.2)],
    )
    (fallback,) = _fallbacks(down)
    assert fallback.text == EMPTY_LLM_TURN_FALLBACK_TEXT


async def test_press_zero_before_first_token_sends_no_fallback_through_real_pipeline():
    """F1：按 0 沒有 UserStartedSpeakingFrame，靠 CallerBargeInFrame 擋下兜底。"""
    down, _ = await run_test(
        Pipeline([_thinking_llm(), EmptyLLMTurnFallbackProcessor()]),
        frames_to_send=[
            LLMContextFrame(context=LLMContext()),
            SleepFrame(sleep=0.2),
            CallerBargeInFrame(),
            InterruptionFrame(),
            SleepFrame(sleep=0.2),
        ],
    )
    assert [f for f in down if isinstance(f, LLMFullResponseEndFrame)], (
        "前提：被取消的 LLM 輪仍推出 End"
    )
    assert _fallbacks(down) == []


# ── end-node-no-reprompt：依通話狀態選補話 ──


def _texts(pushed):
    return [f.text for f in _fallbacks(pushed)]


async def test_conversation_phase_keeps_reprompt_once_then_silence():
    """AC3：對話中（含停在結束節點但未結束）連續兩個空輪：再提示一次、第二次沉默。"""
    proc, pushed = _processor(phase=lambda: PHASE_CONVERSATION)
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    assert _texts(pushed) == [EMPTY_LLM_TURN_FALLBACK_TEXT]


async def test_end_node_phase_says_farewell_on_every_empty_turn():
    """AC3：已結束的結束節點，每個空輪都補固定道別句，不出現再提示。"""
    proc, pushed = _processor(phase=lambda: PHASE_END_NODE)
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    assert _texts(pushed) == [END_NODE_FAREWELL_TEXT, END_NODE_FAREWELL_TEXT]
    farewell = _fallbacks(pushed)[0]
    assert farewell.append_to_context and farewell.persist_to_logs


async def test_end_node_farewell_does_not_spend_the_reprompt():
    """結束節點的道別不改變連續空輪計數：之後回到對話中的空輪仍會再提示一次。"""
    phases = iter([PHASE_END_NODE, PHASE_CONVERSATION])
    proc, pushed = _processor(phase=lambda: next(phases))
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    assert _texts(pushed) == [END_NODE_FAREWELL_TEXT, EMPTY_LLM_TURN_FALLBACK_TEXT]


async def test_end_node_turn_with_text_is_left_alone():
    """AC2：結束節點那輪有道別文字時不補任何話。"""
    proc, pushed = _processor(phase=lambda: PHASE_END_NODE)
    await _feed(
        proc,
        LLMFullResponseStartFrame(),
        LLMTextFrame("謝謝您，再見。"),
        LLMFullResponseEndFrame(),
    )
    assert _fallbacks(pushed) == []


async def test_ending_phase_adds_nothing():
    """AC4：其他路徑已決定結束時，空輪不補任何話。"""
    proc, pushed = _processor(phase=lambda: PHASE_ENDING)
    await _feed(proc, LLMFullResponseStartFrame(), LLMFullResponseEndFrame())
    assert _fallbacks(pushed) == []


async def test_without_phase_output_matches_explicit_conversation():
    """未注入與注入 conversation 逐 frame 相同。

    AC5「與未修版本相同」的證據是本檔未改動的既有測試（皆未注入）仍綠。
    """
    frames = [
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
        LLMFullResponseStartFrame(),
        LLMTextFrame("您好"),
        LLMFullResponseEndFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    ]
    plain, plain_pushed = _processor()
    injected, injected_pushed = _processor(phase=lambda: PHASE_CONVERSATION)
    await _feed(plain, *frames)
    await _feed(injected, *frames)

    def describe(pushed):
        return [(type(f).__name__, getattr(f, "text", None)) for f in pushed]

    assert describe(plain_pushed) == describe(injected_pushed)
    assert _texts(plain_pushed) == [EMPTY_LLM_TURN_FALLBACK_TEXT] * 2


# --- quiet_in_user_turn (livekit-silent-gaps) ---------------------------------


@pytest.mark.parametrize("quiet", [True, False])
async def test_response_start_overtaken_by_the_barge_in_marker(quiet):
    """The marker is a system frame and passes a response start pushed in the
    same instant. Where wordless turns are made up for (cascaded LIVEKIT) the
    open user turn is what tells; elsewhere it stays as it was."""
    proc, pushed = _processor(quiet_in_user_turn=quiet)
    await _feed(
        proc,
        UserStartedSpeakingFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    )
    assert len(_fallbacks(pushed)) == (0 if quiet else 1)


async def test_quiet_only_while_the_caller_has_the_turn():
    proc, pushed = _processor(quiet_in_user_turn=True)
    await _feed(
        proc,
        UserStartedSpeakingFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
        UserStoppedSpeakingFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    )
    assert [f.text for f in _fallbacks(pushed)] == [EMPTY_LLM_TURN_FALLBACK_TEXT]


async def test_end_node_farewell_is_said_over_an_open_user_turn():
    """The call is ending: nothing else would tell the caller."""
    proc, pushed = _processor(quiet_in_user_turn=True, phase=lambda: PHASE_END_NODE)
    await _feed(
        proc,
        UserStartedSpeakingFrame(),
        LLMFullResponseStartFrame(),
        LLMFullResponseEndFrame(),
    )
    assert [f.text for f in _fallbacks(pushed)] == [END_NODE_FAREWELL_TEXT]

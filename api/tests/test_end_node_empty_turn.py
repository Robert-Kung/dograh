"""結束節點的空輪：補固定道別句，不補「請再說一次」（end-node-no-reprompt）。

以真的 ``PipecatEngine`` 走轉移函式進入結束節點，管線依 production 位置
（LLM 之後、TTS 之前，見 ``pipeline_builder.build_pipeline``）插入空輪處理器。
接待節點那輪只呼叫轉移函式、不帶文字（與開發堆疊語音重現同形狀），結束
節點那輪 Mock LLM 已無腳本、回空。變數萃取 mock 帶延遲，模擬實機萃取耗時：
``end_call_with_reason`` 先同步萃取才排入 EndFrame。

處理器與 TTS 之間的記錄器記下 EndFrame 之前送往 TTS 的每個 ``TTSSpeakFrame``。
"""

import ast
import asyncio
import inspect
import textwrap
import types
from unittest.mock import AsyncMock, patch

import pytest
from pipecat.frames.frames import (
    EndFrame,
    Frame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregatorParams,
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.tests.mock_transport import MockTransport
from pipecat.transports.base_transport import TransportParams
from pipecat.turns.user_mute import (
    CallbackUserMuteStrategy,
    MuteUntilFirstBotCompleteUserMuteStrategy,
)

from api.services.pipecat.empty_llm_turn_fallback import (
    EMPTY_LLM_TURN_FALLBACK_TEXT,
    END_NODE_FAREWELL_TEXT,
    PHASE_CONVERSATION,
    PHASE_END_NODE,
    PHASE_ENDING,
    EmptyLLMTurnFallbackProcessor,
)
from api.services.pipecat.worker_runner import run_pipeline_worker
from api.services.workflow.pipecat_engine import PipecatEngine
from api.services.workflow.pipecat_engine_variable_extractor import (
    VariableExtractionManager,
)
from api.services.workflow.workflow_graph import WorkflowGraph
from pipecat.tests import MockLLMService, MockTTSService

EXTRACTION_DELAY_S = 0.2


class _ToTTS(FrameProcessor):
    """記錄送往 TTS 的話術與 EndFrame 的先後。"""

    def __init__(self):
        super().__init__()
        self.events: list[tuple[str, str]] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM:
            if isinstance(frame, TTSSpeakFrame):
                self.events.append(("speak", frame.text))
            elif isinstance(frame, LLMFullResponseEndFrame):
                self.events.append(("llm_end", ""))
            elif isinstance(frame, EndFrame):
                self.events.append(("end", ""))
        await self.push_frame(frame, direction)

    def llm_ends_before_end(self) -> int:
        count = 0
        for kind, _ in self.events:
            if kind == "end":
                break
            count += kind == "llm_end"
        return count

    def spoken_before_end(self) -> list[str]:
        spoken = []
        for kind, text in self.events:
            if kind == "end":
                break
            if kind == "speak":
                spoken.append(text)
        return spoken


def _build(workflow: WorkflowGraph, llm: MockLLMService):
    tts = MockTTSService(mock_audio_duration_ms=40, frame_delay=0)
    transport = MockTransport(
        generate_audio=True,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=16000,
        ),
    )
    context = LLMContext()
    engine = PipecatEngine(
        llm=llm,
        context=context,
        workflow=workflow,
        call_context_vars={"customer_name": "Test User"},
        workflow_run_id=1,
    )
    aggregators = LLMContextAggregatorPair(
        context,
        assistant_params=LLMAssistantAggregatorParams(),
        user_params=LLMUserAggregatorParams(
            user_mute_strategies=[
                MuteUntilFirstBotCompleteUserMuteStrategy(),
                CallbackUserMuteStrategy(should_mute_callback=engine.should_mute_user),
            ],
        ),
    )
    to_tts = _ToTTS()
    pipeline = Pipeline(
        [
            transport.input(),
            aggregators.user(),
            llm,
            EmptyLLMTurnFallbackProcessor(phase=engine.empty_turn_phase),
            to_tts,
            tts,
            transport.output(),
            aggregators.assistant(),
        ]
    )
    task = PipelineWorker(pipeline, params=PipelineParams(), enable_rtvi=False)
    engine.set_task(task)
    return engine, task, to_tts


async def _slow_extraction(*_args, **_kwargs):
    await asyncio.sleep(EXTRACTION_DELAY_S)
    return {"user_intent": "end call"}


async def _run(engine: PipecatEngine, task: PipelineWorker, after_start=None):
    with (
        patch(
            "api.db:db_client.get_organization_id_by_workflow_run_id",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch.object(
            VariableExtractionManager,
            "_perform_extraction",
            side_effect=_slow_extraction,
        ),
    ):

        async def start():
            await asyncio.sleep(0.01)
            await engine.initialize()
            await engine.set_node(engine.workflow.start_node_id)
            if after_start:
                await after_start()
            await engine.llm.queue_frame(LLMContextFrame(engine.context))

        await asyncio.wait_for(
            asyncio.gather(run_pipeline_worker(task), start()), timeout=15
        )


@pytest.mark.asyncio
async def test_empty_end_node_turn_says_farewell_not_reprompt(
    simple_workflow: WorkflowGraph,
):
    """AC1：轉入結束節點後那輪為空，掛斷前只補固定道別句，不補再提示。"""
    llm = MockLLMService(
        mock_steps=[
            MockLLMService.create_function_call_chunks(
                function_name="end_call", arguments={}, tool_call_id="call_end_1"
            ),
        ],
        chunk_delay=0.001,
    )
    engine, task, to_tts = _build(simple_workflow, llm)

    await _run(engine, task)

    # 先確認結束節點那一輪真的生成並結束了（否則是 EndFrame 競態，另案處理）。
    # step 計數在生成被取消時也會前進，所以以 EndFrame 前的第二個 End 為準。
    assert llm.get_current_step() == 2, to_tts.events
    assert to_tts.llm_ends_before_end() == 2, to_tts.events
    spoken = to_tts.spoken_before_end()
    assert EMPTY_LLM_TURN_FALLBACK_TEXT not in spoken, to_tts.events
    assert spoken == [END_NODE_FAREWELL_TEXT], to_tts.events


@pytest.mark.asyncio
async def test_end_node_turn_with_text_adds_nothing(simple_workflow: WorkflowGraph):
    """AC2：結束節點那輪有道別文字時，不補任何固定話術。"""
    llm = MockLLMService(
        mock_steps=[
            MockLLMService.create_function_call_chunks(
                function_name="end_call", arguments={}, tool_call_id="call_end_1"
            ),
            MockLLMService.create_text_chunks("謝謝您，再見。"),
        ],
        chunk_delay=0.001,
    )
    engine, task, to_tts = _build(simple_workflow, llm)

    await _run(engine, task)

    assert llm.get_current_step() == 2, to_tts.events
    assert to_tts.spoken_before_end() == [], to_tts.events


@pytest.mark.asyncio
async def test_mixed_turn_into_end_node_is_observed(simple_workflow: WorkflowGraph):
    """觀察用：接待節點那輪是「文字＋轉移函式」時，結束節點那輪是否生成、補了什麼。

    不設紅綠預期（design Open Questions 2），只確認流程有結束、不出現再提示。
    """
    llm = MockLLMService(
        mock_steps=[
            MockLLMService.create_mixed_chunks(
                text="好的，感謝您。",
                function_name="end_call",
                arguments={},
                tool_call_id="call_end_1",
            ),
        ],
        chunk_delay=0.001,
    )
    engine, task, to_tts = _build(simple_workflow, llm)

    await _run(engine, task)

    observed = f"steps={llm.get_current_step()} events={to_tts.events}"
    # 結束節點那輪沒生成就是 design Open Questions 2 的競態重現：另開 change。
    assert to_tts.llm_ends_before_end() == 2, observed
    assert EMPTY_LLM_TURN_FALLBACK_TEXT not in to_tts.spoken_before_end(), observed


@pytest.mark.asyncio
async def test_empty_turn_after_another_path_ended_adds_nothing(
    simple_workflow: WorkflowGraph,
):
    """AC4：已決定結束但不在結束節點時，空輪不補任何話。"""
    llm = MockLLMService(mock_steps=[], chunk_delay=0.001)
    engine, task, to_tts = _build(simple_workflow, llm)

    async def disposed_elsewhere():
        engine._call_disposed = True

    async def end_after_the_turn():
        while llm.get_current_step() < 1 and not to_tts.events:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        await task.queue_frame(EndFrame())

    await asyncio.gather(
        _run(engine, task, after_start=disposed_elsewhere), end_after_the_turn()
    )

    assert ("llm_end", "") in to_tts.events, to_tts.events
    assert to_tts.spoken_before_end() == [], to_tts.events


def _engine_at(workflow: WorkflowGraph, node_id, disposed: bool) -> PipecatEngine:
    engine = PipecatEngine(
        llm=MockLLMService(mock_steps=[]),
        context=LLMContext(),
        workflow=workflow,
        call_context_vars={},
        workflow_run_id=1,
    )
    engine._current_node = workflow.nodes[node_id] if node_id else None
    engine._call_disposed = disposed
    return engine


@pytest.mark.parametrize(
    ("node_id", "disposed", "expected"),
    [
        (None, False, PHASE_CONVERSATION),
        ("start", False, PHASE_CONVERSATION),
        ("end", False, PHASE_CONVERSATION),
        ("start", True, PHASE_ENDING),
        ("end", True, PHASE_END_NODE),
    ],
)
def test_empty_turn_phase(simple_workflow, node_id, disposed, expected):
    """design D2：結束節點須同時已決定結束才補道別。"""
    engine = _engine_at(simple_workflow, node_id, disposed)
    assert engine.empty_turn_phase() == expected


# ── 語音管線的 production 接線 ──


def test_build_pipeline_hands_the_phase_to_the_fallback():
    import api.services.pipecat.pipeline_builder as pb

    transport = types.SimpleNamespace(input=object, output=object)
    captured = {}

    def phase():
        return PHASE_CONVERSATION

    with patch.object(pb, "Pipeline", lambda p: captured.setdefault("p", p)):
        pb.build_pipeline(
            transport,
            object(),
            object(),
            object(),
            object(),
            object(),
            object(),
            object(),
            object(),
            empty_turn_phase=phase,
        )
    [fallback] = [
        p for p in captured["p"] if isinstance(p, EmptyLLMTurnFallbackProcessor)
    ]
    assert fallback._phase is phase


def test_run_pipeline_passes_the_engine_phase_to_build_pipeline():
    from api.services.pipecat import run_pipeline

    tree = ast.parse(
        textwrap.dedent(inspect.getsource(run_pipeline._run_pipeline_impl))
    )
    [build] = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "build_pipeline"
    ]
    kwargs = {k.arg: ast.unparse(k.value) for k in build.keywords}
    assert kwargs.get("empty_turn_phase") == "engine.empty_turn_phase"

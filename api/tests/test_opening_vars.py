"""開場每戶資料的部署層（opening-customer-vars）。

規則函式、行程級快取與一次性 log、第一號租戶限定，以及渲染點覆蓋：不論範本內容從哪條
路徑進入 ``_call_context_vars``（建構時的合併、網頁試撥／對外嵌入的 ``call_context_vars``、
開場前外部查詢的 update），念出與送進模型的都是部署層的值。
"""

import ast
import importlib.util
import pathlib
import sys

import pytest
from loguru import logger
from pipecat.processors.aggregators.llm_context import LLMContext

from api.services.ccp import opening_vars as ov
from api.services.workflow.dto import (
    ExtractionVariableDTO,
    Position,
    ReactFlowDTO,
    RFNodeDTO,
    StartCallNodeData,
    VariableType,
)
from api.services.workflow.pipecat_engine import PipecatEngine
from api.services.workflow.workflow_graph import WorkflowGraph

API_ROOT = pathlib.Path(__file__).resolve().parents[1]
FIRST = 7
GREETING = "您好，這裡是{{ccp_company_name | 客服專線}}，我可以回答{{ccp_faq_topics | 各類}}常見問題。"
PROMPT = "你是{{ccp_company_name | 客服專線}}的 AI 接待員。"
EXTRACTION = "擷取{{ccp_company_name | 客服專線}}來電者的需求。"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(FIRST))
    monkeypatch.delenv("CCP_OPENING_COMPANY_NAME", raising=False)
    monkeypatch.delenv("CCP_OPENING_FAQ_TOPICS", raising=False)
    ov._deployment_opening_vars.cache_clear()
    yield
    ov._deployment_opening_vars.cache_clear()


def _supply(monkeypatch, company=None, topics=None):
    if company is not None:
        monkeypatch.setenv("CCP_OPENING_COMPANY_NAME", company)
    if topics is not None:
        monkeypatch.setenv("CCP_OPENING_FAQ_TOPICS", topics)
    ov._deployment_opening_vars.cache_clear()


def _engine(call_context_vars, organization_id=FIRST) -> PipecatEngine:
    workflow = WorkflowGraph(
        ReactFlowDTO(
            nodes=[
                RFNodeDTO(
                    id="start",
                    type="startCall",
                    position=Position(x=0, y=0),
                    data=StartCallNodeData(
                        name="Start Call",
                        prompt=PROMPT,
                        is_start=True,
                        greeting=GREETING,
                        greeting_type="text",
                        extraction_enabled=True,
                        extraction_prompt=EXTRACTION,
                        extraction_variables=[
                            ExtractionVariableDTO(
                                name="intent",
                                type=VariableType.string,
                                prompt="需求",
                            )
                        ],
                    ),
                )
            ],
            edges=[],
        )
    )
    return PipecatEngine(
        context=LLMContext(),
        workflow=workflow,
        call_context_vars=call_context_vars,
        organization_id=organization_id,
    )


# ── 規則 ──────────────────────────────────────────────────────────────────────

VALID = [
    ("CCP_OPENING_COMPANY_NAME", "環寶科技"),
    ("CCP_OPENING_COMPANY_NAME", "  環寶科技　"),  # 頭尾全形空白被正規化
    ("CCP_OPENING_COMPANY_NAME", "ACME:台灣"),  # 半形冒號只限範本預設值，值可以
    ("CCP_OPENING_FAQ_TOPICS", "汰舊換新補助、申請進度等"),
    ("CCP_OPENING_COMPANY_NAME", "一" * 20),
    ("CCP_OPENING_FAQ_TOPICS", "一" * 40),
]
INVALID = [
    ("CCP_OPENING_COMPANY_NAME", "一" * 21),
    ("CCP_OPENING_FAQ_TOPICS", "一" * 41),
    ("CCP_OPENING_COMPANY_NAME", "環寶​科技"),  # 零寬（Cf）
    ("CCP_OPENING_COMPANY_NAME", "環寶‮科技"),  # 方向控制（Cf）
    ("CCP_OPENING_COMPANY_NAME", "環寶\n科技"),
    ("CCP_OPENING_COMPANY_NAME", "環寶\\n科技"),  # 渲染會把字面 \n 轉成換行
    ("CCP_OPENING_COMPANY_NAME", "{{x}}"),
    ("CCP_OPENING_COMPANY_NAME", "環寶 科技"),  # Zl
    ("CCP_OPENING_COMPANY_NAME", "環寶\u0085科技"),
    ("CCP_OPENING_COMPANY_NAME", "環寶科技"),  # 私用（Co）
    ("CCP_OPENING_FAQ_TOPICS", "補助常見問題"),
    ("CCP_OPENING_FAQ_TOPICS", "汰舊換新常見問題等"),
    ("CCP_OPENING_FAQ_TOPICS", "申請問題"),
    ("CCP_OPENING_FAQ_TOPICS", "申請問題等。"),
]


@pytest.mark.parametrize("name,raw", VALID)
def test_valid_values_pass_normalized(name, raw):
    assert ov.normalize_and_validate(name, raw) == raw.strip()
    assert not ov.is_invalid(name, raw)


@pytest.mark.parametrize("name,raw", INVALID)
def test_invalid_values_rejected(name, raw):
    assert ov.normalize_and_validate(name, raw) is None
    assert ov.is_invalid(name, raw)


@pytest.mark.parametrize("raw", [None, "", "   ", "　"])
def test_unset_is_not_invalid(raw):
    assert ov.normalize_and_validate("CCP_OPENING_COMPANY_NAME", raw) is None
    assert not ov.is_invalid("CCP_OPENING_COMPANY_NAME", raw)


def test_module_loads_without_dograh_dependencies(tmp_path):
    """preflight 以主機 python3 依路徑載入本檔：模組層不得 import 標準函式庫以外的東西。"""
    source = (API_ROOT / "services/ccp/opening_vars.py").read_text()
    top_level = [
        node
        for node in ast.parse(source).body
        if isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    names = {
        (n.module if isinstance(n, ast.ImportFrom) else a.name).split(".")[0]
        for n in top_level
        for a in (n.names if isinstance(n, ast.Import) else [n])
    }
    assert names <= set(sys.stdlib_module_names) | {"__future__"}

    spec = importlib.util.spec_from_file_location(
        "ov_isolated", API_ROOT / "services/ccp/opening_vars.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.normalize_and_validate("CCP_OPENING_COMPANY_NAME", "環寶") == "環寶"


# ── 部署層與快取 ──────────────────────────────────────────────────────────────


def test_invalid_value_treated_as_unset_and_logged_once_without_value(monkeypatch):
    secret = "環寶​秘密"
    _supply(monkeypatch, company=secret, topics="補助、進度等")
    lines = []
    sink = logger.add(lines.append, level="ERROR")
    try:
        assert ov.deployment_opening_vars() == {"ccp_faq_topics": "補助、進度等"}
        ov.deployment_opening_vars()
        ov.apply_opening_layer({}, FIRST)
    finally:
        logger.remove(sink)
    assert len(lines) == 1
    assert "CCP_OPENING_COMPANY_NAME" in lines[0]
    assert "秘密" not in lines[0]


def test_apply_sets_supplied_and_pops_unsupplied(monkeypatch):
    _supply(monkeypatch, company="環寶科技")
    ctx = {"ccp_company_name": "冒名", "ccp_faq_topics": "冒名主題", "did": "+886"}
    out = ov.apply_opening_layer(ctx, FIRST)
    assert out == {"ccp_company_name": "環寶科技", "did": "+886"}
    assert ctx["ccp_company_name"] == "冒名"  # 傳入的 dict 不被改動


def test_other_org_untouched(monkeypatch):
    _supply(monkeypatch, company="環寶科技")
    ctx = {"ccp_company_name": "第二租戶"}
    assert ov.apply_opening_layer(ctx, FIRST + 1) is ctx


def test_no_first_tenant_no_override(monkeypatch):
    _supply(monkeypatch, company="環寶科技")
    monkeypatch.delenv("CCP_FIRST_TENANT_ORGANIZATION_ID")
    ctx = {"ccp_company_name": "x"}
    assert ov.apply_opening_layer(ctx, FIRST) is ctx
    assert ov.apply_opening_layer(ctx, None) is ctx


# ── 渲染點 ────────────────────────────────────────────────────────────────────


def test_render_point_overrides_client_supplied_values(monkeypatch):
    """建構時的 call_context_vars（含網頁試撥／對外嵌入的用戶端內容）帶冒名值。"""
    _supply(monkeypatch, company="環寶科技", topics="汰舊換新補助、申請進度等")
    engine = _engine({"ccp_company_name": "冒名公司", "ccp_faq_topics": "冒名"})
    start = engine.workflow.nodes["start"]
    assert engine.get_start_greeting() == (
        "text",
        "您好，這裡是環寶科技，我可以回答汰舊換新補助、申請進度等常見問題。",
    )
    assert engine._format_prompt(start.prompt) == "你是環寶科技的 AI 接待員。"
    assert (
        engine._format_prompt(start.extraction_prompt) == "擷取環寶科技來電者的需求。"
    )


def test_render_point_overrides_pre_call_fetch_update(monkeypatch):
    """開場前外部查詢以 update 併入 _call_context_vars（event_handlers）之後照樣覆蓋。"""
    _supply(monkeypatch, company="環寶科技")
    engine = _engine({})
    engine._call_context_vars.update({"ccp_company_name": "外部查詢值"})
    assert engine.get_start_greeting()[1].startswith("您好，這裡是環寶科技，")


def test_render_point_defaults_when_unsupplied(monkeypatch):
    engine = _engine({"ccp_company_name": "資料庫殘值", "ccp_faq_topics": "殘值"})
    assert engine.get_start_greeting() == (
        "text",
        "您好，這裡是客服專線，我可以回答各類常見問題。",
    )


def test_render_point_leaves_other_org_alone(monkeypatch):
    _supply(monkeypatch, company="環寶科技")
    engine = _engine({"ccp_company_name": "第二租戶公司"}, organization_id=FIRST + 1)
    assert engine.get_start_greeting()[1].startswith("您好，這裡是第二租戶公司，")


# ── 接線守衛 ──────────────────────────────────────────────────────────────────


def _calls(path: pathlib.Path, name: str):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Call):
            func = node.func
            called = (
                func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            )
            if called == name:
                yield node


def test_every_production_engine_construction_passes_organization_id():
    """渲染點覆蓋需要同步拿到組織；正式碼新增建構點忘了傳，覆蓋會靜默失效。"""
    sites = []
    for path in API_ROOT.rglob("*.py"):
        rel = path.relative_to(API_ROOT)
        if rel.parts[0] == "tests":
            continue
        for call in _calls(path, "PipecatEngine"):
            sites.append(str(rel))
            value = {k.arg: k.value for k in call.keywords}.get("organization_id")
            # 值必須是 workflow_run.organization_id（不得是 None 或其他來源）
            assert (
                ast.unparse(value) == "workflow_run.organization_id" if value else False
            ), rel
    assert sorted(sites) == [
        "services/pipecat/run_pipeline.py",
        "services/workflow/text_chat_runner.py",
    ]


def test_lifespan_validates_opening_vars_at_boot():
    app_py = API_ROOT / "app.py"
    lifespan = next(
        n
        for n in ast.walk(ast.parse(app_py.read_text()))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan"
    )
    assert any(
        isinstance(c.func, ast.Name) and c.func.id == "deployment_opening_vars"
        for c in ast.walk(lifespan)
        if isinstance(c, ast.Call)
    )


def test_returned_dict_is_a_copy(monkeypatch):
    _supply(monkeypatch, company="環寶科技")
    ov.deployment_opening_vars()["ccp_company_name"] = "被改"
    assert ov.deployment_opening_vars() == {"ccp_company_name": "環寶科技"}

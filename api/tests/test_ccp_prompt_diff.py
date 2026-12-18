"""g2-single-source-console G10: the import review diff (``prompt_diff``) covers
every text that changes what the AI says or decides, and each node's tool
references — not only prompt / greeting / transition_speech."""

from __future__ import annotations

import copy

import pytest

from api.services.ccp import admission as adm
from api.services.ccp import versioning as ver
from api.tests.support.platform_artifacts import requires_ccp_validator, validator_env

pytestmark = requires_ccp_validator


@pytest.fixture(autouse=True)
def _validator(monkeypatch):
    for key, value in validator_env().items():
        monkeypatch.setenv(key, value)
    adm.reset_cache()
    yield
    adm.reset_cache()


BASE = {
    "nodes": [
        {
            "id": "n1",
            "data": {
                "name": "接待",
                "prompt": "你是接待員。",
                "greeting": "您好",
                "extraction_prompt": "擷取來電者姓名",
                "extraction_variables": [
                    {"name": "caller", "type": "string", "prompt": "姓名"}
                ],
                "tool_uuids": ["t-transfer", "t-kb"],
                "mcp_tool_filters": {"t-kb": ["search"]},
            },
        }
    ],
    "edges": [
        {
            "id": "e1",
            "data": {
                "transition_speech": "幫您轉接",
                "condition": "來電者要求真人",
                "label": "轉真人",
            },
        }
    ],
}


def _changed(mutate) -> dict[str, str]:
    draft = copy.deepcopy(BASE)
    mutate(draft)
    return {d["where"]: d["diff"] for d in ver.prompt_diff(BASE, draft)}


def _node(graph):
    return graph["nodes"][0]["data"]


def _edge(graph):
    return graph["edges"][0]["data"]


def test_identical_graphs_have_no_diff():
    assert ver.prompt_diff(BASE, copy.deepcopy(BASE)) == []


@pytest.mark.parametrize(
    ("mutate", "where", "added"),
    [
        (lambda g: _node(g).update(name="改名"), "節點 n1 的 name", "+改名"),
        (
            lambda g: _node(g).update(extraction_prompt="擷取身分證號"),
            "節點 n1 的 extraction_prompt",
            "+擷取身分證號",
        ),
        (
            lambda g: _node(g)["extraction_variables"].append(
                {"name": "id_no", "type": "string", "prompt": "身分證號"}
            ),
            "節點 n1 的 extraction_variables",
            "身分證號",
        ),
        (
            lambda g: _edge(g).update(condition="任何時候"),
            "連線 e1 的 condition",
            "+任何時候",
        ),
        (lambda g: _edge(g).update(label="直接轉"), "連線 e1 的 label", "+直接轉"),
        (lambda g: _node(g).update(prompt="新的"), "節點 n1 的 prompt", "+新的"),
        (lambda g: _node(g).update(greeting="嗨"), "節點 n1 的 greeting", "+嗨"),
        (
            lambda g: _edge(g).update(transition_speech="稍等"),
            "連線 e1 的 transition_speech",
            "+稍等",
        ),
    ],
)
def test_each_reviewed_field_shows_in_the_diff(mutate, where, added):
    changed = _changed(mutate)
    assert list(changed) == [where]
    assert added in changed[where]


def test_tool_reference_additions_and_removals_are_listed_per_node():
    def mutate(g):
        _node(g)["tool_uuids"] = ["t-kb", "t-end"]
        _node(g)["mcp_tool_filters"] = {}

    changed = _changed(mutate)
    assert list(changed) == ["節點 n1 的工具引用"]
    diff = changed["節點 n1 的工具引用"]
    assert "+t-end" in diff
    assert "-t-transfer" in diff
    assert " t-kb" in diff  # still referenced through tool_uuids


def test_a_node_only_on_one_side_shows_its_fields():
    draft = copy.deepcopy(BASE)
    draft["nodes"].append(
        {"id": "n2", "data": {"name": "新節點", "tool_uuids": ["t-new"]}}
    )
    changed = {d["where"]: d["diff"] for d in ver.prompt_diff(BASE, draft)}
    assert set(changed) == {"節點 n2 的 name", "節點 n2 的工具引用"}
    assert "+t-new" in changed["節點 n2 的工具引用"]

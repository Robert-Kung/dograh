"""The start node's closed-hours fields where they are written
(r3b-closed-greeting tasks 2.1–2.2, design E1.1).

Checked on draft save, ``/validate`` and ``/publish``; publish also refuses
"play then hang up" without a text. The DTO reads any string — a draft that
holds an older, longer value must still build a call.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.services.workflow.dto import (
    CLOSED_GREETING_MAX_CHARS,
    ReactFlowDTO,
    closed_greeting_problems,
)
from api.services.workflow.node_specs import all_specs
from api.tests.support.platform_artifacts import requires_ccp_validator

CLEAN = json.loads((Path(__file__).parent / "dto_fixtures" / "clean.json").read_text())


def _definition(**start_data) -> dict:
    definition = copy.deepcopy(CLEAN)
    definition["nodes"][0]["data"].update(start_data)
    return definition


def _messages(problems) -> list[tuple[str, str]]:
    return [(p["field"], p["message"]) for p in problems]


# ── 2.1 DTO and node spec ─────────────────────────────────────────────────


def test_node_spec_describes_both_fields_without_defaults():
    spec = next(s for s in all_specs() if s.name == "startCall")
    props = {p.name: p for p in spec.properties}
    text, action = props["closed_greeting"], props["closed_action"]
    assert text.max_length == CLOSED_GREETING_MAX_CHARS == 200
    assert text.editor == "textarea"
    assert text.default is None
    assert "打烊開場文字" in text.display_name
    for phrase in ("主控台公休", "週表", "目前為非營業時間。", "{{變數}}", "網頁試撥"):
        assert phrase in text.description
    assert action.default is None
    assert [o.value for o in action.options] == ["answer", "hangup"]
    assert "照常答 FAQ" in action.options[0].label
    assert "播完掛斷" in action.options[1].label
    for phrase in ("照原工作流繼續", "按 0", "發布會被拒"):
        assert phrase in action.description
    # review IR3: realtime assistants keep their opening (spec〈realtime 助理暫不
    # 套用打烊開場〉) — the help text must not promise a synthesized greeting.
    for prop in (text, action):
        assert "暫不套用" in prop.description
        assert "合成音" not in prop.description
    assert action.placeholder == "（未選：照常答）"


@pytest.mark.parametrize("value", [123, ["a"], True], ids=["int", "list", "bool"])
def test_non_text_values_read_as_unset_and_do_not_break_the_definition(value):
    # review IR2: run_pipeline parses the definition with ReactFlowDTO; one
    # odd value must not stop every call to the assistant from starting.
    dto = ReactFlowDTO.model_validate(
        _definition(closed_greeting=value, closed_action=value)
    )
    start = dto.nodes[0].data
    assert start.closed_greeting is None
    assert start.closed_action is None


# ── closed_greeting_problems ──────────────────────────────────────────────


def test_valid_values_have_no_problems():
    for data in (
        {},
        {"closed_greeting": "字" * 200, "closed_action": "hangup"},
        {"closed_greeting": None, "closed_action": None},
        {"closed_greeting": "今日公休", "closed_action": "answer"},
    ):
        assert closed_greeting_problems(_definition(**data), publishing=True) == []


def test_too_long_names_the_field_in_chinese_and_counts():
    problems = closed_greeting_problems(_definition(closed_greeting="字" * 213))
    assert _messages(problems) == [
        ("data.closed_greeting", "打烊開場文字超過 200 字（目前 213 字）")
    ]
    assert problems[0]["id"] == "s"
    assert problems[0]["kind"] == "node"


def test_length_is_counted_in_code_points():
    """Emoji are one character each, as the editor counts them."""
    assert closed_greeting_problems(_definition(closed_greeting="😀" * 200)) == []
    assert closed_greeting_problems(_definition(closed_greeting="😀" * 201))


def test_unknown_action_and_non_text_are_refused():
    problems = closed_greeting_problems(
        _definition(closed_greeting=["x"], closed_action="explode")
    )
    assert _messages(problems) == [
        ("data.closed_greeting", "打烊開場文字必須是文字"),
        ("data.closed_action", "打烊時行為只能是「照常答 FAQ」或「播完掛斷」"),
    ]


@pytest.mark.parametrize("text", [None, "", "   "])
def test_hangup_without_text_is_refused_only_on_publish(text):
    definition = _definition(closed_greeting=text, closed_action="hangup")
    assert closed_greeting_problems(definition) == []
    assert _messages(closed_greeting_problems(definition, publishing=True)) == [
        ("data.closed_action", "播完掛斷需要填打烊開場文字")
    ]


def test_malformed_definitions_do_not_raise():
    for definition in (None, {}, {"nodes": "x"}, {"nodes": [1, {"type": "startCall"}]}):
        assert closed_greeting_problems(definition, publishing=True) == []


# ── 2.2 routes ────────────────────────────────────────────────────────────


async def _workflow(db_session, tag: str, definition: dict):
    user, _ = await db_session.get_or_create_user_by_provider_id(f"closed_{tag}")
    org, _ = await db_session.get_or_create_organization_by_provider_id(
        f"closed_org_{tag}", user.id
    )
    await db_session.update_user_selected_organization(user.id, org.id)
    user = await db_session.get_user_by_id(user.id)
    workflow = await db_session.create_workflow(
        name="Closed",
        workflow_definition=definition,
        user_id=user.id,
        organization_id=org.id,
    )
    return user, workflow


async def _draft(db_session, workflow, definition):
    await db_session.save_workflow_draft(
        workflow_id=workflow.id,
        workflow_definition=definition,
        workflow_configurations=None,
        template_context_variables=None,
    )


def _closed_errors(response) -> list[tuple[str, str]]:
    errors = response.json()["detail"]["errors"]
    return [
        (e["field"], e["message"])
        for e in errors
        if e["field"] in ("data.closed_greeting", "data.closed_action")
    ]


async def test_draft_save_refuses_201_characters(test_client_factory, db_session):
    user, workflow = await _workflow(db_session, "put", CLEAN)
    await _draft(db_session, workflow, _definition(closed_greeting="舊"))

    async with test_client_factory(user) as client:
        response = await client.put(
            f"/api/v1/workflow/{workflow.id}",
            json={"workflow_definition": _definition(closed_greeting="字" * 201)},
        )

    assert response.status_code == 422, response.text
    assert _closed_errors(response) == [
        ("data.closed_greeting", "打烊開場文字超過 200 字（目前 201 字）")
    ]
    draft = await db_session.get_draft_version(workflow.id)
    assert draft.workflow_json["nodes"][0]["data"]["closed_greeting"] == "舊"


async def test_validate_reports_an_unknown_action(test_client_factory, db_session):
    user, workflow = await _workflow(db_session, "validate", CLEAN)
    await _draft(db_session, workflow, _definition(closed_action="explode"))

    async with test_client_factory(user) as client:
        response = await client.post(f"/api/v1/workflow/{workflow.id}/validate")

    assert response.status_code == 422, response.text
    assert _closed_errors(response) == [
        ("data.closed_action", "打烊時行為只能是「照常答 FAQ」或「播完掛斷」")
    ]


async def test_publish_refuses_hangup_without_text(test_client_factory, db_session):
    user, workflow = await _workflow(db_session, "publish", CLEAN)
    await _draft(db_session, workflow, _definition(closed_action="hangup"))

    async with test_client_factory(user) as client:
        validated = await client.post(f"/api/v1/workflow/{workflow.id}/validate")
        published = await client.post(f"/api/v1/workflow/{workflow.id}/publish")

    assert validated.status_code == 200, validated.text  # drafts may hold it
    assert published.status_code == 422, published.text
    assert _closed_errors(published) == [
        ("data.closed_action", "播完掛斷需要填打烊開場文字")
    ]


async def test_valid_values_pass_save_and_validate(test_client_factory, db_session):
    user, workflow = await _workflow(db_session, "ok", CLEAN)
    definition = _definition(closed_greeting="字" * 200, closed_action="hangup")

    async with test_client_factory(user) as client:
        saved = await client.put(
            f"/api/v1/workflow/{workflow.id}",
            json={"workflow_definition": definition},
        )
        validated = await client.post(f"/api/v1/workflow/{workflow.id}/validate")

    assert saved.status_code == 200, saved.text
    data = saved.json()["workflow_definition"]["nodes"][0]["data"]
    assert data["closed_greeting"] == "字" * 200
    assert data["closed_action"] == "hangup"
    assert validated.status_code == 200, validated.text


# Publishing goes through ccp admission, which needs the platform's shared
# validator (bind-mounted at /opt/platform/); the fork's own CI lacks it.
@requires_ccp_validator
async def test_valid_values_pass_publish(test_client_factory, db_session):
    user, workflow = await _workflow(db_session, "ok_publish", CLEAN)
    definition = _definition(closed_greeting="字" * 200, closed_action="hangup")

    async with test_client_factory(user) as client:
        saved = await client.put(
            f"/api/v1/workflow/{workflow.id}",
            json={"workflow_definition": definition},
        )
        published = await client.post(f"/api/v1/workflow/{workflow.id}/publish")

    assert saved.status_code == 200, saved.text
    assert published.status_code == 200, published.text


async def test_create_from_definition_gets_the_publish_check(
    test_client_factory, db_session
):
    # review IR2: /create/definition stores the definition as published.
    user, _ = await _workflow(db_session, "create", CLEAN)

    async with test_client_factory(user) as client:
        refused = await client.post(
            "/api/v1/workflow/create/definition",
            json={
                "name": "Closed create",
                "workflow_definition": _definition(closed_action="hangup"),
            },
        )
        created = await client.post(
            "/api/v1/workflow/create/definition",
            json={
                "name": "Closed create ok",
                "workflow_definition": _definition(
                    closed_greeting="今日公休", closed_action="hangup"
                ),
            },
        )

    assert refused.status_code == 422, refused.text
    assert _closed_errors(refused) == [
        ("data.closed_action", "播完掛斷需要填打烊開場文字")
    ]
    assert created.status_code == 200, created.text


# ── MCP tools (review IR2) ────────────────────────────────────────────────


def _mcp_user() -> MagicMock:
    user = MagicMock()
    user.id = 1
    user.selected_organization_id = 1
    return user


async def test_mcp_create_workflow_gets_the_publish_check():
    from api.mcp_server.tools.create_workflow import create_workflow

    payload = _definition(closed_action="hangup")
    module = "api.mcp_server.tools.create_workflow"
    with (
        patch(
            f"{module}.authenticate_mcp_request", AsyncMock(return_value=_mcp_user())
        ),
        patch(
            f"{module}.parse_code",
            AsyncMock(
                return_value={"ok": True, "workflowName": "c", "workflow": payload}
            ),
        ),
        patch(f"{module}.reconcile_positions", return_value=payload),
        patch(f"{module}.db_client.create_workflow", AsyncMock()) as create_mock,
    ):
        result = await create_workflow(code="ignored")

    assert result["created"] is False
    assert result["error_code"] == "validation_error"
    assert "播完掛斷需要填打烊開場文字" in result["error"]
    create_mock.assert_not_awaited()


async def test_mcp_save_workflow_gets_the_draft_check():
    from api.mcp_server.tools.save_workflow import save_workflow

    payload = _definition(closed_greeting="字" * 201)
    module = "api.mcp_server.tools.save_workflow"
    workflow = MagicMock()
    workflow.name = "Closed"
    with (
        patch(
            f"{module}.authenticate_mcp_request", AsyncMock(return_value=_mcp_user())
        ),
        patch(f"{module}.db_client.get_workflow", AsyncMock(return_value=workflow)),
        patch(
            f"{module}.parse_code",
            AsyncMock(
                return_value={"ok": True, "workflowName": "", "workflow": payload}
            ),
        ),
        patch(f"{module}._previous_workflow_json", AsyncMock(return_value=None)),
        patch(f"{module}.reconcile_positions", return_value=payload),
        patch(f"{module}.db_client.save_workflow_draft", AsyncMock()) as save_mock,
    ):
        result = await save_workflow(workflow_id=7, code="ignored")

    assert result["saved"] is False
    assert result["error_code"] == "validation_error"
    assert "打烊開場文字超過 200 字（目前 201 字）" in result["error"]
    save_mock.assert_not_awaited()

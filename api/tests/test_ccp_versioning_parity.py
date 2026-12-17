"""g2-single-source-console task 2.8: ccp ``publish_draft`` rewrites upstream's
publish state transition (design D1, Risks「ccp 重寫上游的發布狀態轉換」).

Same starting state, one workflow published by upstream
``publish_workflow_draft``, its twin by ccp ``publish_draft``; the resulting
``status`` / ``is_current`` / ``published_at`` per version, the released
pointer and the workflows table's three legacy columns must match. When a
dograh upgrade changes upstream's transition, this turns red.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.services.ccp import admission as adm
from api.services.ccp import versioning as ver
from api.tests.support.ccp_versions_world import World, reception
from api.tests.support.platform_artifacts import requires_ccp_validator, validator_env

pytestmark = requires_ccp_validator


@pytest.fixture
async def world(test_engine, monkeypatch):
    for key, value in validator_env().items():
        monkeypatch.setenv(key, value)
    adm.reset_cache()
    maker = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(db_client, "async_session", maker)
    w = World(maker)
    yield w
    await w.cleanup()
    adm.reset_cache()


async def _ok(_definition, _workflow_id):
    return []


async def _shape(world, workflow_id):
    defs = await world.rows(
        "SELECT id, version_number, status, is_current, published_at"
        " FROM workflow_definitions WHERE workflow_id = :w ORDER BY version_number",
        w=workflow_id,
    )
    wf = await world.one(
        "SELECT released_definition_id, workflow_definition, workflow_configurations,"
        " template_context_variables FROM workflows WHERE id = :w",
        w=workflow_id,
    )
    released = next(d.version_number for d in defs if d.id == wf.released_definition_id)
    return {
        "versions": [
            (d.version_number, d.status, d.is_current, d.published_at is not None)
            for d in defs
        ],
        "released_version": released,
        "workflows_columns": (
            wf.workflow_definition,
            wf.workflow_configurations,
            wf.template_context_variables,
        ),
    }


@pytest.mark.parametrize("rounds", [1, 2], ids=["first publish", "second publish"])
async def test_ccp_publish_matches_upstream_state_transition(world, rounds):
    org = await world.org()
    upstream_wf = await world.workflow(org, name="upstream")
    ccp_wf = await world.workflow(org, name="ccp")
    for n in range(rounds):
        graph = reception(org.tools["transfer"], org.tools["kb"], prompt=f"v{n + 2}")
        configs = {"model_overrides": {"llm": {"model": f"m{n}"}}}
        variables = {"opening": f"o{n}"}
        for wf in (upstream_wf, ccp_wf):
            await world.draft(
                wf,
                graph,
                workflow_configurations=configs,
                template_context_variables=variables,
            )
        await db_client.publish_workflow_draft(upstream_wf)
        await ver.publish_draft(ccp_wf, org.id, ver.SERVICE_ACTOR, _ok)

    upstream = await _shape(world, upstream_wf)
    ours = await _shape(world, ccp_wf)
    assert ours == upstream
    assert ours["released_version"] == rounds + 1
    assert ours["workflows_columns"][1] == {
        "model_overrides": {"llm": {"model": f"m{rounds - 1}"}}
    }
    assert ours["workflows_columns"][2] == {"opening": f"o{rounds - 1}"}

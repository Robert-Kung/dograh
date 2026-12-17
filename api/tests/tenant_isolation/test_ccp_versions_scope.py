"""ccp version routes act on one organization only (g2-single-source-console
D5〈組織範圍〉, task 2.9).

Internal routes (``/api/v1/internal/ccp-versions/…``) act on the first tenant
alone: a second tenant naming itself, or the first tenant naming a workflow of
the second, gets 404. Editor routes (``/api/v1/ccp/workflows/…``) act on the
caller's selected organization: another organization's workflow is 404.

Committed data (``support/ccp_versions_world.py``); every request below is a
cross-organization attempt and must leave the other organization untouched.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.services.ccp import admission as adm
from api.tests.support.ccp_versions_world import World, client_for
from api.tests.support.platform_artifacts import requires_ccp_validator, validator_env

pytestmark = requires_ccp_validator

INTERNAL = "/api/v1/internal/ccp-versions/workflows"
SECRET = "test-ccp-versions-secret-0123456789abcdef"


@pytest.fixture
async def pair(test_engine, monkeypatch):
    for key, value in validator_env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CCP_VERSIONS_SECRET", SECRET)
    adm.reset_cache()
    maker = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(db_client, "async_session", maker)
    world = World(maker)
    first = await world.org()
    await world.tenant(first)
    second = await world.org()
    await world.tenant(second)
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(first.id))
    first_wf = await world.workflow(first)
    second_wf = await world.workflow(second)
    yield world, first, first_wf, second, second_wf
    await world.cleanup()
    adm.reset_cache()


@asynccontextmanager
async def _client():
    from api.app import app

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


def _internal(org_id):
    return {
        "X-Dograh-Ccp-Versions-Secret": SECRET,
        "X-CCP-Organization-Id": str(org_id),
    }


async def _untouched(world, workflow_id):
    assert not await world.rows(
        "SELECT 1 FROM ccp_version_events WHERE workflow_id = :w", w=workflow_id
    )
    assert not await world.rows(
        "SELECT 1 FROM ccp_version_tool_snapshots s JOIN workflow_definitions d"
        " ON d.id = s.definition_id WHERE d.workflow_id = :w",
        w=workflow_id,
    )


async def test_backfill_of_another_organizations_workflow_is_not_found(pair):
    world, first, _first_wf, second, second_wf = pair
    async with _client() as c:
        as_second = await c.post(
            f"{INTERNAL}/{second_wf}/backfill", headers=_internal(second.id)
        )
        foreign = await c.post(
            f"{INTERNAL}/{second_wf}/backfill", headers=_internal(first.id)
        )
    assert (as_second.status_code, foreign.status_code) == (404, 404)
    await _untouched(world, second_wf)


async def test_export_of_another_organizations_workflow_is_not_found(pair):
    world, first, _first_wf, second, second_wf = pair
    second_released = (
        await world.one(
            "SELECT released_definition_id AS d FROM workflows WHERE id = :w",
            w=second_wf,
        )
    ).d
    async with _client() as c:
        as_second = await c.get(
            f"{INTERNAL}/{second_wf}/export", headers=_internal(second.id)
        )
        foreign = await c.get(
            f"{INTERNAL}/{second_wf}/export", headers=_internal(first.id)
        )
        foreign_definition = await c.get(
            f"{INTERNAL}/{_first_wf}/export",
            params={"definition_id": second_released},
            headers=_internal(first.id),
        )
    assert (as_second.status_code, foreign.status_code) == (404, 404)
    assert foreign_definition.status_code == 404
    assert second.tools["transfer"] not in foreign_definition.text
    await _untouched(world, second_wf)


async def test_released_of_another_organizations_workflow_is_not_found(pair):
    _world, first, _first_wf, second, second_wf = pair
    async with _client() as c:
        as_second = await c.get(
            f"{INTERNAL}/{second_wf}/released", headers=_internal(second.id)
        )
        foreign = await c.get(
            f"{INTERNAL}/{second_wf}/released", headers=_internal(first.id)
        )
    assert (as_second.status_code, foreign.status_code) == (404, 404)
    assert second.tools["transfer"] not in foreign.text


async def test_version_meta_of_another_organizations_workflow_is_not_found(pair):
    _world, first, _first_wf, second, second_wf = pair
    async with client_for(first.user_id, first.id) as c:
        response = await c.get(f"/api/v1/ccp/workflows/{second_wf}/version-meta")
    assert response.status_code == 404
    assert second.tools["transfer"] not in response.text


async def test_discard_of_another_organizations_draft_is_not_found(pair):
    world, first, _first_wf, _second, second_wf = pair
    draft = await world.draft(second_wf, {"nodes": [], "edges": []})
    async with client_for(first.user_id, first.id) as c:
        response = await c.post(
            f"/api/v1/ccp/workflows/{second_wf}/draft/discard",
            params={"expected_draft_id": draft},
        )
    assert response.status_code == 404
    row = await world.one(
        "SELECT status FROM workflow_definitions WHERE id = :d", d=draft
    )
    assert row.status == "draft"
    await _untouched(world, second_wf)


async def test_rollback_of_another_organizations_workflow_is_not_found(pair):
    world, first, first_wf, second, second_wf = pair
    second_v1 = (
        await world.one(
            "SELECT released_definition_id AS d FROM workflows WHERE id = :w",
            w=second_wf,
        )
    ).d
    await world.draft(second_wf, {"nodes": [], "edges": []})
    async with client_for(first.user_id, first.id) as c:
        foreign = await c.post(
            f"/api/v1/ccp/workflows/{second_wf}/versions/{second_v1}/rollback"
        )
        foreign_target = await c.post(
            f"/api/v1/ccp/workflows/{first_wf}/versions/{second_v1}/rollback"
        )
    assert (foreign.status_code, foreign_target.status_code) == (404, 404)
    assert second.tools["transfer"] not in foreign_target.text
    statuses = await world.rows(
        "SELECT status FROM workflow_definitions WHERE workflow_id = :w ORDER BY id",
        w=second_wf,
    )
    assert [r.status for r in statuses] == ["published", "draft"]
    await _untouched(world, second_wf)
    assert not await world.rows(
        "SELECT 1 FROM ccp_version_events WHERE workflow_id = :w", w=first_wf
    )


async def test_import_into_another_organizations_workflow_is_not_found(pair):
    world, first, first_wf, second, second_wf = pair
    async with _client() as c:
        document = (
            await c.get(f"{INTERNAL}/{first_wf}/export", headers=_internal(first.id))
        ).json()
        as_second = await c.post(
            f"{INTERNAL}/{second_wf}/import",
            json=document,
            headers=_internal(second.id),
        )
        foreign = await c.post(
            f"{INTERNAL}/{second_wf}/import",
            json=document,
            headers=_internal(first.id),
        )
    assert (as_second.status_code, foreign.status_code) == (404, 404)
    statuses = await world.rows(
        "SELECT status FROM workflow_definitions WHERE workflow_id = :w",
        w=second_wf,
    )
    assert [r.status for r in statuses] == ["published"]
    await _untouched(world, second_wf)

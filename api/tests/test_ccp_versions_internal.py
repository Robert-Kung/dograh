"""g2-single-source-console tasks 2.2, 2.5, 2.7: internal ccp version routes
(``/api/v1/internal/ccp-versions/…``; design D2〈回填〉, D5, D9〈讀取〉).

Committed data on the test engine (``support/ccp_versions_world.py``).
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.services.ccp import admission as adm
from api.services.ccp import versioning as ver
from api.tests.support.ccp_versions_world import World, reception
from api.tests.support.platform_artifacts import requires_ccp_validator, validator_env

pytestmark = requires_ccp_validator

BASE = "/api/v1/internal/ccp-versions/workflows"
SECRET = "test-ccp-versions-secret-0123456789abcdef"


@pytest.fixture
async def world(test_engine, monkeypatch):
    for key, value in validator_env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CCP_VERSIONS_SECRET", SECRET)
    adm.reset_cache()
    maker = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(db_client, "async_session", maker)
    w = World(maker)
    yield w
    await w.cleanup()
    adm.reset_cache()


@pytest.fixture
async def first(world, monkeypatch):
    """The first tenant with a published reception workflow, plus a second tenant."""
    org = await world.org()
    await world.tenant(org)
    other = await world.org()
    await world.tenant(other)
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(org.id))
    wf = await world.workflow(org)
    other_wf = await world.workflow(other)
    return org, wf, other, other_wf


@asynccontextmanager
async def _client():
    from api.app import app

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


def _h(org_id, secret=SECRET, **extra):
    headers = {"X-CCP-Organization-Id": str(org_id)}
    if secret is not None:
        headers["X-Dograh-Ccp-Versions-Secret"] = secret
    headers.update(extra)
    return headers


# ── 2.2 backfill ───────────────────────────────────────────────────────────


async def test_backfill_writes_once_and_rerun_does_not_duplicate(first, world):
    org, wf, _, _ = first
    released = (
        await world.one(
            "SELECT released_definition_id AS d FROM workflows WHERE id = :w", w=wf
        )
    ).d
    async with _client() as c:
        first_run = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
        second_run = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))

    assert first_run.status_code == 200, first_run.text
    assert first_run.json()["backfilled"] is True
    assert second_run.status_code == 204, second_run.text
    snaps = await world.rows(
        "SELECT origin, config FROM ccp_version_tool_snapshots WHERE definition_id = :d",
        d=released,
    )
    assert [s.origin for s in snaps] == ["backfill"]
    assert not set(adm.DEPLOYMENT_KEYS) & set(snaps[0].config)
    events = await world.rows(
        "SELECT action, actor_channel FROM ccp_version_events WHERE workflow_id = :w",
        w=wf,
    )
    assert [(e.action, e.actor_channel) for e in events] == [("backfill", "deploy")]


async def test_backfill_skips_a_version_already_snapshotted_at_publish(first, world):
    org, wf, _, _ = first
    await world.draft(
        wf, reception(org.tools["transfer"], org.tools["kb"], prompt="v2")
    )
    await ver.publish_draft(wf, org.id, ver.SERVICE_ACTOR, _ok)
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
    assert response.status_code == 204


async def _ok(_definition, _workflow_id):
    return []


@pytest.mark.parametrize(
    ("secret", "code"), [(None, 403), ("wrong", 403)], ids=["missing", "wrong"]
)
async def test_backfill_needs_the_secret(first, secret, code):
    org, wf, _, _ = first
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id, secret))
    assert response.status_code == code


async def test_backfill_with_the_service_secret_unset_is_503(first, monkeypatch):
    org, wf, _, _ = first
    monkeypatch.delenv("CCP_VERSIONS_SECRET")
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
    assert response.status_code == 503


async def test_first_tenant_unset_is_503(first, monkeypatch):
    org, wf, _, _ = first
    monkeypatch.delenv("CCP_FIRST_TENANT_ORGANIZATION_ID")
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
    assert response.status_code == 503


async def test_other_tenant_and_other_workflow_are_404(first):
    org, wf, other, other_wf = first
    async with _client() as c:
        as_other = await c.post(f"{BASE}/{other_wf}/backfill", headers=_h(other.id))
        foreign = await c.post(f"{BASE}/{other_wf}/backfill", headers=_h(org.id))
    assert as_other.status_code == 404
    assert foreign.status_code == 404


async def test_backfill_without_transfer_reference_reports_reason(world, monkeypatch):
    org = await world.org()
    await world.tenant(org)
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(org.id))
    graph = reception(org.tools["kb"])
    wf = await world.workflow(org, graph)
    async with _client() as c:
        response = await c.post(f"{BASE}/{wf}/backfill", headers=_h(org.id))
    assert response.status_code == 200
    assert response.json()["backfilled"] is False

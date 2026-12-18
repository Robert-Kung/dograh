"""Recording renumber sync vs. the ccp guard trigger (design〈上游原地改寫路徑〉,
row 「錄音改編號同步」).

Upstream ``PATCH /workflow-recordings/{id}`` renames the recording in one
session, then rewrites ``RECORDING_ID: <old>`` in every definition of the
organization in another — including published / archived versions, which the
guard trigger now refuses. This pins what the caller actually sees (the gateway
denies the route; a direct service-key caller is the only one who can reach it):
the recording is already renamed, the versions are not, and the answer is
upstream's generic 500 with a fixed detail — no database error string.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.tests.support.ccp_versions_world import World, client_for, reception


@pytest.fixture
async def world(test_engine, monkeypatch):
    maker = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(db_client, "async_session", maker)
    w = World(maker)
    yield w
    await w.cleanup()


async def test_renumbering_a_recording_used_by_a_published_version(world):
    org = await world.org()
    graph = reception(
        org.tools["transfer"], org.tools["kb"], prompt="先播 RECORDING_ID: greet_old"
    )
    wf = await world.workflow(org, graph)
    async with world.maker() as s:
        rec_id = (
            await s.execute(
                text(
                    "INSERT INTO workflow_recordings (recording_id, workflow_id,"
                    " organization_id, transcript, storage_key, created_by, is_active,"
                    " created_at) VALUES ('greet_old', :w, :o, 't', 'k', :u, true,"
                    " now()) RETURNING id"
                ),
                {"w": wf, "o": org.id, "u": org.user_id},
            )
        ).scalar_one()
        await s.commit()

    async with client_for(org.user_id, org.id) as client:
        response = await client.patch(
            f"/api/v1/workflow-recordings/{rec_id}", json={"recording_id": "greet_new"}
        )

    assert response.status_code == 500
    assert response.json() == {"detail": "Failed to update recording"}
    for needle in ("UPDATE", "workflow_definitions", "ccp:", "SQL"):
        assert needle not in response.text
    renamed = await world.one(
        "SELECT recording_id FROM workflow_recordings WHERE id = :i", i=rec_id
    )
    assert renamed.recording_id == "greet_new"  # committed before the sync failed
    published = await world.one(
        "SELECT workflow_json::text AS j FROM workflow_definitions"
        " WHERE workflow_id = :w AND status = 'published'",
        w=wf,
    )
    assert "RECORDING_ID: greet_old" in published.j

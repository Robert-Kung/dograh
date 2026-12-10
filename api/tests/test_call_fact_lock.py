"""A cancelled marker write releases the run's row lock (line-missed-call-push 2.2).

Against the real test database, on separate committed sessions (the
transactional ``db_session`` fixture shares one session, so it cannot show
lock contention). The marker write runs the real ``write_call_fact`` →
``update_workflow_run``: it takes ``SELECT … FOR UPDATE`` on the run and then
its commit stalls. ``CALL_FACT_WRITE_TIMEOUT_S`` cancels it; the run's outcome
write — the next writer of the same row — must then complete within 5 s.
"""

import asyncio
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.db.models import OrganizationModel, UserModel, WorkflowRunModel
from api.services.observability import call_events, call_outcome

pytestmark = [
    pytest.mark.usefixtures("no_leaked_background_tasks"),
    pytest.mark.real_call_fact_write,
]


@pytest.fixture
async def committed_run(test_engine, monkeypatch):
    maker = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(db_client, "async_session", maker)
    tag = uuid.uuid4().hex[:12]
    async with maker() as session:
        org = OrganizationModel(provider_id=f"test-org-fact-lock-{tag}")
        session.add(org)
        await session.flush()
        user = UserModel(
            provider_id=f"test-user-fact-lock-{tag}", selected_organization_id=org.id
        )
        session.add(user)
        await session.commit()
        org_id, user_id = org.id, user.id
    workflow = await db_client.create_workflow(
        name="fact-lock",
        workflow_definition={"nodes": [], "edges": []},
        user_id=user_id,
        organization_id=org_id,
    )
    async with maker() as session:
        run = WorkflowRunModel(
            name="fact-lock-run",
            workflow_id=workflow.id,
            organization_id=org_id,
            mode="livekit",
            call_type="inbound",
            annotations={},
            initial_context={},
            gathered_context={},
        )
        session.add(run)
        await session.commit()
        run_id = run.id
    yield maker, run_id
    async with maker() as session:
        for stmt, params in (
            ("DELETE FROM workflow_runs WHERE id = :id", {"id": run_id}),
            (
                "UPDATE workflows SET released_definition_id = NULL WHERE id = :id",
                {"id": workflow.id},
            ),
            (
                "DELETE FROM workflow_definitions WHERE workflow_id = :id",
                {"id": workflow.id},
            ),
            ("DELETE FROM workflows WHERE id = :id", {"id": workflow.id}),
            ("DELETE FROM users WHERE id = :id", {"id": user_id}),
            ("DELETE FROM organizations WHERE id = :id", {"id": org_id}),
        ):
            await session.execute(text(stmt), params)
        await session.commit()


async def test_a_cancelled_locked_marker_write_does_not_block_the_outcome(
    committed_run, monkeypatch
):
    maker, run_id = committed_run
    locked = asyncio.Event()
    stalled_once = []

    def stalling_maker():
        session = maker()
        if not stalled_once:
            stalled_once.append(session)

            async def stalled_commit():
                locked.set()  # the FOR UPDATE row lock is held by now
                await asyncio.Event().wait()

            session.commit = stalled_commit
        return session

    monkeypatch.setattr(db_client, "async_session", stalling_maker)
    monkeypatch.setattr(call_outcome, "CALL_FACT_WRITE_TIMEOUT_S", 0.5)
    events = []
    monkeypatch.setattr(
        call_events, "emit", lambda event, **fields: events.append((event, fields))
    )

    call_outcome.spawn_call_fact(
        room_name="cs-lock", workflow_run_id=run_id, fact="transfer_unavailable"
    )
    await asyncio.wait_for(locked.wait(), 5)
    # Wait for the bounded writer to give up (timeout) and report it.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while not events and loop.time() < deadline:
        await asyncio.sleep(0.05)
    assert [(e, f["reason"], f["fact"]) for e, f in events] == [
        ("call_fact.write_failed", "timeout", "transfer_unavailable")
    ]

    await asyncio.wait_for(
        db_client.update_workflow_run(
            run_id, annotations={"call_outcome": "ai_completed"}
        ),
        5,
    )

    async with maker() as session:
        annotations = (
            await session.execute(
                select(WorkflowRunModel.annotations).where(
                    WorkflowRunModel.id == run_id
                )
            )
        ).scalar_one()
    assert annotations.get("call_outcome") == "ai_completed"
    # The cancelled write rolled back: the marker did not land.
    assert "transfer_unavailable" not in annotations

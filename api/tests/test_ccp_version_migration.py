"""g2-single-source-console task 1.2: migration c7f3a9d2e1b4 (design D1〈資料層保證〉, D2).

- duplicate pre-check fails the upgrade loudly (separate scratch database);
- the guard trigger refuses rewriting a non-draft version's script content,
  refuses turning it back into a draft, lets only a draft become discarded and
  keeps a discarded row discarded, but lets status-only archiving and
  ``workflow_configurations`` rewrites (upstream model-configuration v2
  migration) through;
- mechanical scan: every UPDATE of ``workflow_definitions`` in ``api`` and
  ``alembic/versions`` is on the reviewed list (design〈上游原地改寫路徑〉).
"""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from api.db.models import OrganizationModel, UserModel

API_DIR = Path(__file__).resolve().parents[1]
GRAPH = {
    "nodes": [
        {"id": "1", "type": "startCall", "data": {"name": "Start", "prompt": "Hi"}},
        {"id": "2", "type": "endCall", "data": {"name": "End", "prompt": "Bye"}},
    ],
    "edges": [{"id": "e1", "source": "1", "target": "2", "data": {"label": "End"}}],
}
GUARD_SQLSTATE = "CCP09"


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


@pytest.fixture
async def published(db_session, async_session):
    org = OrganizationModel(provider_id=f"ccp-mig-{uuid.uuid4().hex[:8]}")
    async_session.add(org)
    await async_session.flush()
    user = UserModel(
        provider_id=f"ccp-mig-u-{uuid.uuid4().hex[:8]}", selected_organization_id=org.id
    )
    async_session.add(user)
    await async_session.flush()
    wf = await db_session.create_workflow(
        name="Guard",
        workflow_definition=GRAPH,
        user_id=user.id,
        organization_id=org.id,
    )
    row = (
        await async_session.execute(
            text("SELECT id FROM workflow_definitions WHERE workflow_id=:w"),
            {"w": wf.id},
        )
    ).one()
    return wf, row.id, user


async def _expect_guard(async_session, sql: str, params: dict) -> None:
    with pytest.raises(DBAPIError) as info:
        async with async_session.begin_nested():
            await async_session.execute(text(sql), params)
    assert _sqlstate(info.value) == GUARD_SQLSTATE


class TestGuardTrigger:
    async def test_rewriting_published_workflow_json_is_refused(
        self, published, async_session
    ):
        _wf, def_id, _ = published
        await _expect_guard(
            async_session,
            "UPDATE workflow_definitions SET workflow_json="
            "CAST(:j AS json) WHERE id=:i",
            {"j": '{"nodes": [], "edges": []}', "i": def_id},
        )

    async def test_rewriting_template_variables_is_refused(
        self, published, async_session
    ):
        _wf, def_id, _ = published
        await _expect_guard(
            async_session,
            "UPDATE workflow_definitions SET template_context_variables="
            "CAST(:j AS json) WHERE id=:i",
            {"j": '{"company": "x"}', "i": def_id},
        )

    async def test_back_to_draft_with_new_content_is_refused(
        self, published, async_session
    ):
        _wf, def_id, _ = published
        await _expect_guard(
            async_session,
            "UPDATE workflow_definitions SET status='draft', "
            "workflow_json=CAST(:j AS json) WHERE id=:i",
            {"j": '{"nodes": [], "edges": []}', "i": def_id},
        )

    async def test_back_to_draft_alone_is_refused(self, published, async_session):
        _wf, def_id, _ = published
        await _expect_guard(
            async_session,
            "UPDATE workflow_definitions SET status='draft' WHERE id=:i",
            {"i": def_id},
        )

    async def test_status_only_archiving_passes(self, published, async_session):
        _wf, def_id, _ = published
        await async_session.execute(
            text(
                "UPDATE workflow_definitions SET status='archived', "
                "is_current=false WHERE id=:i"
            ),
            {"i": def_id},
        )
        status = (
            await async_session.execute(
                text("SELECT status FROM workflow_definitions WHERE id=:i"),
                {"i": def_id},
            )
        ).scalar_one()
        assert status == "archived"

    async def test_same_content_rewrite_passes(self, published, async_session):
        """jsonb comparison: re-serialising the same value is not a change."""
        _wf, def_id, _ = published
        await async_session.execute(
            text(
                "UPDATE workflow_definitions SET workflow_json="
                "workflow_json::jsonb::json WHERE id=:i"
            ),
            {"i": def_id},
        )

    async def test_drafts_stay_writable(self, published, db_session, async_session):
        wf, _def_id, _ = published
        draft = await db_session.save_workflow_draft(wf.id, workflow_definition=GRAPH)
        await async_session.execute(
            text(
                "UPDATE workflow_definitions SET workflow_json="
                "CAST(:j AS json) WHERE id=:i"
            ),
            {"j": '{"nodes": [], "edges": []}', "i": draft.id},
        )

    async def test_published_to_discarded_is_refused(self, published, async_session):
        _wf, def_id, _ = published
        await _expect_guard(
            async_session,
            "UPDATE workflow_definitions SET status='discarded' WHERE id=:i",
            {"i": def_id},
        )

    async def test_archived_to_discarded_is_refused(self, published, async_session):
        _wf, def_id, _ = published
        await async_session.execute(
            text("UPDATE workflow_definitions SET status='archived' WHERE id=:i"),
            {"i": def_id},
        )
        await _expect_guard(
            async_session,
            "UPDATE workflow_definitions SET status='discarded' WHERE id=:i",
            {"i": def_id},
        )

    async def _discarded(self, wf, db_session, async_session) -> int:
        draft = await db_session.save_workflow_draft(wf.id, workflow_definition=GRAPH)
        await async_session.execute(
            text("UPDATE workflow_definitions SET status='discarded' WHERE id=:i"),
            {"i": draft.id},
        )
        status = (
            await async_session.execute(
                text("SELECT status FROM workflow_definitions WHERE id=:i"),
                {"i": draft.id},
            )
        ).scalar_one()
        assert status == "discarded"
        return draft.id

    async def test_draft_to_discarded_passes(
        self, published, db_session, async_session
    ):
        wf, _def_id, _ = published
        await self._discarded(wf, db_session, async_session)

    @pytest.mark.parametrize("target", ["draft", "published", "archived"])
    async def test_discarded_stays_discarded(
        self, published, db_session, async_session, target
    ):
        wf, def_id, _ = published
        discarded = await self._discarded(wf, db_session, async_session)
        if target == "published":
            # Free the one-published index so only the guard can refuse.
            await async_session.execute(
                text("UPDATE workflow_definitions SET status='archived' WHERE id=:i"),
                {"i": def_id},
            )
        await _expect_guard(
            async_session,
            "UPDATE workflow_definitions SET status=:s WHERE id=:i",
            {"s": target, "i": discarded},
        )

    async def test_discarded_content_is_immutable(
        self, published, db_session, async_session
    ):
        wf, _def_id, _ = published
        discarded = await self._discarded(wf, db_session, async_session)
        await _expect_guard(
            async_session,
            "UPDATE workflow_definitions SET workflow_json="
            "CAST(:j AS json) WHERE id=:i",
            {"j": '{"nodes": [], "edges": []}', "i": discarded},
        )

    async def test_reviewed_rewrite_bypass(self, published, async_session):
        _wf, def_id, _ = published
        async with async_session.begin_nested():
            await async_session.execute(
                text("SET LOCAL ccp.allow_definition_rewrite = 'on'")
            )
            await async_session.execute(
                text(
                    "UPDATE workflow_definitions SET workflow_json="
                    "CAST(:j AS json) WHERE id=:i"
                ),
                {"j": '{"nodes": [], "edges": []}', "i": def_id},
            )

    async def test_second_published_row_is_refused(self, published, async_session):
        wf, _def_id, _ = published
        with pytest.raises(DBAPIError) as info:
            async with async_session.begin_nested():
                await async_session.execute(
                    text(
                        "INSERT INTO workflow_definitions (workflow_id, workflow_json,"
                        " status, version_number, is_current) VALUES (:w,"
                        " CAST('{}' AS json), 'published', 9, false)"
                    ),
                    {"w": wf.id},
                )
        assert _sqlstate(info.value) == "23505"

    async def test_second_draft_row_is_refused(
        self, published, db_session, async_session
    ):
        wf, _def_id, _ = published
        await db_session.save_workflow_draft(wf.id, workflow_definition=GRAPH)
        with pytest.raises(DBAPIError) as info:
            async with async_session.begin_nested():
                await async_session.execute(
                    text(
                        "INSERT INTO workflow_definitions (workflow_id, workflow_json,"
                        " status, version_number, is_current) VALUES (:w,"
                        " CAST('{}' AS json), 'draft', 9, false)"
                    ),
                    {"w": wf.id},
                )
        assert _sqlstate(info.value) == "23505"


class TestUpstreamInPlaceRewrites:
    """design〈上游原地改寫路徑〉: model-configuration v2 rewrites only
    ``workflow_configurations``, which the trigger deliberately leaves alone."""

    async def _migrate(self, published, db_session, async_session, monkeypatch):
        from api.schemas.ai_model_configuration import EffectiveAIModelConfiguration
        from api.services.configuration import ai_model_configuration as amc
        from api.services.configuration.registry import (
            DeepgramSTTConfiguration,
            ElevenlabsTTSConfiguration,
            OpenAILLMService,
        )

        base = EffectiveAIModelConfiguration(
            llm=OpenAILLMService(provider="openai", api_key="sk-llm", model="gpt-4.1"),
            tts=ElevenlabsTTSConfiguration(
                provider="elevenlabs",
                api_key="el-tts",
                model="eleven_flash_v2_5",
                voice="Rachel",
            ),
            stt=DeepgramSTTConfiguration(
                provider="deepgram", api_key="dg-stt", model="nova-3-general"
            ),
        )

        wf, def_id, _user = published
        await async_session.execute(
            text(
                "UPDATE workflow_definitions SET workflow_configurations="
                "CAST(:c AS json) WHERE id=:i"
            ),
            {"c": '{"model_overrides": {"llm": {"model": "x"}}}', "i": def_id},
        )
        monkeypatch.setattr(
            amc.db_client,
            "get_user_configurations",
            AsyncMock(return_value=base),
        )
        await amc.migrate_workflow_model_configurations_to_v2(
            organization_id=wf.organization_id,
            fallback_user_config=base,
        )
        configs = (
            await async_session.execute(
                text(
                    "SELECT workflow_configurations::jsonb FROM workflow_definitions"
                    " WHERE id=:i"
                ),
                {"i": def_id},
            )
        ).scalar_one()
        return configs

    async def test_model_configuration_v2_migration_on_published_version(
        self, published, db_session, async_session, monkeypatch
    ):
        configs = await self._migrate(published, db_session, async_session, monkeypatch)
        assert "model_overrides" not in configs

    async def test_after_smoke_publish_redeploy_migration_still_succeeds(
        self, published, db_session, async_session, monkeypatch
    ):
        """smoke publishes a draft through upstream publish; the next deploy runs
        the v2 migration over the now-archived and published rows."""
        wf, _def_id, _ = published
        await db_session.save_workflow_draft(
            wf.id,
            workflow_definition=GRAPH,
            workflow_configurations={"model_overrides": {"llm": {"model": "y"}}},
        )
        await db_session.publish_workflow_draft(wf.id)
        await self._migrate(published, db_session, async_session, monkeypatch)
        rows = (
            (
                await async_session.execute(
                    text(
                        "SELECT workflow_configurations::jsonb FROM workflow_definitions"
                        " WHERE workflow_id=:w"
                    ),
                    {"w": wf.id},
                )
            )
            .scalars()
            .all()
        )
        assert all("model_overrides" not in r for r in rows)


# ── duplicate pre-check on a scratch database ──────────────────────────────


def _alembic(url: str, target: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, target)


async def test_upgrade_with_two_published_rows_fails_with_guidance(monkeypatch):
    import api.constants
    from api.conftest import get_base_database_url, get_test_database_url

    name = f"ccp_mig_dup_{uuid.uuid4().hex[:8]}"
    base = get_base_database_url()
    url = get_test_database_url().rsplit("/", 1)[0] + "/" + name
    admin = create_async_engine(base, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr(api.constants, "DATABASE_URL", url)
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, _alembic, url, "e9b5d3f0a726")
        engine = create_async_engine(url, poolclass=NullPool)
        async with engine.begin() as conn:
            org = (
                await conn.execute(
                    text(
                        "INSERT INTO organizations (provider_id) VALUES ('dup') RETURNING id"
                    )
                )
            ).scalar_one()
            wf = (
                await conn.execute(
                    text(
                        "INSERT INTO workflows (name, organization_id, workflow_definition,"
                        " template_context_variables, workflow_configurations,"
                        " call_disposition_codes, workflow_uuid, status)"
                        " VALUES ('dup', :o, CAST('{}' AS json), CAST('{}' AS json),"
                        " CAST('{}' AS json), CAST('{}' AS json), :u, 'active') RETURNING id"
                    ),
                    {"o": org, "u": str(uuid.uuid4())},
                )
            ).scalar_one()
            for n in (1, 2):
                await conn.execute(
                    text(
                        "INSERT INTO workflow_definitions (workflow_id, workflow_json,"
                        " status, version_number, is_current) VALUES (:w,"
                        " CAST('{}' AS json), 'published', :n, false)"
                    ),
                    {"w": wf, "n": n},
                )
        await engine.dispose()
        with pytest.raises(RuntimeError) as info:
            await loop.run_in_executor(None, _alembic, url, "c7f3a9d2e1b4")
        message = str(info.value)
        assert f"workflow {wf} has 2 published rows" in message
        assert "runbook" in message
    finally:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


# ── mechanical scan of in-place rewrites (design〈上游原地改寫路徑〉) ─────────

#: file (relative to api/) → number of statements that UPDATE workflow_definitions
#: or assign workflow_json / template_context_variables. Each entry is reviewed:
#:   db/workflow_client.py — save_workflow_draft (draft only), publish (status
#:     only), update_definition_node_summaries (QA node: blocked, warning only);
#:     the two ``workflow.template_context_variables`` hits are the workflows table.
#:   db/workflow_recording_client.py — recording renumber sync: gateway deny;
#:     fails with the guard on non-draft rows (residual).
#:   services/configuration/ai_model_configuration.py — workflow_configurations only.
#:   alembic/versions/d688d0da1123…, 3cd3155084a2… — historical, run before the guard.
#:   services/ccp/versioning.py — ccp publish/rollback state transition: status,
#:     is_current and published_at only (archive the published row, promote one);
#:     discard: status only, draft → discarded (design D4).
ALLOWED = {
    "db/workflow_client.py": 6,
    "services/ccp/versioning.py": 3,
    "db/workflow_recording_client.py": 1,
    "services/configuration/ai_model_configuration.py": 1,
    "alembic/versions/d688d0da1123_backfill_workflow_definition_versioning.py": 3,
    "alembic/versions/3cd3155084a2_dedup_org_scoped_recordings.py": 1,
}

_PATTERNS = (
    re.compile(r"update\(\s*WorkflowDefinitionModel\b"),
    re.compile(r"\bUPDATE\s+workflow_definitions\b", re.IGNORECASE),
    re.compile(r"\.(?:workflow_json|template_context_variables)\s*=(?!=)"),
)


def test_every_in_place_rewrite_of_workflow_definitions_is_reviewed():
    found: dict[str, int] = {}
    for path in sorted(API_DIR.rglob("*.py")):
        rel = path.relative_to(API_DIR).as_posix()
        if rel.startswith("tests/") or "/tests/" in rel or rel == "conftest.py":
            continue
        if rel == "alembic/versions/c7f3a9d2e1b4_add_ccp_workflow_versions.py":
            continue
        source = "\n".join(
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        )
        count = sum(len(p.findall(source)) for p in _PATTERNS)
        if count:
            found[rel] = count
    assert found == ALLOWED, (
        "a new in-place rewrite of workflow_definitions appeared (or a reviewed one "
        "moved). Review it against the ccp guard trigger (design D1〈上游原地改寫路徑〉) "
        f"and update ALLOWED: {found}"
    )

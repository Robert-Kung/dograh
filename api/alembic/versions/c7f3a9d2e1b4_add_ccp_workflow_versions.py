"""add ccp workflow versions (g2-single-source-console D1, D2)

Three ``ccp_`` tables (tool snapshots per published version, tool config
attached to a draft, version events), one-published / one-draft partial unique
indexes on ``workflow_definitions``, and a trigger that refuses rewriting the
script content of a non-draft version.

A discarded draft is not deleted (``workflow_runs.definition_id`` is a NO ACTION
foreign key: a draft used in a text-chat test cannot be deleted); it becomes
``status = 'discarded'``. The trigger lets only a draft become discarded, and a
discarded row keeps that status and its content (design D4).

The trigger guards ``workflow_json`` and ``template_context_variables`` only.
``workflow_configurations`` is deployment-site configuration, and upstream's
model-configuration v2 migration rewrites it in place on every deploy
(design D1, r3 H3). A reviewed data migration that must rewrite the guarded
columns sets ``SET LOCAL ccp.allow_definition_rewrite = 'on'`` first.

Revision ID: c7f3a9d2e1b4
Revises: e9b5d3f0a726
Create Date: 2026-12-17
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c7f3a9d2e1b4"
down_revision: Union[str, None] = "e9b5d3f0a726"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# SQLSTATE raised by the guard trigger; api.services.ccp.versioning maps it to 409.
GUARD_SQLSTATE = "CCP09"

_DUPLICATE_CHECK = """
SELECT workflow_id, status, count(*) AS n
FROM workflow_definitions
WHERE status IN ('published', 'draft') AND workflow_id IS NOT NULL
GROUP BY workflow_id, status
HAVING count(*) > 1
ORDER BY workflow_id, status
"""

_GUARD_FUNCTION = f"""
CREATE OR REPLACE FUNCTION ccp_guard_workflow_definition_rewrite()
RETURNS trigger AS $$
BEGIN
    IF coalesce(current_setting('ccp.allow_definition_rewrite', true), '') = 'on' THEN
        RETURN NEW;
    END IF;
    IF OLD.status IS DISTINCT FROM 'draft' THEN
        IF NEW.status = 'draft' THEN
            RAISE EXCEPTION 'ccp: a non-draft workflow definition cannot return to draft'
                USING ERRCODE = '{GUARD_SQLSTATE}';
        END IF;
        IF NEW.status IS DISTINCT FROM OLD.status
           AND (NEW.status = 'discarded' OR OLD.status = 'discarded') THEN
            RAISE EXCEPTION 'ccp: only a draft can be discarded, and a discarded workflow definition stays discarded'
                USING ERRCODE = '{GUARD_SQLSTATE}';
        END IF;
        IF NEW.workflow_json::jsonb IS DISTINCT FROM OLD.workflow_json::jsonb
           OR NEW.template_context_variables::jsonb
              IS DISTINCT FROM OLD.template_context_variables::jsonb THEN
            RAISE EXCEPTION 'ccp: the content of a non-draft workflow definition is immutable'
                USING ERRCODE = '{GUARD_SQLSTATE}';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

_GUARD_TRIGGER = """
CREATE TRIGGER ccp_guard_workflow_definition_rewrite
BEFORE UPDATE OF workflow_json, template_context_variables, status
ON workflow_definitions
FOR EACH ROW EXECUTE FUNCTION ccp_guard_workflow_definition_rewrite()
"""


def upgrade() -> None:
    duplicates = op.get_bind().execute(sa.text(_DUPLICATE_CHECK)).fetchall()
    if duplicates:
        listed = ", ".join(f"workflow {w} has {n} {s} rows" for w, s, n in duplicates)
        raise RuntimeError(
            "ccp workflow versions: cannot add the one-published/one-draft unique "
            f"indexes: {listed}. Resolve per deploy/runbook/02-upgrade.md before "
            "upgrading (archive the extra published rows, delete the extra drafts)."
        )

    op.create_table(
        "ccp_version_tool_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "definition_id",
            sa.Integer(),
            sa.ForeignKey("workflow_definitions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tool_uuid", sa.String(length=36), nullable=False),
        sa.Column("config", postgresql.JSONB(), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "origin IN ('publish', 'rollback', 'backfill')",
            name="ccp_version_tool_snapshots_origin",
        ),
        sa.UniqueConstraint(
            "definition_id", name="uq_ccp_version_tool_snapshots_definition"
        ),
    )
    op.create_table(
        "ccp_draft_tool_configs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "definition_id",
            sa.Integer(),
            sa.ForeignKey("workflow_definitions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("config", postgresql.JSONB(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("source_sha256", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('import', 'template')", name="ccp_draft_tool_configs_source"
        ),
        sa.UniqueConstraint(
            "definition_id", name="uq_ccp_draft_tool_configs_definition"
        ),
    )
    op.create_table(
        "ccp_version_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "workflow_id",
            sa.Integer(),
            sa.ForeignKey("workflows.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("from_definition_id", sa.Integer(), nullable=True),
        sa.Column("to_definition_id", sa.Integer(), nullable=True),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("actor_channel", sa.String(length=8), nullable=False),
        sa.Column(
            "overwritten_tool_fields",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("source_sha256", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "action IN ('publish', 'rollback', 'discard', 'import', "
            "'load_template', 'export', 'backfill')",
            name="ccp_version_events_action",
        ),
        sa.CheckConstraint(
            "actor_channel IN ('editor', 'cli', 'deploy')",
            name="ccp_version_events_channel",
        ),
    )
    op.create_index(
        "ix_ccp_version_events_workflow_created",
        "ccp_version_events",
        ["workflow_id", "created_at"],
    )

    op.create_index(
        "uq_workflow_definitions_one_published",
        "workflow_definitions",
        ["workflow_id"],
        unique=True,
        postgresql_where=sa.text("status = 'published'"),
    )
    op.create_index(
        "uq_workflow_definitions_one_draft",
        "workflow_definitions",
        ["workflow_id"],
        unique=True,
        postgresql_where=sa.text("status = 'draft'"),
    )

    op.execute(_GUARD_FUNCTION)
    op.execute(_GUARD_TRIGGER)


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS ccp_guard_workflow_definition_rewrite "
        "ON workflow_definitions"
    )
    op.execute("DROP FUNCTION IF EXISTS ccp_guard_workflow_definition_rewrite()")
    op.drop_index(
        "uq_workflow_definitions_one_draft", table_name="workflow_definitions"
    )
    op.drop_index(
        "uq_workflow_definitions_one_published", table_name="workflow_definitions"
    )
    op.drop_index(
        "ix_ccp_version_events_workflow_created", table_name="ccp_version_events"
    )
    op.drop_table("ccp_version_events")
    op.drop_table("ccp_draft_tool_configs")
    op.drop_table("ccp_version_tool_snapshots")

"""add recording_retention_audit.organization_id (mt-s1-tenant-settings)

Nullable: rows written before per-tenant retention stay NULL (their run's
organization is in workflow_runs). New rows carry the organization whose
retention setting deleted them (call-recording-compliance〈刪除稽核軌跡〉).

Revision ID: a6c3e8f1d402
Revises: e9b5d3f0a726
Create Date: 2026-11-26
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a6c3e8f1d402"
down_revision: Union[str, None] = "e9b5d3f0a726"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "recording_retention_audit",
        sa.Column("organization_id", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("recording_retention_audit", "organization_id")

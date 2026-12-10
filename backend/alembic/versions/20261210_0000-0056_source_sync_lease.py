"""Per-source sync lease (#476, ADR-0009 amendment).

Revision ID: 0056_source_sync_lease
Revises: 0055_answer_limit

Two nullable columns on ``sources``: the holder's run token and the lease
expiry. A NULL pair means the source is free; existing rows start free, so no
backfill (and no RLS-affected DML) is needed.
"""

import sqlalchemy as sa
from alembic import op

revision = "0056_source_sync_lease"
down_revision = "0055_answer_limit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sources", sa.Column("sync_lease_id", sa.Uuid(), nullable=True))
    op.add_column(
        "sources", sa.Column("sync_lease_expires_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("sources", "sync_lease_expires_at")
    op.drop_column("sources", "sync_lease_id")

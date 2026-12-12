"""Add runtime_profile column to code_runs (#1067, ADR-0038 §5).

Records the curated Python runtime profile identifier (e.g. ``base`` or
``python-data-science``) alongside ``image_digest`` and ``resolved_packages``
for full execution provenance.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0070_sandbox_runtime_profile"
down_revision = "0069_action_approvals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "code_runs",
        sa.Column("runtime_profile", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("code_runs", "runtime_profile")

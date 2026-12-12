"""Track authorized staged roots per reusable sandbox generation."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0064_sandbox_staged_lineage"
down_revision = "0063_database_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sandbox_sessions",
        sa.Column("staged_lineage_roots", sa.JSON().with_variant(postgresql.JSONB(), "postgresql")),
    )


def downgrade() -> None:
    op.drop_column("sandbox_sessions", "staged_lineage_roots")

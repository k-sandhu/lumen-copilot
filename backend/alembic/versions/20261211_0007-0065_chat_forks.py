"""Independent conversation forks and durable source-union tracking."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0065_chat_forks"
down_revision = "0064_sandbox_staged_lineage"
branch_labels = None
depends_on = None

_TABLE = "chat_sessions"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("fork_origin_session_id", sa.Uuid(), nullable=True))
    op.add_column(_TABLE, sa.Column("fork_origin_message_id", sa.Uuid(), nullable=True))
    op.add_column(
        _TABLE,
        sa.Column(
            "fork_source_document_ids",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=True,
        ),
    )
    for suffix, table in (("session", "chat_sessions"), ("message", "messages")):
        column = f"fork_origin_{suffix}_id"
        op.create_foreign_key(
            f"fk_chat_sessions_fork_origin_{suffix}",
            _TABLE,
            table,
            [column],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(f"ix_chat_sessions_{column}", _TABLE, [column])


def downgrade() -> None:
    # Earlier application versions have no source-union gate. An independent
    # copy can still contain governed text after its origin has been deleted.
    # Drain any in-flight fork first. Retain this lock through the DDL so no
    # child can commit after the retention check but before its gate is removed.
    op.execute("LOCK TABLE chat_sessions IN ACCESS EXCLUSIVE MODE")
    op.execute("SELECT set_config('app.tenant_id', 'bypass', true)")
    op.execute(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM chat_sessions WHERE fork_source_document_ids IS NOT NULL "
        "AND fork_source_document_ids <> 'null'::jsonb) "
        "THEN RAISE EXCEPTION 'Downgrade blocked by retained conversation forks. "
        "Use a release that enforces fork source permissions.'; END IF; "
        "END $$"
    )
    for suffix in ("message", "session"):
        column = f"fork_origin_{suffix}_id"
        op.drop_index(f"ix_chat_sessions_{column}", table_name=_TABLE)
        op.drop_constraint(f"fk_chat_sessions_fork_origin_{suffix}", _TABLE, type_="foreignkey")
        op.drop_column(_TABLE, column)
    op.drop_column(_TABLE, "fork_source_document_ids")

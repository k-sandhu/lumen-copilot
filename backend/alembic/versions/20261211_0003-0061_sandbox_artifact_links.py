"""Add separate sandbox execution provenance and known output capture state (#577)."""

import sqlalchemy as sa
from alembic import op

revision = "0061_sandbox_artifact_links"
down_revision = "0060_shared_tasks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("code_runs", sa.Column("message_id", sa.Uuid(), nullable=True))
    op.add_column("code_runs", sa.Column("tool_invocation_id", sa.Uuid(), nullable=True))
    op.add_column("code_runs", sa.Column("output_capture_status", sa.String(16), nullable=True))
    op.create_check_constraint(
        "ck_code_runs_output_capture_status",
        "code_runs",
        "output_capture_status in ('complete', 'partial', 'failed', 'not_attempted')",
    )
    op.create_index(
        "ix_code_runs_tool_invocation", "code_runs", ["tenant_id", "tool_invocation_id"]
    )
    op.add_column("artifacts", sa.Column("code_run_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_artifacts_code_run",
        "artifacts",
        "code_runs",
        ["code_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_artifacts_code_run", "artifacts", ["tenant_id", "code_run_id"])

    # The bypass is transaction-local. Every migration join still matches scope.
    op.execute("SELECT set_config('app.tenant_id', 'bypass', true)")
    op.execute("""
        UPDATE artifacts AS a
        SET code_run_id = c.id, run_id = c.run_id
        FROM code_runs AS c
        WHERE a.produced_by = 'tool'
          AND a.run_id = c.id
          AND a.tenant_id = c.tenant_id AND a.owner_id = c.owner_id
          AND a.session_id IS NOT DISTINCT FROM c.session_id
          AND CAST(a.id AS text) = ANY(c.artifact_ids)
    """)
    op.execute("""
        UPDATE code_runs AS c
        SET message_id = m.id
        FROM messages AS m
        JOIN chat_sessions AS s ON s.id = m.session_id AND s.tenant_id = m.tenant_id
        WHERE c.trace_id = m.id AND m.role = 'assistant'
          AND c.session_id = s.id AND c.tenant_id = s.tenant_id AND c.owner_id = s.owner_id
    """)


def downgrade() -> None:
    op.execute("SELECT set_config('app.tenant_id', 'bypass', true)")
    op.execute("""
        UPDATE artifacts AS a
        SET run_id = c.id
        FROM code_runs AS c
        WHERE a.code_run_id = c.id AND a.tenant_id = c.tenant_id AND a.owner_id = c.owner_id
          AND a.session_id IS NOT DISTINCT FROM c.session_id
          AND CAST(a.id AS text) = ANY(c.artifact_ids)
    """)
    op.drop_index("ix_artifacts_code_run", table_name="artifacts")
    op.drop_constraint("fk_artifacts_code_run", "artifacts", type_="foreignkey")
    op.drop_column("artifacts", "code_run_id")
    op.drop_index("ix_code_runs_tool_invocation", table_name="code_runs")
    op.drop_constraint("ck_code_runs_output_capture_status", "code_runs", type_="check")
    op.drop_column("code_runs", "output_capture_status")
    op.drop_column("code_runs", "tool_invocation_id")
    op.drop_column("code_runs", "message_id")

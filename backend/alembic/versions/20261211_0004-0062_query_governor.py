"""Add tenant-scoped database query admission and cancellation (spec 0049)."""

import sqlalchemy as sa
from alembic import op

revision = "0062_query_governor"
down_revision = "0061_sandbox_artifact_links"
branch_labels = None
depends_on = None

_PREDICATE = (
    "current_setting('app.tenant_id', true) = 'bypass' "
    "OR tenant_id = NULLIF(NULLIF(current_setting('app.tenant_id', true), 'bypass'), '')::uuid"
)


def upgrade() -> None:
    op.create_table(
        "query_controls",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("source", sa.String(48), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint("tenant_id", "source", name="uq_query_control"),
    )
    op.create_table(
        "query_leases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("operation", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(48), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("source_ip", sa.String(64), nullable=False),
        sa.Column("statement_digest", sa.String(64), nullable=False),
        sa.Column("parameters_digest", sa.String(64), nullable=False),
        sa.UniqueConstraint("tenant_id", "owner_id", "operation", name="uq_query_operation"),
        sa.CheckConstraint(
            "state IN ('early','waiting','active','stopping','pending','settled')",
            name="ck_query_lease_state",
        ),
    )
    op.create_index("ix_query_usage", "query_leases", ["tenant_id", "started_at"])
    op.create_index("ix_query_pending", "query_leases", ["tenant_id", "state", "deadline"])
    for table in ("query_controls", "query_leases"):
        op.create_index(f"ix_{table}_tenant_id", table, ["tenant_id"])
        if op.get_context().dialect.name == "postgresql":
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY rls_{table} ON {table} USING ({_PREDICATE}) WITH CHECK ({_PREDICATE})"
            )


def downgrade() -> None:
    op.drop_table("query_leases")
    op.drop_table("query_controls")

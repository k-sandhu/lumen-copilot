"""Unified HITL action_approvals table and approval_mode posture columns (ADR-0044, #501)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0069_action_approvals"
down_revision = "0068_native_desktop_auth"
branch_labels = None
depends_on = None

_SETTING = "current_setting('app.tenant_id', true)"
_RLS_PREDICATE = (
    f"{_SETTING} = 'bypass' OR tenant_id = NULLIF(NULLIF({_SETTING}, ''), 'bypass')::uuid"
)


def upgrade() -> None:
    op.create_table(
        "action_approvals",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stream_id", sa.String(128), nullable=True),
        sa.Column(
            "session_id",
            sa.Uuid(),
            sa.ForeignKey("chat_sessions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("call_id", sa.String(200), nullable=False),
        sa.Column("tool_invocation_id", sa.Uuid(), nullable=False),
        sa.Column("tool_name", sa.String(200), nullable=False),
        sa.Column("risk_tier", sa.String(8), nullable=False),
        sa.Column("execution_target", sa.String(16), nullable=False, server_default="server"),
        sa.Column("delivery_mode", sa.String(16), nullable=False, server_default="in_turn"),
        sa.Column("approval_mode", sa.String(32), nullable=False),
        sa.Column("args_hash", sa.String(64), nullable=False),
        sa.Column("summary", sa.String(500), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column(
            "decided_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.String(500), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "tenant_id", "tool_invocation_id", name="uq_action_approvals_tenant_invocation"
        ),
        sa.CheckConstraint("risk_tier IN ('T1', 'T2', 'T3')", name="ck_action_approvals_risk_tier"),
        sa.CheckConstraint(
            "execution_target IN ('server', 'client')",
            name="ck_action_approvals_execution_target",
        ),
        sa.CheckConstraint(
            "delivery_mode IN ('in_turn', 'inbox')",
            name="ck_action_approvals_delivery_mode",
        ),
        sa.CheckConstraint(
            "approval_mode IN ('auto_approve', 'confirm_writes', 'confirm_all')",
            name="ck_action_approvals_approval_mode",
        ),
        sa.CheckConstraint("length(args_hash) = 64", name="ck_action_approvals_args_hash_len"),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'denied', 'expired', 'cancelled')",
            name="ck_action_approvals_status",
        ),
    )
    op.create_index("ix_action_approvals_tenant_id", "action_approvals", ["tenant_id"])
    op.create_index("ix_action_approvals_owner_id", "action_approvals", ["owner_id"])
    op.create_index("ix_action_approvals_stream_id", "action_approvals", ["stream_id"])
    op.create_index(
        "ix_action_approvals_tenant_stream_status",
        "action_approvals",
        ["tenant_id", "stream_id", "status"],
    )
    op.create_index(
        "ix_action_approvals_tenant_owner_status_created",
        "action_approvals",
        ["tenant_id", "owner_id", "status", "created_at"],
    )

    op.add_column("tenants", sa.Column("approval_mode", sa.String(32), nullable=True))
    op.create_check_constraint(
        "ck_tenants_approval_mode",
        "tenants",
        "approval_mode IS NULL OR approval_mode IN "
        "('auto_approve', 'confirm_writes', 'confirm_all')",
    )

    op.add_column("user_preferences", sa.Column("approval_mode", sa.String(32), nullable=True))
    op.create_check_constraint(
        "ck_user_preferences_approval_mode",
        "user_preferences",
        "approval_mode IS NULL OR approval_mode IN "
        "('auto_approve', 'confirm_writes', 'confirm_all')",
    )

    if op.get_context().dialect.name == "postgresql":
        op.execute("ALTER TABLE action_approvals ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE action_approvals FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY rls_action_approvals ON action_approvals "
            f"USING ({_RLS_PREDICATE}) WITH CHECK ({_RLS_PREDICATE})"
        )


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP POLICY IF EXISTS rls_action_approvals ON action_approvals")
        op.execute("ALTER TABLE action_approvals NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE action_approvals DISABLE ROW LEVEL SECURITY")

    op.drop_constraint("ck_user_preferences_approval_mode", "user_preferences", type_="check")
    op.drop_column("user_preferences", "approval_mode")

    op.drop_constraint("ck_tenants_approval_mode", "tenants", type_="check")
    op.drop_column("tenants", "approval_mode")

    op.drop_index("ix_action_approvals_tenant_owner_status_created", table_name="action_approvals")
    op.drop_index("ix_action_approvals_tenant_stream_status", table_name="action_approvals")
    op.drop_index("ix_action_approvals_stream_id", table_name="action_approvals")
    op.drop_index("ix_action_approvals_owner_id", table_name="action_approvals")
    op.drop_index("ix_action_approvals_tenant_id", table_name="action_approvals")
    op.drop_table("action_approvals")

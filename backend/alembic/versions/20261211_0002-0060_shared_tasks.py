"""Add tenant-scoped personal lists, team rosters and tasks (spec 0042)."""

import sqlalchemy as sa
from alembic import op

revision = "0060_shared_tasks"
down_revision = "0059_rls_sentinel"
branch_labels = None
depends_on = None

_PREDICATE = (
    "current_setting('app.tenant_id', true) = 'bypass' "
    "OR tenant_id = NULLIF(NULLIF(current_setting('app.tenant_id', true), 'bypass'), '')::uuid"
)


def upgrade() -> None:
    op.create_table(
        "task_lists",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "owner_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("tenant_id", "id", name="uq_task_list_scope"),
        sa.CheckConstraint("kind IN ('team','personal')", name="ck_list_kind"),
    )
    op.create_index("ix_task_lists_page", "task_lists", ["tenant_id", "created_at", "id"])
    op.create_table(
        "task_list_members",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("list_id", sa.Uuid(), nullable=False),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "list_id"], ["task_lists.tenant_id", "task_lists.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("tenant_id", "list_id", "user_id", name="uq_task_roster_scope"),
    )
    op.create_index(
        "ix_task_member_lists", "task_list_members", ["tenant_id", "user_id", "list_id"]
    )
    op.create_table(
        "work_tasks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("list_id", sa.Uuid(), nullable=False),
        sa.Column("assignee_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(240), nullable=False),
        sa.Column("notes", sa.String(4000), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("due_date", sa.Date()),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "list_id"], ["task_lists.tenant_id", "task_lists.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "list_id", "assignee_id"],
            [
                "task_list_members.tenant_id",
                "task_list_members.list_id",
                "task_list_members.user_id",
            ],
            ondelete="NO ACTION",
        ),
    )
    op.create_index(
        "ix_work_tasks_page", "work_tasks", ["tenant_id", "list_id", "created_at", "id"]
    )
    op.create_index(
        "ix_work_tasks_mine",
        "work_tasks",
        ["tenant_id", "list_id", "assignee_id", "created_at", "id"],
    )
    for table in ("task_lists", "task_list_members", "work_tasks"):
        op.create_index(f"ix_{table}_tenant_id", table, ["tenant_id"])
        if op.get_context().dialect.name == "postgresql":
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY rls_{table} ON {table} "
                f"USING ({_PREDICATE}) WITH CHECK ({_PREDICATE})"
            )


def downgrade() -> None:
    op.drop_table("work_tasks")
    op.drop_table("task_list_members")
    op.drop_table("task_lists")

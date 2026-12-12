"""SCIM 2.0 bearer tokens, SCIM user fields, and external group sync (ADR-0043 §6/§7)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0067_scim_provisioning"
down_revision = "0066_oidc_sso_identity"
branch_labels = None
depends_on = None

# Exact 0059_rls_sentinel guarded RLS predicate (INV-1).
_RLS_PREDICATE = (
    "current_setting('app.tenant_id', true) = 'bypass' "
    "OR tenant_id = NULLIF(NULLIF(current_setting('app.tenant_id', true), ''), 'bypass')::uuid"
)


def upgrade() -> None:
    dialect = op.get_context().dialect.name

    # 1. Per-tenant SCIM 2.0 bearer tokens (hashed only, RLS-backed).
    op.create_table(
        "scim_tokens",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("token_prefix", sa.String(24), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "revoked_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("token_hash", name="uq_scim_tokens_token_hash"),
    )
    op.create_index("ix_scim_tokens_tenant_id", "scim_tokens", ["tenant_id"])

    if dialect == "postgresql":
        op.execute("ALTER TABLE scim_tokens ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE scim_tokens FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY rls_scim_tokens ON scim_tokens "
            f"USING ({_RLS_PREDICATE}) WITH CHECK ({_RLS_PREDICATE})"
        )

    # 2. Additive SCIM columns on users (lifecycle columns is_active,
    # deprovisioned_at, token_version, nullable password_hash, and
    # email_attestation_source were already added in 0066_oidc_sso_identity).
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("scim_external_id", sa.String(512), nullable=True))
        batch_op.add_column(sa.Column("display_name", sa.String(200), nullable=True))

    op.create_index(
        "uq_users_tenant_scim_external_id",
        "users",
        ["tenant_id", "scim_external_id"],
        unique=True,
        postgresql_where=sa.text("scim_external_id IS NOT NULL"),
        sqlite_where=sa.text("scim_external_id IS NOT NULL"),
    )

    # 3. External group sync columns & widened kind constraint on groups.
    with op.batch_alter_table("groups") as batch_op:
        batch_op.drop_constraint("ck_groups_kind", type_="check")
        batch_op.create_check_constraint(
            "ck_groups_kind",
            "kind in ('user', 'system', 'external')",
        )
        batch_op.add_column(sa.Column("external_id", sa.String(512), nullable=True))
        batch_op.add_column(sa.Column("external_email", sa.String(320), nullable=True))
        batch_op.add_column(
            sa.Column("external_synced_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "sync_stale",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )

    op.create_index(
        "uq_groups_tenant_external_id",
        "groups",
        ["tenant_id", "external_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'external' AND external_id IS NOT NULL"),
        sqlite_where=sa.text("kind = 'external' AND external_id IS NOT NULL"),
    )
    op.create_index(
        "uq_groups_tenant_external_email_lower",
        "groups",
        ["tenant_id", sa.text("lower(external_email)")],
        unique=True,
        postgresql_where=sa.text("kind = 'external' AND external_email IS NOT NULL"),
        sqlite_where=sa.text("kind = 'external' AND external_email IS NOT NULL"),
    )


def downgrade() -> None:
    dialect = op.get_context().dialect.name

    op.drop_index("uq_groups_tenant_external_email_lower", table_name="groups")
    op.drop_index("uq_groups_tenant_external_id", table_name="groups")
    with op.batch_alter_table("groups") as batch_op:
        batch_op.drop_column("sync_stale")
        batch_op.drop_column("external_synced_at")
        batch_op.drop_column("external_email")
        batch_op.drop_column("external_id")
        batch_op.drop_constraint("ck_groups_kind", type_="check")
        batch_op.create_check_constraint(
            "ck_groups_kind",
            "kind in ('user', 'system')",
        )

    op.drop_index("uq_users_tenant_scim_external_id", table_name="users")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("display_name")
        batch_op.drop_column("scim_external_id")

    if dialect == "postgresql":
        op.execute("DROP POLICY IF EXISTS rls_scim_tokens ON scim_tokens")
        op.execute("ALTER TABLE scim_tokens NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE scim_tokens DISABLE ROW LEVEL SECURITY")

    op.drop_index("ix_scim_tokens_tenant_id", table_name="scim_tokens")
    op.drop_table("scim_tokens")

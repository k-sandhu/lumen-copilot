"""Native desktop refresh-token metadata and OAuth2 PKCE auth codes (ADR-0045, #1117)."""

import sqlalchemy as sa
from alembic import op

revision = "0068_native_desktop_auth"
down_revision = "0067_scim_provisioning"
branch_labels = None
depends_on = None

_PREDICATE = (
    "current_setting('app.tenant_id', true) = 'bypass' "
    "OR tenant_id = NULLIF(NULLIF(current_setting('app.tenant_id', true), 'bypass'), '')::uuid"
)


def upgrade() -> None:
    op.add_column(
        "refresh_tokens",
        sa.Column("client_kind", sa.String(16), nullable=False, server_default="web"),
    )
    op.add_column("refresh_tokens", sa.Column("device_id", sa.String(128), nullable=True))
    op.add_column("refresh_tokens", sa.Column("token_family_id", sa.Uuid(), nullable=True))
    op.create_check_constraint(
        "ck_refresh_tokens_client_kind",
        "refresh_tokens",
        "client_kind IN ('web', 'desktop')",
    )
    op.create_index(
        "ix_refresh_tokens_token_family_id",
        "refresh_tokens",
        ["tenant_id", "token_family_id"],
    )
    op.create_index(
        "ix_refresh_tokens_user_device",
        "refresh_tokens",
        ["tenant_id", "user_id", "device_id"],
    )

    op.create_table(
        "native_auth_codes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("code_challenge", sa.String(128), nullable=False),
        sa.Column("code_challenge_method", sa.String(8), nullable=False, server_default="S256"),
        sa.Column("redirect_uri", sa.String(512), nullable=False),
        sa.Column("device_id", sa.String(128), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("code_hash", name="uq_native_auth_codes_code_hash"),
        sa.CheckConstraint(
            "code_challenge_method = 'S256'",
            name="ck_native_auth_codes_challenge_method",
        ),
    )
    op.create_index("ix_native_auth_codes_tenant_id", "native_auth_codes", ["tenant_id"])
    op.create_index("ix_native_auth_codes_user_id", "native_auth_codes", ["tenant_id", "user_id"])
    if op.get_context().dialect.name == "postgresql":
        op.execute("ALTER TABLE native_auth_codes ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE native_auth_codes FORCE ROW LEVEL SECURITY")
        op.execute(
            "CREATE POLICY rls_native_auth_codes ON native_auth_codes "
            f"USING ({_PREDICATE}) WITH CHECK ({_PREDICATE})"
        )


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP POLICY IF EXISTS rls_native_auth_codes ON native_auth_codes")
        op.execute("ALTER TABLE native_auth_codes NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE native_auth_codes DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_native_auth_codes_user_id", table_name="native_auth_codes")
    op.drop_index("ix_native_auth_codes_tenant_id", table_name="native_auth_codes")
    op.drop_table("native_auth_codes")

    op.drop_index("ix_refresh_tokens_user_device", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_token_family_id", table_name="refresh_tokens")
    op.drop_constraint("ck_refresh_tokens_client_kind", "refresh_tokens", type_="check")
    op.drop_column("refresh_tokens", "token_family_id")
    op.drop_column("refresh_tokens", "device_id")
    op.drop_column("refresh_tokens", "client_kind")

"""Tenant-scoped PostgreSQL source catalog and probe cooldown (spec 0051)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0063_database_catalog"
down_revision = "0062_query_governor"
branch_labels = None
depends_on = None

_KINDS = "kind IN ('mcp_auth', 'search_api', 'connector_oauth', 'other')"
_WITH_POSTGRES = "kind IN ('mcp_auth', 'search_api', 'connector_oauth', 'postgres_read', 'other')"
_SOURCE = "database_catalog_sources"
_GATE = "database_catalog_probe_gates"
_POLICY = (
    "current_setting('app.tenant_id', true) = 'bypass' OR "
    "tenant_id = NULLIF(NULLIF(current_setting('app.tenant_id', true), 'bypass'), '')::uuid"
)


def upgrade() -> None:
    op.drop_constraint("ck_secrets_kind", "secrets", type_="check")
    op.create_check_constraint("ck_secrets_kind", "secrets", _WITH_POSTGRES)
    op.create_table(
        _SOURCE,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("policy_alias", sa.String(48), nullable=False),
        sa.Column("policy_generation", sa.BigInteger(), nullable=False),
        sa.Column("secret_ref", sa.Uuid(), sa.ForeignKey("secrets.id", ondelete="SET NULL")),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("fingerprint", sa.String(64)),
        sa.Column("validated_at", sa.DateTime(timezone=True)),
        sa.Column("credential_stamp", sa.String(64)),
        sa.Column("next_probe_at", sa.DateTime(timezone=True)),
        sa.Column(
            "catalog", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "policy_alias", name="uq_database_catalog_policy"),
        sa.CheckConstraint(
            "state IN ('ready', 'validated', 'drifted', 'disabled')",
            name="ck_database_catalog_state",
        ),
    )
    op.create_index("ix_database_catalog_sources_tenant_id", _SOURCE, ["tenant_id"])
    op.create_table(
        _GATE,
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("next_probe_at", sa.DateTime(timezone=True), nullable=False),
    )
    if op.get_bind().dialect.name == "postgresql":
        for table in (_SOURCE, _GATE):
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY rls_{table} ON {table} USING ({_POLICY}) WITH CHECK ({_POLICY})"
            )


def downgrade() -> None:
    op.drop_table(_GATE)
    op.drop_table(_SOURCE)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL app.tenant_id = 'bypass'")
    op.execute("UPDATE secrets SET kind = 'other' WHERE kind = 'postgres_read'")
    op.drop_constraint("ck_secrets_kind", "secrets", type_="check")
    op.create_check_constraint("ck_secrets_kind", "secrets", _KINDS)

"""Per-tenant OIDC SSO identity tables, user lifecycle columns, and RLS sentinel (#1111).

Implements the schema foundation from ADR-0043 §7:
- New RLS-backed tables (with exact ``0059_rls_sentinel`` guarded policies):
  ``tenant_auth_policies``, ``tenant_domains``, ``identity_providers``,
  ``user_identities``.
- Additive alterations on ``users`` (nullable ``password_hash`` for federated
  accounts, ``auth_source``, ``is_active``, ``deprovisioned_at``,
  ``token_version``, ``is_break_glass``, ``email_attestation_source``).
- Widened ``ck_secrets_kind`` on ``secrets`` to admit ``'idp_oidc'`` and
  ``'idp_saml'``.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0066_oidc_sso_identity"
down_revision = "0065_chat_forks"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

# Exact 0059_rls_sentinel guarded predicate (spec 0004 §2.1, ADR-0043 §7).
_SETTING = "current_setting('app.tenant_id', true)"
_RLS_PREDICATE = (
    f"{_SETTING} = 'bypass' OR tenant_id = NULLIF(NULLIF({_SETTING}, ''), 'bypass')::uuid"
)

_NEW_RLS_TABLES = (
    "tenant_auth_policies",
    "tenant_domains",
    "identity_providers",
    "user_identities",
)


def _enable_rls(table: str) -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY rls_{table} ON {table} "
        f"USING ({_RLS_PREDICATE}) WITH CHECK ({_RLS_PREDICATE})"
    )


def _disable_rls(table: str) -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"DROP POLICY IF EXISTS rls_{table} ON {table}")
    op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


def upgrade() -> None:
    # --- 1. Additive alterations on users -----------------------------------
    op.alter_column("users", "password_hash", existing_type=sa.Text(), nullable=True)
    op.add_column(
        "users",
        sa.Column("auth_source", sa.String(length=20), nullable=False, server_default="local"),
    )
    op.add_column(
        "users",
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        "users",
        sa.Column("deprovisioned_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("token_version", sa.BigInteger(), nullable=False, server_default="1"),
    )
    op.add_column(
        "users",
        sa.Column("is_break_glass", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "users",
        sa.Column("email_attestation_source", sa.String(length=24), nullable=True),
    )
    op.create_check_constraint(
        "ck_users_auth_source",
        "users",
        "auth_source IN ('local', 'oidc', 'saml', 'scim')",
    )
    op.create_check_constraint(
        "ck_users_password_or_federated",
        "users",
        "password_hash IS NOT NULL OR auth_source <> 'local'",
    )
    op.create_check_constraint(
        "ck_users_email_attestation_source",
        "users",
        "email_attestation_source IS NULL OR "
        "email_attestation_source IN ('admin_manual', 'connector_oauth', 'idp_sso', 'scim')",
    )

    # --- 2. Widen secrets.kind check constraint -----------------------------
    if op.get_context().dialect.name == "postgresql":
        op.drop_constraint("ck_secrets_kind", "secrets", type_="check")
        op.create_check_constraint(
            "ck_secrets_kind",
            "secrets",
            "kind in ('mcp_auth', 'search_api', 'connector_oauth', 'postgres_read', "
            "'idp_oidc', 'idp_saml', 'other')",
        )

    # --- 3. identity_providers ----------------------------------------------
    op.create_table(
        "identity_providers",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("protocol", sa.String(length=10), nullable=False),
        sa.Column("provider_vendor", sa.String(length=32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("issuer_url", sa.Text(), nullable=True),
        sa.Column("client_id", sa.String(length=255), nullable=True),
        sa.Column(
            "client_secret_ref",
            sa.Uuid(),
            sa.ForeignKey("secrets.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "scopes",
            _JSON,
            nullable=False,
            server_default=sa.text('\'["openid","email","profile"]\''),
        ),
        sa.Column("allowed_hosted_domains", _JSON, nullable=True),
        sa.Column("entra_tenant_id", sa.String(length=64), nullable=True),
        sa.Column("pinned_key_thumbprints", _JSON, nullable=True),
        sa.Column("discovery_snapshot", _JSON, nullable=True),
        sa.Column("discovery_fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("jit_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "allow_email_linking", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("role_claim_mapping", _JSON, nullable=True),
        sa.Column("clock_skew_seconds", sa.Integer(), nullable=False, server_default="60"),
        sa.Column(
            "created_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "name", name="uq_identity_providers_tenant_name"),
        sa.CheckConstraint("protocol IN ('oidc', 'saml')", name="ck_idp_protocol"),
        sa.CheckConstraint(
            "provider_vendor IN ("
            "'keycloak', 'okta', 'entra', 'google_workspace', 'generic_oidc', 'generic_saml')",
            name="ck_idp_vendor",
        ),
        sa.CheckConstraint(
            "protocol <> 'oidc' OR (issuer_url IS NOT NULL AND client_id IS NOT NULL)",
            name="ck_idp_oidc_required",
        ),
        sa.CheckConstraint(
            "clock_skew_seconds >= 0 AND clock_skew_seconds <= 120",
            name="ck_idp_clock_skew",
        ),
    )
    op.create_index("ix_identity_providers_tenant_id", "identity_providers", ["tenant_id"])

    # --- 4. tenant_auth_policies --------------------------------------------
    op.create_table(
        "tenant_auth_policies",
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("auth_mode", sa.String(length=20), nullable=False, server_default="local_only"),
        sa.Column(
            "default_idp_id",
            sa.Uuid(),
            sa.ForeignKey("identity_providers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("scim_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("scim_reconcile_max_age_hours", sa.Integer(), nullable=True),
        sa.Column("break_glass_max_admins", sa.Integer(), nullable=False, server_default="2"),
        sa.Column(
            "updated_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "auth_mode IN ('local_only', 'sso_optional', 'sso_enforced')",
            name="ck_tenant_auth_policies_mode",
        ),
        sa.CheckConstraint(
            "scim_reconcile_max_age_hours IS NULL OR scim_reconcile_max_age_hours >= 1",
            name="ck_tenant_auth_policies_scim_max_age",
        ),
        sa.CheckConstraint(
            "break_glass_max_admins >= 1 AND break_glass_max_admins <= 5",
            name="ck_tenant_auth_policies_break_glass_max",
        ),
    )

    # --- 5. tenant_domains --------------------------------------------------
    op.create_table(
        "tenant_domains",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column("verification_token", sa.String(length=128), nullable=False),
        sa.Column(
            "verification_method", sa.String(length=24), nullable=False, server_default="dns_txt"
        ),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "verified_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "domain", name="uq_tenant_domains_tenant_domain"),
        sa.CheckConstraint(
            "verification_method IN ('dns_txt', 'operator_bootstrap')",
            name="ck_tenant_domains_method",
        ),
    )
    op.create_index("ix_tenant_domains_tenant_id", "tenant_domains", ["tenant_id"])
    op.create_index(
        "uq_tenant_domains_verified_global",
        "tenant_domains",
        [sa.text("lower(domain)")],
        unique=True,
        postgresql_where=sa.text("verified_at IS NOT NULL"),
    )

    # --- 6. user_identities -------------------------------------------------
    op.create_table(
        "user_identities",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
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
        sa.Column(
            "provider_id",
            sa.Uuid(),
            sa.ForeignKey("identity_providers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_subject", sa.String(length=512), nullable=False),
        sa.Column("external_email", sa.String(length=320), nullable=True),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "provider_id",
            "external_subject",
            name="uq_user_identities_subject",
        ),
    )
    op.create_index("ix_user_identities_tenant_id", "user_identities", ["tenant_id"])
    op.create_index("ix_user_identities_tenant_user", "user_identities", ["tenant_id", "user_id"])

    # --- 7. Guarded RLS policies (0059_rls_sentinel) ------------------------
    for table in _NEW_RLS_TABLES:
        _enable_rls(table)


def downgrade() -> None:
    for table in reversed(_NEW_RLS_TABLES):
        _disable_rls(table)

    op.drop_index("ix_user_identities_tenant_user", table_name="user_identities")
    op.drop_index("ix_user_identities_tenant_id", table_name="user_identities")
    op.drop_table("user_identities")

    op.drop_index("uq_tenant_domains_verified_global", table_name="tenant_domains")
    op.drop_index("ix_tenant_domains_tenant_id", table_name="tenant_domains")
    op.drop_table("tenant_domains")

    op.drop_table("tenant_auth_policies")

    op.drop_index("ix_identity_providers_tenant_id", table_name="identity_providers")
    op.drop_table("identity_providers")

    if op.get_context().dialect.name == "postgresql":
        op.drop_constraint("ck_secrets_kind", "secrets", type_="check")
        op.create_check_constraint(
            "ck_secrets_kind",
            "secrets",
            "kind in ('mcp_auth', 'search_api', 'connector_oauth', 'postgres_read', 'other')",
        )

    op.drop_constraint("ck_users_email_attestation_source", "users", type_="check")
    op.drop_constraint("ck_users_password_or_federated", "users", type_="check")
    op.drop_constraint("ck_users_auth_source", "users", type_="check")
    op.drop_column("users", "email_attestation_source")
    op.drop_column("users", "is_break_glass")
    op.drop_column("users", "token_version")
    op.drop_column("users", "deprovisioned_at")
    op.drop_column("users", "is_active")
    op.drop_column("users", "auth_source")
    op.alter_column("users", "password_hash", existing_type=sa.Text(), nullable=False)

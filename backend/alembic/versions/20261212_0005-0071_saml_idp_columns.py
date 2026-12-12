"""Add SAML 2.0 identity provider configuration columns (ADR-0043 §4/§7, #1113).

Additive, reversible alteration on ``identity_providers`` (which already carries
the ``0059_rls_sentinel`` RLS policy from ``0066_oidc_sso_identity`` and already
admits ``protocol='saml'`` and ``secrets.kind='idp_saml'``):
- ``saml_entity_id`` (IdP Entity ID)
- ``saml_sso_url`` (IdP HTTP-Redirect SingleSignOnService URL)
- ``saml_idp_certs`` (ordered JSON list of PEM X.509 signing certificates)
- ``saml_sp_key_secret_ref`` (optional CC-C vault FK for SP private key)
- ``saml_nameid_format`` (optional requested NameIDFormat URI)
- ``saml_attribute_mapping`` (optional JSON attribute claim mapping)
- ``ck_idp_saml_required`` check constraint on PostgreSQL
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0071_saml_idp_columns"
down_revision = "0070_sandbox_runtime_profile"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("identity_providers", sa.Column("saml_entity_id", sa.Text(), nullable=True))
    op.add_column("identity_providers", sa.Column("saml_sso_url", sa.Text(), nullable=True))
    op.add_column("identity_providers", sa.Column("saml_idp_certs", _JSON, nullable=True))
    op.add_column(
        "identity_providers",
        sa.Column(
            "saml_sp_key_secret_ref",
            sa.Uuid(),
            sa.ForeignKey("secrets.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "identity_providers",
        sa.Column("saml_nameid_format", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "identity_providers",
        sa.Column("saml_attribute_mapping", _JSON, nullable=True),
    )
    if op.get_context().dialect.name == "postgresql":
        op.create_check_constraint(
            "ck_idp_saml_required",
            "identity_providers",
            "protocol <> 'saml' OR "
            "(saml_entity_id IS NOT NULL AND saml_sso_url IS NOT NULL "
            "AND saml_idp_certs IS NOT NULL)",
        )


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.drop_constraint("ck_idp_saml_required", "identity_providers", type_="check")
    op.drop_column("identity_providers", "saml_attribute_mapping")
    op.drop_column("identity_providers", "saml_nameid_format")
    op.drop_column("identity_providers", "saml_sp_key_secret_ref")
    op.drop_column("identity_providers", "saml_idp_certs")
    op.drop_column("identity_providers", "saml_sso_url")
    op.drop_column("identity_providers", "saml_entity_id")

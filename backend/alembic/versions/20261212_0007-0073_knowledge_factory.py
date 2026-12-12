"""Knowledge Factory RLS-backed schema: policy, flags, proposals, versions & tenant skills.

Implements ADR-0046 and issue #1099:
- ``knowledge_factory_policy``: tenant approval posture (``auto_approve`` default,
  tighten-only via ``confirm_writes`` / ``confirm_all``), overrides, and kill-switch.
- ``knowledge_proposals``: unified proposal state machine with canonical payload hash.
- ``knowledge_flags``: audience-safe runtime & manual signal ledger.
- ``knowledge_proposal_provenance``: typed, revision-pinned root references (<= 64).
- ``knowledge_proposal_decisions``: single-use human or policy-recorded approvals.
- ``knowledge_versions``: immutable promoted snapshots supporting deterministic 1-click rollback.
- ``tenant_skill_versions`` & ``tenant_skill_pointers``: immutable tenant skills and
  ``draft`` / ``staged`` / ``active`` environment pointers.

All 8 tables carry non-null ``tenant_id`` FK -> ``tenants.id`` and fail-closed
PostgreSQL Row-Level Security using the ``0059_rls_sentinel`` guard predicate.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0073_knowledge_factory"
down_revision = "0072_run_delivery_idempotency"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_SETTING = "current_setting('app.tenant_id', true)"
_RLS_PREDICATE = (
    f"{_SETTING} = 'bypass' OR tenant_id = NULLIF(NULLIF({_SETTING}, ''), 'bypass')::uuid"
)

_KF_TABLES = (
    "knowledge_factory_policy",
    "knowledge_proposals",
    "knowledge_flags",
    "knowledge_proposal_provenance",
    "knowledge_proposal_decisions",
    "knowledge_versions",
    "tenant_skill_versions",
    "tenant_skill_pointers",
)


def upgrade() -> None:
    op.create_table(
        "knowledge_factory_policy",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "approval_posture",
            sa.String(32),
            nullable=False,
            server_default="auto_approve",
        ),
        sa.Column("target_overrides", _JSON, nullable=False, server_default="{}"),
        sa.Column("scope_overrides", _JSON, nullable=False, server_default="{}"),
        sa.Column(
            "require_approval_for_rollback",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "disable_skill_on_root_revocation",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "k_anonymity_min_users",
            sa.Integer(),
            nullable=False,
            server_default="3",
        ),
        sa.Column(
            "curator_max_proposals_per_run",
            sa.Integer(),
            nullable=False,
            server_default="10",
        ),
        sa.Column(
            "updated_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("tenant_id", name="uq_kf_policy_tenant"),
        sa.CheckConstraint(
            "approval_posture IN ('auto_approve', 'confirm_writes', 'confirm_all')",
            name="ck_kf_policy_approval_posture",
        ),
        sa.CheckConstraint(
            "k_anonymity_min_users >= 2",
            name="ck_kf_policy_k_anonymity_min",
        ),
        sa.CheckConstraint(
            "curator_max_proposals_per_run >= 1 AND curator_max_proposals_per_run <= 100",
            name="ck_kf_policy_curator_max_proposals",
        ),
    )
    op.create_index("ix_kf_policy_tenant_id", "knowledge_factory_policy", ["tenant_id"])

    op.create_table(
        "knowledge_proposals",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target_kind", sa.String(32), nullable=False),
        sa.Column("target_id", sa.String(128), nullable=False),
        sa.Column("base_revision", sa.Integer(), nullable=True),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="draft"),
        sa.Column("audience_scope", sa.String(16), nullable=False),
        sa.Column("scope_ref", sa.String(128), nullable=True),
        sa.Column("audience_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("summary", sa.String(1000), nullable=False, server_default=""),
        sa.Column("exact_diff", _JSON, nullable=False),
        sa.Column("author_consent_refs", _JSON, nullable=False, server_default="[]"),
        sa.Column("eval_gate_digest", sa.String(64), nullable=True),
        sa.Column("eval_passed", sa.Boolean(), nullable=True),
        sa.Column(
            "requires_human_resolution",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("conflict_markers", _JSON, nullable=False, server_default="[]"),
        sa.Column("source", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("dedup_key", sa.String(64), nullable=False),
        sa.Column("nonce", sa.String(64), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column(
            "requester_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("promoted_version_id", sa.Uuid(), nullable=True),
        sa.Column("promoted_revision", sa.Integer(), nullable=True),
        sa.Column("invalidation_reason", sa.String(64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "target_kind IN ("
            "'tenant_skill', 'knowledge_hub', 'process_hub', 'sql_catalog_entry', 'org_memory')",
            name="ck_kp_target_kind",
        ),
        sa.CheckConstraint(
            "operation IN ('create', 'update', 'deprecate', 'reverify')",
            name="ck_kp_operation",
        ),
        sa.CheckConstraint(
            "status IN ("
            "'draft', 'staged', 'pending_approval', 'approved', 'promoted', "
            "'rejected', 'expired', 'invalidated', 'withdrawn', 'rolled_back', 'superseded')",
            name="ck_kp_status",
        ),
        sa.CheckConstraint(
            "audience_scope IN ('personal', 'collection', 'space', 'org')",
            name="ck_kp_audience_scope",
        ),
        sa.CheckConstraint(
            "source IN ('curator', 'manual')",
            name="ck_kp_source",
        ),
        sa.CheckConstraint("length(payload_hash) = 64", name="ck_kp_payload_hash_len"),
        sa.CheckConstraint("length(dedup_key) = 64", name="ck_kp_dedup_key_len"),
    )
    op.create_index("ix_kp_tenant_id", "knowledge_proposals", ["tenant_id"])
    op.create_index(
        "ix_kp_tenant_status_created",
        "knowledge_proposals",
        ["tenant_id", "status", "created_at"],
    )
    op.create_index(
        "ix_kp_tenant_target",
        "knowledge_proposals",
        ["tenant_id", "target_kind", "target_id"],
    )
    op.create_index(
        "ix_kp_tenant_dedup",
        "knowledge_proposals",
        ["tenant_id", "dedup_key"],
    )

    op.create_table(
        "knowledge_flags",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False, server_default="medium"),
        sa.Column("summary", sa.String(280), nullable=False),
        sa.Column("subject_key", sa.String(64), nullable=True),
        sa.Column("resource_refs", _JSON, nullable=False, server_default="[]"),
        sa.Column("source", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("audience_scope", sa.String(16), nullable=False),
        sa.Column(
            "collection_scope_id",
            sa.Uuid(),
            sa.ForeignKey("collections.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("space_scope_id", sa.Uuid(), nullable=True),
        sa.Column(
            "group_scope_id",
            sa.Uuid(),
            sa.ForeignKey("groups.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "raised_by_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "assigned_to_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
        sa.Column(
            "assistant_id",
            sa.Uuid(),
            sa.ForeignKey("assistants.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("status", sa.String(32), nullable=False, server_default="open"),
        sa.Column(
            "linked_proposal_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_proposals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("triage_note", sa.String(500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "category IN ("
            "'missing_definition', 'stale_source', 'conflicting_sources', "
            "'unclear_procedure', 'sql_catalog_gap', 'skill_gap')",
            name="ck_kf_category",
        ),
        sa.CheckConstraint(
            "severity IN ('low', 'medium', 'high', 'critical')",
            name="ck_kf_severity",
        ),
        sa.CheckConstraint(
            "source IN ('tool', 'manual')",
            name="ck_kf_source",
        ),
        sa.CheckConstraint(
            "audience_scope IN ('personal', 'collection', 'space', 'org')",
            name="ck_kf_audience_scope",
        ),
        sa.CheckConstraint(
            "status IN ("
            "'open', 'triaged', 'assigned', 'linked_to_proposal', 'resolved', 'dismissed')",
            name="ck_kf_status",
        ),
        sa.CheckConstraint(
            "(audience_scope = 'personal' AND collection_scope_id IS NULL "
            "AND space_scope_id IS NULL) OR "
            "(audience_scope = 'collection' AND collection_scope_id IS NOT NULL "
            "AND space_scope_id IS NULL) OR "
            "(audience_scope = 'space' AND space_scope_id IS NOT NULL "
            "AND collection_scope_id IS NULL) OR "
            "(audience_scope = 'org' AND collection_scope_id IS NULL "
            "AND space_scope_id IS NULL)",
            name="ck_kf_scope_target",
        ),
    )
    op.create_index("ix_kf_tenant_id", "knowledge_flags", ["tenant_id"])
    op.create_index(
        "ix_kf_tenant_status_created",
        "knowledge_flags",
        ["tenant_id", "status", "created_at"],
    )
    op.create_index(
        "ix_kf_tenant_scope_category",
        "knowledge_flags",
        ["tenant_id", "audience_scope", "category"],
    )

    op.create_table(
        "knowledge_proposal_provenance",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "proposal_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_proposals.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("root_kind", sa.String(32), nullable=False),
        sa.Column("root_id", sa.String(128), nullable=False),
        sa.Column("root_revision", sa.String(128), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "proposal_id",
            "root_kind",
            "root_id",
            name="uq_kp_provenance_proposal_root",
        ),
        sa.CheckConstraint(
            "root_kind IN ("
            "'document', 'collection', 'sql_view', 'skill', "
            "'knowledge_hub', 'process_hub', 'source')",
            name="ck_kp_provenance_root_kind",
        ),
    )
    op.create_index("ix_kp_provenance_tenant_id", "knowledge_proposal_provenance", ["tenant_id"])
    op.create_index(
        "ix_kp_provenance_tenant_root",
        "knowledge_proposal_provenance",
        ["tenant_id", "root_kind", "root_id"],
    )

    op.create_table(
        "knowledge_proposal_decisions",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "proposal_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_proposals.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("approval_scope", sa.String(32), nullable=False),
        sa.Column(
            "decider_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "policy_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_factory_policy.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "authorizing_admin_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "decision IN ('approved', 'rejected')",
            name="ck_kp_decisions_decision",
        ),
        sa.CheckConstraint(
            "approval_scope IN ('human_review', 'tenant_auto_approve_policy')",
            name="ck_kp_decisions_approval_scope",
        ),
        sa.CheckConstraint("length(payload_hash) = 64", name="ck_kp_decisions_hash_len"),
    )
    op.create_index("ix_kp_decisions_tenant_id", "knowledge_proposal_decisions", ["tenant_id"])
    op.create_index(
        "ix_kp_decisions_tenant_proposal",
        "knowledge_proposal_decisions",
        ["tenant_id", "proposal_id"],
    )
    op.create_index(
        "uq_kp_decisions_single_consumed",
        "knowledge_proposal_decisions",
        ["tenant_id", "proposal_id"],
        unique=True,
        postgresql_where=sa.text("consumed_at IS NOT NULL"),
        sqlite_where=sa.text("consumed_at IS NOT NULL"),
    )

    op.create_table(
        "knowledge_versions",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target_kind", sa.String(32), nullable=False),
        sa.Column("target_id", sa.String(128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("audience_scope", sa.String(16), nullable=False),
        sa.Column("scope_ref", sa.String(128), nullable=True),
        sa.Column("payload", _JSON, nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("provenance_roots", _JSON, nullable=False, server_default="[]"),
        sa.Column(
            "proposal_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_proposals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("rolled_back_from_version", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("stale_provenance", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("withheld", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "created_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "target_kind",
            "target_id",
            "version",
            name="uq_kv_tenant_target_version",
        ),
        sa.CheckConstraint(
            "target_kind IN ("
            "'tenant_skill', 'knowledge_hub', 'process_hub', 'sql_catalog_entry', 'org_memory')",
            name="ck_kv_target_kind",
        ),
        sa.CheckConstraint(
            "audience_scope IN ('personal', 'collection', 'space', 'org')",
            name="ck_kv_audience_scope",
        ),
        sa.CheckConstraint("version >= 1", name="ck_kv_version_positive"),
        sa.CheckConstraint("length(payload_hash) = 64", name="ck_kv_payload_hash_len"),
    )
    op.create_index("ix_kv_tenant_id", "knowledge_versions", ["tenant_id"])
    op.create_index(
        "ix_kv_tenant_target",
        "knowledge_versions",
        ["tenant_id", "target_kind", "target_id"],
    )
    op.create_index(
        "uq_kv_single_active",
        "knowledge_versions",
        ["tenant_id", "target_kind", "target_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
        sqlite_where=sa.text("is_active = 1"),
    )

    op.create_table(
        "tenant_skill_versions",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("skill_id", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("audience_scope", sa.String(16), nullable=False),
        sa.Column("scope_ref", sa.String(128), nullable=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("family", sa.String(32), nullable=False),
        sa.Column("triggers", _JSON, nullable=False, server_default="[]"),
        sa.Column("input", _JSON, nullable=False, server_default="[]"),
        sa.Column("output", _JSON, nullable=False, server_default="[]"),
        sa.Column("example", sa.Text(), nullable=False, server_default=""),
        sa.Column("required_tools", _JSON, nullable=False, server_default="[]"),
        sa.Column("evidence", _JSON, nullable=False, server_default="[]"),
        sa.Column("instructions", _JSON, nullable=False, server_default="[]"),
        sa.Column("test_fixtures", _JSON, nullable=False, server_default="[]"),
        sa.Column("provenance_roots", _JSON, nullable=False, server_default="[]"),
        sa.Column(
            "proposal_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_proposals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("tenant_id", "skill_id", "version", name="uq_tsv_tenant_skill_version"),
        sa.CheckConstraint("version >= 1", name="ck_tsv_version_positive"),
        sa.CheckConstraint(
            "audience_scope IN ('personal', 'collection', 'space', 'org')",
            name="ck_tsv_audience_scope",
        ),
    )
    op.create_index("ix_tsv_tenant_id", "tenant_skill_versions", ["tenant_id"])
    op.create_index("ix_tsv_tenant_skill", "tenant_skill_versions", ["tenant_id", "skill_id"])

    op.create_table(
        "tenant_skill_pointers",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("skill_id", sa.String(64), nullable=False),
        sa.Column("env", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("stale_provenance", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("disabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "proposal_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_proposals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("tenant_id", "skill_id", "env", name="uq_tsp_tenant_skill_env"),
        sa.CheckConstraint("env IN ('draft', 'staged', 'active')", name="ck_tsp_env"),
        sa.CheckConstraint("version >= 1", name="ck_tsp_version_positive"),
    )
    op.create_index("ix_tsp_tenant_id", "tenant_skill_pointers", ["tenant_id"])
    op.create_index("ix_tsp_tenant_skill", "tenant_skill_pointers", ["tenant_id", "skill_id"])

    if op.get_context().dialect.name == "postgresql":
        for table in _KF_TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY rls_{table} ON {table} "
                f"USING ({_RLS_PREDICATE}) WITH CHECK ({_RLS_PREDICATE})"
            )


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        for table in reversed(_KF_TABLES):
            op.execute(f"DROP POLICY IF EXISTS rls_{table} ON {table}")
            op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")

    op.drop_index("ix_tsp_tenant_skill", table_name="tenant_skill_pointers")
    op.drop_index("ix_tsp_tenant_id", table_name="tenant_skill_pointers")
    op.drop_table("tenant_skill_pointers")

    op.drop_index("ix_tsv_tenant_skill", table_name="tenant_skill_versions")
    op.drop_index("ix_tsv_tenant_id", table_name="tenant_skill_versions")
    op.drop_table("tenant_skill_versions")

    op.drop_index("uq_kv_single_active", table_name="knowledge_versions")
    op.drop_index("ix_kv_tenant_target", table_name="knowledge_versions")
    op.drop_index("ix_kv_tenant_id", table_name="knowledge_versions")
    op.drop_table("knowledge_versions")

    op.drop_index("uq_kp_decisions_single_consumed", table_name="knowledge_proposal_decisions")
    op.drop_index("ix_kp_decisions_tenant_proposal", table_name="knowledge_proposal_decisions")
    op.drop_index("ix_kp_decisions_tenant_id", table_name="knowledge_proposal_decisions")
    op.drop_table("knowledge_proposal_decisions")

    op.drop_index("ix_kp_provenance_tenant_root", table_name="knowledge_proposal_provenance")
    op.drop_index("ix_kp_provenance_tenant_id", table_name="knowledge_proposal_provenance")
    op.drop_table("knowledge_proposal_provenance")

    op.drop_index("ix_kf_tenant_scope_category", table_name="knowledge_flags")
    op.drop_index("ix_kf_tenant_status_created", table_name="knowledge_flags")
    op.drop_index("ix_kf_tenant_id", table_name="knowledge_flags")
    op.drop_table("knowledge_flags")

    op.drop_index("ix_kp_tenant_dedup", table_name="knowledge_proposals")
    op.drop_index("ix_kp_tenant_target", table_name="knowledge_proposals")
    op.drop_index("ix_kp_tenant_status_created", table_name="knowledge_proposals")
    op.drop_index("ix_kp_tenant_id", table_name="knowledge_proposals")
    op.drop_table("knowledge_proposals")

    op.drop_index("ix_kf_policy_tenant_id", table_name="knowledge_factory_policy")
    op.drop_table("knowledge_factory_policy")

"""SQLAlchemy 2.0 ORM models — the MVP relational schema (spec 0004 §4).

These are the **only** persistence-shape definitions; nobody outside ``db/`` may
import them (ADR-0004 boundary). They mirror, but are distinct from, the pure
domain entities in ``app.domain.entities`` — repositories map row ⇄ entity so a
``Session`` and these ORM rows never leak upward (backend/AGENTS.md).

Tenancy & ownership invariants baked into the schema (spec 0004 §2.1/§2.2):

* **Every tenant-scoped table** carries a non-null ``tenant_id`` FK → ``tenants``,
  indexed, so the repository tenant predicate (INV-1) is always cheap and the
  RLS backstop (a follow-up, §2.1) has a column to key off.
* **Ownership-bearing tables** (``collections``, ``documents``, ``chat_sessions``,
  ``sources``) carry ``owner_id`` FK → ``users`` — the "user sees only their own"
  default.
* ``chunks`` keeps the embedding **in-row** beside ``tenant_id`` + the document
  FK so permission-aware retrieval is one ``WHERE`` clause (spec 0004 §4).
* ``audit_events`` is append-only (the app DB role gets no UPDATE/DELETE on it —
  enforced in the migration, §2.4); the model is write-then-read only.

The active pgvector column width is a schema constant shared with the config
default; startup readiness rejects a runtime override that disagrees.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.orm import Mapped, declared_attr, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.core.config import CANONICAL_EMBEDDING_DIMENSIONS, LEGACY_EMBEDDING_DIMENSIONS
from app.db.base import Base
from app.db.ids import uuid7
from app.db.types import Embedding, StringArray

# JSON-typed metadata: JSONB on Postgres (indexable), generic JSON elsewhere
# (SQLite test runs). JSONB() is untyped upstream; the ignore is local + narrow.
_JSON = JSON().with_variant(JSONB(), "postgresql")  # type: ignore[no-untyped-call]


class TimestampMixin:
    """``created_at`` / ``updated_at`` columns, server-defaulted in UTC."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class TenantScopedMixin:
    """A non-null, indexed ``tenant_id`` FK on every tenant-scoped table.

    The single most important column in the schema: it is the predicate the
    repositories require (INV-1) and the key the RLS backstop will use. Indexed
    because *every* scoped query filters on it.
    """

    @declared_attr
    def tenant_id(cls) -> Mapped[uuid.UUID]:  # noqa: N805
        return mapped_column(
            Uuid(as_uuid=True),
            ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )


def _pk() -> Mapped[uuid.UUID]:
    """A UUID primary key, generated app-side (portable across dialects)."""
    return mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)


class QueryControl(TenantScopedMixin, Base):
    """Administrator pause switch. Revision fences old operations across resume."""

    __tablename__ = "query_controls"
    __table_args__ = (UniqueConstraint("tenant_id", "source", name="uq_query_control"),)
    id: Mapped[uuid.UUID] = _pk()
    source: Mapped[str] = mapped_column(String(48))
    paused: Mapped[bool] = mapped_column(Boolean)
    revision: Mapped[int] = mapped_column(BigInteger)


class QueryLease(TenantScopedMixin, Base):
    """Content-free work reservation. Pending counts against concurrency until proved gone."""

    __tablename__ = "query_leases"
    __table_args__ = (
        UniqueConstraint("tenant_id", "owner_id", "operation", name="uq_query_operation"),
        Index("ix_query_usage", "tenant_id", "started_at"),
        Index("ix_query_pending", "tenant_id", "state", "deadline"),
        CheckConstraint(
            "state IN ('early','waiting','active','stopping','pending','settled')",
            name="ck_query_lease_state",
        ),
    )
    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True))
    operation: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True))
    source: Mapped[str] = mapped_column(String(48))
    generation: Mapped[int] = mapped_column(BigInteger)
    revision: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(12))
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    request_id: Mapped[str] = mapped_column(String(128))
    source_ip: Mapped[str] = mapped_column(String(64))
    statement_digest: Mapped[str] = mapped_column(String(64))
    parameters_digest: Mapped[str] = mapped_column(String(64))


class Tenant(TimestampMixin, Base):
    """A customer boundary — the root every ``tenant_id`` references."""

    __tablename__ = "tenants"
    __table_args__ = (
        # Per-tenant chat tool-use-turn budget override (issue #148): NULL ⇒ use
        # the system default; when set it must sit in the supported band so a
        # misconfiguration can neither disable bounding nor explode answer cost.
        CheckConstraint(
            "max_tool_turns IS NULL OR (max_tool_turns >= 1 AND max_tool_turns <= 50)",
            name="ck_tenants_max_tool_turns_range",
        ),
        CheckConstraint(
            "approval_mode IS NULL OR approval_mode IN "
            "('auto_approve', 'confirm_writes', 'confirm_all')",
            name="ck_tenants_approval_mode",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # Per-tenant override of the agent's tool-use-turn budget; NULL ⇒ the system
    # default (``Settings.chat_max_tool_turns``). Admin-configurable (issue #148).
    max_tool_turns: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Per-tenant application logo (object-store key); NULL ⇒ the default brand mark.
    logo_key: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    # Ordered fallback model ids for turn-level failover (ADR-0016 §4, #413):
    # when the answer's model exhausts its retry budget on transient provider
    # faults, the runtime fails over down this list. NULL/empty ⇒ no fallback
    # (fail exactly as before #413). Admin-configurable; each id is validated
    # like a send-path model id at write time (the DB stores what admin PUT
    # accepted — a JSON list of strings).
    fallback_models: Mapped[list[str] | None] = mapped_column(_JSON, nullable=True)
    # Per-tenant approval posture override (ADR-0044, #501); NULL ⇒ inherit deployment floor.
    approval_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)


class User(TenantScopedMixin, TimestampMixin, Base):
    """A principal (local, OIDC SSO, or SCIM-provisioned) bound to one tenant."""

    __tablename__ = "users"
    __table_args__ = (
        # Email is unique within a tenant, not globally (multi-tenant).
        UniqueConstraint("tenant_id", "email", name="uq_users_tenant_email"),
        Index(
            "uq_users_tenant_scim_external_id",
            "tenant_id",
            "scim_external_id",
            unique=True,
            postgresql_where=text("scim_external_id IS NOT NULL"),
            sqlite_where=text("scim_external_id IS NOT NULL"),
        ),
        CheckConstraint(
            "auth_source IN ('local', 'oidc', 'saml', 'scim')",
            name="ck_users_auth_source",
        ),
        CheckConstraint(
            "password_hash IS NOT NULL OR auth_source <> 'local'",
            name="ck_users_password_or_federated",
        ),
        CheckConstraint(
            "email_attestation_source IS NULL OR "
            "email_attestation_source IN ('admin_manual', 'connector_oauth', 'idp_sso', 'scim')",
            name="ck_users_email_attestation_source",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    # Nullable for SCIM/SSO-provisioned users with no local password (ADR-0043 §7).
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    # RBAC roles (spec 0004 §2.3); a string array — empty = no privileges.
    roles: Mapped[list[str]] = mapped_column(StringArray, nullable=False, default=list)
    # Identity attestation for connector-ACL mapping (ADR-0019 §2, ADR-0043 §5):
    # set by an admin's audited attest action, OAuth callback, SSO, or SCIM 2.0.
    # NULL = unattested — the ACL mapper never emits a principal for this user.
    email_attested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    email_attested_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    email_attestation_source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # Enterprise federation & lifecycle fields (ADR-0043 §1/§5/§6/§7).
    auth_source: Mapped[str] = mapped_column(
        String(20), nullable=False, default="local", server_default="local"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    deprovisioned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    token_version: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=1, server_default="1"
    )
    is_break_glass: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    scim_external_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Per-user profile avatar (object-store key); NULL ⇒ the initials fallback in the
    # shell. Keyed ``{tenant_id}/{user_id}/{sha}/{filename}`` — the tenant prefix is
    # the isolation seam, the user_id segment scopes it to the owning user. The user
    # manages their OWN avatar (not admin-gated); the shell renders it via a presigned
    # GET URL delivered on ``GET /auth/me``.
    avatar_key: Mapped[str | None] = mapped_column(String(1000), nullable=True)


class ScimToken(TenantScopedMixin, Base):
    """Per-tenant SCIM 2.0 bearer token (ADR-0043 §6/§7).

    Only the SHA-256 ``token_hash`` (globally unique) and non-secret display
    ``token_prefix`` are stored. Strictly separated from user JWTs (INV-4).
    Tenant-scoped and guarded by the 0059_rls_sentinel RLS policy (INV-1).
    """

    __tablename__ = "scim_tokens"
    __table_args__ = (UniqueConstraint("token_hash", name="uq_scim_tokens_token_hash"),)

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    token_prefix: Mapped[str] = mapped_column(String(24), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class RefreshToken(TenantScopedMixin, Base):
    """A rotating, revocable refresh token (spec 0004 §2.3, ADR-0045 §3.2).

    No ``TimestampMixin``/``updated_at``: a token row is created, optionally
    revoked, then expires — it is never re-described. Only the **hash** of the
    opaque token is stored (``token_hash``, unique) so a DB read yields no usable
    token. ``revoked_at`` set ⇒ the token can no longer be used (logout or
    rotation); ``expires_at`` is the hard lifetime cap.
    """

    __tablename__ = "refresh_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_refresh_tokens_token_hash"),
        CheckConstraint("client_kind IN ('web', 'desktop')", name="ck_refresh_tokens_client_kind"),
        Index("ix_refresh_tokens_user_id", "user_id"),
        Index("ix_refresh_tokens_token_family_id", "tenant_id", "token_family_id"),
        Index("ix_refresh_tokens_user_device", "tenant_id", "user_id", "device_id"),
    )

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    client_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="web", server_default="web"
    )
    device_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    token_family_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class NativeAuthCode(TenantScopedMixin, Base):
    """Single-use OAuth2 PKCE (S256) authorization code for native desktop login (ADR-0045 §3.2)."""

    __tablename__ = "native_auth_codes"
    __table_args__ = (
        UniqueConstraint("code_hash", name="uq_native_auth_codes_code_hash"),
        CheckConstraint(
            "code_challenge_method = 'S256'",
            name="ck_native_auth_codes_challenge_method",
        ),
        Index("ix_native_auth_codes_user_id", "tenant_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    code_challenge: Mapped[str] = mapped_column(String(128), nullable=False)
    code_challenge_method: Mapped[str] = mapped_column(
        String(8), nullable=False, default="S256", server_default="S256"
    )
    redirect_uri: Mapped[str] = mapped_column(String(512), nullable=False)
    device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Collection(TenantScopedMixin, TimestampMixin, Base):
    """A folder grouping a user's documents. Ownership-bearing."""

    __tablename__ = "collections"

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    documents: Mapped[list[Document]] = relationship(
        back_populates="collection", cascade="all, delete-orphan"
    )


class Source(TenantScopedMixin, TimestampMixin, Base):
    """A connected external source ingested by a connector (ADR-0009 §4).

    Tenant- and owner-scoped, deny-by-default: only the adding user (within
    their tenant) can retrieve what a source ingests (INV-1/INV-2). ``type`` is
    the connector name (e.g. ``web``); ``config`` is the connector's opaque,
    portable JSON (e.g. ``{"url": ..., "mode": ...}``). ``status`` tracks the
    sync lifecycle (``pending|syncing|ready|error``); ``indexed_count`` is how
    many documents the last sync produced, ``last_error`` the failure detail.
    Ingested ``documents`` link back via ``source_id``; removing a source removes
    its docs and — when it then holds nothing else — the auto-created backing
    collection (ADR-0009 §5). That cleanup is driven by
    :meth:`~app.services.sources_service.SourcesService.delete`, **not** the
    ``documents.source_id`` FK ``ON DELETE CASCADE``: an ORM parent delete nulls
    the nullable child FK before the DB cascade fires (the #139 orphan bug), so
    the service deletes the documents explicitly. The FK cascade stays as a
    DB-level backstop for non-ORM deletes.
    """

    __tablename__ = "sources"

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    config: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    indexed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Managed-connector OAuth surface (ADR-0019 §1; NULL/0 for `web` sources).
    # ``auth_secret_ref`` → the CC-C ``secrets`` row holding the refresh token
    # (SET NULL on secret delete: the source then reports reauthorize-required
    # rather than dangling); never token material. ``connect_generation`` is the
    # monotonic flow counter the OAuth callback compares (stale flow ⇒ reject).
    # ``connected_account`` is provider-account metadata ({"email": ...}).
    # ``sync_cursor`` is the incremental-sync resume point (ADR-0019 §3).
    auth_secret_ref: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("secrets.id", ondelete="SET NULL"),
        nullable=True,
    )
    connect_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    connected_account: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    sync_cursor: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ACL-mirror health surface (ADR-0019 §2, F-CB-2): when the source's mirrored
    # ACLs were last refreshed by a sync, and how many documents mapped to no
    # Lumen principal (ingested but invisible — attestation lights them up).
    # NULL for non-ACL connectors and before the first sync.
    acl_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unmapped_acl_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # ADR-0019 §3 full-resync-required state. Set when a replay page comes back
    # ``integrity=incomplete`` — which stale-stamps EVERY mirrored document of
    # the source, a condition only a full re-examination can clear. Durable (it
    # must survive a crash) and sticky (it outlives any number of incremental
    # retries: a page-level retry re-examines a subset, never the corpus).
    # Cleared only by a completed full sync. NULL = false.
    acl_resync_required: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # The per-source sync lease (#476, ADR-0009 amendment): at most one sync
    # run owns a source at a time. ``sync_lease_id`` is the holder's run token,
    # ``sync_lease_expires_at`` when an unrenewed lease lapses (a crashed
    # worker blocks the source only until then). Every committing step of a
    # run is fenced on still holding it. Both NULL = free.
    sync_lease_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    sync_lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    documents: Mapped[list[Document]] = relationship(back_populates="source")


class Document(TenantScopedMixin, TimestampMixin, Base):
    """An uploaded file; ingested into ``chunks`` async (#21). Ownership-bearing."""

    __tablename__ = "documents"
    __table_args__ = (
        Index("ix_documents_collection_id", "collection_id"),
        Index("ix_documents_source_id", "source_id"),
        # Identity-based reconcile (ADR-0019 §3): a provider document maps to at
        # most ONE row per source. Partial — direct uploads (external_id NULL)
        # are unconstrained.
        Index(
            "uq_documents_source_external_id",
            "source_id",
            "external_id",
            unique=True,
            postgresql_where=text("external_id IS NOT NULL"),
            sqlite_where=text("external_id IS NOT NULL"),
        ),
        CheckConstraint("size_bytes >= 0", name="ck_documents_size_nonneg"),
        CheckConstraint("kind in ('document', 'audio', 'video')", name="ck_documents_kind"),
        CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0", name="ck_documents_duration_nonneg"
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    collection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("collections.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The source this doc was ingested from; null for direct uploads (ADR-0009
    # §4). ON DELETE CASCADE is a DB-level backstop only: the app path deletes a
    # source's docs explicitly in the sources service (an ORM parent delete nulls
    # this nullable FK before the cascade fires — the #139 orphan bug), §5.
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("sources.id", ondelete="CASCADE"),
        nullable=True,
    )
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(255), nullable=False)
    # Public discovery metadata from the connector, never connector config or
    # credentials. Uploads may leave these NULL and fall back to filename.
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_modified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    discovery_metadata: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # Tenant-prefixed object key; direct uploads use random quarantine keys,
    # while connector/legacy small objects may be content-addressed.
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    ingestion_metadata: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    # Durable fencing token for one active ingestion claimant. Every heartbeat,
    # checkpoint, and terminal write compares this value so a stale/redelivered
    # worker cannot overwrite a newer run after lease takeover.
    ingestion_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # Durable, content-safe ingestion diagnostics (#346).  The attempt count is
    # incremented when a worker claims the row; the structured failure contains
    # only a normalized code, safe operator copy, attempt, and correlation id.
    ingestion_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    ingestion_failure: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    # --- Mirrored source ACL (ADR-0019 §2/§3, spec 0004 §2.2 exclusive split) ---
    # ``acl_enforced=false`` (uploads, web): today's owner-or-grant predicate.
    # ``acl_enforced=true`` (managed connectors): retrieval requires a FRESH
    # mirrored-principal intersection and NOTHING else — owner/grants never
    # apply.
    #
    # **No default, at any layer** (ADR-0019 §2: the mode is never defaulted at
    # write time). There is deliberately no ORM ``default`` and no
    # ``server_default``: migration 0040 backfilled the pre-existing upload/web
    # rows and then DROPPED the server default in the same migration, so an
    # insert that omits the mode is a NOT NULL violation rather than a silently
    # owner/grant-governed document. The one write seam
    # (``DocumentRepository.create``) takes it as a mandatory argument.
    acl_enforced: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # The mirrored principal-set (JSON array of `user:<uuid>` / `tenant`); NULL
    # for non-connector documents. An empty array admits no one (fail closed).
    acl_principals: Mapped[list[str] | None] = mapped_column(_JSON, nullable=True)
    # When the ACL was last examined/attested by a sync. NULL ⇒ stale ⇒ deny;
    # the cascade stale-stamp (§3) sets it NULL for an immediate deny.
    acl_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The container scope chain (drive id + ancestor folder ids) the cascade
    # stale-stamp matches on (§3). JSON array of opaque scope ids; NULL for
    # non-connector documents.
    acl_scope_ids: Mapped[list[str] | None] = mapped_column(_JSON, nullable=True)
    # The provider's stable document id — identity-based reconcile (§3); NULL
    # for direct uploads and full-replace connectors.
    external_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="document")
    duration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    transcript_language: Mapped[str | None] = mapped_column(String(64), nullable=True)
    transcription_model: Mapped[str | None] = mapped_column(String(255), nullable=True)

    collection: Mapped[Collection] = relationship(back_populates="documents")
    source: Mapped[Source | None] = relationship(back_populates="documents")
    chunks: Mapped[list[Chunk]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )


class DocumentUpload(TenantScopedMixin, TimestampMixin, Base):
    """A server-private S3 multipart control-plane session (spec 0008)."""

    __tablename__ = "document_uploads"
    __table_args__ = (
        UniqueConstraint("document_id", name="uq_document_uploads_document_id"),
        Index("ix_document_uploads_tenant_owner", "tenant_id", "owner_id"),
        Index("ix_document_uploads_expires_at", "expires_at"),
        CheckConstraint("size_bytes > 0", name="ck_document_uploads_size_positive"),
        CheckConstraint("part_size_bytes >= 5242880", name="ck_document_uploads_part_size"),
        CheckConstraint(
            "part_count >= 1 AND part_count <= 10000", name="ck_document_uploads_part_count"
        ),
        CheckConstraint(
            "state in ('initiated', 'completing', 'completed', 'aborted', 'expired', 'failed')",
            name="ck_document_uploads_state",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    # Reserved before a Document row exists; therefore intentionally not an FK.
    document_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    collection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("collections.id", ondelete="CASCADE"), nullable=False
    )
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    # Never exposed on the wire or in audit metadata.
    provider_upload_id: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="initiated")
    part_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    part_count: Mapped[int] = mapped_column(Integer, nullable=False)
    last_modified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Chunk(TenantScopedMixin, TimestampMixin, Base):
    """A retrievable passage of a document, embedding stored in-row (spec 0004 §4).

    The ``embedding`` column sits beside ``tenant_id`` + ``document_id`` so a
    permission-aware retrieval query is one ``WHERE`` clause. Width =
    the canonical schema contract (2048). Nullable so a row can exist before the
    embedding is computed (two-phase ingestion, #21).
    """

    __tablename__ = "chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "ord", name="uq_chunks_document_ord"),
        # Composite targets below let the database prove that any optional
        # transcript segment belongs to this exact source document. The
        # ordinary single-column FK remains responsible for SET NULL when a
        # transcript is regenerated.
        UniqueConstraint("id", "transcript_segment_id", name="uq_chunks_id_transcript_segment"),
        ForeignKeyConstraint(
            ("transcript_segment_id", "document_id"),
            ("transcript_segments.id", "transcript_segments.document_id"),
            name="fk_chunks_transcript_segment_document",
        ),
        CheckConstraint("char_start >= 0", name="ck_chunks_char_start_nonneg"),
        CheckConstraint("char_end >= char_start", name="ck_chunks_char_span"),
        CheckConstraint(
            "(time_start_ms IS NULL AND time_end_ms IS NULL) OR "
            "(time_start_ms IS NOT NULL AND time_end_ms IS NOT NULL "
            "AND time_start_ms >= 0 AND time_end_ms > time_start_ms)",
            name="ck_chunks_time_span",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ord: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(
        Embedding(CANONICAL_EMBEDDING_DIMENSIONS), nullable=True
    )
    # Migration 0044 keeps every pre-existing 1,024-float vector intact beside
    # the native 2,048 target. It is read only by DB migration/recovery tooling;
    # retrieval never mixes vector spaces.
    legacy_embedding: Mapped[list[float] | None] = mapped_column(
        "embedding_legacy_1024",
        Embedding(LEGACY_EMBEDDING_DIMENSIONS),
        nullable=True,
    )
    # Coordinate-space identity for ``embedding``. NULL only for legacy/not-yet
    # re-embedded rows; retrieval and index publication require the current
    # settings fingerprint before a chunk is eligible.
    embedding_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    char_start: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source_locations: Mapped[list[dict[str, object]] | None] = mapped_column(_JSON, nullable=True)
    time_start_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    time_end_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    transcript_segment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("transcript_segments.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    speaker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    speaker_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    document: Mapped[Document] = relationship(back_populates="chunks")


class TranscriptSpeaker(TenantScopedMixin, Base):
    """A file-local diarizer speaker plus contextual name evidence."""

    __tablename__ = "transcript_speakers"
    __table_args__ = (
        UniqueConstraint("document_id", "speaker_id", name="uq_transcript_speaker"),
        CheckConstraint(
            "name_status in ('unknown', 'inferred')", name="ck_transcript_speaker_name_status"
        ),
        CheckConstraint(
            "name_confidence IS NULL OR (name_confidence >= 0 AND name_confidence <= 1)",
            name="ck_transcript_speaker_confidence",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    speaker_id: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    name_status: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    name_confidence: Mapped[float | None] = mapped_column(nullable=True)
    name_method: Mapped[str | None] = mapped_column(String(40), nullable=True)
    evidence_segment_ids: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)


class TranscriptSegment(TenantScopedMixin, Base):
    """One ordered, diarized transcript turn with player-relative timing."""

    __tablename__ = "transcript_segments"
    __table_args__ = (
        UniqueConstraint("document_id", "ordinal", name="uq_transcript_segment_ordinal"),
        UniqueConstraint("id", "document_id", name="uq_transcript_segments_id_document"),
        CheckConstraint("ordinal >= 0", name="ck_transcript_segment_ordinal"),
        CheckConstraint(
            "start_ms >= 0 AND end_ms > start_ms", name="ck_transcript_segment_time_span"
        ),
        CheckConstraint(
            "char_start >= 0 AND char_end > char_start", name="ck_transcript_segment_char_span"
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_transcript_segment_confidence",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    speaker_id: Mapped[str] = mapped_column(String(64), nullable=False)
    start_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    end_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    char_start: Mapped[int] = mapped_column(Integer, nullable=False)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float | None] = mapped_column(nullable=True)


class TranscriptionCheckpoint(TenantScopedMixin, TimestampMixin, Base):
    """Normalized paid STT chunk result, durable before embedding/retry."""

    __tablename__ = "transcription_checkpoints"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", "model", name="uq_transcription_checkpoint"),
        CheckConstraint("chunk_index >= 0", name="ck_transcription_checkpoint_index"),
        CheckConstraint(
            "start_ms >= 0 AND end_ms > start_ms", name="ck_transcription_checkpoint_time_span"
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    start_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    end_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    language: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Provider-neutral normalized word dicts: text/start_ms/end_ms/speaker_id.
    words: Mapped[list[dict[str, object]]] = mapped_column(_JSON, nullable=False, default=list)


class LegacyEmbeddingArchive(TenantScopedMixin, Base):
    """Detached rollback vectors for connector content revisions during #346.

    No document FK by design: full-source reconciliation may delete/recreate a
    document, but rollback evidence must remain byte-for-byte until the 1,024
    space is explicitly retired by a later migration.
    """

    __tablename__ = "embedding_legacy_archive_0044"
    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "content_revision",
            "replacement_attempt",
            "replacement_fingerprint",
            "ord",
            name="uq_embedding_legacy_archive_revision_ord",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    document_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    original_chunk_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    content_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    replacement_attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    replacement_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    ord: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    char_start: Mapped[int] = mapped_column(Integer, nullable=False)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(
        Embedding(LEGACY_EMBEDDING_DIMENSIONS), nullable=False
    )
    archived_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ChatSession(TenantScopedMixin, TimestampMixin, Base):
    """A conversation thread. Ownership-bearing."""

    __tablename__ = "chat_sessions"
    __table_args__ = (Index("ix_chat_sessions_assistant_id", "assistant_id"),)

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    handle_next: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # Optional assistant pin (ADR-0011 §1): a session started from an assistant
    # records both which assistant and the exact pinned version it ran, so the
    # transcript is reproducible after the assistant is edited/rolled back. Both
    # NULL for ad-hoc chat (the default, unchanged path). SET NULL on delete so a
    # deleted assistant/version does not cascade-delete the conversation.
    assistant_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assistants.id", ondelete="SET NULL"),
        nullable=True,
    )
    assistant_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assistant_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Non-FK bound marker (#581): SET NULL above erases the pin when an assistant
    # is deleted, which would silently turn a governed session into unrestricted
    # ad-hoc chat. This flag is set once at creation (assistant-started sessions
    # only) and never cleared, so the send path can fail closed when the pinned
    # config can no longer be loaded.
    assistant_bound: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    fork_origin_session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "chat_sessions.id", name="fk_chat_sessions_fork_origin_session", ondelete="SET NULL"
        ),
        nullable=True,
        index=True,
    )
    fork_origin_message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "messages.id",
            name="fk_chat_sessions_fork_origin_message",
            ondelete="SET NULL",
            use_alter=True,
        ),
        nullable=True,
        index=True,
    )
    # Durable even when the origin is deleted. None means this is an ordinary chat.
    fork_source_document_ids: Mapped[list[str] | None] = mapped_column(_JSON, nullable=True)

    messages: Mapped[list[Message]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        foreign_keys="Message.session_id",
    )


class SourceHandle(TenantScopedMixin, Base):
    """Durable conversation evidence identities; no corpus source text."""

    __tablename__ = "source_handles"
    __table_args__ = (
        UniqueConstraint("tenant_id", "session_id", "handle", name="uq_source_handles_identity"),
    )
    id: Mapped[uuid.UUID] = _pk()
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False
    )
    handle: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False)


class UserPreference(TenantScopedMixin, TimestampMixin, Base):
    """A user's account preferences — one row per user (spec 0005, epic #144).

    Created lazily on the first ``PATCH /preferences``: a fresh user has no row,
    and ``GET /preferences`` returns the implicit server-default state without
    writing (read-before-write). ``default_model`` is an override stored as a
    plain string id from the ``/models`` registry — validated at write time and
    fail-closed at chat time (a model later removed from the registry falls back
    to the server default). Tenant-scoped (INV-1); the unique ``(tenant_id,
    user_id)`` makes the row a per-user singleton (the upsert target).
    """

    __tablename__ = "user_preferences"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_user_preferences_tenant_user"),
        CheckConstraint(
            "home_layout IN ('ask_resume', 'start_task', 'team_workspace')",
            name="ck_user_preferences_home_layout",
        ),
        CheckConstraint(
            "approval_mode IS NULL OR approval_mode IN "
            "('auto_approve', 'confirm_writes', 'confirm_all')",
            name="ck_user_preferences_approval_mode",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    default_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # A per-user free-text instruction prepended to the chat system prompt (the
    # user's persona/preamble). NULL ⇒ no custom instructions. Capped in the wire
    # model (422 over-limit); composed BEFORE the grounding contract at chat time so
    # it can shape tone/scope but never remove grounding/citation rules (INV-3).
    custom_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    home_layout: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Per-user narrowing approval posture override (ADR-0044, #501); NULL ⇒ inherit tenant floor.
    approval_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)


class SavedSearch(TenantScopedMixin, TimestampMixin, Base):
    """A saved ``/search`` query + its filters (spec 0005, epic #144).

    Ownership-bearing: ``owner_id`` scopes it to the saving user (deny-by-default,
    spec 0004 §2.2). ``query`` + the nullable ``collection_id`` / ``source`` /
    ``type`` are exactly the ``/search`` parameters, so applying a saved search
    re-runs the same query. Tenant-scoped (INV-1) + RLS-backstopped (the 0010
    migration).
    """

    __tablename__ = "saved_searches"
    __table_args__ = (Index("ix_saved_searches_tenant_owner", "tenant_id", "owner_id"),)

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    query: Mapped[str] = mapped_column(String(1000), nullable=False)
    collection_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    source: Mapped[str | None] = mapped_column(String(20), nullable=True)
    type: Mapped[str | None] = mapped_column(String(100), nullable=True)


class RecentSearch(TenantScopedMixin, Base):
    """A recent ``/search`` query, per user (spec 0005, epic #144).

    No ``TimestampMixin``: a recent search is created then *touched* (its
    ``last_used_at`` bumped when the same normalized query is run again) — there is
    no separate created/updated pair. De-duplicated by ``(tenant_id, user_id,
    normalized_query)`` so re-running a query updates one row rather than piling up;
    the repository caps the count per user (oldest evicted). Tenant-scoped (INV-1)
    + RLS-backstopped (the 0011 migration). ``query`` keeps the latest display form;
    ``normalized_query`` (trimmed/lower-cased) is the dedupe key.
    """

    __tablename__ = "recent_searches"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "user_id", "normalized_query", name="uq_recent_searches_tenant_user_norm"
        ),
        Index("ix_recent_searches_tenant_user_used", "tenant_id", "user_id", "last_used_at"),
    )

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    query: Mapped[str] = mapped_column(String(1000), nullable=False)
    normalized_query: Mapped[str] = mapped_column(String(1000), nullable=False)
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Message(TenantScopedMixin, TimestampMixin, Base):
    """One turn in a chat session (oldest → newest by ``created_at``)."""

    __tablename__ = "messages"
    # Paged history reads filter on session_id and order by (created_at, id), in
    # either direction (#864, migration 0057). The leading session_id column
    # also covers plain session lookups and the chat_sessions cascade, which is
    # why it replaces the old single-column ix_messages_session_id.
    __table_args__ = (Index("ix_messages_session_created_id", "session_id", "created_at", "id"),)

    id: Mapped[uuid.UUID] = _pk()
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # The model that produced an assistant message; null for user/system turns.
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The clarifying question an assistant turn ended with (spec 0006 #429):
    # the REST AskUserQuestion payload verbatim, so the UI can re-render the
    # options after reload. NULL for every other turn.
    question: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    # How an assistant turn ended (#574): "cancelled" for a partial answer
    # persisted at user Stop; NULL for ordinary/legacy turns.
    finish_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Persist only the server-selected kind; never store model-authored disclosure.
    limit_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Immutable answer-level provenance, independent of chunk/citation cascades.
    # NULL means unknown (legacy); [] means explicitly no source documents.
    # No document FK: deletion must retain the id so recall fails closed.
    source_document_ids: Mapped[list[str] | None] = mapped_column(_JSON, nullable=True)

    session: Mapped[ChatSession] = relationship(
        back_populates="messages", foreign_keys=[session_id]
    )
    citations: Mapped[list[Citation]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )


class Citation(TenantScopedMixin, TimestampMixin, Base):
    """A passage-level reference from an assistant message (INV-3).

    Resolves to a ``chunk`` the caller was permitted to retrieve; the span is
    message-relative (contracts/openapi.yaml Citation char_start/char_end).
    """

    __tablename__ = "citations"
    __table_args__ = (
        ForeignKeyConstraint(
            ("chunk_id", "transcript_segment_id"),
            ("chunks.id", "chunks.transcript_segment_id"),
            name="fk_citations_chunk_transcript_segment",
        ),
        CheckConstraint("char_start >= 0", name="ck_citations_char_start_nonneg"),
        CheckConstraint("char_end >= char_start", name="ck_citations_char_span"),
        CheckConstraint(
            "(time_start_ms IS NULL AND time_end_ms IS NULL) OR "
            "(time_start_ms IS NOT NULL AND time_end_ms IS NOT NULL "
            "AND time_start_ms >= 0 AND time_end_ms > time_start_ms)",
            name="ck_citations_time_span",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    message_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("messages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chunk_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chunks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    char_start: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    score: Mapped[float | None] = mapped_column(nullable=True)
    time_start_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    time_end_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    transcript_segment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("transcript_segments.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    speaker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    speaker_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    handle: Mapped[str | None] = mapped_column(String(32), nullable=True)

    message: Mapped[Message] = relationship(back_populates="citations")


class WebCitation(TenantScopedMixin, Base):
    __tablename__ = "web_citations"
    id: Mapped[uuid.UUID] = _pk()
    message_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("messages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    handle: Mapped[str] = mapped_column(String(32), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    snippet: Mapped[str] = mapped_column(Text, nullable=False)


class AuditEvent(TenantScopedMixin, Base):
    """One append-only product-audit record (spec 0004 §2.4).

    No ``TimestampMixin`` / ``updated_at``: an audit event is immutable. ``ts``
    is the event time (server-defaulted). The application DB role is granted no
    UPDATE/DELETE on this table (the migration revokes them) so the log is
    tamper-evident by construction; the per-event hash-chain is a follow-up
    (§2.4 ``revisit-at-implementation``).
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_tenant_ts", "tenant_id", "ts"),
        Index("ix_audit_events_actor_id", "actor_id"),
        # Composite indexes for the filtered, time-ordered GET /audit reads (#82):
        # each leads with tenant_id (INV-1) and ends with ts so one index serves
        # both the equality filter and the `ORDER BY ts DESC` the read uses.
        Index("ix_audit_events_tenant_action_ts", "tenant_id", "action", "ts"),
        Index("ix_audit_events_tenant_actor_ts", "tenant_id", "actor_id", "ts"),
        Index("ix_audit_events_tenant_resource_ts", "tenant_id", "resource_id", "ts"),
        # `source_origin` and `source_ip` must agree (#546): an event claiming a
        # client records that client's address, and an event that claims no client
        # records none. Declared here as well as in migration 0041 so the rule holds
        # in the SQLite test database too — a writer that gets the pair wrong should
        # fail in the suite, not first in production.
        CheckConstraint(
            "(source_origin = 'client' AND source_ip IS NOT NULL) "
            "OR (source_origin <> 'client' AND source_ip IS NULL)",
            name="ck_audit_events_origin_ip_agree",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Nullable: a `system`/`anonymous` actor has no user id (spec 0004 §2.4).
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(100), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Where the action came from — ``client`` / ``system`` / ``unknown`` (#546). The
    #: typed companion to ``source_ip``, and required on every event: the envelope
    #: always demanded a source, but a background task has no address, so callers
    #: passed a sentinel that ``INET`` rejected — aborting the transaction the audit
    #: write shares with the action it records.
    source_origin: Mapped[str] = mapped_column(String(16), nullable=False)
    #: The peer address, non-null IFF ``source_origin == 'client'`` (a CHECK constraint
    #: enforces the pair, so the invariant does not rely on the writer alone).
    source_ip: Mapped[str | None] = mapped_column(
        String(45).with_variant(INET(), "postgresql"), nullable=True
    )
    event_metadata: Mapped[dict[str, object]] = mapped_column(
        "metadata", _JSON, nullable=False, default=dict
    )


class Artifact(TenantScopedMixin, Base):
    """A file an agent/run produced — tenant/owner-scoped, immutable (issue #208).

    Distinct from the user-uploaded ``documents`` table: this is where the
    file-writing tool and the code sandbox persist their output (CC-12). Mirrors
    the ``documents`` tenant/owner + storage-key pattern, but is **immutable** —
    no ``updated_at`` (a new version is a new row), and no ``status`` (the bytes
    exist the moment the row does). ``produced_by`` (chat_session|run|tool) is the
    write origin; the three nullable link ids let the artifact point back at the
    producing session/run/tool invocation.

    Only ``session_id`` is a real FK (``chat_sessions`` exists and is tenant-scoped
    + CASCADE like the other links). ``run_id`` and ``tool_invocation_id`` are
    plain nullable UUID columns rather than FKs because their referent tables (the
    run/agent framework, CC-A) do not exist yet — mirroring how ``grants`` keeps
    ``resource_id``/``principal_id`` FK-less because the referent varies; the
    service validates linkage. They become FKs when those tables land.

    Tenant-scoped (INV-1) with the same ``0007``-style RLS backstop applied in the
    ``0013`` migration. ``retention_expires_at`` (nullable ⇒ keep) is the janitor
    purge boundary; ``ix_artifacts_retention`` serves the sweep.
    """

    __tablename__ = "artifacts"
    __table_args__ = (
        Index("ix_artifacts_tenant_owner", "tenant_id", "owner_id"),
        Index("ix_artifacts_session_id", "session_id"),
        Index("ix_artifacts_code_run", "tenant_id", "code_run_id"),
        # The retention janitor's sweep predicate: rows whose retention has
        # elapsed. Partial index (retention_expires_at IS NOT NULL) on Postgres so
        # the common "keep forever" rows (NULL) do not bloat it; a plain index
        # elsewhere (SQLite test runs ignore the WHERE clause harmlessly).
        Index(
            "ix_artifacts_retention",
            "retention_expires_at",
            postgresql_where=text("retention_expires_at IS NOT NULL"),
        ),
        CheckConstraint("size_bytes >= 0", name="ck_artifacts_size_nonneg"),
        CheckConstraint(
            "produced_by in ('chat_session', 'run', 'tool')",
            name="ck_artifacts_produced_by",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    produced_by: Mapped[str] = mapped_column(String(20), nullable=False)
    # Optional back-links to the producing context. Only session_id is an FK (its
    # table exists); run_id / tool_invocation_id are plain UUIDs until CC-A lands.
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="CASCADE"),
        nullable=True,
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    tool_invocation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    code_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("code_runs.id", ondelete="SET NULL", name="fk_artifacts_code_run"),
        nullable=True,
    )
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The object-store key (tenant-prefixed, content-addressed; app.storage.keys),
    # under the ``artifacts/`` prefix.
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    retention_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Grant(TenantScopedMixin, Base):
    """An explicit access grant — the sharing seam behind INV-2 (spec 0004 §2.2).

    No ``TimestampMixin``/``updated_at``: a grant is created then revoked
    (deleted), never re-described — so only ``created_at`` is kept. Each row says
    a ``principal`` (MVP: a ``user``, by ``principal_id``) may access a
    ``resource`` (a ``collection`` or ``document``, by ``resource_id``) within
    this tenant, at ``role`` (MVP: ``viewer``). ``resource_id``/``principal_id``
    are plain UUID columns rather than FKs because the referent's *table* varies
    with the type (a document vs a collection; a user vs — later — a group): the
    grant service validates existence + ownership before inserting.

    The ``UNIQUE(tenant_id, resource_type, resource_id, principal_type,
    principal_id)`` makes re-granting idempotent; the two composite indexes serve
    the retrieval filter (by principal) and the grant service (by resource). The
    ``CheckConstraint``s pin the enum domains at the DB so a bad type can never be
    stored. Tenant-scoped like every table (INV-1); the ``0008`` migration also
    puts it under the RLS backstop.
    """

    __tablename__ = "grants"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "resource_type",
            "resource_id",
            "principal_type",
            "principal_id",
            name="uq_grants_resource_principal",
        ),
        Index("ix_grants_tenant_principal", "tenant_id", "principal_id"),
        Index("ix_grants_tenant_resource", "tenant_id", "resource_type", "resource_id"),
        CheckConstraint(
            "resource_type in ('collection', 'document')",
            name="ck_grants_resource_type",
        ),
        CheckConstraint(
            "principal_type in ('user', 'group', 'role')",
            name="ck_grants_principal_type",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    resource_type: Mapped[str] = mapped_column(String(20), nullable=False)
    resource_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    principal_type: Mapped[str] = mapped_column(String(20), nullable=False)
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TaskList(TenantScopedMixin, Base):
    __tablename__ = "task_lists"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_task_list_scope"),
        CheckConstraint("kind IN ('team','personal')", name="ck_list_kind"),
        Index("ix_task_lists_page", "tenant_id", "created_at", "id"),
    )

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(8))
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TaskListMember(TenantScopedMixin, Base):
    """The owner also has a row, so assignment always references the roster."""

    __tablename__ = "task_list_members"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "list_id"], ["task_lists.tenant_id", "task_lists.id"], ondelete="CASCADE"
        ),
        UniqueConstraint("tenant_id", "list_id", "user_id", name="uq_task_roster_scope"),
        Index("ix_task_member_lists", "tenant_id", "user_id", "list_id"),
    )

    id: Mapped[uuid.UUID] = _pk()
    list_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))


class WorkTask(TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "work_tasks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "list_id", "assignee_id"],
            [
                "task_list_members.tenant_id",
                "task_list_members.list_id",
                "task_list_members.user_id",
            ],
            ondelete="NO ACTION",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "list_id"], ["task_lists.tenant_id", "task_lists.id"], ondelete="CASCADE"
        ),
        Index("ix_work_tasks_page", "tenant_id", "list_id", "created_at", "id"),
        Index("ix_work_tasks_mine", "tenant_id", "list_id", "assignee_id", "created_at", "id"),
    )

    id: Mapped[uuid.UUID] = _pk()
    list_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    assignee_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    title: Mapped[str] = mapped_column(String(240))
    notes: Mapped[str] = mapped_column(String(4000))
    due_date: Mapped[date | None] = mapped_column(Date)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=1)


class Group(TenantScopedMixin, TimestampMixin, Base):
    """A tenant-scoped set of users an admin manages (ADR-0022 §1).

    A group confers **nothing on its own**: it only makes a ``grants`` row whose
    ``principal_type='group'`` apply to its members. That keeps groups out of the
    RBAC story entirely — :class:`~app.domain.entities.Role` still decides what a
    user may *do*; a group only widens what they may *see*.

    ``kind='system'`` marks the per-tenant "All members" group that expresses
    tenant-wide visibility. It cannot be renamed, deleted, or explicitly
    populated, and it has **no** :class:`GroupMember` rows: membership is derived
    (ADR-0022 §3), because materializing it would need a back-fill plus a
    user-creation hook, and a missed hook silently denies access. A partial
    unique index (migration ``0041``) allows at most one per tenant.

    ``UNIQUE(tenant_id, lower(name))`` makes a name a per-tenant singleton
    case-insensitively — "Tax Team" and "tax team" are one group, which is what
    an admin typing into a box expects. Tenant-scoped like every table (INV-1);
    ``0041`` also puts it under the RLS backstop.
    """

    __tablename__ = "groups"
    __table_args__ = (
        # Case-insensitive per-tenant uniqueness, and at most one system group
        # per tenant — both expressed exactly as migration 0041 creates them so
        # the registry and the migration cannot drift.
        Index(
            "uq_groups_tenant_name_lower",
            "tenant_id",
            text("lower(name)"),
            unique=True,
        ),
        Index(
            "uq_groups_tenant_system",
            "tenant_id",
            unique=True,
            postgresql_where=text("kind = 'system'"),
            sqlite_where=text("kind = 'system'"),
        ),
        Index(
            "uq_groups_tenant_external_id",
            "tenant_id",
            "external_id",
            unique=True,
            postgresql_where=text("kind = 'external' AND external_id IS NOT NULL"),
            sqlite_where=text("kind = 'external' AND external_id IS NOT NULL"),
        ),
        Index(
            "uq_groups_tenant_external_email_lower",
            "tenant_id",
            text("lower(external_email)"),
            unique=True,
            postgresql_where=text("kind = 'external' AND external_email IS NOT NULL"),
            sqlite_where=text("kind = 'external' AND external_email IS NOT NULL"),
        ),
        CheckConstraint("kind in ('user', 'system', 'external')", name="ck_groups_kind"),
    )

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="user")
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    # SCIM 2.0 / IdP external group sync columns (ADR-0043 §6/§7):
    external_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    external_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    external_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sync_stale: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )


class GroupMember(TenantScopedMixin, Base):
    """One user's membership of one group (ADR-0022 §1).

    No ``TimestampMixin``/``updated_at``: a membership is added then removed,
    never re-described. ``tenant_id`` is denormalized so the table is
    tenant-scoped like every other and carries the identical RLS policy (INV-1)
    without a join.

    Both FKs cascade on delete — removing a group drops its membership, removing
    a user drops them from every group — so a deleted principal can never leave
    a dangling row that widens someone's allow-set. ``UNIQUE(group_id, user_id)``
    makes adding a member idempotent.

    The ``(tenant_id, user_id)`` index serves the hot path: the retrieval
    allow-set reads "which groups is this requester in?" once per request.
    Membership is deliberately **not** cached on the principal or in the token —
    that is what makes revocation take effect on the next request (ADR-0022 §7).
    """

    __tablename__ = "group_members"
    __table_args__ = (
        UniqueConstraint("group_id", "user_id", name="uq_group_members_group_user"),
        Index("ix_group_members_tenant_user", "tenant_id", "user_id"),
        Index("ix_group_members_group", "group_id"),
    )

    id: Mapped[uuid.UUID] = _pk()
    group_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("groups.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DatabaseCatalogSource(TenantScopedMixin, TimestampMixin, Base):
    """Tenant-managed metadata restricted to an operator-approved PostgreSQL policy."""

    __tablename__ = "database_catalog_sources"
    __table_args__ = (
        UniqueConstraint("tenant_id", "policy_alias", name="uq_database_catalog_policy"),
        CheckConstraint(
            "state IN ('ready', 'validated', 'drifted', 'disabled')",
            name="ck_database_catalog_state",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(100))
    policy_alias: Mapped[str] = mapped_column(String(48))
    policy_generation: Mapped[int] = mapped_column(BigInteger)
    secret_ref: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("secrets.id", ondelete="SET NULL")
    )
    revision: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(10))
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credential_stamp: Mapped[str | None] = mapped_column(String(64))
    next_probe_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    catalog: Mapped[dict[str, object]] = mapped_column(_JSON)


class DatabaseCatalogProbeGate(Base):
    """Shared tenant probe cooldown across API replicas."""

    __tablename__ = "database_catalog_probe_gates"
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    next_probe_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Secret(TenantScopedMixin, TimestampMixin, Base):
    """An encrypted per-tenant credential — the secrets vault row (issue #209).

    The credential seam for MCP registration (E3) and a hosted web-search key
    (SPIKE-4). Tenant- and owner-scoped, deny-by-default (INV-1/§2.2): only the
    owner (or a tenant admin) may see or use it, and a cross-tenant id is
    invisible. **No column ever holds plaintext** — the credential lives only as
    ``ciphertext`` + ``nonce`` under ``key_version`` (AES-256-GCM envelope
    encryption, ``app.core.crypto``); ``hint`` is a non-reversing masked tail (e.g.
    the last four chars) so the UI can show *which* secret without the value.

    ``ciphertext``/``nonce`` are ``LargeBinary`` → ``bytea`` on Postgres, ``BLOB``
    on the SQLite test engine (portable, like ``db/types``). ``kind`` is a
    ``CheckConstraint``-pinned enum domain so a bad kind can never be stored. The
    ``UNIQUE(tenant_id, owner_id, name)`` makes a secret name a per-owner singleton
    (a stable handle an adapter can look up + the re-store/rotate target).
    Tenant-scoped like every table (INV-1); the ``0013`` migration also puts it
    under the RLS backstop and denies the app role nothing extra — reads/writes go
    through the write-only service, never a router.
    """

    __tablename__ = "secrets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "owner_id", "name", name="uq_secrets_owner_name"),
        Index("ix_secrets_tenant_owner", "tenant_id", "owner_id"),
        CheckConstraint(
            "kind in ('mcp_auth', 'search_api', 'connector_oauth', 'postgres_read', "
            "'idp_oidc', 'idp_saml', 'other')",
            name="ck_secrets_kind",
        ),
        CheckConstraint("key_version >= 1", name="ck_secrets_key_version_positive"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    # The envelope: encrypted bytes (with GCM's auth tag) + the per-encryption
    # nonce + the key version that produced it. Never the plaintext (issue #209).
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_version: Mapped[int] = mapped_column(Integer, nullable=False)
    # A non-reversing masked tail for the UI (e.g. last 4 chars). Not the value.
    hint: Mapped[str] = mapped_column(String(64), nullable=False)
    # Who created it (owner or a tenant admin); SET NULL so removing that user does
    # not cascade-delete the secret.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class McpServer(TenantScopedMixin, TimestampMixin, Base):
    """A registered remote MCP server (ADR-0012 §5, issue #226). Ownership-bearing.

    Tenant- and owner-scoped, deny-by-default (INV-1/§2.2): only the registering
    user (or a tenant admin) sees/manages it, and a cross-tenant id is invisible.
    **No column holds the credential** — the auth token/header lives in the CC-C
    ``secrets`` vault (issue #209), and this row keeps only ``auth_secret_ref`` (the
    secret's id, SET NULL so removing the secret does not orphan the server) plus
    ``secret_hint`` (a masked tail projected from the secret at register/rotate for
    the UI). ``transport`` / ``status`` are ``CheckConstraint``-pinned enum domains
    (remote transports only — ``stdio`` can never be stored; ADR-0012 §1).
    ``endpoint_url`` is the https endpoint (SSRF-checked in the service before a row
    is written, and again on every connect). ``discovered_tools`` is the last
    ``list_tools()`` snapshot as portable JSON. Tenant-scoped like every table
    (INV-1); the ``0020`` migration puts it under the RLS backstop.
    """

    __tablename__ = "mcp_servers"
    __table_args__ = (
        Index("ix_mcp_servers_tenant_owner", "tenant_id", "owner_id"),
        CheckConstraint(
            "transport in ('streamable_http', 'sse')",
            name="ck_mcp_servers_transport",
        ),
        CheckConstraint(
            "status in ('pending', 'ready', 'error')",
            name="ck_mcp_servers_status",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    transport: Mapped[str] = mapped_column(String(20), nullable=False)
    endpoint_url: Mapped[str] = mapped_column(Text, nullable=False)
    # The CC-C secret's id (a SecretRef.id), never the credential itself; SET NULL
    # so deleting the vault secret does not cascade-delete the server row.
    auth_secret_ref: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("secrets.id", ondelete="SET NULL"),
        nullable=True,
    )
    # A masked tail of the stored credential for the UI (e.g. ``****abcd``); never
    # the value. NULL when no auth is stored (an anonymous server).
    secret_hint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    last_health_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The last list_tools() snapshot (names + schemas + read-only annotations).
    discovered_tools: Mapped[list[dict[str, object]]] = mapped_column(
        _JSON, nullable=False, default=list
    )


class LlmProvider(TenantScopedMixin, TimestampMixin, Base):
    """A registered per-tenant LLM provider (foundation PR). Ownership-bearing.

    The persistence half of per-tenant LLM provider registration: a tenant admin
    registers an OpenAI-compatible provider (name + base URL + API key), the backend
    discovers its models via ``GET {base_url}/models`` and stores a snapshot + health
    status. Tenant- and owner-scoped, deny-by-default (INV-1/§2.2): only the
    registering admin (or another tenant admin) sees/manages it, and a cross-tenant
    id is invisible. Mirrors :class:`McpServer` throughout (per-tenant registration +
    a CC-C secret ref + auto-discovery + health status).

    **No column holds the API key** — it lives in the CC-C ``secrets`` vault (#209),
    and this row keeps only ``api_key_secret_ref`` (the secret's id, SET NULL so
    removing the secret does not orphan the provider) plus ``secret_hint`` (a masked
    tail projected from the secret at register/rotate for the UI). ``provider_type`` /
    ``status`` are ``CheckConstraint``-pinned enum domains (``openai_compatible`` only
    for now; the enum is small but extensible). ``base_url`` is the OpenAI-compatible
    API root (SSRF-checked in the service before a row is written, and again on every
    discovery — the same ``resolve_safe_ip`` guard MCP uses). ``discovered_models`` is
    the last ``GET /models`` snapshot as portable JSON (a list of
    ``{"id": str, "label": str | null}``). Tenant-scoped like every table (INV-1);
    the ``0023`` migration puts it under the RLS backstop.

    This is the model-catalog foundation only: routing chat/embeddings through a
    registered provider (and surfacing it in the chat model picker) is a follow-up PR.
    """

    __tablename__ = "llm_providers"
    __table_args__ = (
        Index("ix_llm_providers_tenant_owner", "tenant_id", "owner_id"),
        Index("ix_llm_providers_tenant_enabled", "tenant_id", "enabled"),
        CheckConstraint(
            "provider_type in ('openai_compatible')",
            name="ck_llm_providers_provider_type",
        ),
        CheckConstraint(
            "status in ('pending', 'reachable', 'ready', 'error')",
            name="ck_llm_providers_status",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    # The admin who registered it (INV-2). CASCADE — a deprovisioned admin's
    # providers go with them (live config, not a completed record).
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    provider_type: Mapped[str] = mapped_column(String(30), nullable=False)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    # → a CC-C secret (#209); NEVER the API key itself. SET NULL so deleting the
    # vault secret does not cascade-delete the provider row.
    api_key_secret_ref: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("secrets.id", ondelete="SET NULL"),
        nullable=True,
    )
    # A masked tail of the stored API key for the UI (e.g. ``****abcd``); never the
    # value. NULL when no key is stored (an anonymous provider).
    secret_hint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    last_discovery_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The last GET /models snapshot: a list of {"id": str, "label": str | null}.
    discovered_models: Mapped[list[dict[str, object]]] = mapped_column(
        _JSON, nullable=False, default=list
    )
    # Evidence-based validation (spec 0029, migration 0050): the independent
    # checks from the last validation run, the stable safe failure code, the
    # staleness timestamp, and the grandfather flag for pre-existing ready rows.
    validation_checks: Mapped[list[dict[str, object]]] = mapped_column(
        _JSON, nullable=False, default=list
    )
    last_error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    validation_grandfathered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    validation_result: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)


class TenantToolPolicy(TenantScopedMixin, TimestampMixin, Base):
    """A per-tenant admin override of one tool's governance (issue #223).

    The persistence half of admin tool governance: one row is an admin's decision
    for one registered tool within one tenant — is it ``enabled`` for the tenant,
    and does an invocation still ``require_approval``. **Absence of a row means the
    tool's built-in default applies** (deny-by-default): a ``requires_approval``
    tool (e.g. ``run_python``) stays denied until an admin writes a row that
    enables it AND pre-approves it (``enabled=true`` + ``requires_approval=false``).
    That is the switch the policy-driven approval gate consults at invoke time.

    ``tool_name`` is the registry's single source of truth (validated against the
    registry in the service before a write — no free-text tool can be stored). The
    unique ``(tenant_id, tool_name)`` constraint makes the override a per-tenant
    upsert; ``updated_by`` records the admin who last set it (audit corroboration).
    Tenant-scoped like every table (INV-1); the ``0021`` migration puts it under
    the same fail-closed RLS backstop as every other tenant-scoped table.
    """

    __tablename__ = "tenant_tool_policy"
    __table_args__ = (
        UniqueConstraint("tenant_id", "tool_name", name="uq_tenant_tool_policy_tenant_tool"),
    )

    id: Mapped[uuid.UUID] = _pk()
    # The registered tool name (validated against the registry in the service).
    tool_name: Mapped[str] = mapped_column(String(200), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    requires_approval: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # The admin who last set this override (INV-6 corroboration); SET NULL so a
    # deprovisioned admin does not cascade-delete the tenant's live policy.
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class TenantSandboxPolicy(TenantScopedMixin, TimestampMixin, Base):
    """A per-tenant admin policy for the code-execution sandbox (issue #233).

    The persistence half of admin sandbox governance: one row is an admin's policy for
    the code-execution sandbox (#230/#231) within one tenant — whether code execution
    is ``enabled`` for the tenant, the package allow/deny lists, the outbound egress
    posture (``egress_allowed`` + ``egress_allowlist``), and the runtime / memory /
    quota caps. **Absence of a row means code execution stays DISABLED for the tenant**
    (deny-by-default / fail-closed, matching #230's deploy-wide kill-switch default
    OFF).

    The stored caps are CEILINGS the enforcement path clamps to the deploy-wide
    ``SANDBOX_*`` config — a per-tenant policy can only NARROW, never widen (a runtime
    above the config cap is clamped; the metadata IP is never egress-allowlistable).
    The unique ``(tenant_id)`` constraint makes the policy a per-tenant singleton;
    ``updated_by`` records the admin who last set it (audit corroboration). Tenant-
    scoped like every table (INV-1); the ``0022`` migration puts it under the same
    fail-closed RLS backstop as every other tenant-scoped table.
    """

    __tablename__ = "tenant_sandbox_policy"
    __table_args__ = (
        UniqueConstraint("tenant_id", name="uq_tenant_sandbox_policy_tenant"),
        CheckConstraint("max_runtime_s > 0", name="ck_tenant_sandbox_policy_runtime_pos"),
        CheckConstraint("max_memory_mb > 0", name="ck_tenant_sandbox_policy_memory_pos"),
        CheckConstraint("daily_runtime_cap_s > 0", name="ck_tenant_sandbox_policy_daily_pos"),
        CheckConstraint("max_concurrency > 0", name="ck_tenant_sandbox_policy_concurrency_pos"),
    )

    id: Mapped[uuid.UUID] = _pk()
    # Deny-by-default: a stored row does NOT imply enabled — an admin must turn it on.
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Package governance: an allowlist (empty ⇒ curated base image only) + a denylist
    # (takes precedence over the allowlist). JSON string arrays.
    allowed_packages: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    denied_packages: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    # Egress governance: deny-by-default network posture + the host:port allowlist (the
    # metadata IP is stripped in the service — never reachable, G4).
    egress_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    egress_allowlist: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    # Runtime / memory / quota caps — CEILINGS clamped to the deploy-wide SANDBOX_*
    # config in the enforcement path (a per-tenant value only ever narrows).
    max_runtime_s: Mapped[int] = mapped_column(Integer, nullable=False)
    max_memory_mb: Mapped[int] = mapped_column(Integer, nullable=False)
    daily_runtime_cap_s: Mapped[int] = mapped_column(Integer, nullable=False)
    max_concurrency: Mapped[int] = mapped_column(Integer, nullable=False)
    # The admin who last set this policy (INV-6 corroboration); SET NULL so a
    # deprovisioned admin does not cascade-delete the tenant's live policy.
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class TenantAutonomyPolicy(TenantScopedMixin, TimestampMixin, Base):
    """A per-tenant admin autonomy cap (issue #218).

    The persistence half of admin autonomy governance (ADR-0011 §3): one row is an
    admin's ceiling on how far ANY assistant in the tenant may effectively act —
    ``max_autonomy`` is the maximum :class:`~app.domain.entities.AutonomyLevel` an
    assistant's EFFECTIVE autonomy is ``min``'d to. **Absence of a row means no
    ceiling** — an assistant runs at its own configured level (the permissive
    default, mirroring how ``tenant_tool_policy`` / ``tenant_sandbox_policy`` fall
    back to their built-in defaults). Enforcement is two-sided: publishing/upgrading
    an assistant above the cap is rejected/clamped, and the run-time tool gate uses
    the clamped level to decide whether a T1 side-effecting tool may execute.

    ``max_autonomy`` is one of the four enum string values (validated in the service
    and constrained at the DB via a CHECK). The unique ``(tenant_id)`` constraint
    makes the cap a per-tenant singleton; ``updated_by`` records the admin who last
    set it (audit corroboration). Tenant-scoped like every table (INV-1); the
    ``0023`` migration puts it under the same fail-closed RLS backstop as every other
    tenant-scoped table.
    """

    __tablename__ = "tenant_autonomy_policy"
    __table_args__ = (
        UniqueConstraint("tenant_id", name="uq_tenant_autonomy_policy_tenant"),
        CheckConstraint(
            "max_autonomy in ('suggest', 'draft', 'act_with_approval', 'act_auto')",
            name="ck_tenant_autonomy_policy_max_autonomy",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    # The autonomy ceiling — one of the AutonomyLevel enum values (validated in the
    # service; CHECK-constrained above). An assistant's effective autonomy is min'd
    # to this. Absence of a row means no ceiling (the permissive default).
    max_autonomy: Mapped[str] = mapped_column(String(20), nullable=False)
    # The admin who last set this cap (INV-6 corroboration); SET NULL so a
    # deprovisioned admin does not cascade-delete the tenant's live cap.
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class ToolInvocation(TenantScopedMixin, Base):
    """One governed tool-call record (CC-7 / issue #207 §4) — the tool trace/audit row.

    No ``TimestampMixin``/``updated_at``: an invocation record is written once and
    never re-described — so only ``created_at`` is kept (like ``audit_events`` and
    ``grants``). One row **per invocation**, whatever the outcome: a success, an
    off-allow-list/unapproved **denial**, or a tool **failure** are all recorded
    (``ok`` + ``error``), so the trace has no silent gap. This feeds the WS trace
    now and AgentOps analytics later (E14) — it is not itself the append-only audit
    log (that stays ``audit_events``), so it is an ordinary tenant-scoped table
    (the app role may write it; it is not UPDATE/DELETE-revoked).

    ``args_hash`` is a stable, non-reversible hash of the call args (never the raw
    args — the same discipline as the audit query hash, spec 0004 §2.4). ``run_id``
    is reserved for a future multi-step agent-run grouping (nullable, MVP unused).
    Tenant-leading indexes serve the two reads: by session (the trace for a chat)
    and by (tenant, tool) (per-tool analytics). RLS: put under the same fail-closed
    ``app.tenant_id`` backstop as every tenant-scoped table (the migration).
    """

    __tablename__ = "tool_invocations"
    __table_args__ = (
        Index("ix_tool_invocations_tenant_session", "tenant_id", "session_id"),
        Index("ix_tool_invocations_tenant_tool", "tenant_id", "tool_name"),
        # The message-hydration read path (#377 history reload) filters on
        # (tenant_id, message_id IN …) — Postgres does not index the FK
        # automatically, so without this every history fetch scans the tenant's
        # trace rows (#397).
        Index("ix_tool_invocations_tenant_message", "tenant_id", "message_id"),
        CheckConstraint("duration_ms >= 0", name="ck_tool_invocations_duration_nonneg"),
    )

    id: Mapped[uuid.UUID] = _pk()
    # The chat session the call ran in (nullable: an ad-hoc/non-session invocation
    # path may not carry one). SET NULL so deleting a session keeps the trace rows.
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The assistant message the call contributed to (nullable, same rationale).
    # DEFERRABLE INITIALLY DEFERRED: the chat runtime records a tool_invocations
    # row *during* the tool loop keyed to the pre-minted assistant message id,
    # but that message row is only INSERTed by `_persist` at the end of the SAME
    # transaction. The reference is a legitimate intra-transaction forward ref, so
    # the FK is validated at COMMIT (message present) rather than at flush (would
    # spuriously fail with an IntegrityError and abort every tool-using answer).
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("messages.id", ondelete="SET NULL", deferrable=True, initially="DEFERRED"),
        nullable=True,
    )
    # Reserved for a future multi-step agent-run grouping (E14); no FK yet.
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    args_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # The ``ERROR_*`` code when ``ok`` is False (governance denial or failure);
    # null on success.
    error: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # A short, user-safe result summary for the thread trace (#377 — "what it
    # returned"): produced by OUR tool handlers (e.g. "3 passages", "13 documents"),
    # never a raw payload or vendor string, and bounded at the write chokepoint
    # (the repository truncates). Null when the handler produced none (denials).
    result_summary: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Per-message arrival order (#397). ``created_at``'s server default is the
    # TRANSACTION timestamp on Postgres, so every call in one answer turn ties —
    # the ordinal (assigned by the runner's per-turn counter) is what actually
    # guarantees the contract's oldest-first ordering.
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LlmUsage(TenantScopedMixin, Base):
    """Per-answer LLM token/cache accounting (#409, ADR-0016 §2.6) — write-once.

    One row per produced answer (chat AND headless runs — both ride the shared
    runtime), summing token usage across every completion turn of the answer's
    loop: prompt/completion/total plus the provider cache accounting
    (``cached_prompt_tokens`` read from cache, ``cache_write_tokens`` written to
    it). This is the substrate the cache-hit KPI, AgentOps analytics (#300),
    credit budgets, and the ADR-0018 sub-agent budgets read — the *record*, not
    the dashboard (those are #300's).

    ``cost_usd`` sums provider-billed USD, NULL when no call was priced;
    ``unpriced_calls`` counts unknown charges, including incomplete dispatches.

    Like ``tool_invocations`` it is a trace/analytics table, not the append-only
    audit log: written once (no ``updated_at``), ordinary tenant-scoped access,
    nullable SET-NULL links so deleting a session/message keeps the accounting.
    ``model`` records the PUBLIC id of the route that incurred the spend (#426)
    — the ``GET /models`` id, ``provider:<uuid>:<raw-id>`` for a per-tenant
    provider, exactly what ``messages.model`` and ``done`` carry; never the
    resolved raw id, key or base URL. ``String(255)`` to MATCH
    ``messages.model`` (a narrower width could fail the usage insert, and the
    whole answer, for an id the message row accepts). The partial-unique
    ``(tenant_id, message_id)`` index makes "one row per answer" structural (a
    second record for a message is an IntegrityError, not silent
    double-counting); it is partial so historical message-less rows (SET NULL on
    delete) and future headless/sub-agent rows (keyed by ``run_id``) stay
    unconstrained. ``run_id`` is reserved for that grouping (nullable; no FK yet,
    mirroring ``tool_invocations.run_id``). RLS: the ``0032`` migration puts it
    under the same fail-closed ``app.tenant_id`` backstop as every tenant-scoped
    table.

    ``id`` is a time-ordered UUIDv7 (#439), not a random uuid4: the reads
    order by ``created_at, id`` and ``created_at`` ties (second-resolution on
    SQLite; transaction-start ``now()`` on Postgres), so the id tie-break must
    follow insertion order or "the most recent usage record" is a coin flip.
    Rows written before #439 keep their uuid4 ids — only their ties stay
    arbitrary.
    """

    __tablename__ = "llm_usage"
    __table_args__ = (
        Index("ix_llm_usage_tenant_session", "tenant_id", "session_id"),
        # Time-window reads ("usage this month") are the #300 analytics access
        # path; tenant-leading (INV-1).
        Index("ix_llm_usage_tenant_created", "tenant_id", "created_at"),
        # "One row per answer" made structural (#419 review): a second record
        # for the same assistant message is an IntegrityError, not silent
        # double-counting. Partial (message_id IS NOT NULL) so historical rows
        # whose message was deleted (SET NULL) — and future message-less rows
        # (headless/sub-agent, keyed by run_id) — stay unconstrained.
        Index(
            "uq_llm_usage_tenant_message",
            "tenant_id",
            "message_id",
            unique=True,
            postgresql_where=text("message_id IS NOT NULL"),
            sqlite_where=text("message_id IS NOT NULL"),
        ),
        CheckConstraint(
            "prompt_tokens >= 0 AND completion_tokens >= 0 AND total_tokens >= 0 "
            "AND cached_prompt_tokens >= 0 AND cache_write_tokens >= 0",
            name="ck_llm_usage_tokens_nonneg",
        ),
        CheckConstraint("cost_usd >= 0", name="ck_llm_usage_cost_nonneg"),
        CheckConstraint("unpriced_calls >= 0", name="ck_llm_usage_unpriced_nonneg"),
    )

    # Time-ordered (#439): the ``ORDER BY created_at, id`` tie-break of the
    # "last"/"oldest first" reads. Same column type — no migration.
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid7)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The answer this scope belongs to (#413 / #440 NEW-1): the pre-minted
    # assistant message id, set on EVERY route scope of an answer — including
    # message-less failed/superseded scopes and error-path salvage rows (which
    # may have no message row, hence no FK). Groups (answer, route-scope)
    # durably so the ledger can reconstruct multi-route answers.
    answer_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # The assistant message the answer persisted as. An ORDINARY immediate FK
    # (#419 review): unlike ``tool_invocations`` (written DURING the loop,
    # before the message insert), the usage row is recorded strictly AFTER
    # ``_persist`` flushes the message row in the same transaction — there is
    # no forward reference, so no deferral is needed.
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("messages.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Reserved for headless-run / sub-agent grouping (ADR-0018); no FK yet —
    # deliberately mirroring the ``tool_invocations.run_id`` precedent (0013).
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # 255 to match ``messages.model`` (#419 review): the value is the same
    # public model id (#426), so a width mismatch could fail the usage insert —
    # and with it the whole answer — for a model id the message row accepts.
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cached_prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(48, 30), nullable=True)
    unpriced_calls: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # The LAST answer-loop turn's prompt size (suggestions excluded) — window
    # occupancy for the context meter (#434 NEW-1); prompt_tokens stays the
    # billing sum. NULL on legacy rows / providers reporting no usage.
    context_prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Assistant(TenantScopedMixin, TimestampMixin, Base):
    """A saved, named, governed chat configuration — the mutable head (ADR-0011 §1, #211).

    Tenant- and owner-scoped (INV-1/INV-2): a caller sees only their own (or
    granted) assistants. An assistant is **not** a new engine — it is a saved
    version of the three inputs the chat runtime already consumes (``instructions``
    → system prompt, ``tool_allowlist`` → the CC-A allowed-tool set,
    ``knowledge_scope`` → the retrieval filter) plus a ``model`` default, an
    accountable ``owner_id`` + a ``backup_owner_id`` (required before publish, §4),
    an ``autonomy_level``, and a lifecycle ``status``.

    ``owner_id``/``backup_owner_id`` use ``ON DELETE SET NULL`` (not CASCADE) so
    deprovisioning a user leaves the row for admin reassignment rather than
    silently deleting a governed config (ADR-0011 §4 — orphan handling). The two
    enum domains are ``CheckConstraint``-pinned so a bad value can never be stored.
    Tenant-scoped like every table (INV-1); the ``0016`` migration puts it under
    the RLS backstop.
    """

    __tablename__ = "assistants"
    __table_args__ = (
        Index("ix_assistants_tenant_owner", "tenant_id", "owner_id"),
        CheckConstraint(
            "autonomy_level in ('suggest', 'draft', 'act_with_approval', 'act_auto')",
            name="ck_assistants_autonomy_level",
        ),
        CheckConstraint(
            "status in ('draft', 'published', 'disabled')",
            name="ck_assistants_status",
        ),
        # Library-governance certification domain (E6-6, #217) — CHECK-pinned so a
        # bad value can never be stored, the same posture as the other enum columns.
        CheckConstraint(
            "certification_state in ('none', 'certified', 'deprecated')",
            name="ck_assistants_certification_state",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
        index=True,
    )
    backup_owner_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    # NULL ⇒ the smart server default resolved fail-closed at run time.
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The narrowing retrieval filter {collection_ids, source_ids, modes}.
    knowledge_scope: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False, default=dict)
    # The CC-A allowed-tool set (string[]). [] ⇒ the ad-hoc default set.
    tool_allowlist: Mapped[list[object]] = mapped_column(_JSON, nullable=False, default=list)
    autonomy_level: Mapped[str] = mapped_column(String(20), nullable=False, default="suggest")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft")

    # --- Library governance (E6-6/E6-8, #217) — an orthogonal admin axis --------
    # Certification verdict (none|certified|deprecated); admin-only mutation.
    certification_state: Mapped[str] = mapped_column(
        String(20), nullable=False, default="none", server_default="none"
    )
    # Whether an admin has featured/pinned the assistant in the library.
    featured: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # A free-text library grouping label (nullable ⇒ uncategorised).
    category: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Set (in lockstep with status=disabled) when an admin disables the assistant so
    # the "only a published assistant may start" gate blocks it; NULL ⇒ not disabled.
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    versions: Mapped[list[AssistantVersion]] = relationship(
        back_populates="assistant", cascade="all, delete-orphan"
    )


class AssistantVersion(TenantScopedMixin, Base):
    """An immutable published snapshot — the ``assistant_versions`` row (ADR-0011 §1, #211).

    No ``TimestampMixin``/``updated_at``: a published version is **write-once**
    (append-only) — the app DB role is granted no UPDATE/DELETE on it (the ``0016``
    migration revokes them), the same posture as ``audit_events``. A session/run
    pins the exact ``id`` it ran, so editing or rolling back an assistant never
    rewrites what a past transcript ran on. ``config`` is the full frozen assistant
    definition; ``version`` is monotonic per assistant (``UNIQUE`` within it). A
    rollback appends a **new** version copying a prior ``config`` — never mutates
    history. Tenant-scoped (INV-1); the ``0016`` migration also puts it under the
    RLS backstop.
    """

    __tablename__ = "assistant_versions"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "assistant_id",
            "version",
            name="uq_assistant_versions_assistant_version",
        ),
        Index("ix_assistant_versions_tenant_assistant", "tenant_id", "assistant_id"),
        CheckConstraint("version >= 1", name="ck_assistant_versions_version_positive"),
    )

    id: Mapped[uuid.UUID] = _pk()
    assistant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assistants.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # Who published (or rolled back to create) this version. SET NULL so removing
    # that user does not cascade-delete the immutable snapshot.
    author_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    config: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False, default=dict)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    diff_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    assistant: Mapped[Assistant] = relationship(back_populates="versions")


class Run(TenantScopedMixin, Base):
    """One execution of an assistant — scheduled or manual — the ``runs`` row (ADR-0015 §2, #235).

    The headless-run record: an assistant run that executes with **no WebSocket
    client present**, persisting a full transcript. Tenant- and owner-scoped
    (INV-1/INV-2): ``owner_id`` is the run's principal, so ``retrieval/`` admits
    exactly what that user could retrieve interactively — a headless run can never
    read what its runner can't. It pins the exact ``assistant_version_id`` executed
    (reproducible after edits) and links its cited answer through the shared
    ``messages`` chain (``message_id``), so INV-3 holds identically to interactive
    chat. ``schedule_id`` is null for a manual/run-now run. ``status`` walks the
    :class:`~app.domain.entities.RunStatus` state machine; the two enum domains are
    ``CheckConstraint``-pinned so a bad value can never be stored. Tenant-scoped
    like every table (INV-1); the ``0017`` migration puts it under the RLS backstop.

    No ``TimestampMixin``/``updated_at``: a run's lifecycle is expressed by
    ``started_at``/``finished_at`` + ``status``, not a generic updated stamp.
    """

    __tablename__ = "runs"
    __table_args__ = (
        Index("ix_runs_tenant_owner", "tenant_id", "owner_id"),
        Index("ix_runs_tenant_assistant", "tenant_id", "assistant_id"),
        Index("ix_runs_tenant_schedule", "tenant_id", "schedule_id"),
        Index("ix_runs_tenant_status", "tenant_id", "status"),
        CheckConstraint("trigger in ('schedule', 'manual')", name="ck_runs_trigger"),
        CheckConstraint(
            "status in ('queued', 'running', 'succeeded', 'failed', 'escalated')",
            name="ck_runs_status",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    # The run's principal — retrieval runs *as* this user (INV-2). SET NULL on
    # user delete so a completed run's record survives deprovisioning (like the
    # assistant owner), never cascade-deleted.
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
        index=True,
    )
    assistant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assistants.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The pinned version executed — a run is reproducible after the assistant is
    # edited (E1 versioning). SET NULL so pruning history does not delete the run.
    assistant_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assistant_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Null ⇒ a manual/run-now run. The FK → ``schedules`` lands with the scheduler
    # (#236, the ``0018`` migration): SET NULL so deleting a schedule leaves its
    # already-recorded runs (a run's history outlives the schedule that fired it).
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("schedules.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The internal chat session the headless runtime persists its message/citations
    # against (ADR-0015 §2 — "citations reuse the existing chain"). SET NULL so the
    # run record outlives a pruned session.
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    # The resolved input_params snapshotted for this fire.
    inputs: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False, default=dict)
    # The schedule's delivery configuration snapshotted at dispatch (#583) so
    # post-dispatch schedule edits/deletions never mutate this run's delivery plan.
    delivery_snapshot: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    # The assistant message the transcript produced (the shared messages chain).
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("messages.id", ondelete="SET NULL"),
        nullable=True,
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Typed failure/escalation reason {code, message} — never a raw vendor string.
    error: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    steps: Mapped[list[RunStep]] = relationship(back_populates="run", cascade="all, delete-orphan")


class RunStep(TenantScopedMixin, Base):
    """One ordered step of a run's persisted transcript — a ``run_steps`` row (ADR-0015 §2, #235).

    The durable analogue of the WS envelope stream: the :class:`RunTranscriptSink`
    appends one row per published chat envelope so an **unwatched** run's stream is
    fully reconstructable. ``seq`` is monotonic per run — the same ordering
    guarantee as the WS ``seq``; ``(run_id, seq)`` is UNIQUE so a step can never be
    duplicated or reordered. ``payload`` carries the envelope ``data`` typed per
    ``kind``. Tenant-scoped (INV-1); the ``0017`` migration puts it under RLS.

    No ``TimestampMixin``/``updated_at``: a transcript step is written once and
    never re-described (append-only, like an audit event).
    """

    __tablename__ = "run_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_run_steps_run_seq"),
        Index("ix_run_steps_tenant_run", "tenant_id", "run_id"),
        CheckConstraint("seq >= 0", name="ck_run_steps_seq_nonneg"),
        CheckConstraint(
            "kind in ('delta', 'tool_call', 'tool_result', 'citation', 'error')",
            name="ck_run_steps_kind",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    run: Mapped[Run] = relationship(back_populates="steps")


class Schedule(TenantScopedMixin, TimestampMixin, Base):
    """A user-defined recurring run of a saved assistant — a ``schedules`` row (ADR-0015 §2, #236).

    The dynamic scheduler's source of truth (Postgres authoritative; the derived
    RedBeat entry lives in Redis, ADR-0015 §1). Tenant- and owner-scoped
    (INV-1/INV-2): ``owner_id`` is the run's **principal** — a fired run retrieves
    only what the owner could retrieve interactively. ``assistant_id`` (CASCADE — a
    schedule is meaningless without its assistant) is the saved assistant to run;
    ``cadence`` is the normalized canonical 5-field cron string (a structured cadence
    is normalized to cron + the original preserved in ``cadence_structured`` for the
    UI); ``timezone`` (IANA) drives the DST-correct ``next_run_at``. ``enabled`` =
    firing; pausing sets it false (the derived RedBeat entry is removed).
    ``overlap_policy`` gates a fire while a prior run is still active (ADR-0015 §5).
    ``input_params``/``delivery`` are jsonb. ``last_run_at``/``last_status`` summarize
    the last fire for the list view. Tenant-scoped (INV-1); the ``0018`` migration
    puts it under the RLS backstop and adds the ``runs.schedule_id`` FK.
    """

    __tablename__ = "schedules"
    __table_args__ = (
        Index("ix_schedules_tenant_owner", "tenant_id", "owner_id"),
        Index("ix_schedules_tenant_assistant", "tenant_id", "assistant_id"),
        # The Beat reconcile sweep reads enabled schedules across the fleet; a
        # tenant-leading (enabled) index serves it and the owner list-view filter.
        Index("ix_schedules_tenant_enabled", "tenant_id", "enabled"),
        CheckConstraint(
            "overlap_policy in ('skip', 'queue', 'allow')",
            name="ck_schedules_overlap_policy",
        ),
        CheckConstraint(
            "last_status is null or "
            "last_status in ('queued', 'running', 'succeeded', 'failed', 'escalated')",
            name="ck_schedules_last_status",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    # The run's principal — retrieval runs *as* this user (INV-2). SET NULL on user
    # delete so a schedule survives deprovisioning for admin reassignment (like the
    # assistant owner), never cascade-deleted.
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
        index=True,
    )
    assistant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assistants.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The normalized canonical 5-field cron string (the stored recurrence form). A
    # structured cadence is normalized to this + preserved in ``cadence_structured``.
    cadence_cron: Mapped[str] = mapped_column(String(100), nullable=False)
    # The original structured cadence blob when the schedule was created that way
    # (null for a raw-cron schedule) — lets the UI round-trip the human form.
    cadence_structured: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    input_params: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False, default=dict)
    delivery: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False, default=dict)
    overlap_policy: Mapped[str] = mapped_column(String(20), nullable=False, default="skip")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Computed tz/DST-correct; null while paused (no upcoming fire).
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(20), nullable=True)


class RunDelivery(TenantScopedMixin, Base):
    """One in-app delivery of a completed run's output — a ``run_deliveries`` row (#238).

    The persistence of the run inbox (ADR-0015 §6): when a run reaches a terminal, a
    delivery lands here so the owner sees its ``summary`` + a link to the full cited
    transcript without opening the app. Tenant- and owner-scoped (INV-1/§2.2):
    ``recipient_id`` is the owner the run ran *as*, so a delivery in another tenant /
    addressed to another user is a 404 (existence non-disclosure, enforced one layer
    up in the service off the tenant-scoped repository's ``None``). ``run_id``
    (CASCADE — a delivery is meaningless without its run) links back to
    ``GET /runs/{id}``; the nullable ``schedule_id`` (SET NULL) records the schedule
    that fired it (null for a manual run). ``kind`` distinguishes an immediate inbox
    delivery from a digest-batched one; ``status`` walks the
    :class:`~app.domain.entities.RunDeliveryStatus` machine; both enum domains are
    ``CheckConstraint``-pinned so a bad value can never be stored. ``read_at`` stamps
    when the owner opened it. Tenant-scoped like every table (INV-1); the ``0023``
    migration puts it under the RLS backstop.

    No ``TimestampMixin``/``updated_at``: a delivery's lifecycle is ``created_at`` +
    ``read_at`` + ``status``, not a generic updated stamp.
    """

    __tablename__ = "run_deliveries"
    __table_args__ = (
        # Idempotency key (#583): at most one logical delivery per (tenant, run, kind)
        # so Celery retries or concurrent completion tasks can never create duplicates.
        UniqueConstraint(
            "tenant_id",
            "run_id",
            "kind",
            name="uq_run_deliveries_tenant_run_kind",
        ),
        # The owner inbox reads (newest first) + the pending-digest sweep; each
        # tenant-leading so the equality filter uses one index (INV-1).
        Index("ix_run_deliveries_tenant_recipient", "tenant_id", "recipient_id"),
        Index("ix_run_deliveries_tenant_status", "tenant_id", "status"),
        Index("ix_run_deliveries_run_id", "run_id"),
        CheckConstraint("kind in ('inbox', 'digest')", name="ck_run_deliveries_kind"),
        CheckConstraint(
            "status in ('pending', 'delivered', 'read', 'failed')",
            name="ck_run_deliveries_status",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    # The owner the run ran as — the delivery recipient (INV-2/§2.2). SET NULL on
    # user delete so a delivery record survives deprovisioning, never cascade-deleted.
    recipient_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
        index=True,
    )
    # CASCADE: a delivery is meaningless without its run.
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The schedule that fired the run (null for a manual run). SET NULL so the
    # delivery outlives the schedule that produced it (like ``runs.schedule_id``).
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("schedules.id", ondelete="SET NULL"),
        nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="inbox")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="delivered")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SandboxSession(TenantScopedMixin, Base):
    """Durable identity for one reusable chat-scoped sandbox (ADR-0020, #457)."""

    __tablename__ = "sandbox_sessions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "chat_session_id", name="uq_sandbox_sessions_tenant_chat"),
        Index("ix_sandbox_sessions_tenant_owner", "tenant_id", "owner_id"),
        CheckConstraint(
            "status in ('active', 'closed', 'error')",
            name="ck_sandbox_sessions_status",
        ),
        CheckConstraint("generation >= 1", name="ck_sandbox_sessions_generation"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chat_session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Opaque resolver references to flattened staged roots for this generation.
    # NULL marks a workspace created before lineage tracking existed.
    staged_lineage_roots: Mapped[list[str] | None] = mapped_column(_JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    image_digest: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CodeRun(TenantScopedMixin, Base):
    """One agent-authored reusable sandbox run (ADR-0020, #457).

    The durable record of a run of adversarial-by-assumption Python in the isolated
    sandbox: the exact ``code`` executed (inspectable, E15-7/E6-5), the pinned
    ``image_digest`` actually used (reproducibility, E3-7), captured
    ``stdout``/``stderr``, ``exit_code``, ``duration_ms``, measured
    ``resource_usage`` (jsonb), and the ``artifact_ids`` of any output files
    collected via CC-B (#208). Tenant- and owner-scoped (INV-1/INV-2): a run in
    another tenant / owned by another user is a 404 (existence non-disclosure). The
    nullable ``session_id`` (a real FK — its table exists, SET NULL) links a run
    fired inside a chat turn; ``run_id`` / ``trace_id`` are plain nullable UUIDs
    (their referent tables are the run/agent-trace framework — they become FKs when
    those land, mirroring ``artifacts``).

    ``status`` walks the :class:`~app.domain.entities.CodeRunStatus` machine; a
    crash-safe task always writes a terminal, never a stuck ``running`` (ADR-0020,
    INV-8). No ``TimestampMixin``/``updated_at``: the lifecycle is ``created_at`` →
    ``started_at`` → ``finished_at`` + ``status``. Tenant-scoped like every table
    (INV-1); the ``0019`` migration puts it under the RLS backstop.
    """

    __tablename__ = "code_runs"
    __table_args__ = (
        Index("ix_code_runs_tenant_owner", "tenant_id", "owner_id"),
        Index("ix_code_runs_tenant_status", "tenant_id", "status"),
        Index("ix_code_runs_session_id", "session_id"),
        Index("ix_code_runs_sandbox_session_id", "sandbox_session_id"),
        Index("ix_code_runs_tool_invocation", "tenant_id", "tool_invocation_id"),
        CheckConstraint(
            "output_capture_status in ('complete', 'partial', 'failed', 'not_attempted')",
            name="ck_code_runs_output_capture_status",
        ),
        CheckConstraint(
            "status in ('queued', 'running', 'succeeded', 'failed', 'timeout', "
            "'killed', 'denied')",
            name="ck_code_runs_status",
        ),
        CheckConstraint(
            "exit_code is null or exit_code >= 0", name="ck_code_runs_exit_code_nonneg"
        ),
        CheckConstraint(
            "duration_ms is null or duration_ms >= 0", name="ck_code_runs_duration_nonneg"
        ),
        CheckConstraint(
            "sandbox_generation is null or sandbox_generation >= 1",
            name="ck_code_runs_sandbox_generation",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    # The run's principal — the sandbox runs code *on this user's behalf* (INV-2).
    # SET NULL on user delete so a completed run's record survives deprovisioning.
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
        index=True,
    )
    # The chat session the run fired inside (only real link FK; its table exists).
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    sandbox_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    sandbox_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The parent agent run / trace — plain nullable UUIDs until those tables land.
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    trace_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # The sandbox commits independently of the assistant message and tool trace.
    message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    tool_invocation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    output_capture_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    # The exact Python source executed — inspectable (E15-7/E6-5), reproducible.
    code: Mapped[str] = mapped_column(Text, nullable=False)
    requested_packages: Mapped[list[str]] = mapped_column(StringArray, nullable=False, default=list)
    #: What the run ACTUALLY installed, transitive dependencies included, with the
    #: sha256 of each artefact (#509). ``requested_packages`` above is only what the
    #: model asked for, so a run that pulled in thirty distributions audited as one.
    #: Nullable: NULL means "predates this column", which is a different fact from an
    #: empty list ("this run installed nothing").
    resolved_packages: Mapped[list[dict[str, str]] | None] = mapped_column(_JSON, nullable=True)
    # Captured output. Default empty (never null) so a queued run already has readable
    # output fields.
    stdout: Mapped[str] = mapped_column(Text, nullable=False, default="")
    stderr: Mapped[str] = mapped_column(Text, nullable=False, default="")
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Measured peak mem / cpu time / max pids / output bytes (best-effort).
    resource_usage: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    # The enforced bounds the run was admitted under + why it ended (#589).
    effective_limits: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    termination_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The pinned base-image digest actually used (reproducibility, E3-7).
    image_digest: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Selected curated Python runtime profile id (e.g. 'base', 'python-data-science', #1067).
    runtime_profile: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Ids of artifacts the run emitted (collected via CC-B, tenant-scoped). Stored as
    # a portable string array; default empty until the run produces output files.
    artifact_ids: Mapped[list[str]] = mapped_column(StringArray, nullable=False, default=list)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SessionSummary(TenantScopedMixin, TimestampMixin, Base):
    """One rolling summary + evidence digest per chat session (#416, ADR-0016 §3.2).

    ``summary`` is the rolling text over turns older than the verbatim window —
    conversational content only, NEVER source-document text (the ADR rule; the
    summarizer prompt enforces it, and evidence travels as IDs below).
    ``covers_through_message_id`` marks how far it reaches (no FK — the covered
    message may be pruned after it is absorbed). ``evidence`` is the last
    answer's cited-evidence digest as **IDs only** — a JSON list of
    ``{"document_id": ..., "chunk_id": ...}`` — rehydrated through ``retrieval/``
    under the requester's CURRENT permissions at the next answer (INV-2).
    ``version`` increments per summary write so the assembled prefix changes
    only at summary boundaries (cache-aligned, ADR-0016 §2).
    """

    __tablename__ = "session_summaries"
    __table_args__ = (
        UniqueConstraint("tenant_id", "session_id", name="uq_session_summaries_session"),
        Index("ix_session_summaries_tenant_session", "tenant_id", "session_id"),
    )

    id: Mapped[uuid.UUID] = _pk()
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The coverage cursor (#446 finding 5): (created_at, id) of the newest
    # covered message — a durable total order for SQL-side filtering and
    # forward-only compare-and-swap, valid even after the boundary is pruned.
    covers_through_message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    covers_through_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    evidence: Mapped[list[dict[str, str]] | None] = mapped_column(_JSON, nullable=True)
    # {document_id: name} the summary mentions — captured at write time so the
    # read path can redact names of no-longer-permitted documents (#446 f.1).
    mentioned_documents: Mapped[dict[str, str] | None] = mapped_column(_JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class TenantAuthPolicy(TimestampMixin, Base):
    """Per-tenant authentication & provisioning posture (ADR-0043 §5/§7, #1111)."""

    __tablename__ = "tenant_auth_policies"
    __table_args__ = (
        CheckConstraint(
            "auth_mode IN ('local_only', 'sso_optional', 'sso_enforced')",
            name="ck_tenant_auth_policies_mode",
        ),
        CheckConstraint(
            "scim_reconcile_max_age_hours IS NULL OR scim_reconcile_max_age_hours >= 1",
            name="ck_tenant_auth_policies_scim_max_age",
        ),
        CheckConstraint(
            "break_glass_max_admins >= 1 AND break_glass_max_admins <= 5",
            name="ck_tenant_auth_policies_break_glass_max",
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
    )
    auth_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default="local_only", server_default="local_only"
    )
    default_idp_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("identity_providers.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
    )
    scim_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    scim_reconcile_max_age_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    break_glass_max_admins: Mapped[int] = mapped_column(
        Integer, nullable=False, default=2, server_default="2"
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class TenantDomain(TenantScopedMixin, TimestampMixin, Base):
    """Verified corporate email domains owned by a tenant (ADR-0043 §2/§7, #1111)."""

    __tablename__ = "tenant_domains"
    __table_args__ = (
        UniqueConstraint("tenant_id", "domain", name="uq_tenant_domains_tenant_domain"),
        CheckConstraint(
            "verification_method IN ('dns_txt', 'operator_bootstrap')",
            name="ck_tenant_domains_method",
        ),
        Index(
            "uq_tenant_domains_verified_global",
            "domain",
            unique=True,
            postgresql_where=text("verified_at IS NOT NULL"),
            sqlite_where=text("verified_at IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    domain: Mapped[str] = mapped_column(String(255), nullable=False)
    verification_token: Mapped[str] = mapped_column(String(128), nullable=False)
    verification_method: Mapped[str] = mapped_column(
        String(24), nullable=False, default="dns_txt", server_default="dns_txt"
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verified_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class IdentityProvider(TenantScopedMixin, TimestampMixin, Base):
    """Per-tenant OIDC / SAML identity provider config (ADR-0043 §2/§7, #1111).

    Client secrets live exclusively in the CC-C secrets vault referenced via
    ``client_secret_ref``.
    """

    __tablename__ = "identity_providers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_identity_providers_tenant_name"),
        CheckConstraint("protocol IN ('oidc', 'saml')", name="ck_idp_protocol"),
        CheckConstraint(
            "provider_vendor IN ("
            "'keycloak', 'okta', 'entra', 'google_workspace', 'generic_oidc', 'generic_saml')",
            name="ck_idp_vendor",
        ),
        CheckConstraint(
            "protocol <> 'oidc' OR (issuer_url IS NOT NULL AND client_id IS NOT NULL)",
            name="ck_idp_oidc_required",
        ),
        CheckConstraint(
            "protocol <> 'saml' OR "
            "(saml_entity_id IS NOT NULL AND saml_sso_url IS NOT NULL "
            "AND saml_idp_certs IS NOT NULL)",
            name="ck_idp_saml_required",
        ),
        CheckConstraint(
            "clock_skew_seconds >= 0 AND clock_skew_seconds <= 120",
            name="ck_idp_clock_skew",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    protocol: Mapped[str] = mapped_column(String(10), nullable=False)
    provider_vendor: Mapped[str] = mapped_column(String(32), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # OIDC fields
    issuer_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    client_secret_ref: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("secrets.id", ondelete="SET NULL"),
        nullable=True,
    )
    scopes: Mapped[list[str]] = mapped_column(
        _JSON,
        nullable=False,
        default=lambda: ["openid", "email", "profile"],
    )
    allowed_hosted_domains: Mapped[list[str] | None] = mapped_column(_JSON, nullable=True)
    entra_tenant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pinned_key_thumbprints: Mapped[list[str] | None] = mapped_column(_JSON, nullable=True)
    discovery_snapshot: Mapped[dict[str, object] | None] = mapped_column(_JSON, nullable=True)
    discovery_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # SAML 2.0 fields (ADR-0043 §4/§7, #1113)
    saml_entity_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    saml_sso_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    saml_idp_certs: Mapped[list[str] | None] = mapped_column(_JSON, nullable=True)
    saml_sp_key_secret_ref: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("secrets.id", ondelete="SET NULL"),
        nullable=True,
    )
    saml_nameid_format: Mapped[str | None] = mapped_column(String(255), nullable=True)
    saml_attribute_mapping: Mapped[dict[str, str] | None] = mapped_column(_JSON, nullable=True)
    # Shared federation policy
    jit_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    allow_email_linking: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    role_claim_mapping: Mapped[dict[str, str] | None] = mapped_column(_JSON, nullable=True)
    clock_skew_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default="60"
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class UserIdentity(TenantScopedMixin, TimestampMixin, Base):
    """Immutable external IdP subject <-> Lumen user binding (ADR-0043 §5/§7, #1111)."""

    __tablename__ = "user_identities"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "provider_id",
            "external_subject",
            name="uq_user_identities_subject",
        ),
        Index("ix_user_identities_tenant_user", "tenant_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("identity_providers.id", ondelete="CASCADE"),
        nullable=False,
    )
    external_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    external_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ActionApproval(TenantScopedMixin, Base):
    """Unified interactive HITL approval state machine (ADR-0044 §3.2, #501).

    One tenant-scoped table shared across in-turn Web chat (#501), Desktop
    client execution (#1118), and Phase 2 Inbox (#297). Single-use execution
    is enforced atomically via ``consumed_at`` and canonical ``args_hash``.
    """

    __tablename__ = "action_approvals"
    __table_args__ = (
        Index("ix_action_approvals_tenant_stream_status", "tenant_id", "stream_id", "status"),
        Index(
            "ix_action_approvals_tenant_owner_status_created",
            "tenant_id",
            "owner_id",
            "status",
            "created_at",
        ),
        UniqueConstraint(
            "tenant_id", "tool_invocation_id", name="uq_action_approvals_tenant_invocation"
        ),
        CheckConstraint(
            "risk_tier IN ('T1', 'T2', 'T3')",
            name="ck_action_approvals_risk_tier",
        ),
        CheckConstraint(
            "execution_target IN ('server', 'client')",
            name="ck_action_approvals_execution_target",
        ),
        CheckConstraint(
            "delivery_mode IN ('in_turn', 'inbox')",
            name="ck_action_approvals_delivery_mode",
        ),
        CheckConstraint(
            "approval_mode IN ('auto_approve', 'confirm_writes', 'confirm_all')",
            name="ck_action_approvals_approval_mode",
        ),
        CheckConstraint(
            "length(args_hash) = 64",
            name="ck_action_approvals_args_hash_len",
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'denied', 'expired', 'cancelled')",
            name="ck_action_approvals_status",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    stream_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    call_id: Mapped[str] = mapped_column(String(200), nullable=False)
    tool_invocation_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(200), nullable=False)
    risk_tier: Mapped[str] = mapped_column(String(8), nullable=False)
    execution_target: Mapped[str] = mapped_column(String(16), nullable=False, default="server")
    delivery_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="in_turn")
    approval_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    args_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# --- Knowledge Factory (ADR-0046, #1099) ------------------------------------


class KnowledgeFactoryPolicy(TenantScopedMixin, TimestampMixin, Base):
    """Per-tenant Knowledge Factory approval posture and governance controls."""

    __tablename__ = "knowledge_factory_policy"
    __table_args__ = (
        UniqueConstraint("tenant_id", name="uq_kf_policy_tenant"),
        CheckConstraint(
            "approval_posture IN ('auto_approve', 'confirm_writes', 'confirm_all')",
            name="ck_kf_policy_approval_posture",
        ),
        CheckConstraint("k_anonymity_min_users >= 2", name="ck_kf_policy_k_anonymity_min"),
        CheckConstraint(
            "curator_max_proposals_per_run >= 1 AND curator_max_proposals_per_run <= 100",
            name="ck_kf_policy_curator_max_proposals",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    approval_posture: Mapped[str] = mapped_column(
        String(32), nullable=False, default="auto_approve"
    )
    target_overrides: Mapped[dict[str, str]] = mapped_column(_JSON, nullable=False, default=dict)
    scope_overrides: Mapped[dict[str, str]] = mapped_column(_JSON, nullable=False, default=dict)
    require_approval_for_rollback: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    disable_skill_on_root_revocation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    k_anonymity_min_users: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    curator_max_proposals_per_run: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class KnowledgeProposal(TenantScopedMixin, TimestampMixin, Base):
    """Unified proposal envelope and canonical-hash state machine (ADR-0046 §4)."""

    __tablename__ = "knowledge_proposals"
    __table_args__ = (
        Index("ix_kp_tenant_status_created", "tenant_id", "status", "created_at"),
        Index("ix_kp_tenant_target", "tenant_id", "target_kind", "target_id"),
        Index("ix_kp_tenant_dedup", "tenant_id", "dedup_key"),
        CheckConstraint(
            "target_kind IN ("
            "'tenant_skill', 'knowledge_hub', 'process_hub', 'sql_catalog_entry', 'org_memory')",
            name="ck_kp_target_kind",
        ),
        CheckConstraint(
            "operation IN ('create', 'update', 'deprecate', 'reverify')",
            name="ck_kp_operation",
        ),
        CheckConstraint(
            "status IN ("
            "'draft', 'staged', 'pending_approval', 'approved', 'promoted', "
            "'rejected', 'expired', 'invalidated', 'withdrawn', 'rolled_back', 'superseded')",
            name="ck_kp_status",
        ),
        CheckConstraint(
            "audience_scope IN ('personal', 'collection', 'space', 'org')",
            name="ck_kp_audience_scope",
        ),
        CheckConstraint("source IN ('curator', 'manual')", name="ck_kp_source"),
        CheckConstraint("length(payload_hash) = 64", name="ck_kp_payload_hash_len"),
        CheckConstraint("length(dedup_key) = 64", name="ck_kp_dedup_key_len"),
    )

    id: Mapped[uuid.UUID] = _pk()
    target_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[str] = mapped_column(String(128), nullable=False)
    base_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    audience_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    audience_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    summary: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    exact_diff: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False)
    author_consent_refs: Mapped[list[dict[str, object]]] = mapped_column(
        _JSON, nullable=False, default=list
    )
    eval_gate_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    eval_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    requires_human_resolution: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    conflict_markers: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")
    dedup_key: Mapped[str] = mapped_column(String(64), nullable=False)
    nonce: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    requester_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    promoted_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    promoted_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    invalidation_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class KnowledgeFlag(TenantScopedMixin, TimestampMixin, Base):
    """Audience-safe runtime and manual knowledge gap signal ledger (ADR-0046 §2)."""

    __tablename__ = "knowledge_flags"
    __table_args__ = (
        Index("ix_kf_tenant_status_created", "tenant_id", "status", "created_at"),
        Index("ix_kf_tenant_scope_category", "tenant_id", "audience_scope", "category"),
        CheckConstraint(
            "category IN ("
            "'missing_definition', 'stale_source', 'conflicting_sources', "
            "'unclear_procedure', 'sql_catalog_gap', 'skill_gap')",
            name="ck_kf_category",
        ),
        CheckConstraint(
            "severity IN ('low', 'medium', 'high', 'critical')",
            name="ck_kf_severity",
        ),
        CheckConstraint("source IN ('tool', 'manual')", name="ck_kf_source"),
        CheckConstraint(
            "audience_scope IN ('personal', 'collection', 'space', 'org')",
            name="ck_kf_audience_scope",
        ),
        CheckConstraint(
            "status IN ("
            "'open', 'triaged', 'assigned', 'linked_to_proposal', 'resolved', 'dismissed')",
            name="ck_kf_status",
        ),
        CheckConstraint(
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

    id: Mapped[uuid.UUID] = _pk()
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    summary: Mapped[str] = mapped_column(String(280), nullable=False)
    subject_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resource_refs: Mapped[list[dict[str, str]]] = mapped_column(_JSON, nullable=False, default=list)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")
    audience_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    collection_scope_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("collections.id", ondelete="CASCADE"),
        nullable=True,
    )
    space_scope_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    group_scope_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("groups.id", ondelete="SET NULL"),
        nullable=True,
    )
    raised_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    assigned_to_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    assistant_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assistants.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    linked_proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_proposals.id", ondelete="SET NULL"),
        nullable=True,
    )
    triage_note: Mapped[str | None] = mapped_column(String(500), nullable=True)


class KnowledgeProposalProvenance(TenantScopedMixin, Base):
    """Typed, revision-pinned root references cited by a proposal (ADR-0046 §4.4)."""

    __tablename__ = "knowledge_proposal_provenance"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "proposal_id",
            "root_kind",
            "root_id",
            name="uq_kp_provenance_proposal_root",
        ),
        Index("ix_kp_provenance_tenant_root", "tenant_id", "root_kind", "root_id"),
        CheckConstraint(
            "root_kind IN ("
            "'document', 'collection', 'sql_view', 'skill', "
            "'knowledge_hub', 'process_hub', 'source')",
            name="ck_kp_provenance_root_kind",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    proposal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_proposals.id", ondelete="CASCADE"),
        nullable=False,
    )
    root_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    root_id: Mapped[str] = mapped_column(String(128), nullable=False)
    root_revision: Mapped[str] = mapped_column(String(128), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class KnowledgeProposalDecision(TenantScopedMixin, Base):
    """Single-use human or policy-recorded proposal decision bound to payload_hash."""

    __tablename__ = "knowledge_proposal_decisions"
    __table_args__ = (
        Index("ix_kp_decisions_tenant_proposal", "tenant_id", "proposal_id"),
        Index(
            "uq_kp_decisions_single_consumed",
            "tenant_id",
            "proposal_id",
            unique=True,
            postgresql_where=text("consumed_at IS NOT NULL"),
            sqlite_where=text("consumed_at IS NOT NULL"),
        ),
        CheckConstraint(
            "decision IN ('approved', 'rejected')",
            name="ck_kp_decisions_decision",
        ),
        CheckConstraint(
            "approval_scope IN ('human_review', 'tenant_auto_approve_policy')",
            name="ck_kp_decisions_approval_scope",
        ),
        CheckConstraint("length(payload_hash) = 64", name="ck_kp_decisions_hash_len"),
    )

    id: Mapped[uuid.UUID] = _pk()
    proposal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_proposals.id", ondelete="CASCADE"),
        nullable=False,
    )
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    approval_scope: Mapped[str] = mapped_column(String(32), nullable=False)
    decider_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    policy_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_factory_policy.id", ondelete="SET NULL"),
        nullable=True,
    )
    authorizing_admin_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class KnowledgeVersion(TenantScopedMixin, Base):
    """Immutable promoted knowledge snapshot supporting deterministic 1-click rollback."""

    __tablename__ = "knowledge_versions"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "target_kind",
            "target_id",
            "version",
            name="uq_kv_tenant_target_version",
        ),
        Index("ix_kv_tenant_target", "tenant_id", "target_kind", "target_id"),
        Index(
            "uq_kv_single_active",
            "tenant_id",
            "target_kind",
            "target_id",
            unique=True,
            postgresql_where=text("is_active = true"),
            sqlite_where=text("is_active = 1"),
        ),
        CheckConstraint(
            "target_kind IN ("
            "'tenant_skill', 'knowledge_hub', 'process_hub', 'sql_catalog_entry', 'org_memory')",
            name="ck_kv_target_kind",
        ),
        CheckConstraint(
            "audience_scope IN ('personal', 'collection', 'space', 'org')",
            name="ck_kv_audience_scope",
        ),
        CheckConstraint("version >= 1", name="ck_kv_version_positive"),
        CheckConstraint("length(payload_hash) = 64", name="ck_kv_payload_hash_len"),
    )

    id: Mapped[uuid.UUID] = _pk()
    target_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    audience_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payload: Mapped[dict[str, object]] = mapped_column(_JSON, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    provenance_roots: Mapped[list[dict[str, str]]] = mapped_column(
        _JSON, nullable=False, default=list
    )
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_proposals.id", ondelete="SET NULL"),
        nullable=True,
    )
    rolled_back_from_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    stale_provenance: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    withheld: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TenantSkillVersion(TenantScopedMixin, Base):
    """Immutable tenant-scoped skill snapshot (ADR-0046 §5.1)."""

    __tablename__ = "tenant_skill_versions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "skill_id", "version", name="uq_tsv_tenant_skill_version"),
        Index("ix_tsv_tenant_skill", "tenant_id", "skill_id"),
        CheckConstraint("version >= 1", name="ck_tsv_version_positive"),
        CheckConstraint(
            "audience_scope IN ('personal', 'collection', 'space', 'org')",
            name="ck_tsv_audience_scope",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    skill_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    audience_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    family: Mapped[str] = mapped_column(String(32), nullable=False)
    triggers: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    input: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    output: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    example: Mapped[str] = mapped_column(Text, nullable=False, default="")
    required_tools: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    evidence: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    instructions: Mapped[list[str]] = mapped_column(_JSON, nullable=False, default=list)
    test_fixtures: Mapped[list[dict[str, object]]] = mapped_column(
        _JSON, nullable=False, default=list
    )
    provenance_roots: Mapped[list[dict[str, str]]] = mapped_column(
        _JSON, nullable=False, default=list
    )
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_proposals.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TenantSkillPointer(TenantScopedMixin, Base):
    """Mutable environment pointer (draft/staged/active) into tenant_skill_versions."""

    __tablename__ = "tenant_skill_pointers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "skill_id", "env", name="uq_tsp_tenant_skill_env"),
        Index("ix_tsp_tenant_skill", "tenant_id", "skill_id"),
        CheckConstraint("env IN ('draft', 'staged', 'active')", name="ck_tsp_env"),
        CheckConstraint("version >= 1", name="ck_tsp_version_positive"),
    )

    id: Mapped[uuid.UUID] = _pk()
    skill_id: Mapped[str] = mapped_column(String(64), nullable=False)
    env: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    stale_provenance: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_proposals.id", ondelete="SET NULL"),
        nullable=True,
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

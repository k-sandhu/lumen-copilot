"""Domain entities for the relational schema (spec 0004 §4).

Pure, frozen dataclasses — **no ORM, no SQLAlchemy, no framework imports**
(backend/AGENTS.md: ``domain/`` is pure). The ``db/`` repositories return *these*
to their callers, never an ORM row or a ``Session`` (ADR-0004 boundary rule:
adapters expose domain types). When the persistence shape changes, the mapping
in ``db/`` moves and nothing upstream does.

Each entity mirrors a row of the corresponding table. Tenant-scoped entities
carry ``tenant_id``; ownership-bearing ones also carry ``owner_id`` (spec 0004
§2.1/§2.2). The wire shapes in ``contracts/openapi.yaml`` are a *projection* of
these (e.g. ``Collection.document_count`` is computed, not stored); services map
domain → wire, so these stay storage-faithful.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID

from app.domain.answer_limits import AnswerLimitKind
from app.domain.chat import AskUserQuestion
from app.domain.ingestion import ExtractionOutcome, SourceLocation
from app.domain.scheduling import Cadence


class Role(str, enum.Enum):
    """RBAC roles (spec 0004 §2.3). A user may hold several."""

    MEMBER = "member"
    ADMIN = "admin"
    SECURITY = "security"


class MessageRole(str, enum.Enum):
    """Author of a chat message (contracts/openapi.yaml MessageRole)."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class DocumentStatus(str, enum.Enum):
    """Ingestion lifecycle (contracts/openapi.yaml DocumentStatus)."""

    PENDING = "pending"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class DocumentKind(str, enum.Enum):
    """Processing/viewer family for an uploaded object (spec 0008)."""

    DOCUMENT = "document"
    AUDIO = "audio"
    VIDEO = "video"


class DocumentUploadState(str, enum.Enum):
    """Durable direct-multipart state machine (spec 0008 §2)."""

    INITIATED = "initiated"
    COMPLETING = "completing"
    COMPLETED = "completed"
    ABORTED = "aborted"
    EXPIRED = "expired"
    FAILED = "failed"


class SourceStatus(str, enum.Enum):
    """Connector sync lifecycle (contracts/openapi.yaml SourceStatus, ADR-0009 §4).

    ``pending_auth`` = a managed source was created but its OAuth consent has
    not completed (ADR-0019 §1 — run the connect flow); ``pending`` = authorized
    (or a ``web`` source), first sync not yet run; ``syncing`` = a sync is in
    flight; ``ready`` = the last sync succeeded and content is indexed;
    ``error`` = the last sync failed (see ``last_error``).
    """

    PENDING_AUTH = "pending_auth"
    PENDING = "pending"
    SYNCING = "syncing"
    READY = "ready"
    ERROR = "error"


class WebSourceMode(str, enum.Enum):
    """How a ``web`` source's URL is interpreted (contracts/openapi.yaml, ADR-0009 §2).

    ``page`` = one URL → one document; ``feed`` = an RSS/Atom feed → many
    documents (bounded); ``sitemap`` = a sitemap.xml → many documents (bounded).
    The server detects the mode from the fetched content.
    """

    PAGE = "page"
    FEED = "feed"
    SITEMAP = "sitemap"


class AuditOutcome(str, enum.Enum):
    """Outcome of an audited action (spec 0004 §2.4)."""

    ALLOWED = "allowed"
    DENIED = "denied"
    ERROR = "error"


class ArtifactProducedBy(str, enum.Enum):
    """What produced an artifact (issue #208) — the write origin.

    An artifact is a file an agent/run *produced* (distinct from a user-uploaded
    ``document``). ``CHAT_SESSION`` = written during an interactive chat turn,
    ``RUN`` = produced by a background run, ``TOOL`` = emitted by a tool/code
    invocation. The value is fixed at creation from the producing context, never
    from request input, and pins which nullable link id (``session_id`` /
    ``run_id`` / ``tool_invocation_id``) the row carries.
    """

    CHAT_SESSION = "chat_session"
    RUN = "run"
    TOOL = "tool"


class GrantResourceType(str, enum.Enum):
    """What kind of resource an explicit grant is on (spec 0004 §2.2).

    A grant on a ``COLLECTION`` cascades to every document in it; a grant on a
    ``DOCUMENT`` is on that one document. These are the MVP resources; the column
    is sized to admit more later without a schema change.
    """

    COLLECTION = "collection"
    DOCUMENT = "document"


class GrantPrincipalType(str, enum.Enum):
    """Who an explicit grant is *to* (spec 0004 §2.2).

    The MVP only issues ``USER`` grants (a grantee user id). ``GROUP``/``ROLE``
    are modelled now — the column admits them — so group/role sharing lands later
    as a service change, not a migration.
    """

    USER = "user"
    GROUP = "group"
    ROLE = "role"


class GrantRole(str, enum.Enum):
    """The access level an explicit grant confers (spec 0004 §2.2).

    The MVP confers read access only (``VIEWER``) — the whole product is T0/read
    (spec 0004 §2.5), so a grant never carries a write capability. Richer roles
    are a later extension; the column admits them.
    """

    VIEWER = "viewer"


class SecretKind(str, enum.Enum):
    """What a stored secret is *for* (issue #209).

    The consumer seam: ``MCP_AUTH`` is an MCP server's auth token/header (E3),
    ``SEARCH_API`` a hosted web-search provider key (SPIKE-4),
    ``CONNECTOR_OAUTH`` a managed connector's OAuth refresh token (ADR-0019 §1 —
    referenced by ``sources.auth_secret_ref``, read only in-process by the sync
    path), ``IDP_OIDC`` / ``IDP_SAML`` per-tenant enterprise IdP credentials
    (ADR-0043 §2/§4), ``OTHER`` a forward-compatible catch-all for future
    connector/action credentials. The DB CHECK (``ck_secrets_kind``) mirrors
    this set — widening it is a migration, not just an enum edit.
    """

    MCP_AUTH = "mcp_auth"
    SEARCH_API = "search_api"
    CONNECTOR_OAUTH = "connector_oauth"
    POSTGRES_READ = "postgres_read"
    IDP_OIDC = "idp_oidc"
    IDP_SAML = "idp_saml"
    OTHER = "other"


class AuthMode(str, enum.Enum):
    """Per-tenant authentication posture (ADR-0043 §5)."""

    LOCAL_ONLY = "local_only"
    SSO_OPTIONAL = "sso_optional"
    SSO_ENFORCED = "sso_enforced"


class AuthSource(str, enum.Enum):
    """How a user identity is backed (ADR-0043 §5/§7)."""

    LOCAL = "local"
    OIDC = "oidc"
    SAML = "saml"
    SCIM = "scim"


class IdentityProviderProtocol(str, enum.Enum):
    """Supported enterprise SSO protocols (ADR-0043 §7)."""

    OIDC = "oidc"
    SAML = "saml"


class IdentityProviderVendor(str, enum.Enum):
    """Supported enterprise IdP vendor profiles (ADR-0043 §2/§7)."""

    KEYCLOAK = "keycloak"
    OKTA = "okta"
    ENTRA = "entra"
    GOOGLE_WORKSPACE = "google_workspace"
    GENERIC_OIDC = "generic_oidc"
    GENERIC_SAML = "generic_saml"


class DomainVerificationMethod(str, enum.Enum):
    """How a corporate domain ownership claim was verified (ADR-0043 §2/§7)."""

    DNS_TXT = "dns_txt"
    OPERATOR_BOOTSTRAP = "operator_bootstrap"


class EmailAttestationSource(str, enum.Enum):
    """Provenance of a user's verified email attestation (ADR-0043 §5/§7)."""

    ADMIN_MANUAL = "admin_manual"
    CONNECTOR_OAUTH = "connector_oauth"
    IDP_SSO = "idp_sso"
    SCIM = "scim"


class McpServerStatus(str, enum.Enum):
    """Health state of a registered MCP server (ADR-0012 §5, contract ``McpServerStatus``).

    ``PENDING`` before the first successful probe (a freshly registered server),
    ``READY`` after a healthy handshake, ``ERROR`` when the last probe failed
    (see ``last_error``). Mirrors the ``mcp_servers.status`` CHECK domain and the
    frozen ``McpServerStatus`` contract enum.
    """

    PENDING = "pending"
    READY = "ready"
    ERROR = "error"


class LlmProviderStatus(str, enum.Enum):
    """Evidence-based validation state of a per-tenant LLM provider (spec 0029).

    ``PENDING`` before the first probe, ``REACHABLE`` when the model catalog was
    discovered but authentication/capabilities are unverified (a public
    ``GET {base_url}/models`` never implies key validity), ``READY`` only when
    the required checks passed via the explicit test-connection action,
    ``ERROR`` when the last probe failed (see ``last_error_code``). Mirrors the
    ``llm_providers.status`` CHECK domain and the frozen ``LlmProviderStatus``
    contract enum. Only ``READY`` providers are routable (spec 0029).
    """

    PENDING = "pending"
    REACHABLE = "reachable"
    READY = "ready"
    ERROR = "error"


class LlmProviderType(str, enum.Enum):
    """What API shape a registered LLM provider speaks (contract ``LlmProviderType``).

    ``OPENAI_COMPATIBLE`` covers OpenRouter / OpenAI / vLLM and any host exposing
    the OpenAI ``GET /v1/models`` + ``POST /v1/chat/completions`` shape — one small
    but extensible enum (a new provider family adds a value + a discovery mapper,
    never a schema migration). Mirrors the ``llm_providers.provider_type`` CHECK
    domain.
    """

    OPENAI_COMPATIBLE = "openai_compatible"


class AutonomyLevel(str, enum.Enum):
    """How much an assistant may act on its own (ADR-0011 §3, contract ``AutonomyLevel``).

    Capped by the risk tier of the assistant's allowed tools; at MVP the whole
    product is T0/T1, so autonomy governs only app-local tools through the CC-A
    approval seam. ``SUGGEST`` is the default for a new assistant.

    The four values are **totally ordered** by how far the assistant may act
    (``SUGGEST`` < ``DRAFT`` < ``ACT_WITH_APPROVAL`` < ``ACT_AUTO``) so an admin's
    per-tenant cap can be a ``min`` (issue #218): an assistant's EFFECTIVE autonomy
    is ``min(assistant.autonomy_level, tenant cap)``, and a T1 side-effecting tool
    is gated by that effective level at run time.
    """

    SUGGEST = "suggest"
    DRAFT = "draft"
    ACT_WITH_APPROVAL = "act_with_approval"
    ACT_AUTO = "act_auto"

    @property
    def rank(self) -> int:
        """The numeric autonomy rank (0–3) — higher means the assistant may act further.

        ``SUGGEST`` = 0 … ``ACT_AUTO`` = 3. Lets a cap be expressed as a ``min`` and a
        run-time gate as a ``>=`` comparison without a lookup table (issue #218).
        """
        return _AUTONOMY_ORDER.index(self)

    def clamped_to(self, cap: AutonomyLevel) -> AutonomyLevel:
        """This level, lowered to ``cap`` if it exceeds it (the tenant-cap ``min``).

        The EFFECTIVE autonomy of an assistant is ``min(assistant, tenant cap)``: an
        assistant configured above the tenant ceiling runs at the ceiling, never above
        it (issue #218). Returns ``self`` when already at or below the cap.
        """
        return self if self.rank <= cap.rank else cap


# The autonomy values in ascending order (SUGGEST lowest, ACT_AUTO highest). The
# single source for ``AutonomyLevel.rank`` so the ordering is defined once.
_AUTONOMY_ORDER: tuple[AutonomyLevel, ...] = (
    AutonomyLevel.SUGGEST,
    AutonomyLevel.DRAFT,
    AutonomyLevel.ACT_WITH_APPROVAL,
    AutonomyLevel.ACT_AUTO,
)


class AssistantStatus(str, enum.Enum):
    """Assistant lifecycle (ADR-0011 §1, contract ``AssistantStatus``).

    ``DRAFT`` = the working head, never published; ``PUBLISHED`` = has at least
    one immutable version and may start sessions; ``DISABLED`` = cannot start new
    sessions (an orphaned/retired assistant).
    """

    DRAFT = "draft"
    PUBLISHED = "published"
    DISABLED = "disabled"


class CertificationState(str, enum.Enum):
    """Admin library-governance certification (E6-6, issue #217, contract ``CertificationState``).

    An **orthogonal** governance axis to the lifecycle ``status`` (a certified
    assistant is still ``published``/``disabled`` on its own axis). ``NONE`` = not
    reviewed; ``CERTIFIED`` = an admin vouched for it (trusted in the library);
    ``DEPRECATED`` = an admin flagged it for retirement (still runnable, but the
    library warns). Only an admin transitions this (deny-by-default, INV-5); the
    default for a fresh assistant is ``NONE``.
    """

    NONE = "none"
    CERTIFIED = "certified"
    DEPRECATED = "deprecated"


class KnowledgeMode(str, enum.Enum):
    """A retrieval source class an assistant's scope may draw from (contract ``KnowledgeMode``)."""

    COMPANY = "company"
    UPLOADED = "uploaded"
    WEB = "web"
    MODEL = "model"


class RunTrigger(str, enum.Enum):
    """Why an assistant run fired (ADR-0015 §2, contract ``RunTrigger``).

    ``SCHEDULE`` = a cadence fire (the scheduler #236 enqueues it); ``MANUAL`` =
    a run-now (the API / test harness enqueues it). A run always records exactly
    one trigger so the audit trail shows *why* it ran.
    """

    SCHEDULE = "schedule"
    MANUAL = "manual"


class RunStatus(str, enum.Enum):
    """The run state machine (ADR-0015 §2, contract ``RunStatus``).

    ``QUEUED`` → ``RUNNING`` → one terminal of ``SUCCEEDED`` / ``FAILED`` /
    ``ESCALATED``. ``ESCALATED`` is a first-class terminal distinct from
    ``FAILED`` (the run needs a human, ADR-0015 §6). A crash never leaves a run
    stuck ``RUNNING``: the Celery task's failure path writes ``FAILED`` with a
    typed error (INV-8 — an illegal transition is rejected). ``#239`` owns the
    escalation triggers; this epic fixes only that ``escalated`` is a status.
    """

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ESCALATED = "escalated"


# The terminal run statuses — a run in one of these will never transition again
# (the exactly-one-terminal contract, mirroring the chat runtime's WS lifecycle).
_TERMINAL_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.ESCALATED}
)


class CodeRunStatus(str, enum.Enum):
    """The sandbox code-run state machine (ADR-0020, contract ``CodeRunStatus``).

    ``QUEUED`` (enqueued, not yet started) → ``RUNNING`` (executing in the ephemeral
    container) → one terminal of ``SUCCEEDED`` (exit 0) / ``FAILED`` (non-zero exit) /
    historical ``TIMEOUT`` / explicitly cancelled ``KILLED`` / ``DENIED`` (refused
    **before** execution — code execution disabled or a package-policy block). A crash
    never leaves a run stuck ``RUNNING``: the Celery
    task's failure path writes ``FAILED`` with a typed error (INV-8 — the sandbox never
    ends in silence, ADR-0013 §5).
    """

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMEOUT = "timeout"
    KILLED = "killed"
    DENIED = "denied"


class SandboxOutputCaptureStatus(str, enum.Enum):
    """Whether collection retained all output files, independently of process exit."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    FAILED = "failed"
    NOT_ATTEMPTED = "not_attempted"


class SandboxSessionStatus(str, enum.Enum):
    """Lifecycle of a reusable chat-scoped Python sandbox (ADR-0020)."""

    ACTIVE = "active"
    CLOSED = "closed"
    ERROR = "error"


# The terminal code-run statuses — a run in one of these never transitions again.
_TERMINAL_CODE_RUN_STATUSES: frozenset[CodeRunStatus] = frozenset(
    {
        CodeRunStatus.SUCCEEDED,
        CodeRunStatus.FAILED,
        CodeRunStatus.TIMEOUT,
        CodeRunStatus.KILLED,
        CodeRunStatus.DENIED,
    }
)


class OverlapPolicy(str, enum.Enum):
    """What happens when a schedule fires while its prior run is still active (ADR-0015 §5).

    ``SKIP`` (the default) records a skipped fire and enqueues nothing — so a slow
    daily run never stacks up; ``QUEUE`` enqueues behind the active run; ``ALLOW``
    runs concurrently. The dispatcher checks the schedule's active-run count against
    this before enqueuing (INV-8: the overlap gate is a policy, not an accident).
    """

    SKIP = "skip"
    QUEUE = "queue"
    ALLOW = "allow"


class DigestCadence(str, enum.Enum):
    """How often completed runs roll into an in-app digest (ADR-0015 §6, contract).

    v1 delivery is in-app only (no external egress, INV-7): ``NONE`` = no digest,
    ``DAILY``/``WEEKLY`` = periodic in-app roll-up. The delivery detail is #238; this
    fixes only the shape the schedule stores.
    """

    NONE = "none"
    DAILY = "daily"
    WEEKLY = "weekly"


@dataclass(frozen=True, slots=True)
class DeliveryPlan:
    """Explicit in-app delivery plan compiled from an immutable schedule snapshot (#583).

    Separates active digest cadences (``DAILY``/``WEEKLY``) from ``NONE`` / ``None``
    so a "No digest" schedule never falls through a truthy or non-null check and
    queues a duplicate digest row alongside an immediate inbox delivery.
    """

    inbox: bool
    digest: DigestCadence | None = None

    @property
    def has_digest(self) -> bool:
        """True only when an active periodic digest cadence is enabled."""
        return self.digest is not None and self.digest is not DigestCadence.NONE

    @property
    def kinds(self) -> tuple[RunDeliveryKind, ...]:
        """The exact ordered set of delivery kinds to materialize for one run."""
        planned: list[RunDeliveryKind] = []
        if self.inbox:
            planned.append(RunDeliveryKind.INBOX)
        if self.has_digest:
            planned.append(RunDeliveryKind.DIGEST)
        return tuple(planned)


@dataclass(frozen=True, slots=True)
class ScheduleDelivery:
    """Where a completed run's result lands (ADR-0015 §6, contract ``ScheduleDelivery``).

    v1 in-app only: ``inbox`` lands the run in the owner's in-app run inbox;
    ``digest`` optionally rolls recent runs into a periodic in-app notification.
    External channels (email/Slack) are deferred (T2-ish egress, INV-7 — #238).
    """

    inbox: bool = True
    digest: DigestCadence | None = None

    @property
    def digest_enabled(self) -> bool:
        """True only for an active digest cadence (DAILY/WEEKLY), never NONE or None."""
        return self.digest is not None and self.digest is not DigestCadence.NONE

    def to_plan(self) -> DeliveryPlan:
        """Compile this delivery configuration into a normalized :class:`DeliveryPlan`."""
        return DeliveryPlan(
            inbox=self.inbox,
            digest=self.digest if self.digest_enabled else None,
        )

    @classmethod
    def default(cls) -> ScheduleDelivery:
        """The v1 default delivery: land in the inbox, no digest."""
        return cls(inbox=True, digest=None)


class RunStepKind(str, enum.Enum):
    """A run-transcript step kind (ADR-0015 §2, contract ``RunStepKind``).

    The durable analogue of the WS envelope type set: ``DELTA`` (incremental
    output), ``TOOL_CALL`` / ``TOOL_RESULT`` (a tool turn), ``CITATION`` (a
    grounded passage), ``ERROR`` (a failure step). The :class:`RunTranscriptSink`
    maps each published chat envelope to one of these so an unwatched run's
    stream is fully reconstructable from ``run_steps``.
    """

    DELTA = "delta"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    CITATION = "citation"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class KnowledgeScope:
    """The assistant's retrieval filter (ADR-0011 §1/§2, contract ``KnowledgeScope``).

    A **narrowing** set layered on top of the per-user INV-2 permission predicate
    inside ``retrieval/`` — it can only *intersect*, never widen, what the running
    principal may already retrieve. Empty lists ⇒ no narrowing on that axis.
    ``collection_ids``/``source_ids`` scope retrieval to owned/granted collections
    or connected sources; ``modes`` selects which source classes the scope draws
    from.
    """

    collection_ids: tuple[UUID, ...] = ()
    source_ids: tuple[UUID, ...] = ()
    modes: tuple[KnowledgeMode, ...] = ()

    @classmethod
    def empty(cls) -> KnowledgeScope:
        """The no-narrowing scope (a fresh draft's default)."""
        return cls()


@dataclass(frozen=True, slots=True)
class Assistant:
    """A saved, named, governed chat configuration — the ``assistants`` head row (#211).

    The **mutable head** / working definition (ADR-0011 §1): the three inputs the
    chat runtime already consumes (``instructions`` → system prompt,
    ``tool_allowlist`` → the CC-A allowed-tool set, ``knowledge_scope`` → the
    retrieval filter) plus a ``model`` default, an accountable ``owner_id`` +
    a ``backup_owner_id`` (required before publish), an ``autonomy_level``, and a
    lifecycle ``status``. Tenant- and owner-scoped (INV-1/INV-2): a caller sees
    only their own (or granted) assistants; a cross-tenant/non-owned id is 404.
    ``current_version`` is the published head version number (``None`` while never
    published) — a projection the service fills, not a stored column.
    ``effective_autonomy`` is the assistant's autonomy after the tenant admin cap is
    applied (``min(autonomy_level, tenant cap)``, issue #218) — also a projection the
    service fills (``None`` until filled), so the library/run detail can show how far
    the assistant may *actually* act versus its configured level.

    **Library governance (E6-6/E6-8, issue #217 — an orthogonal admin axis).**
    ``certification_state`` (an admin's certify/deprecate verdict),
    ``featured`` (an admin's library pin), ``category`` (a library grouping label),
    and ``disabled_at`` (when an admin disabled it — set in lockstep with
    ``status=disabled`` so the existing run/chat/schedule "only a published
    assistant may start" gate blocks a disabled assistant, INV-8). ``owner_orphaned``
    is a **projection** (not stored): whether the owner is no longer a member of the
    tenant, so the library can flag an abandoned assistant for admin reassignment.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    backup_owner_id: UUID | None
    name: str
    description: str | None
    instructions: str | None
    model: str | None
    knowledge_scope: KnowledgeScope
    tool_allowlist: tuple[str, ...]
    autonomy_level: AutonomyLevel
    status: AssistantStatus
    certification_state: CertificationState
    featured: bool
    category: str | None
    disabled_at: datetime | None
    created_at: datetime
    updated_at: datetime
    current_version: int | None = None
    effective_autonomy: AutonomyLevel | None = None
    owner_orphaned: bool = False


@dataclass(frozen=True, slots=True)
class AssistantVersion:
    """An immutable published snapshot — an ``assistant_versions`` row (#211).

    Write-once (append-only): the full frozen definition a session/run pins to
    (ADR-0011 §1). ``config`` is the complete assistant config at publish time; a
    rollback creates a **new** version whose ``config`` copies a prior one — history
    is never mutated or deleted. ``author_id`` is who published (or rolled back to
    create) it; ``notes``/``diff_summary`` are advisory release metadata.
    """

    id: UUID
    tenant_id: UUID
    assistant_id: UUID
    version: int
    author_id: UUID | None
    config: dict[str, object]
    notes: str | None
    diff_summary: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Secret:
    """One stored credential — the full ``secrets`` row (issue #209).

    Tenant- and owner-scoped (INV-1/§2.2). **No field holds plaintext**: the
    credential lives only as ``ciphertext`` + ``nonce`` under ``key_version``
    (envelope encryption, ``app.core.crypto``); ``hint`` is a non-reversing masked
    tail (e.g. the last four characters) for the UI. This full entity — including
    the ciphertext bytes — is returned by the repository *inside the service
    only*; the service hands callers the plaintext-free :class:`SecretRef` for
    metadata/list, and decrypts to a bare ``str`` solely for an in-process
    adapter's ``get_secret_plaintext`` (never a router).
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    name: str
    kind: SecretKind
    ciphertext: bytes
    nonce: bytes
    key_version: int
    hint: str
    created_by: UUID | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class SecretRef:
    """The plaintext-free projection of a secret (issue #209 — the safe shape).

    What ``store_secret`` returns and ``list_secrets`` yields: identity +
    metadata + the masked ``hint``, and **never** the value, the ciphertext, or
    the nonce. This is the only secret shape any HTTP surface may serialize (AC-1,
    AC-3); the plaintext is reachable exclusively through the service's internal
    ``get_secret_plaintext`` for in-process adapters.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    name: str
    kind: SecretKind
    hint: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class Tenant:
    """A customer boundary. The root of every isolation predicate (INV-1)."""

    id: UUID
    name: str
    created_at: datetime
    updated_at: datetime
    # Per-tenant override of the chat agent's tool-use-turn budget (issue #148).
    # ``None`` ⇒ use the system default (``Settings.chat_max_tool_turns``); when
    # set it caps how many tool-calling turns the answer runtime may take before
    # it forces a final synthesis (1–50). A tenant admin configures it.
    max_tool_turns: int | None = None
    # Per-tenant application logo (object-store key); ``None`` ⇒ the default brand
    # mark. A tenant admin uploads it (admin branding); the shell renders it via a
    # presigned GET URL delivered on ``GET /auth/me``.
    logo_key: str | None = None
    # Ordered turn-failover model ids (ADR-0016 §4, #413): when an answer's model
    # exhausts its bounded retry budget on transient provider faults, the runtime
    # fails over down this list. ``None``/empty ⇒ no fallback (pre-#413 behavior).
    # Admin-configured; each id validated like a send-path model id at write time.
    fallback_models: list[str] | None = None
    # Per-tenant approval posture override (ADR-0044, #501); ``None`` inherits deployment floor.
    approval_mode: str | None = None


@dataclass(frozen=True, slots=True)
class User:
    """A local, SSO, or SCIM-provisioned principal bound to one tenant (ADR-0043)."""

    id: UUID
    tenant_id: UUID
    email: str
    password_hash: str | None
    roles: tuple[Role, ...]
    created_at: datetime
    updated_at: datetime
    # Per-user profile avatar (object-store key); ``None`` ⇒ the shell renders the
    # initials fallback. The user manages their own; the shell reads a presigned GET
    # URL delivered on ``GET /auth/me`` (mirrors the tenant ``logo_key``, but per-user).
    avatar_key: str | None = None
    # Identity attestation for connector-ACL mapping (ADR-0019 §2 / ADR-0043 §5):
    # set by a tenant admin's audited attest action, connector OAuth, verified
    # IdP SSO, or SCIM. ``None`` = unattested.
    email_attested_at: datetime | None = None
    email_attested_by: UUID | None = None
    email_attestation_source: EmailAttestationSource | None = None
    # Enterprise federation & lifecycle fields (ADR-0043 §1/§5/§6/§7):
    # ``is_active=False`` fails closed on login, refresh, bearer verification, and
    # ACL/group resolution; ``token_version`` monotonically increments on
    # deactivation/revocation so pre-existing access JWTs fail closed immediately.
    auth_source: AuthSource = AuthSource.LOCAL
    is_active: bool = True
    deprovisioned_at: datetime | None = None
    token_version: int = 1
    is_break_glass: bool = False
    scim_external_id: str | None = None
    display_name: str | None = None


class GroupKind(str, enum.Enum):
    """Whether a group is admin-authored, derived system, or SCIM-synced (ADR-0022/0043).

    ``USER`` groups are created, named, populated and deleted by an admin.
    ``SYSTEM`` is the single per-tenant "All members" group that expresses
    tenant-wide visibility: it cannot be renamed, deleted or explicitly
    populated, and it has **no membership rows** — every active user in the
    tenant belongs to it by derivation.
    ``EXTERNAL`` groups are synchronized via SCIM 2.0 from an enterprise IdP
    (ADR-0043 §6): their membership is SCIM-authoritative (manual Admin UI edits
    refused 409) and feeds mirrored connector ACL expansion (``group:<uuid>``).
    """

    USER = "user"
    SYSTEM = "system"
    EXTERNAL = "external"


@dataclass(frozen=True, slots=True)
class Group:
    """A tenant-scoped set of users (ADR-0022 §1, ADR-0043 §6).

    A group confers nothing by itself — it makes a ``grants`` row whose
    ``principal_type`` is :attr:`GrantPrincipalType.GROUP` apply to its members,
    and for active non-stale ``EXTERNAL`` groups it widens ``AllowSet.acl_principals``
    with ``group:<id>`` for mirrored connector ACLs (ADR-0019 / ADR-0043 §6).
    :class:`Role` still decides what a user may *do*; a group only widens what
    they may *see*.
    """

    id: UUID
    tenant_id: UUID
    name: str
    kind: GroupKind
    created_at: datetime
    updated_at: datetime
    created_by: UUID | None = None
    external_id: str | None = None
    external_email: str | None = None
    external_synced_at: datetime | None = None
    sync_stale: bool = False

    @property
    def is_system(self) -> bool:
        """True for the tenant's derived "All members" group (immutable)."""
        return self.kind is GroupKind.SYSTEM

    @property
    def is_external(self) -> bool:
        """True for an IdP/SCIM-synchronized group (membership is SCIM-authoritative)."""
        return self.kind is GroupKind.EXTERNAL


@dataclass(frozen=True, slots=True)
class ScimToken:
    """A per-tenant SCIM 2.0 bearer token record (ADR-0043 §6).

    Only the SHA-256 ``token_hash`` and non-secret display ``token_prefix`` are
    persisted; the raw secret is returned once at minting and never stored.
    Strictly separated from user access JWTs (INV-4).
    """

    id: UUID
    tenant_id: UUID
    name: str
    token_prefix: str
    token_hash: str
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    created_by: UUID | None
    revoked_by: UUID | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class GroupMember:
    """One user's membership of one :class:`Group` (ADR-0022 §1).

    Only ever exists for :attr:`GroupKind.USER` groups — the system group's
    membership is derived, never stored.
    """

    id: UUID
    tenant_id: UUID
    group_id: UUID
    user_id: UUID
    added_at: datetime
    added_by: UUID | None = None


@dataclass(frozen=True, slots=True)
class RefreshToken:
    """A rotating, revocable refresh-token record (spec 0004 §2.3, ADR-0045 §3.2).

    The opaque token itself is never stored — only its hash (``token_hash``), so
    a DB leak does not yield usable tokens. ``revoked_at`` set ⇒ unusable
    (logout or rotation); ``expires_at`` caps its lifetime. One row per issued
    token; refresh rotates by revoking the presented row and issuing a new one.

    ``client_kind`` separates web cookie sessions (``"web"``) from native
    desktop sessions (``"desktop"``) so cross-surface token presentation fails
    closed. Native tokens also carry ``device_id`` and ``token_family_id`` for
    per-device binding and rotation replay family revocation.
    """

    id: UUID
    tenant_id: UUID
    user_id: UUID
    token_hash: str
    expires_at: datetime
    created_at: datetime
    revoked_at: datetime | None = None
    client_kind: str = "web"
    device_id: str | None = None
    token_family_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class NativeAuthCode:
    """A single-use, short-lived OAuth2 PKCE (S256) authorization code (ADR-0045 §3.2).

    Only the SHA-256 hash of the raw code is persisted. Codes are bound to
    ``(tenant_id, user_id, device_id, redirect_uri, code_challenge)`` and expire
    within 60 seconds.
    """

    id: UUID
    tenant_id: UUID
    user_id: UUID
    code_hash: str
    code_challenge: str
    code_challenge_method: str
    redirect_uri: str
    device_id: str
    expires_at: datetime
    created_at: datetime
    consumed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Collection:
    """A folder grouping a user's documents. Ownership-bearing (spec 0004 §2.2)."""

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    name: str
    description: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class Document:
    """An uploaded file. Ownership-bearing; ingested into ``chunks`` (#21).

    The mirrored-ACL surface (ADR-0019 §2/§3, spec 0004 §2.2) is additive:
    ``acl_enforced=False`` (uploads, ``web``) keeps the owner-or-grant model;
    ``acl_enforced=True`` (managed connectors) makes retrieval require a fresh
    mirrored-principal intersection and nothing else. ``external_id`` is the
    provider's stable id (identity-based reconcile); ``acl_scope_ids`` is the
    container scope chain the §3 cascade stale-stamp matches on.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    collection_id: UUID
    filename: str
    mime_type: str
    size_bytes: int
    storage_key: str
    status: DocumentStatus
    error: str | None
    created_at: datetime
    updated_at: datetime
    acl_enforced: bool = False
    acl_principals: tuple[str, ...] | None = None
    acl_synced_at: datetime | None = None
    acl_scope_ids: tuple[str, ...] | None = None
    external_id: str | None = None
    source_text: str | None = None
    source_locations: tuple[SourceLocation, ...] = ()
    ingestion_metadata: dict[str, object] | None = None
    title: str | None = None
    source_path: str | None = None
    source_modified_at: datetime | None = None
    discovery_metadata: dict[str, object] | None = None
    ingestion_attempts: int = 0
    ingestion_failure: dict[str, object] | None = None
    kind: DocumentKind = DocumentKind.DOCUMENT
    duration_ms: int | None = None
    transcript_language: str | None = None
    transcription_model: str | None = None

    @property
    def ingestion_outcome(self) -> ExtractionOutcome | None:
        value = (self.ingestion_metadata or {}).get("ingestion_outcome")
        return ExtractionOutcome(str(value)) if value is not None else None

    @property
    def ingestion_fingerprint(self) -> dict[str, object] | None:
        value = (self.ingestion_metadata or {}).get("ingestion_fingerprint")
        return cast(dict[str, object], value) if isinstance(value, dict) else None


@dataclass(frozen=True, slots=True)
class DocumentUpload:
    """Server-private direct-multipart session.

    ``provider_upload_id`` and ``storage_key`` deliberately exist only on this
    domain/persistence object; wire projections omit both (spec 0008 §2/§6).
    """

    id: UUID
    tenant_id: UUID
    document_id: UUID
    owner_id: UUID
    collection_id: UUID
    filename: str
    mime_type: str
    size_bytes: int
    storage_key: str
    provider_upload_id: str
    state: DocumentUploadState
    part_size_bytes: int
    part_count: int
    expires_at: datetime
    created_at: datetime
    updated_at: datetime
    last_modified_at: datetime | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TranscriptSpeaker:
    """One file-local diarizer identity and optional contextual name."""

    id: UUID
    tenant_id: UUID
    document_id: UUID
    speaker_id: str
    display_name: str | None
    name_status: str
    name_confidence: float | None
    name_method: str | None
    evidence_segment_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    """One ordered diarized turn on the original media timeline."""

    id: UUID
    tenant_id: UUID
    document_id: UUID
    ordinal: int
    speaker_id: str
    start_ms: int
    end_ms: int
    char_start: int
    char_end: int
    text: str
    confidence: float | None


@dataclass(frozen=True, slots=True)
class TranscriptionCheckpoint:
    """Paid, normalized provider-chunk output persisted before embedding."""

    id: UUID
    tenant_id: UUID
    document_id: UUID
    chunk_index: int
    model: str
    start_ms: int
    end_ms: int
    language: str | None
    words: tuple[dict[str, object], ...]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class Source:
    """A connected external source ingested by a connector (ADR-0009 §4).

    Tenant- and owner-scoped, deny-by-default: only the adding user (within
    their tenant) can retrieve what a source ingests (INV-1/INV-2). ``type`` is
    the connector name (e.g. ``web``); ``config`` is the connector's opaque,
    portable JSON (e.g. ``{"url": ..., "mode": ...}``). ``status`` tracks the
    sync lifecycle; ``indexed_count`` is how many documents the last sync
    produced, ``last_error`` the failure detail. Ingested ``documents`` link
    back via ``source_id``; deleting a source removes them (and the auto-created
    backing collection when it holds nothing else) via the sources service — see
    :meth:`~app.services.sources_service.SourcesService.delete`.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    type: str
    config: dict[str, object]
    status: SourceStatus
    indexed_count: int
    last_synced_at: datetime | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    # Managed-connector OAuth surface (ADR-0019 §1; null/0 for `web` sources).
    # ``auth_secret_ref`` points at the CC-C vault row holding the refresh token
    # (never the token itself); ``connect_generation`` is the monotonic per-source
    # flow counter the callback compares against; ``connected_account`` is
    # provider-account metadata ({"email": ...}) — never token material;
    # ``sync_cursor`` is the incremental-sync resume point (ADR-0019 §3).
    auth_secret_ref: UUID | None = None
    connect_generation: int = 0
    connected_account: dict[str, object] | None = None
    sync_cursor: str | None = None
    # ACL-mirror health (ADR-0019 §2, F-CB-2): last mirrored-ACL refresh + the
    # unmapped-document count the wire's GdriveSource surface reports.
    acl_synced_at: datetime | None = None
    unmapped_acl_count: int | None = None
    # ADR-0019 §3's durable full-resync-required state. An
    # ``integrity=incomplete`` page stale-stamps EVERY mirrored document of the
    # source, and only a full re-examination can restore them — so the
    # requirement is **sticky**: it survives a crash and outlives any number of
    # incremental retries (a page-level retry can never satisfy a source-wide
    # stamp), and only a completed full sync clears it. Internal sync state,
    # not a wire field.
    acl_resync_required: bool = False
    # Per-source sync lease (#476/#898): internal worker-ownership state, not a
    # wire field. ``sync_lease_id`` identifies the active worker run and
    # ``sync_lease_expires_at`` is when an unrenewed lease lapses.
    sync_lease_id: UUID | None = None
    sync_lease_expires_at: datetime | None = None

    def is_sync_stale(self, *, now: datetime, lease_seconds: int) -> bool:
        """Whether a ``syncing`` source is stale and eligible for recovery (#898).

        A ``syncing`` source is stale when either:

        * a worker claimed the row lease (``sync_lease_id`` set) and the lease
          has expired (``sync_lease_expires_at <= now``) or lacks an expiry; or
        * no worker has claimed a lease (``sync_lease_id`` is ``None``, e.g.
          after manual ``POST /sources/{id}/sync`` before a worker picks up the
          message) and the row has sat untouched for at least ``lease_seconds``.

        A source with a live lease (``sync_lease_expires_at > now``) or a
        freshly enqueued unclaimed row is active, not stale. Naive datetimes
        (SQLite) are normalized to UTC before comparing.
        """
        if self.status is not SourceStatus.SYNCING:
            return False
        current = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
        if self.sync_lease_id is not None:
            if self.sync_lease_expires_at is None:
                return True
            expires = (
                self.sync_lease_expires_at.replace(tzinfo=UTC)
                if self.sync_lease_expires_at.tzinfo is None
                else self.sync_lease_expires_at.astimezone(UTC)
            )
            return expires <= current
        updated = (
            self.updated_at.replace(tzinfo=UTC)
            if self.updated_at.tzinfo is None
            else self.updated_at.astimezone(UTC)
        )
        return updated <= current - timedelta(seconds=lease_seconds)


@dataclass(frozen=True, slots=True)
class McpServer:
    """A registered remote MCP server — the full ``mcp_servers`` row (ADR-0012 §5).

    Tenant- and owner-scoped, deny-by-default: only the registering user (within
    their tenant) can retrieve/manage it (INV-1/INV-2). ``transport`` is the remote
    transport (``streamable_http``/``sse`` — stdio is impossible by type);
    ``endpoint_url`` is the https endpoint (SSRF-checked on register and every
    connect). ``auth_secret_ref`` is the id of a CC-C secret (a ``SecretRef.id``
    stringified) — **never the credential itself**; ``None`` for an anonymous
    server. ``secret_hint`` is the masked tail projected from that secret for the
    UI (also never the value). ``status`` tracks the health lifecycle;
    ``last_health_at`` is the last successful probe, ``last_error`` the last safe
    failure reason; ``discovered_tools`` is the last ``list_tools()`` snapshot
    (names + schemas + read-only annotations), stored as portable JSON.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    name: str
    transport: str
    endpoint_url: str
    auth_secret_ref: str | None
    enabled: bool
    status: McpServerStatus
    last_health_at: datetime | None
    last_error: str | None
    discovered_tools: list[dict[str, object]]
    secret_hint: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class LlmProvider:
    """A registered per-tenant LLM provider — the full ``llm_providers`` row.

    Tenant- and owner-scoped, deny-by-default: only the registering admin (within
    their tenant) can retrieve/manage it (INV-1/INV-2). ``provider_type`` is the
    API shape (``openai_compatible``); ``base_url`` is the provider's OpenAI-
    compatible API root (SSRF-checked on register and every discovery). The API key
    is **never** on this row — it lives in the CC-C secrets vault; ``api_key_secret_ref``
    is the id of that secret (a ``SecretRef.id`` stringified), ``None`` for an
    anonymous provider, and ``secret_hint`` is the masked tail projected from it for
    the UI (also never the value). ``status`` tracks the discovery lifecycle;
    ``last_discovery_at`` is the last successful discovery, ``last_error`` the last
    safe failure reason; ``discovered_models`` is the last ``GET /models`` snapshot
    (a list of ``{"id": str, "label": str | None}``), stored as portable JSON.

    This is the model-catalog foundation only: nothing here surfaces a provider in
    the chat picker or routes a completion — that is a follow-up PR.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    name: str
    provider_type: str
    base_url: str
    api_key_secret_ref: str | None
    secret_hint: str | None
    enabled: bool
    status: LlmProviderStatus
    last_discovery_at: datetime | None
    last_error: str | None
    discovered_models: list[dict[str, object]]
    created_at: datetime
    updated_at: datetime
    # Evidence-based validation (spec 0029, migration 0050). ``secret_hint``
    # above is vault-internal and is never projected to the wire or audit.
    validation_checks: list[dict[str, object]] = field(default_factory=list)
    last_error_code: str | None = None
    validated_at: datetime | None = None
    validation_grandfathered: bool = False
    validation_result: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class TenantToolPolicy:
    """An admin's per-tenant override of one tool's governance (issue #223).

    One row of the ``tenant_tool_policy`` table: is ``tool_name`` ``enabled`` for
    the tenant, and does an invocation still ``requires_approval``. Tenant-scoped
    (INV-1); ``updated_by`` is the admin who last set it (may be ``None`` if that
    user was later deprovisioned — the override outlives them). Absence of a row
    (not represented here) means the tool's built-in default applies — the
    deny-by-default rule the service and the approval gate enforce.
    """

    id: UUID
    tenant_id: UUID
    tool_name: str
    enabled: bool
    requires_approval: bool
    updated_by: UUID | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TenantSandboxPolicy:
    """An admin's per-tenant policy for the code-execution sandbox (issue #233).

    One row of the ``tenant_sandbox_policy`` table: is code execution ``enabled`` for
    the tenant, the package allow/deny lists, the outbound egress posture
    Compatibility fields from ADR-0013 retain egress/runtime/quota values, but ADR-0020
    reusable sessions enforce fixed offline execution and no automatic caps.
    Tenant-scoped (INV-1); ``updated_by`` is the admin who last set it (may be ``None``
    if that user was later deprovisioned — the policy outlives them). Absence of a row
    (not represented here) means code execution stays DISABLED for the tenant — the
    deny-by-default rule the enforcement path enforces. The stored caps are CEILINGS
    the enforcement path clamps to the deploy-wide ``SANDBOX_*`` config (a per-tenant
    value only ever narrows, never widens).
    """

    id: UUID
    tenant_id: UUID
    enabled: bool
    allowed_packages: tuple[str, ...]
    denied_packages: tuple[str, ...]
    egress_allowed: bool
    egress_allowlist: tuple[str, ...]
    max_runtime_s: int
    max_memory_mb: int
    daily_runtime_cap_s: int
    max_concurrency: int
    updated_by: UUID | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TenantAutonomyPolicy:
    """An admin's per-tenant autonomy cap (issue #218).

    One row of the ``tenant_autonomy_policy`` table: the maximum
    :class:`AutonomyLevel` any assistant in the tenant may effectively run at
    (``max_autonomy``). Tenant-scoped (INV-1); ``updated_by`` is the admin who last
    set it (may be ``None`` if that user was later deprovisioned — the cap outlives
    them). Absence of a row (not represented here) means **no ceiling** — an
    assistant runs at its own configured level (the permissive default, mirroring
    how the tool/sandbox policies fall back to their built-in defaults). An
    assistant's EFFECTIVE autonomy is ``min(assistant.autonomy_level, max_autonomy)``,
    enforced at publish time and at run time.
    """

    id: UUID
    tenant_id: UUID
    max_autonomy: AutonomyLevel
    updated_by: UUID | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class Chunk:
    """A retrievable passage of a document, with its embedding in-row.

    The ``embedding`` lives beside ``tenant_id`` (and the document FK) so
    permission-aware retrieval is one ``WHERE`` clause (backend/AGENTS.md, spec
    0004 §4). ``char_start``/``char_end`` carry the source span for citations
    (CC-11). The vector is exposed as a plain ``list[float]`` — no pgvector type
    crosses the boundary.
    """

    id: UUID
    tenant_id: UUID
    document_id: UUID
    ord: int
    text: str
    embedding: tuple[float, ...] | None
    char_start: int
    char_end: int
    created_at: datetime
    source_locations: tuple[SourceLocation, ...] = ()
    time_start_ms: int | None = None
    time_end_ms: int | None = None
    transcript_segment_id: UUID | None = None
    speaker_id: str | None = None
    speaker_name: str | None = None
    embedding_fingerprint: str | None = None


@dataclass(frozen=True, slots=True)
class ChatSession:
    """A conversation thread. Ownership-bearing (spec 0004 §2.2).

    ``assistant_id``/``assistant_version_id`` are the optional assistant pin
    (ADR-0011 §1): a session started from an assistant records both the assistant
    and the exact published version it ran, so the transcript is reproducible after
    the assistant is edited/rolled back. Both ``None`` ⇒ ad-hoc chat (the default,
    unchanged path) — **unless** ``assistant_bound`` is set: the FKs are
    ``ON DELETE SET NULL``, so deleting an assistant would otherwise erase the
    only evidence the session was ever governed by one. The non-FK bound marker
    survives that deletion so the send path can fail closed (#581) instead of
    silently continuing as unrestricted ad-hoc chat.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    title: str
    model: str
    created_at: datetime
    updated_at: datetime
    assistant_id: UUID | None = None
    assistant_version_id: UUID | None = None
    assistant_bound: bool = False
    fork_origin_session_id: UUID | None = None
    fork_origin_message_id: UUID | None = None
    fork_source_document_ids: tuple[UUID, ...] | None = None


class HomeLayout(str, enum.Enum):
    """The account's optional Home layout selection."""

    ASK_RESUME = "ask_resume"
    START_TASK = "start_task"
    TEAM_WORKSPACE = "team_workspace"


@dataclass(frozen=True, slots=True)
class UserPreferences:
    """A user's account preferences (spec 0005). One row per user, created lazily
    on the first write — a fresh user has none, and the service then returns the
    implicit server-default state (``default_model`` ``None``). Tenant-scoped."""

    id: UUID
    tenant_id: UUID
    user_id: UUID
    default_model: str | None
    # A per-user free-text instruction prepended to the chat system prompt; ``None``
    # ⇒ none. Composed before the grounding contract at chat time (INV-3 preserved).
    custom_instructions: str | None
    created_at: datetime
    updated_at: datetime
    home_layout: HomeLayout | None = None
    # Per-user narrowing approval posture override (ADR-0044, #501); ``None`` inherits tenant floor.
    approval_mode: str | None = None


@dataclass(frozen=True, slots=True)
class SavedSearch:
    """A saved ``/search`` query + its optional filters (spec 0005, epic #144).

    Ownership-bearing (spec 0004 §2.2): a caller only ever sees their own.
    ``query`` + ``collection_id`` / ``source`` / ``type`` capture exactly what
    ``/search`` accepts, so applying one re-runs the same search.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    name: str
    query: str
    collection_id: UUID | None
    source: str | None
    type: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RecentSearch:
    """A recent ``/search`` query the caller ran (spec 0005, epic #144).

    The wire projection: the display query + when it was last used. De-duplicated
    per ``(tenant, user, normalized query)`` and capped per user by the repository.
    """

    query: str
    last_used_at: datetime


@dataclass(frozen=True, slots=True)
class Message:
    """One turn in a chat session. Assistant turns may carry citations."""

    id: UUID
    tenant_id: UUID
    session_id: UUID
    role: MessageRole
    content: str
    model: str | None
    created_at: datetime
    # The clarifying question this assistant turn ended with, if any
    # (spec 0006 #429); None for every other turn.
    question: AskUserQuestion | None = None
    #: Immutable prompt dependencies, independent of deletable citations.
    source_document_ids: tuple[UUID, ...] | None = None
    #: How the turn ended (#574): "cancelled" for a stopped partial, else None.
    finish_reason: str | None = None
    #: Recall-only projection of stored name mentions, captured before text processing.
    mentioned_document_ids: tuple[UUID, ...] = ()
    #: Server ceiling that ended research; prose is built from the central table.
    limit_kind: AnswerLimitKind | None = None


@dataclass(frozen=True, slots=True)
class Citation:
    """A passage-level reference from an assistant message (INV-3).

    Points at a ``chunk`` the caller was permitted to retrieve, with the span
    within it. ``char_start``/``char_end`` are message-relative offsets the UI
    renders as a clickable reference (contracts/openapi.yaml Citation).
    """

    id: UUID
    tenant_id: UUID
    message_id: UUID
    chunk_id: UUID
    char_start: int
    char_end: int
    score: float | None
    created_at: datetime
    time_start_ms: int | None = None
    time_end_ms: int | None = None
    transcript_segment_id: UUID | None = None
    speaker_id: str | None = None
    speaker_name: str | None = None


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """One append-only product-audit record (spec 0004 §2.4).

    Required fields per §2.4; ``metadata`` carries event-specific extras
    (query hash, retrieved document ids, model id, citation count for
    ``retrieval.query``/``answer.generated``). The table grants the app role no
    ``UPDATE``/``DELETE`` (enforced in the migration) — append-only by design.
    """

    id: UUID
    tenant_id: UUID
    actor_id: UUID | None
    action: str
    resource_type: str
    resource_id: str | None
    outcome: AuditOutcome
    request_id: str | None
    #: Where the action came from — client / system / unknown (#546). Required on
    #: every event; `source_ip` is set exactly when this is `client`.
    source_origin: str
    source_ip: str | None
    metadata: dict[str, object] = field(default_factory=dict)
    ts: datetime = field(default_factory=lambda: datetime.min)


@dataclass(frozen=True, slots=True)
class Artifact:
    """A file an agent/run produced — the ``artifacts`` table row (issue #208).

    Distinct from a user-uploaded :class:`Document`: this is the persistence seam
    for the file-writing tool and the code sandbox's output files (CC-12). Tenant-
    and owner-scoped, deny-by-default (spec 0004 §2.1/§2.2, INV-1/INV-2): a
    caller sees only their own artifacts (plus any explicitly granted). Immutable
    — a new version is a new row (no ``updated_at``). ``produced_by`` records the
    write origin and pins which nullable link id is set (``session_id`` /
    ``run_id`` / ``tool_invocation_id``). ``storage_key`` is the tenant-prefixed,
    content-addressed object key under the ``artifacts/`` prefix
    (:mod:`app.storage.keys`); ``sha256`` is that content address.
    ``retention_expires_at`` (nullable = keep) is when a janitor may purge it.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    produced_by: ArtifactProducedBy
    filename: str
    mime_type: str
    size_bytes: int
    storage_key: str
    sha256: str
    created_at: datetime
    session_id: UUID | None = None
    run_id: UUID | None = None
    tool_invocation_id: UUID | None = None
    retention_expires_at: datetime | None = None
    code_run_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Grant:
    """An explicit access grant — the ``grants`` table row (spec 0004 §2.2, CC-1).

    Records that ``principal`` (MVP: a user, ``principal_type=user`` +
    ``principal_id``) may access ``resource`` (a ``collection`` or ``document``,
    by id) the requester does not own, at ``role`` (MVP: ``viewer``). The
    retrieval permission filter widens to admit a row whose owner is the requester
    **or** for which such a grant exists (INV-2); a collection grant cascades to
    its documents. Tenant-scoped (INV-1): a grant only ever applies within its own
    tenant. ``granted_by`` is the owner/admin who created it (audited).
    """

    id: UUID
    tenant_id: UUID
    resource_type: GrantResourceType
    resource_id: UUID
    principal_type: GrantPrincipalType
    principal_id: UUID
    role: GrantRole
    granted_by: UUID | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ToolInvocation:
    """One governed tool-call record — the ``tool_invocations`` table row (CC-7 #207).

    The durable trace of a single tool invocation through the governed registry
    (issue #207 §4): which tool ran in which session, for which assistant message,
    whether it succeeded, and how long it took. Written **per invocation** — a
    governance denial (off-allow-list / unapproved) and a tool failure are recorded
    too, with ``ok=False`` + the ``error`` code — so the trace never has a silent
    gap (feeds the WS trace now and AgentOps analytics later, E14).

    Tenant-scoped (INV-1). ``args_hash`` is a stable non-reversible hash of the
    call arguments (not the raw args — same discipline as the audit query hash,
    spec 0004 §2.4) so a reviewer can correlate identical calls without storing
    potentially sensitive argument text. ``run_id`` is reserved for a future
    multi-step agent-run grouping; the MVP leaves it ``None``.
    """

    id: UUID
    tenant_id: UUID
    session_id: UUID | None
    message_id: UUID | None
    tool_name: str
    args_hash: str
    ok: bool
    error: str | None
    duration_ms: int
    # Short, user-safe result line from OUR tool handler ("3 passages",
    # "13 documents") for the thread trace (#377); never raw args/payloads.
    result_summary: str | None = None
    # Per-message arrival order (#397) — the real oldest-first key; created_at
    # is the transaction timestamp, so same-turn rows tie on it.
    ordinal: int = 0
    run_id: UUID | None = None
    created_at: datetime = field(default_factory=lambda: datetime.min)


@dataclass(frozen=True, slots=True)
class LlmUsageRecord:
    """Per-answer LLM token/cache accounting — the ``llm_usage`` table row (#409).

    One record per produced answer, summing token usage across every completion
    turn of the answer's loop, including the provider cache accounting
    (``cached_prompt_tokens`` served from the provider's prompt cache,
    ``cache_write_tokens`` written into it — ADR-0016 §2.6). The substrate the
    cache-hit KPI, AgentOps analytics (#300), credit budgets, and sub-agent
    budgets (ADR-0018) read. Tenant-scoped (INV-1). ``model`` is the id the
    caller requested (matches ``Message.model``); ``run_id`` is reserved for
    headless-run / sub-agent grouping.
    """

    id: UUID
    tenant_id: UUID
    session_id: UUID | None
    # The answer this route scope belongs to (#413): the pre-minted assistant
    # message id, set on every scope — message-bearing or not. Not an FK.
    answer_id: UUID | None
    message_id: UUID | None
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_prompt_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: Decimal | None = None
    unpriced_calls: int = 0
    # Final-turn window occupancy (#434 NEW-1); None ⇒ unknown (legacy row /
    # provider reported no usage) — readers fall back to prompt_tokens.
    context_prompt_tokens: int | None = None
    run_id: UUID | None = None
    created_at: datetime = field(default_factory=lambda: datetime.min)


@dataclass(frozen=True, slots=True)
class LlmUsageTotals:
    """Summed ``llm_usage`` accounting for one chat session (spec 0007 #429).

    ``answers`` is how many usage rows (produced answers) the sums cover. All
    zero for a session with no answers yet — an honest empty meter, never an
    error.
    """

    answers: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_prompt_tokens: int
    cache_write_tokens: int


@dataclass(frozen=True, slots=True)
class RunError:
    """A typed run failure / escalation reason — the ``runs.error`` jsonb (ADR-0015 §2).

    Never a raw vendor string (the runtime's opaque-error rule): ``code`` is a
    stable machine-readable reason (e.g. ``model_unavailable``, ``ambiguous``,
    ``tool_failed``) and ``message`` a human line for the owner's inbox. Present
    only on ``failed`` / ``escalated`` runs; the contract ``RunError`` shape.
    """

    code: str
    message: str

    def to_dict(self) -> dict[str, object]:
        return {"code": self.code, "message": self.message}

    @classmethod
    def from_dict(cls, raw: object) -> RunError | None:
        """Rebuild from a stored jsonb blob (``None`` / malformed ⇒ ``None``)."""
        if not isinstance(raw, dict):
            return None
        code = raw.get("code")
        message = raw.get("message")
        if not isinstance(code, str) or not isinstance(message, str):
            return None
        return cls(code=code, message=message)


@dataclass(frozen=True, slots=True)
class Run:
    """One execution of an assistant — scheduled or manual — the ``runs`` row (ADR-0015 §2).

    Tenant- and owner-scoped (INV-1/INV-2): a run in another tenant or owned by
    another user is a 404 (existence non-disclosure). It pins the exact
    ``assistant_version_id`` executed so a run is reproducible after the assistant
    is edited (E1 versioning). ``status`` walks the :class:`RunStatus` state
    machine; a headless run persists its cited answer through the *same* messages
    /citations chain (``message_id`` links it), so INV-3 holds identically to
    interactive chat. ``id`` doubles as the WS ``streamId`` for live attach
    (ADR-0015 §3). ``owner_id`` is the run's principal — retrieval runs *as* them.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    assistant_id: UUID
    assistant_version_id: UUID | None
    schedule_id: UUID | None
    session_id: UUID | None
    trigger: RunTrigger
    status: RunStatus
    inputs: dict[str, object]
    summary: str | None
    message_id: UUID | None
    error: RunError | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
    delivery_snapshot: ScheduleDelivery | None = None

    @property
    def is_terminal(self) -> bool:
        """True once the run has reached a terminal status (never transitions again)."""
        return self.status in _TERMINAL_RUN_STATUSES


@dataclass(frozen=True, slots=True)
class RunStep:
    """One ordered step of a run's persisted transcript — a ``run_steps`` row (ADR-0015 §2).

    The durable equivalent of a WS envelope: ``seq`` is monotonic per run (the
    same ordering guarantee as the WS ``seq``; ``(run_id, seq)`` is unique), and
    ``payload`` carries the envelope ``data`` typed per ``kind``. Reconstructs
    exactly what a live watcher would have seen for an unwatched run.
    """

    id: UUID
    tenant_id: UUID
    run_id: UUID
    seq: int
    kind: RunStepKind
    payload: dict[str, object]
    created_at: datetime


class RunDeliveryKind(str, enum.Enum):
    """How a completed run's output reached the owner (ADR-0015 §6, issue #238).

    ``INBOX`` = an immediate in-app inbox delivery on run completion (the T0/T1-safe
    default); ``DIGEST`` = a run rolled into a periodic in-app digest batch (a
    low-urgency run the schedule opted into a daily/weekly roll-up, so it does not
    ping the owner per fire). External channels (email/Slack) are deferred T2-ish
    egress (INV-7) — no kind here, by design.
    """

    INBOX = "inbox"
    DIGEST = "digest"


class RunDeliveryStatus(str, enum.Enum):
    """The lifecycle of one in-app run delivery (ADR-0015 §6, issue #238).

    ``PENDING`` = created, not yet surfaced to the owner (a run awaiting its digest
    batch); ``DELIVERED`` = visible in the owner's inbox (unread); ``READ`` = the
    owner opened it; ``FAILED`` = the delivery could not be produced (visible +
    retryable, never a silent drop — AC-3). A delivery walks
    ``PENDING`` → ``DELIVERED`` → ``READ`` (or ``FAILED`` on the produce path).
    """

    PENDING = "pending"
    DELIVERED = "delivered"
    READ = "read"
    FAILED = "failed"


# The terminal-for-reading statuses — a delivery the owner has already seen.
_READ_RUN_DELIVERY_STATUSES: frozenset[RunDeliveryStatus] = frozenset({RunDeliveryStatus.READ})


@dataclass(frozen=True, slots=True)
class RunDelivery:
    """One in-app delivery of a completed run's output — a ``run_deliveries`` row (#238).

    The persistence of "a completed scheduled run appears in the recipient's in-app
    inbox with a summary + a link to the run" (AC-1). Tenant- and owner-scoped
    (INV-1/§2.2): ``recipient_id`` is the owner the run ran *as* — a delivery in
    another tenant or addressed to another user is a 404 (existence non-disclosure).
    ``run_id`` links back to the full cited transcript (``GET /runs/{id}``);
    ``summary`` is the inbox line (the run's ``summary``); ``kind`` distinguishes an
    immediate inbox delivery from a digest-batched one; ``status`` walks the
    :class:`RunDeliveryStatus` machine. ``read_at`` stamps when the owner opened it.

    A **failed** delivery is a queryable row (``status=failed``), never a silent
    drop (AC-3) — the run itself still carries its terminal outcome, but the delivery
    surface records that its inbox notification could not be produced so it can be
    retried.
    """

    id: UUID
    tenant_id: UUID
    recipient_id: UUID
    run_id: UUID
    schedule_id: UUID | None
    kind: RunDeliveryKind
    status: RunDeliveryStatus
    summary: str | None
    created_at: datetime
    read_at: datetime | None = None

    @property
    def is_read(self) -> bool:
        """True once the owner has opened this delivery (never reverts)."""
        return self.status in _READ_RUN_DELIVERY_STATUSES


@dataclass(frozen=True, slots=True)
class Schedule:
    """A user-defined recurring run of a saved assistant — the ``schedules`` row (ADR-0015 §2).

    Tenant- and owner-scoped (INV-1/INV-2): a schedule in another tenant or owned by
    another user is a 404 (existence non-disclosure). ``owner_id`` is the run's
    **principal** — a fired run retrieves only what the owner could retrieve
    interactively (INV-2), the load-bearing security property of the epic.
    ``cadence`` (normalized to a canonical cron) + ``timezone`` (IANA) drive the
    DST-correct ``next_run_at`` (null while paused). ``enabled`` = firing; pausing
    sets it false and removes the derived RedBeat entry. ``last_run_at`` /
    ``last_status`` summarize the last fire for the list view.

    ``Cadence``/``ScheduleDelivery`` are imported from ``app.domain.scheduling`` /
    this module; the repository maps the stored jsonb ⇄ these.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    assistant_id: UUID
    cadence: Cadence
    timezone: str
    input_params: dict[str, object]
    delivery: ScheduleDelivery
    overlap_policy: OverlapPolicy
    enabled: bool
    next_run_at: datetime | None
    last_run_at: datetime | None
    last_status: RunStatus | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ResourceUsage:
    """Measured resource consumption for a finished code run (ADR-0013 §4, contract).

    Best-effort — a field is ``None`` when the runtime did not report it. Stored as
    the ``code_runs.resource_usage`` jsonb and projected to the contract
    ``ResourceUsage`` shape. ``output_bytes`` is the captured stdout+stderr size.
    """

    peak_memory_bytes: int | None = None
    cpu_time_ms: int | None = None
    max_pids: int | None = None
    output_bytes: int | None = None

    def to_dict(self) -> dict[str, object]:
        """Render to the stored jsonb (omitting ``None`` fields)."""
        raw: dict[str, object] = {}
        if self.peak_memory_bytes is not None:
            raw["peak_memory_bytes"] = self.peak_memory_bytes
        if self.cpu_time_ms is not None:
            raw["cpu_time_ms"] = self.cpu_time_ms
        if self.max_pids is not None:
            raw["max_pids"] = self.max_pids
        if self.output_bytes is not None:
            raw["output_bytes"] = self.output_bytes
        return raw

    @classmethod
    def from_dict(cls, raw: object) -> ResourceUsage | None:
        """Rebuild from a stored jsonb blob (``None`` / non-dict ⇒ ``None``)."""
        if not isinstance(raw, dict):
            return None

        def _int(key: str) -> int | None:
            value = raw.get(key)
            return value if isinstance(value, int) and not isinstance(value, bool) else None

        return cls(
            peak_memory_bytes=_int("peak_memory_bytes"),
            cpu_time_ms=_int("cpu_time_ms"),
            max_pids=_int("max_pids"),
            output_bytes=_int("output_bytes"),
        )


@dataclass(frozen=True, slots=True)
class SandboxSession:
    """One durable tenant/owner/chat-scoped reusable sandbox identity (ADR-0020)."""

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    chat_session_id: UUID
    generation: int
    status: SandboxSessionStatus
    image_digest: str
    created_at: datetime
    last_used_at: datetime
    closed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CodeRun:
    """One agent-authored sandbox code run — the ``code_runs`` row (ADR-0013 §4).

    Tenant- and owner-scoped (INV-1/INV-2): a run in another tenant or owned by
    another user is a 404 (existence non-disclosure). Records the exact ``code``
    executed (inspectable, E15-7/E6-5), the pinned ``image_digest`` actually used
    (reproducibility, E3-7), captured ``stdout``/``stderr``,
    the ``exit_code``, ``duration_ms``, and measured ``resource_usage``. ``status``
    walks the :class:`CodeRunStatus` machine; a crash writes a terminal
    (``failed``), never a stuck ``running`` (ADR-0013 §5). ``artifact_ids`` are the
    output files the run emitted, collected via CC-B (#208) and tenant-scoped like
    any artifact. ``trace_id`` links the run to the parent agent trace (E15-7). The
    exact ``code`` + input refs + image digest are enough to re-run it.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    status: CodeRunStatus
    code: str
    stdout: str
    stderr: str
    artifact_ids: list[UUID]
    requested_packages: tuple[str, ...]
    created_at: datetime
    session_id: UUID | None = None
    sandbox_session_id: UUID | None = None
    sandbox_generation: int | None = None
    run_id: UUID | None = None
    trace_id: UUID | None = None
    exit_code: int | None = None
    duration_ms: int | None = None
    resource_usage: ResourceUsage | None = None
    image_digest: str | None = None
    #: Selected Python runtime profile id (e.g. ``base`` or ``python-data-science``, #1067).
    runtime_profile: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    #: The install manifest the runner reported (#509) — what actually landed,
    #: transitive dependencies included. `requested_packages` above is only what the
    #: model asked for. ``None`` means the run predates the column, which is a
    #: different fact from an empty tuple ("this run installed nothing").
    resolved_packages: tuple[dict[str, str], ...] | None = None
    #: The enforced bounds this run was admitted under (#589) — deployment
    #: ceilings narrowed by tenant policy, with per-field source. ``None``
    #: predates the column (migration 0051).
    effective_limits: dict[str, object] | None = None
    #: Why the run ended (#589): ``completed``, a denial reason code, or a
    #: ``sandbox_limit_*`` code when a bound terminated it.
    termination_reason: str | None = None
    message_id: UUID | None = None
    tool_invocation_id: UUID | None = None
    output_capture_status: SandboxOutputCaptureStatus | None = None

    @property
    def is_terminal(self) -> bool:
        """True once the run has reached a terminal status (never transitions again)."""
        return self.status in _TERMINAL_CODE_RUN_STATUSES


@dataclass(frozen=True)
class SessionSummary:
    """One session's rolling summary + evidence digest (#416, ADR-0016 §3.2).

    ``summary`` covers turns up to ``covers_through_message_id`` (conversational
    content only — source text never enters a summary); ``evidence`` is the last
    answer's cited digest as ID pairs only, rehydrated under the requester's
    CURRENT permissions at the next answer (INV-2). ``version`` increments per
    summary write (the assembled prefix changes only at summary boundaries).
    """

    id: UUID
    tenant_id: UUID
    session_id: UUID
    summary: str | None
    covers_through_message_id: UUID | None
    covers_through_created_at: datetime | None
    evidence: tuple[tuple[UUID, UUID], ...]  # (document_id, chunk_id) pairs
    #: {document_id: name} the summary text mentions — read-time redaction key.
    mentioned_documents: tuple[tuple[UUID, str], ...]
    version: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TenantAuthPolicy:
    """Per-tenant authentication & federation posture (ADR-0043 §5/§7)."""

    tenant_id: UUID
    auth_mode: AuthMode
    default_idp_id: UUID | None
    scim_enabled: bool
    scim_reconcile_max_age_hours: int | None
    break_glass_max_admins: int
    updated_by: UUID | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TenantDomain:
    """A corporate email domain claimed (and optionally verified) by a tenant (ADR-0043 §2/§7)."""

    id: UUID
    tenant_id: UUID
    domain: str
    verification_token: str
    verification_method: DomainVerificationMethod
    verified_at: datetime | None
    verified_by: UUID | None
    created_at: datetime
    updated_at: datetime

    @property
    def is_verified(self) -> bool:
        return self.verified_at is not None


@dataclass(frozen=True, slots=True)
class IdentityProvider:
    """Per-tenant OIDC/SAML identity provider configuration (ADR-0043 §2/§7).

    Never carries plaintext secrets: OIDC client secrets live exclusively in the
    CC-C encrypted secrets vault, referenced by ``client_secret_ref``.
    """

    id: UUID
    tenant_id: UUID
    name: str
    protocol: IdentityProviderProtocol
    provider_vendor: IdentityProviderVendor
    enabled: bool
    issuer_url: str | None
    client_id: str | None
    client_secret_ref: UUID | None
    scopes: tuple[str, ...]
    allowed_hosted_domains: tuple[str, ...] | None
    entra_tenant_id: str | None
    pinned_key_thumbprints: tuple[str, ...] | None
    discovery_snapshot: dict[str, object] | None
    discovery_fetched_at: datetime | None
    jit_enabled: bool
    allow_email_linking: bool
    role_claim_mapping: dict[str, str] | None
    clock_skew_seconds: int
    created_by: UUID | None
    updated_by: UUID | None
    created_at: datetime
    updated_at: datetime
    saml_entity_id: str | None = None
    saml_sso_url: str | None = None
    saml_idp_certs: tuple[str, ...] | None = None
    saml_sp_key_secret_ref: UUID | None = None
    saml_nameid_format: str | None = None
    saml_attribute_mapping: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class UserIdentity:
    """Immutable binding between an external IdP subject and a Lumen user (ADR-0043 §5/§7)."""

    id: UUID
    tenant_id: UUID
    user_id: UUID
    provider_id: UUID
    external_subject: str
    external_email: str | None
    last_login_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ActionApproval:
    """One unified interactive HITL approval record (ADR-0044 §3.2, #501).

    Shared across in-turn Web chat (#501), Desktop local execution (#1118),
    and the future Actions & Approvals Inbox (#297). Tenant- and owner-scoped
    (INV-1/INV-2), cryptographically bound to ``args_hash`` (INV-7), and
    single-use via atomic ``consumed_at`` stamping.
    """

    id: UUID
    tenant_id: UUID
    owner_id: UUID
    stream_id: str | None
    session_id: UUID | None
    message_id: UUID | None
    run_id: UUID | None
    call_id: str
    tool_invocation_id: UUID
    tool_name: str
    risk_tier: str
    execution_target: str
    delivery_mode: str
    approval_mode: str
    args_hash: str
    summary: str
    status: str
    decided_by: UUID | None
    decided_at: datetime | None
    decision_reason: str | None
    consumed_at: datetime | None
    expires_at: datetime
    created_at: datetime

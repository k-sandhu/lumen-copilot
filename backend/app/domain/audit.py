"""Audit taxonomy + envelope policy — pure domain (spec 0004 §2.4, issue #23).

The *policy* half of the product audit log (mission filter #4, "auditable"):
the event-type taxonomy, the actor value object, and the fail-closed
required-field gate. Pure — **no ORM, no SQLAlchemy, no framework imports**
(backend/AGENTS.md: ``domain/`` is pure). The I/O half (writing through the
append-only ``AuditEventRepository``) lives in ``app.services.audit``.

The audit log is a **product** record, distinct from ops telemetry
(structlog/OTel/Prometheus, ``app.core.logging``) — ADR-0004 "audit through one
sink". Every consequential read/answer/auth/denied-access emits one event whose
shape is pinned here so the sink can never persist a malformed record (INV-6).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from uuid import UUID

from app.domain.entities import AuditOutcome


class AuditAction(str, enum.Enum):
    """The audit event taxonomy (spec 0004 §2.4) — the *only* permitted actions.

    Deny by default: an action outside this set is rejected by
    ``validate_envelope`` before any write. The ``action.*`` trio is **reserved**
    for the write tiers (T2+, spec 0004 §2.5) — present so the taxonomy is stable
    when the approval-gated action path lands, but unused at the (all-T0) MVP.
    """

    AUTH_LOGIN = "auth.login"
    AUTH_LOGIN_FAILED = "auth.login_failed"
    AUTH_LOGOUT = "auth.logout"
    # Enterprise identity & OIDC SSO (ADR-0043 §9, #1111) — additive to §2.4.
    AUTH_BREAK_GLASS_LOGIN = "auth.break_glass_login"
    # Forced session revocation (ADR-0043 §9, issue #1112): SCIM deprovisioning,
    # admin revocation, or token-reuse revocation.
    AUTH_SESSION_REVOKED = "auth.session_revoked"
    # Native desktop auth (ADR-0045 §3.2 / §7.2, #1117) — additive to §2.4.
    AUTH_NATIVE_LOGIN = "auth.native_login"
    AUTH_NATIVE_REFRESH = "auth.native_refresh"
    AUTH_NATIVE_REFRESH_REPLAYED = "auth.native_refresh_replayed"
    USER_JIT_PROVISIONED = "user.jit_provisioned"
    USER_IDENTITY_LINKED = "user.identity_linked"
    USER_BREAK_GLASS_UPDATED = "user.break_glass_updated"
    IDP_CREATED = "idp.created"
    IDP_UPDATED = "idp.updated"
    IDP_DELETED = "idp.deleted"
    IDP_TESTED = "idp.tested"
    TENANT_DOMAIN_ADDED = "tenant.domain_added"
    TENANT_DOMAIN_VERIFIED = "tenant.domain_verified"
    TENANT_DOMAIN_DELETED = "tenant.domain_deleted"
    TENANT_AUTH_POLICY_UPDATED = "tenant.auth_policy_updated"
    TASK_LIST_CREATE = "task_list.create"
    TASK_LIST_INVITE = "task_list.invite"
    TASK_LIST_REVOKE = "task_list.revoke"
    TASK_LIST_READ = "task_list.read"
    TASK_LIST_INDEX = "task_list.index"
    TASK_CREATE = "task.create"
    TASK_UPDATE = "task.update"
    TASK_READ = "task.read"
    TASK_INDEX = "task.index"
    COLLECTION_CREATED = "collection.created"
    COLLECTION_INGESTION_DIAGNOSTICS_VIEWED = "collection.ingestion_diagnostics_viewed"
    # A collection delete must remain visible even when it was empty (issue
    # #579). Per-document cascade events cannot prove that the collection
    # itself was removed, so this is additive to the §2.4 taxonomy.
    COLLECTION_DELETED = "collection.deleted"
    # Direct multipart/media lifecycle (spec 0008 / ADR-0023 / #571). The
    # capability/storage ids are never audit metadata; these actions record the
    # state transition only. Completion reuses DOCUMENT_UPLOADED below.
    DOCUMENT_UPLOAD_STARTED = "document.upload_started"
    DOCUMENT_UPLOAD_ABORTED = "document.upload_aborted"
    DOCUMENT_UPLOAD_EXPIRED = "document.upload_expired"
    DOCUMENT_UPLOADED = "document.uploaded"
    DOCUMENT_TRANSCRIBED = "document.transcribed"
    DOCUMENT_VIEWED = "document.viewed"
    DOCUMENT_DOWNLOADED = "document.downloaded"
    DOCUMENT_DELETED = "document.deleted"
    # Full-document summary with explicit evidence coverage (spec 0057, #981):
    # a model read of a whole document, distinct from a ranked retrieval.query.
    DOCUMENT_SUMMARIZED = "document.summarized"
    # Connector sources (ADR-0009 §5: every add/sync/delete emits an audit event).
    # Additive to the spec 0004 §2.4 MVP taxonomy — deny-by-default is preserved
    # (the set only grows; no action is relaxed). The connector framework landed
    # after spec 0004, so its source lifecycle events extend the taxonomy here.
    SOURCE_ADDED = "source.added"
    SOURCE_SYNCED = "source.synced"
    SOURCE_DELETED = "source.deleted"
    # Managed-connector OAuth (ADR-0019 §1, additive per spec 0004 §2.4):
    # emitted on callback success AND, with outcome=denied|error, on
    # callback-stage failures that resolve to a trusted tenant. A denied
    # *initiation* (JWT-bound, pre-state) emits PERMISSION_DENIED instead;
    # a sync-stage refresh failure rides SOURCE_SYNCED outcome=error. Metadata
    # carries the account email + scopes — never tokens/codes/verifiers.
    SOURCE_CONNECTED = "source.connected"
    # Bounded, goal-directed web imports (spec 0054, issue #958). Additive to
    # spec 0004 §2.4: every bounded preview discovery and every selected commit
    # into a collection emits a content-free audit event (INV-6).
    WEB_IMPORT_DISCOVERED = "web_import.discovered"
    WEB_IMPORT_COMMITTED = "web_import.committed"
    # Approved connector & MCP server recommendations (spec 0058, issue #1018).
    # Additive to spec 0004 §2.4: every recommendation set is audited with a task
    # hash and the returned ids/statuses — never the task text (INV-6).
    INTEGRATION_RECOMMENDED = "integration.recommended"
    # Identity attestation for connector-ACL mapping (ADR-0019 §2): a tenant
    # admin attested a member's email identity (incl. the provider-verified
    # auto-attestation of the connecting admin at OAuth callback).
    USER_IDENTITY_ATTESTED = "user.identity_attested"
    RETRIEVAL_QUERY = "retrieval.query"
    ANSWER_GENERATED = "answer.generated"
    # #574: exactly one event per user-cancelled answer, written with the
    # persisted partial (or alone when nothing had streamed).
    ANSWER_CANCELLED = "answer.cancelled"
    # #1012: an independent history copy, with counts only.
    CHAT_SESSION_FORKED = "chat.session.forked"
    # #416 (ADR-0016 §3.2): the rolling-summary write and the next-answer
    # evidence rehydration are audited reads/writes of conversational state.
    SESSION_SUMMARIZED = "session.summarized"
    EVIDENCE_REHYDRATED = "retrieval.evidence_rehydrated"
    PERMISSION_DENIED = "permission.denied"
    # Explicit ACL grants (spec 0004 §2.2 / CC-1 / issue #18). Additive to the
    # §2.4 MVP taxonomy — deny-by-default is preserved (the set only grows; no
    # action is relaxed). Sharing is an audited event: who granted/revoked which
    # principal access to which resource. The grant *API*/UI is a follow-up; the
    # service that emits these is the testable seam landed here.
    PERMISSION_GRANTED = "permission.granted"
    # Group management (ADR-0022 §2) — admin-only, every mutation audited so
    # a change to who can see what is provable after the fact (INV-6).
    GROUP_CREATED = "group.created"
    GROUP_UPDATED = "group.updated"
    GROUP_DELETED = "group.deleted"
    GROUP_MEMBER_ADDED = "group.member_added"
    GROUP_MEMBER_REMOVED = "group.member_removed"
    PERMISSION_REVOKED = "permission.revoked"
    # Admin per-tenant settings write (issue #148). Additive to the §2.4 taxonomy
    # — deny-by-default is preserved (the set only grows). The first /admin write:
    # a reversible, tenant-scoped T1 action (spec 0004 §2.5 — "authorized owner;
    # audited; no extra approval"), audited like every consequential action.
    TENANT_SETTINGS_UPDATED = "tenant.settings_updated"
    # Admin per-tenant application logo (branding). Additive to the §2.4 taxonomy —
    # deny-by-default is preserved (the set only grows). A reversible, tenant-scoped
    # T1 action (spec 0004 §2.5 — "authorized owner; audited; no extra approval"):
    # an admin sets or clears the tenant's logo, audited like every /admin write.
    TENANT_BRANDING_UPDATED = "tenant.branding_updated"
    # Per-user profile avatar. Additive to the §2.4 taxonomy — deny-by-default is
    # preserved (the set only grows). A reversible action a user takes on their OWN
    # account (not admin-gated): setting or clearing their avatar, audited like every
    # consequential account change (INV-6). The object key itself is not audited (it is
    # derivable and not security-relevant) — only that the action ran and who ran it.
    USER_AVATAR_UPDATED = "user.avatar_updated"
    # Per-tenant secrets vault (issue #209). Additive to the §2.4 taxonomy —
    # deny-by-default is preserved (the set only grows). Credential handling is a
    # single-chokepoint concern like auth/audit: storing, *reading* (which
    # adapter/actor read it — never the value), and deleting a secret each emit an
    # event. ``secret.accessed`` is what makes an in-process plaintext read
    # provable after the fact (AC-5 / INV-6).
    SECRET_CREATED = "secret.created"
    SECRET_ACCESSED = "secret.accessed"
    SECRET_DELETED = "secret.deleted"
    # Agent/run-produced artifacts (issue #208, CC-12). Additive to the §2.4
    # taxonomy — deny-by-default is preserved (the set only grows; no action is
    # relaxed). Writing an artifact is a T1 action (spec 0004 §2.5 — owner-gated,
    # audited, no extra approval); every create/download/delete emits one event.
    ARTIFACT_CREATED = "artifact.created"
    ARTIFACT_DOWNLOADED = "artifact.downloaded"
    ARTIFACT_DELETED = "artifact.deleted"
    # Governed tool platform (CC-7 / issue #207). Additive to the §2.4 taxonomy —
    # deny-by-default is preserved (the set only grows; no action is relaxed).
    # Every tool invocation emits BOTH: ``tool.invoked`` before the handler runs
    # (the intent, incl. an off-allow-list/unapproved denial) and ``tool.result``
    # after (the outcome — ok/error, duration). These are the trace + audit half
    # of the tool gateway (INV-6); ``retrieval.query`` still records the retrieval
    # semantics for the three retrieval tools, so a retrieval tool emits both the
    # generic tool events and the retrieval event.
    TOOL_INVOKED = "tool.invoked"
    TOOL_RESULT = "tool.result"
    # Governed remote-to-local client tool execution (ADR-0045 §7.2, issue #1118).
    # Additive to the §2.4 taxonomy — deny-by-default is preserved. Every metadata
    # payload is content-free: args_hash (never raw args), call_id, device_id,
    # workspace_root_id, effective/applied modes, duration_ms, exit_code — never
    # raw file contents, diffs, stdout/stderr, workstation paths, or tokens.
    LOCAL_TOOL_INVOKED = "local_tool.invoked"
    LOCAL_TOOL_APPROVED = "local_tool.approved"
    LOCAL_TOOL_DENIED = "local_tool.denied"
    LOCAL_TOOL_RESULT = "local_tool.result"
    LOCAL_TOOL_CANCELLED = "local_tool.cancelled"
    # Unified HITL interactive tool approval lifecycle (ADR-0044, #501).
    TOOL_APPROVAL_REQUESTED = "tool.approval_requested"
    TOOL_APPROVED = "tool.approved"
    TOOL_APPROVAL_DENIED = "tool.approval_denied"
    APPROVAL_MODE_UPDATED = "approval_mode.updated"
    # Admin per-tenant tool governance (issue #223). Additive to the §2.4 taxonomy
    # — deny-by-default is preserved (the set only grows; no action is relaxed).
    # Setting a tenant's per-tool ``enabled`` / ``requires_approval`` override is a
    # reversible, tenant-scoped **T1** governance write (spec 0004 §2.5 —
    # "authorized owner; audited; no extra approval"): admin-gated (INV-5) and
    # audited here (INV-6). This is the switch the policy-driven approval gate
    # consults, so its provenance (who enabled/pre-approved which tool) is provable.
    TOOL_POLICY_UPDATED = "tool_policy.updated"
    # Custom assistants (ADR-0011, issue #211). Additive to the §2.4 taxonomy —
    # deny-by-default is preserved (the set only grows; no action is relaxed). An
    # assistant is a governed config; every lifecycle mutation is audited (INV-6):
    # create/update/delete the mutable head, publish (freeze an immutable version),
    # and rollback (append a new version from a prior snapshot). The per-tenant
    # autonomy cap has its own action (``autonomy_cap.updated``, #218, below);
    # ownership transfer gets its own when #217 lands (ADR-0011 §3/§4).
    ASSISTANT_CREATED = "assistant.created"
    ASSISTANT_UPDATED = "assistant.updated"
    ASSISTANT_DELETED = "assistant.deleted"
    ASSISTANT_PUBLISHED = "assistant.published"
    ASSISTANT_ROLLED_BACK = "assistant.rolled_back"
    # Admin library governance (E6-6/E6-8, issue #217). Additive to the §2.4
    # taxonomy — deny-by-default is preserved (the set only grows; no action is
    # relaxed). Certifying / featuring / deprecating / disabling an assistant, and
    # transferring its accountable ownership, are admin-only (INV-5) governance
    # actions, each audited here (INV-6) so a library-governance decision is
    # provable after the fact: who certified/disabled/reassigned which assistant.
    ASSISTANT_CERTIFIED = "assistant.certified"
    ASSISTANT_FEATURED = "assistant.featured"
    ASSISTANT_DEPRECATED = "assistant.deprecated"
    ASSISTANT_DISABLED = "assistant.disabled"
    ASSISTANT_OWNERSHIP_TRANSFERRED = "assistant.ownership_transferred"
    # Read-only preview/test/debug of a DRAFT assistant before publishing (E6-5,
    # issue #215). A test run executes the draft config with write-tier tools forced
    # into simulate/deny mode (no artifact, no code run, no external effect) and
    # returns a debug trace. Auditing it (INV-6) keeps automation-adjacent activity
    # provable — a test run is owner-gated and audited even though it mutates nothing.
    ASSISTANT_TESTED = "assistant.tested"
    # Conversational agent builder (E6-1, issue #213). Additive to the §2.4
    # taxonomy — deny-by-default is preserved (the set only grows; no action is
    # relaxed). Drafting a config from a plain-language description creates NOTHING
    # (nothing is persisted until the user saves via ``assistant.created``); it is
    # still a consequential read of the caller's collections/sources + a model call,
    # so the *intent* to draft is audited (INV-6) — who asked the builder to draft
    # what, and how many clarifications/omissions it surfaced.
    ASSISTANT_DRAFTED = "assistant.drafted"
    # Headless agent runs (ADR-0015 §4, issue #235). Additive to the §2.4 taxonomy
    # — deny-by-default is preserved (the set only grows; no action is relaxed).
    # Every run is bracketed by ``run.started``/``run.finished`` (INV-6) so the
    # trail shows who a scheduled/manual run ran *as* (the owner) and how it
    # terminated (succeeded/failed/escalated) — automation is auditable, never a
    # silent side-channel. The per-retrieval ``retrieval.query`` + ``answer.generated``
    # events the shared runtime already emits still fire inside a run.
    RUN_STARTED = "run.started"
    RUN_FINISHED = "run.finished"
    # Run failure & escalation handling (ADR-0015 §6, E7-5, issue #239). Additive to
    # the §2.4 taxonomy — deny-by-default is preserved (the set only grows; no action
    # is relaxed). When a run cannot decide *safely* (ambiguity / missing input /
    # restricted data / an unrecoverable tool failure / an approval with no approver)
    # it ends ``escalated`` and the receiving human resumes / cancels / reroutes it —
    # each of those handoff actions is audited (INV-6) so an escalated run is never
    # silently dropped, and the trail shows who acted on the escalation. The escalate
    # event itself rides ``run.finished`` (the terminal is ``escalated``); these record
    # the *human's* decision afterward.
    RUN_ESCALATED = "run.escalated"
    RUN_RESUMED = "run.resumed"
    RUN_CANCELLED = "run.cancelled"
    RUN_REROUTED = "run.rerouted"
    # Dynamic per-tenant scheduler (ADR-0015 §6, issue #236). Additive to the §2.4
    # taxonomy — deny-by-default is preserved (the set only grows; no action is
    # relaxed). A schedule is an owner-gated T1 config (spec 0004 §2.5 — reversible
    # internal write, audited); every lifecycle mutation and control is audited
    # (INV-6): create/update/delete the schedule, pause/resume (toggle firing), and
    # run-now (enqueue an out-of-band manual run immediately). A *scheduled* fire's
    # run is still bracketed by ``run.started``/``run.finished`` — the schedule
    # actions record the owner's control over the schedule itself.
    SCHEDULE_CREATED = "schedule.created"
    SCHEDULE_UPDATED = "schedule.updated"
    SCHEDULE_DELETED = "schedule.deleted"
    SCHEDULE_PAUSED = "schedule.paused"
    SCHEDULE_RESUMED = "schedule.resumed"
    SCHEDULE_RUN_NOW = "schedule.run_now"
    # Scheduled-run delivery (ADR-0015 §6, issue #238). Additive to the §2.4
    # taxonomy — deny-by-default is preserved (the set only grows; no action is
    # relaxed). A completed run's output is delivered to the owner's in-app inbox
    # (``run.delivered``), rolled into a periodic in-app digest (``run.digest_sent``),
    # or marked read by the owner (``run.delivery_read``). Delivery v1 is in-app
    # only — external channels (email/Slack) are deferred T2-ish egress (INV-7) and
    # would each be a new §6 boundary row when they land. Every delivery is audited
    # (INV-6) so a run's output is never a silent side-channel: the trail shows what
    # reached whom and when it was read.
    RUN_DELIVERED = "run.delivered"
    RUN_DELIVERY_READ = "run.delivery_read"
    RUN_DIGEST_SENT = "run.digest_sent"
    # Sandbox code execution (ADR-0013 §4, issue #230). Additive to the §2.4
    # taxonomy — deny-by-default is preserved (the set only grows; no action is
    # relaxed). Every code run is bracketed by ``code_run.started``/``code_run.finished``
    # (INV-6) so the trail shows who ran adversarial-by-assumption Python (the owner),
    # the terminal status (succeeded/failed/timeout/killed), and any produced
    # artifacts. ``code_run.denied`` records a run refused BEFORE execution — code
    # execution disabled for the tenant, or a package-policy block: a refusal is
    # audited, never a silent drop.
    CODE_RUN_STARTED = "code_run.started"
    CODE_RUN_FINISHED = "code_run.finished"
    CODE_RUN_DENIED = "code_run.denied"
    CODE_RUN_CANCELLED = "code_run.cancelled"
    SANDBOX_SESSION_CREATED = "sandbox_session.created"
    SANDBOX_SESSION_RESET = "sandbox_session.reset"
    SANDBOX_SESSION_CLOSED = "sandbox_session.closed"
    # Admin per-tenant sandbox governance (issue #233). Additive to the §2.4 taxonomy
    # — deny-by-default is preserved (the set only grows; no action is relaxed).
    # Setting a tenant's sandbox policy is a reversible, tenant-scoped **T1**
    # governance write (spec 0004 §2.5 —
    # "authorized owner; audited; no extra approval"): admin-gated (INV-5) and audited
    # here (INV-6). This is the policy the sandbox admission path consults per run, so
    # its provenance (who enabled/narrowed what) is provable after the fact.
    SANDBOX_POLICY_UPDATED = "sandbox_policy.updated"
    # Admin per-tenant autonomy cap (ADR-0011 §3, issue #218). Additive to the §2.4
    # taxonomy — deny-by-default is preserved (the set only grows; no action is
    # relaxed). Setting the tenant's maximum assistant autonomy (the ceiling an
    # assistant's EFFECTIVE autonomy is min'd to) is a reversible, tenant-scoped
    # **T1** governance write (spec 0004 §2.5 — "authorized owner; audited; no extra
    # approval"): admin-gated (INV-5) and audited here (INV-6). This is the cap the
    # publish path and the run-time autonomy gate consult, so who tightened/relaxed
    # how far an agent may act is provable after the fact.
    AUTONOMY_CAP_UPDATED = "autonomy_cap.updated"
    # Per-tenant MCP server registration (ADR-0012 §5, issue #226). Additive to the
    # §2.4 taxonomy — deny-by-default is preserved (the set only grows; no action is
    # relaxed). Registering a remote MCP server is an owner-gated T1 config write
    # (spec 0004 §2.5 — reversible internal write, audited); every lifecycle mutation
    # (register/update/delete) and the on-demand health/discovery probe (tested) is
    # audited (INV-6). The stored credential (CC-C #209) is never in the metadata —
    # only its masked hint, mirroring the secrets vault's own events.
    MCP_SERVER_REGISTERED = "mcp_server.registered"
    MCP_SERVER_UPDATED = "mcp_server.updated"
    MCP_SERVER_DELETED = "mcp_server.deleted"
    MCP_SERVER_TESTED = "mcp_server.tested"
    # Per-tenant LLM providers (foundation PR). Additive to the §2.4 taxonomy —
    # deny-by-default is preserved (the set only grows; no action is relaxed).
    # Registering a per-tenant LLM provider is an admin-gated T1 config write (spec
    # 0004 §2.5 — reversible internal write, audited); every lifecycle mutation
    # (created/updated/deleted) and the on-demand model-discovery probe (discovered)
    # is audited (INV-6). The stored API key (CC-C #209) is never in the metadata —
    # only its presence (spec 0029: no key-derived fragment, not even a masked
    # tail). The connection test (spec 0029) is the bounded authenticated probe.
    LLM_PROVIDER_CREATED = "llm_provider.created"
    LLM_PROVIDER_UPDATED = "llm_provider.updated"
    LLM_PROVIDER_DELETED = "llm_provider.deleted"
    LLM_PROVIDER_DISCOVERED = "llm_provider.discovered"
    LLM_PROVIDER_CONNECTION_TESTED = "llm_provider.connection_tested"
    # SCIM 2.0 provisioning & bearer-token lifecycle (ADR-0043 §6/§9, issue #1112).
    # Additive to the spec 0004 §2.4 taxonomy — deny-by-default is preserved.
    # Never place raw tokens or hashes in audit metadata.
    SCIM_TOKEN_CREATED = "scim.token_created"
    SCIM_TOKEN_REVOKED = "scim.token_revoked"
    SCIM_USER_PROVISIONED = "scim.user_provisioned"
    SCIM_USER_UPDATED = "scim.user_updated"
    SCIM_USER_DEPROVISIONED = "scim.user_deprovisioned"
    SCIM_GROUP_SYNCED = "scim.group_synced"
    SCIM_GROUP_DELETED = "scim.group_deleted"
    # Knowledge Factory signal ledger, proposals, policy, and versioned promotion
    # (ADR-0046 §7, issue #1099). Additive to spec 0004 §2.4 — deny-by-default is
    # preserved. Content-free metadata only (IDs, hashes, target kinds, scopes,
    # outcomes — never raw restricted passages, prompt text, or secrets).
    KNOWLEDGE_POLICY_UPDATED = "knowledge.policy.updated"
    KNOWLEDGE_FLAG_CREATED = "knowledge.flag.created"
    KNOWLEDGE_FLAG_TRIAGED = "knowledge.flag.triaged"
    KNOWLEDGE_CURATOR_STARTED = "knowledge.curator.started"
    KNOWLEDGE_CURATOR_FINISHED = "knowledge.curator.finished"
    KNOWLEDGE_PROPOSAL_CREATED = "knowledge.proposal.created"
    KNOWLEDGE_PROPOSAL_STAGED = "knowledge.proposal.staged"
    KNOWLEDGE_PROPOSAL_DECIDED = "knowledge.proposal.decided"
    KNOWLEDGE_PROPOSAL_PROMOTED = "knowledge.proposal.promoted"
    KNOWLEDGE_PROPOSAL_INVALIDATED = "knowledge.proposal.invalidated"
    KNOWLEDGE_PROPOSAL_ROLLED_BACK = "knowledge.proposal.rolled_back"
    # Reserved for the write tiers (T2+) — see spec 0004 §2.5.
    ACTION_REQUESTED = "action.requested"
    ACTION_APPROVED = "action.approved"
    ACTION_EXECUTED = "action.executed"


# Convenience membership set for cheap "is this a known action?" checks without
# constructing the enum. Always mirrors ``AuditAction`` (asserted in tests).
AUDIT_ACTIONS: frozenset[str] = frozenset(a.value for a in AuditAction)


class AuditEnvelopeError(ValueError):
    """A proposed audit event is malformed — a required field is missing or invalid.

    Raised by ``validate_envelope`` (and therefore by the sink's ``emit``)
    *before* anything is written, so a defective event never reaches the
    append-only table (INV-6, fail-closed). It is a domain error, not an HTTP
    concern; the calling feature decides how (if at all) to surface it — but a
    failure to audit must never silently succeed.
    """


class AuditSourceOrigin(str, enum.Enum):
    """Where an audited action came from (spec 0004 §2.4).

    The typed companion to ``source_ip``, and the reason that field can finally be
    honest. The envelope has always required a ``source_ip``, but a background task has
    no client address — so callers passed a sentinel string, which the ``INET`` column
    rejected, which rolled back the very action being audited (issue #546).

    Recording the ORIGIN separately makes the contract stateable instead of
    exception-ridden: every event says where it came from, and an event that claims a
    client records that client's address.

    * ``CLIENT`` — a real request from a peer whose address is known. ``source_ip`` is
      set, and is the only case where it is.
    * ``SYSTEM`` — background/scheduled work (Celery tasks, jobs). No client exists, so
      ``source_ip`` is NULL by definition, not by accident.
    * ``UNKNOWN`` — a request whose peer address could not be determined (an AF_UNIX
      peer behind a socket-mode proxy makes ``request.client`` ``None``). Deliberately
      distinct from ``SYSTEM``: "a person did this and we could not see from where" is
      a different fact — and a different operational problem — from "the platform did
      this".
    """

    CLIENT = "client"
    SYSTEM = "system"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class AuditActor:
    """Who performed an audited action (spec 0004 §2.4 ``actor_id`` field).

    Exactly one of three shapes: an authenticated **user** (carries a user id),
    the **system** (background tasks, scheduled jobs — no user id), or
    **anonymous** (an unauthenticated principal, e.g. a failed login — no user
    id). The two id-less shapes are distinguished by ``is_system`` /
    ``is_anonymous`` so a reader can tell "the platform did this" from "someone
    not yet identified did this" even though both store ``actor_id = NULL``.
    """

    actor_id: UUID | None
    is_system: bool = False
    is_anonymous: bool = False

    @classmethod
    def user(cls, user_id: UUID) -> AuditActor:
        """An authenticated principal, identified by ``user_id``."""
        return cls(actor_id=user_id)

    @classmethod
    def system(cls) -> AuditActor:
        """The platform itself (a task/job with no human actor)."""
        return cls(actor_id=None, is_system=True)

    @classmethod
    def anonymous(cls) -> AuditActor:
        """An unauthenticated principal (e.g. a failed login attempt)."""
        return cls(actor_id=None, is_anonymous=True)

    @property
    def label(self) -> str:
        """A stable human label: the user id, ``"system"``, or ``"anonymous"``."""
        if self.is_system:
            return "system"
        if self.is_anonymous:
            return "anonymous"
        return str(self.actor_id)


def _coerce_action(action: AuditAction | str) -> AuditAction:
    """Normalise an action to a taxonomy member, or raise.

    Accepts the enum directly, or a taxonomy string (so call sites need not
    import the enum). Anything outside the taxonomy is a deny-by-default error.
    """
    if isinstance(action, AuditAction):
        return action
    try:
        return AuditAction(action)
    except ValueError as exc:
        raise AuditEnvelopeError(
            f"action {action!r} is not in the audit taxonomy (spec 0004 §2.4)"
        ) from exc


def validate_envelope(
    *,
    tenant_id: UUID | None,
    action: AuditAction | str | None,
    resource_type: str | None,
    outcome: AuditOutcome | None,
    resource_id: str | None,
    request_id: str | None,
    source_ip: str | None,
) -> AuditAction:
    """Fail-closed required-field gate for an audit event (INV-6).

    Validates the always-required envelope fields *before* a write and returns
    the normalised :class:`AuditAction`. ``event_id`` and ``ts`` are
    server-assigned (uuid default + ``now()``), and ``actor_id`` is allowed to
    be null (system/anonymous), so they are not checked here; everything else
    listed under spec 0004 §2.4 "Required fields (every event)" must be present
    and well-formed — including ``resource_id``, ``request_id``, and
    ``source_ip`` (the spec outranks code, AGENTS.md §4): an event with any of
    them nulled or blank is rejected, never persisted.

    Raises:
        AuditEnvelopeError: if any required field is missing or invalid. Nothing
            is persisted in that case — the caller's ``emit`` aborts before the
            repository is touched.
    """
    if tenant_id is None:
        raise AuditEnvelopeError("audit event requires a tenant_id")
    if action is None:
        raise AuditEnvelopeError("audit event requires an action")
    if resource_type is None or not str(resource_type).strip():
        raise AuditEnvelopeError("audit event requires a non-empty resource_type")
    if outcome is None:
        raise AuditEnvelopeError("audit event requires an outcome")
    if not isinstance(outcome, AuditOutcome):
        raise AuditEnvelopeError(
            f"outcome {outcome!r} is not a valid AuditOutcome (allowed|denied|error)"
        )
    # Per spec 0004 §2.4 these three are "Required fields (every event)"; the
    # spec outranks code (AGENTS.md §4), so enforce them fail-closed rather than
    # silently persisting an event with them nulled.
    if resource_id is None or not str(resource_id).strip():
        raise AuditEnvelopeError("audit event requires a non-empty resource_id")
    if request_id is None or not str(request_id).strip():
        raise AuditEnvelopeError("audit event requires a non-empty request_id")
    if source_ip is None or not str(source_ip).strip():
        raise AuditEnvelopeError("audit event requires a non-empty source_ip")
    return _coerce_action(action)

"""Adapter-bound tool-platform types (CC-7 #207) — the ``services/`` half.

The pieces of the tool vocabulary that reference an adapter or the ``auth``
principal, and so cannot live in the pure ``domain/tools`` module (backend/AGENTS.md:
``domain/`` is pure): the permission-scoped :class:`ToolContext` (which carries the
``retrieval/`` service), the :class:`ToolDefinition` + its handler signature, and
the :class:`ApprovalGate` seam (which references a :class:`~app.auth.principal.Principal`).

A tool is a :class:`ToolDefinition`: identity + JSON-Schema, governance metadata
(risk tier per spec 0004 §2.5, ``requires_approval``, ``read_only``), and a handler.
Governance consistency is checked at construction so a miscategorised tool is a
registration-time error, not a runtime surprise (INV-7 is structural).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.domain.entities import (
    Artifact,
    ArtifactProducedBy,
    CodeRunStatus,
    SandboxOutputCaptureStatus,
)
from app.domain.tools import APPROVAL_REASON_GATE_INERT, RiskTier, ToolHandlerResult
from app.retrieval import RetrievalService
from app.services.artifacts_service import ArtifactLinks
from app.services.tools.handles import EvidenceHandles


class ToolCancellationPending(Exception):
    """The tool await stopped locally, but remote cleanup still needs confirmation.

    This is control flow, never a model-facing tool result. The callback retains
    the execution identity and opens a fresh transaction for each cleanup retry.
    """

    def __init__(self, cleanup: Callable[[], Awaitable[None]]) -> None:
        super().__init__("Tool cancellation cleanup is unconfirmed.")
        self.cleanup = cleanup


@asynccontextmanager
async def preserve_tool_cleanup_on_close(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Keep the same cleanup continuation if a cancellation interrupts session close."""
    pending: ToolCancellationPending | None = None
    try:
        async with session as active_session:
            try:
                yield active_session
            except ToolCancellationPending as exc:
                pending = exc
                raise
    except asyncio.CancelledError:
        if pending is None:
            raise
        # Continue unwinding to the existing producer finalizer, which owns
        # the remote kill, settlement and eventual terminal.
        raise pending from None


@runtime_checkable
class ArtifactWriter(Protocol):
    """The narrow artifact-write seam a T1 file-writing tool persists through (#220).

    A tool never constructs a storage client (issue #220) — it writes through the
    #208 ``ArtifactsService``, which is already scoped to the caller's tenant +
    owner at construction (``tenant_id``/``owner_id`` come from the principal,
    never request input). This Protocol exposes only ``create_artifact`` so a
    write tool cannot reach the read/list/delete surface; the real
    :class:`~app.services.artifacts_service.ArtifactsService` satisfies it
    structurally, and a test fake need only implement this one method.

    Validation (allowlist / size cap) and the ``artifact.created`` audit both live
    inside the service (CC-B), so tenant isolation and INV-6 are preserved by
    delegation — the tool only supplies the bytes + metadata.
    """

    async def create_artifact(
        self,
        *,
        data: bytes,
        filename: str,
        content_type: str,
        produced_by: ArtifactProducedBy,
        links: ArtifactLinks | None = None,
    ) -> Artifact:
        """Validate, store, and register a produced artifact; return its row."""
        ...


@dataclass(frozen=True, slots=True)
class SandboxRun:
    """The terminal outcome of a governed ``run_python`` submission (issue #231).

    The narrow domain shape the sandbox seam hands back to the ``run_python`` tool
    once a code run reaches a terminal :class:`~app.domain.entities.CodeRunStatus`:
    the ``code_run_id`` (for ``GET /code-runs/{id}`` inspection and the WS
    ``runId`` correlation), the terminal ``status``/``exit_code``/``duration_ms``,
    the captured ``stdout``/``stderr`` tails the tool summarises
    back to the model, and the ids of any artifacts the run produced (collected via
    CC-B #208). It carries **no** runner/Docker wire object — the sandbox boundary
    exposes domain types only (ADR-0004).

    ``reason_code`` (issue #502) is the typed ``domain.code_execution.SANDBOX_REASON_*``
    the admission or execution path resolved — the deploy kill-switch, the tenant
    policy, the package policy, an unreachable/refusing runner. It is ``None`` for a
    run that reached a terminal on its own merits (a success, a non-zero exit, an
    explicit cancel). Without it the tool could only re-read the refusal's *prose*
    out of ``stderr``, so the durable ``tool_invocations`` row recorded a generic
    ``code_execution_denied`` and a truncated sentence — losing exactly the
    distinction #502 exists to make.
    """

    code_run_id: UUID
    status: CodeRunStatus
    exit_code: int | None
    duration_ms: int | None
    stdout: str
    stderr: str
    artifact_ids: tuple[UUID, ...] = ()
    sandbox_session_id: UUID | None = None
    sandbox_generation: int | None = None
    reason_code: str | None = None
    output_capture_status: SandboxOutputCaptureStatus | None = None


@runtime_checkable
class SandboxToolRunner(Protocol):
    """The narrow code-execution seam the ``run_python`` tool submits through (#231).

    A tool never orchestrates a container, never talks to the ``sandbox-runner``,
    and never enqueues a Celery task itself (ADR-0004: the ``sandbox/`` module owns
    code execution, ``tasks/`` owns enqueue). This Protocol exposes one method:
    submit the model-authored ``code`` to the merged sandbox engine (#230), await
    the terminal :class:`~app.domain.entities.CodeRun`, and return a
    :class:`SandboxRun` summary — streaming ``code_output`` chunks and a terminal
    ``code_result`` over the chat stream as the run progresses (the ADR-0020
    contract). The real implementation is already scoped to the caller's tenant +
    owner (from the principal, never tool args), so tenant isolation (INV-1/INV-2)
    and the ``code_run.*`` audit (INV-6) hold by delegation; a test fake implements
    only this one method.

    The seam is **admin-gated at the deploy/tenant layer** (``SANDBOX_ENABLED`` /
    the per-tenant enable #233): a disabled tenant's submission comes back as a
    ``denied`` :class:`SandboxRun` (never a raised exception), which the tool folds
    into an ``ok=False`` result. A submission that never even reaches a run (the
    seam is not wired for this session) is the tool's ``sandbox is None`` guard.
    """

    async def submit(
        self, *, code: str, packages: tuple[str, ...] = (), tool_invocation_id: UUID | None = None
    ) -> SandboxRun:
        """Run ``code`` in the sandbox to a terminal status; return its outcome.

        Streams ``code_output`` chunks and a terminal ``code_result`` over the chat
        stream, correlated by the ``runId`` (the ``code_run`` id). Approved package
        requirements are installed as root and persist in the chat's generation.
        """
        ...


@dataclass(frozen=True, slots=True)
class RecalledTurn:
    """One turn read back out of the conversation's compacted range (#569).

    Deliberately **not** a :class:`~app.domain.entities.Message`: recall must not
    hand a tool handler a row it could render fields off blindly. It carries the
    three things a recalled turn is *for* — who spoke, when, and what was said —
    plus ``cited_document_ids``, the immutable source-document snapshot written
    with the answer (independent of deletable chunks and citation rows). Unknown
    legacy provenance is explicitly marked and withheld for assistant turns.

    Those ids govern passage-derived prose; the summary's mention map also
    governs document names in otherwise uncited assistant turns. A stored assistant turn quotes
    documents inline, so replaying one verbatim re-serves text whose grant may
    since have been revoked (epic #533 design rule 1; the same class of leak as
    #536, reached from a third direction). The seam filters the union of stored
    source and mention dependencies BEFORE matching. The handler checks those ids
    against the same permission snapshot before rendering; excluded turns contribute
    no marker or count.
    """

    role: str
    created_at: datetime
    content: str
    cited_document_ids: tuple[UUID, ...] = ()
    provenance_known: bool = True
    #: Stored name dependencies of this row, independent of its rendered prefix.
    mentioned_document_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class RecallOutcome:
    """What a transcript read found — or why it deliberately found nothing (#569).

    ``turns`` is chronological (oldest → newest) so the handler renders in
    reading order. ``refusal`` is set instead when the seam declined: the
    per-answer call budget is spent, or this exact query was already asked this
    turn. It is a *sentence for the model*, not an exception — an exhausted
    budget must end the recall loop, not the answer.

    ``compaction_started`` is False while the whole conversation is still in the
    live window. That is the structural stopping rule: there is nothing to
    recall because the model can already see everything, and saying so plainly
    beats returning an empty list the model will read as "search harder".
    """

    turns: tuple[RecalledTurn, ...] = ()
    compaction_started: bool = True
    refusal: str | None = None
    mentioned_documents: tuple[tuple[UUID, str], ...] = ()
    #: IDs/names authorized ONCE before selection, also used for final withholding.
    permitted_document_names: tuple[tuple[UUID, str], ...] = ()


@runtime_checkable
class TranscriptReader(Protocol):
    """The narrow own-conversation read seam ``read_conversation`` reads through (#569).

    Constructed by the chat runtime already bound to ONE session and the caller's
    principal, so the tool cannot name a session — there is no session argument to
    smuggle one through. That binding is load-bearing: RLS on ``chat_sessions`` /
    ``messages`` is **tenant-only** (``20260624_0000-0007_tenancy_rls.py``), so a
    cross-tenant read is stopped by the database but a *same-tenant, wrong-owner*
    read is not. Ownership rests on one app-layer predicate, and a tool handler
    does not route through :class:`~app.services.chat_service.ChatService` — so
    the implementation re-checks ownership itself rather than trusting that its
    constructor was called from the right place.

    The seam also owns the **stopping rule** (the per-answer call budget and the
    repeat-query short-circuit): a bound the model is *told about* in a
    description is a suggestion, whereas one enforced in the only object that can
    reach the messages table is a bound.
    """

    async def recall(
        self, *, query: str | None, limit: int, retrieval: RetrievalService
    ) -> RecallOutcome:
        """Match ONLY currently permitted compacted turns."""
        ...

    def for_session(self, session: AsyncSession) -> TranscriptReader:
        """A view on the same conversation bound to an ISOLATED DB session (#412).

        A read-only tool joins the turn's **concurrent** batch, and every
        collaborator that closes over the runtime's ``AsyncSession`` must be
        rebound before its handler overlaps with anything else — an
        ``AsyncSession`` used from two coroutines at once is a race, which is
        exactly why ``artifacts``/``sandbox`` are stripped and ``retrieval`` is
        rebuilt in the call scope. A transcript reader is the first *read* seam
        that is not ``retrieval``, so it carries its own rebind.

        The returned view **shares this one's budget and asked-set**: fan-out
        must not be a way to buy extra recall calls by issuing them at the same
        moment.
        """
        ...


@dataclass(frozen=True, slots=True)
class OutlookConnectionStatus:
    """Connection status for a user-bound delegated Outlook session (#957)."""

    connected: bool
    status: Literal["connected", "disconnected", "expired", "principal_mismatch"]
    account_email: str | None = None
    timezone: str = "UTC"


@dataclass(frozen=True, slots=True)
class OutlookFolderItem:
    """Bounded domain projection of one delegated Outlook mail folder."""

    folder_id: str
    display_name: str
    total_item_count: int = 0
    unread_item_count: int = 0


@dataclass(frozen=True, slots=True)
class OutlookAttachmentMeta:
    """Metadata-only projection of an Outlook message attachment (never downloads bytes)."""

    attachment_id: str
    name: str
    content_type: str
    size_bytes: int
    is_inline: bool = False


@dataclass(frozen=True, slots=True)
class OutlookMailSummary:
    """Bounded, sanitized domain projection of one Outlook search result."""

    message_id: str
    conversation_id: str
    subject: str
    sender: str
    recipients: tuple[str, ...]
    received_at: str
    snippet: str
    web_link: str
    folder_id: str | None = None
    has_attachments: bool = False


@dataclass(frozen=True, slots=True)
class OutlookThreadMessage:
    """Bounded, sanitized domain projection of one message inside an Outlook thread."""

    message_id: str
    conversation_id: str
    subject: str
    sender: str
    to_recipients: tuple[str, ...]
    cc_recipients: tuple[str, ...]
    received_at: str
    body: str
    web_link: str
    attachments: tuple[OutlookAttachmentMeta, ...] = ()


@dataclass(frozen=True, slots=True)
class OutlookThreadResult:
    """Bounded Outlook thread read result."""

    conversation_id: str
    messages: tuple[OutlookThreadMessage, ...]
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class OutlookCalendarEvent:
    """Bounded, sanitized domain projection of one Outlook calendar event."""

    event_id: str
    subject: str
    start: str
    end: str
    timezone: str
    location: str
    organizer: str
    attendees: tuple[str, ...]
    is_all_day: bool
    sensitivity: str
    preview: str
    web_link: str
    online_meeting_url: str | None = None


@runtime_checkable
class OutlookDelegatedReader(Protocol):
    """Narrow read-only delegated Outlook seam bound to ONE principal (#957).

    Exposes read-only mail and calendar operations only (never send, forward,
    delete, or calendar mutation). Every method accepts the requesting
    :class:`Principal` and MUST fail closed if the caller does not match the
    session's bound ``(tenant_id, user_id)`` or if the connection has been
    disconnected/revoked (INV-1 / INV-2).
    """

    def status(self, principal: Principal) -> OutlookConnectionStatus:
        """Return connection status for ``principal`` without making network calls."""
        ...

    async def list_folders(
        self, *, principal: Principal, limit: int = 25
    ) -> tuple[OutlookFolderItem, ...]:
        """Browse the requesting user's delegated mail folders."""
        ...

    async def search_mail(
        self,
        *,
        principal: Principal,
        query: str | None,
        folder_id: str | None,
        limit: int,
    ) -> tuple[OutlookMailSummary, ...]:
        """Search or list recent messages in the requesting user's mailbox."""
        ...

    async def read_thread(
        self,
        *,
        principal: Principal,
        conversation_id: str | None,
        message_id: str | None,
        max_messages: int,
    ) -> OutlookThreadResult:
        """Read a permitted thread and list attachment metadata only."""
        ...

    async def list_events(
        self,
        *,
        principal: Principal,
        start_datetime: str,
        end_datetime: str,
        timezone: str,
        calendar_id: str | None,
        limit: int,
    ) -> tuple[OutlookCalendarEvent, ...]:
        """Query calendar events in a bounded window in the user's time zone."""
        ...


@dataclass(frozen=True, slots=True)
class ToolContext:
    """The permission-scoped context a tool handler runs against (issue #207).

    Carries *who* is asking (``principal`` — the tenant + user the ``retrieval/``
    filter keys off, INV-2) and the collaborators a tool may use. It is the only
    handle a handler gets: a tool never reaches an unfiltered adapter, only the
    permission-filtered ``retrieval`` service and the request-scoped knobs
    (``collection_ids``/``default_k``). New tool families extend this additively
    (e.g. a future ``http`` client) without widening any existing tool's reach.

    ``artifacts`` is the optional #208 write seam a T1 file-writing tool persists
    through (``None`` for a read-only run that offers no write tool — the handler
    then reports a typed ``ok=False`` rather than crashing). ``simulate_writes``
    is the read-only test-mode flag (F-AB-5): when set, a write tool builds and
    validates the bytes but does **not** persist — the artifact-producing action is
    simulated, so the read-only harness never mutates state.

    ``sandbox`` is the optional #231 code-execution seam the ``run_python`` tool
    submits through. It defaults ``None`` — a session that does not offer
    ``run_python`` (the deny-by-default case; ``run_python`` is off the ad-hoc
    allow-list and admin-gated) is never wired with a runner, so no untested
    execution plumbing hangs off a path that cannot use it, and the tool reports a
    typed ``ok=False`` if ever invoked without the seam rather than crashing.
    """

    principal: Principal
    retrieval: RetrievalService
    collection_ids: list[UUID] | None = None
    #: Assistant knowledge-scope source narrowing (#581): when set, retrieval
    #: only reaches documents whose ``source_id`` is in this list — an ADDITIONAL
    #: filter over the caller's allow-set, resolved in SQL inside ``retrieval/``
    #: (the search index carries no source field). ``None`` ⇒ no source narrowing.
    source_ids: list[UUID] | None = None
    #: Pinned documents (spec 0007 #429): when set, passage search narrows to
    #: these ids — an ADDITIONAL filter over the caller's allow-set, applied
    #: inside ``retrieval/`` (INV-2 unchanged; an inaccessible id contributes
    #: nothing and discloses nothing). ``None`` ⇒ unchanged behavior.
    document_ids: list[UUID] | None = None
    default_k: int = 6
    #: The enforceable CEILING on a single search's ``k`` (ADR-0016 §1 / #410):
    #: the context assembler derives it from the input budget and a retrieval tool
    #: clamps even an explicit, model-supplied ``k`` to it, so a search issued
    #: after assembly cannot overflow the window it was budgeted against. Defaults
    #: to the widest retrieval ceiling (50, ``list_documents``'s cap) — each tool
    #: still clamps to its OWN max, so this is inert on a roomy run and only bites
    #: when a tight budget lowers it.
    max_k: int = 50
    #: The per-passage snippet char budget a search renders into the transcript
    #: (ADR-0016 §1 / #410): the assembler lowers it under a tight window so each
    #: returned passage adds less to the context. Defaults to the retrieval tool's
    #: own snippet cap (600) — inert unless a tighter budget lowers it.
    snippet_budget: int = 600
    artifacts: ArtifactWriter | None = None
    # Allocated by the runner before dispatch, never supplied by model arguments.
    tool_invocation_id: UUID | None = None
    call_id: str | None = None
    args_hash: str | None = None
    session_id: UUID | None = None
    simulate_writes: bool = False
    sandbox: SandboxToolRunner | None = None
    #: The #569 own-conversation read seam ``read_conversation`` reads through,
    #: pre-bound to this run's session + principal. ``None`` outside interactive
    #: chat (a sub-agent, a headless run — contexts with no conversation to
    #: recall); the handler then reports a typed ``ok=False`` instead of
    #: crashing, exactly as ``sandbox=None`` does for ``run_python``.
    transcript: TranscriptReader | None = None
    #: The runner's authoritative per-run catalog, for actionable handler advice.
    #: Empty outside the runner: do not promise a recovery tool without evidence
    #: it is allowed. This field conveys availability, never grants permission.
    allowed_tools: frozenset[str] = frozenset()
    #: Conversation-bound D identities only; authorization remains in retrieval.
    document_id_resolver: Callable[[str], UUID | None] | None = None
    handles: EvidenceHandles | None = None
    #: Optional turn-scoped, principal-bound delegated Outlook read seam (#957).
    #: ``None`` unless the user explicitly opted into Outlook for this turn.
    outlook: OutlookDelegatedReader | None = None
    # One reviewed operation. Absent in ordinary, delegated and headless turns.
    governed_sql: Callable[[str, Principal], Awaitable[ToolHandlerResult]] | None = None


# The signature every tool handler satisfies: given the model-supplied ``args`` and
# the permission-scoped :class:`ToolContext`, produce a partial result body
# (:class:`~app.domain.tools.ToolHandlerResult`). The handler returns a normal
# ``ok=True`` empty result for a "no results" case — it does not raise for that;
# the runner wraps its own ``call_id``/``duration_ms``/timeout/exception handling
# around it (issue #207 §4/§7), turning a raised handler into an ``ok=False`` result.
ToolHandler = Callable[[dict[str, Any], ToolContext], Awaitable[ToolHandlerResult]]


ExecutionTarget = Literal["server", "client"]


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """A governed tool the model may call (issue #207 §1).

    Declares the tool's identity + schema (``name`` / ``description`` /
    ``json_schema`` — the JSON Schema for its arguments, advertised to the model),
    its governance metadata (``risk_tier`` per spec 0004 §2.5, ``requires_approval``,
    ``read_only``), and the ``handler`` that runs it. Frozen so a registered
    definition cannot be mutated after discovery.

    Governance consistency (checked at construction): a ``read_only`` tool is
    ``T0`` and never ``requires_approval``; a write-tier (T2/T3) tool
    ``requires_approval`` (INV-7 — no consequential action without approval). The
    ``timeout_seconds`` bounds a single invocation so a slow tool cannot stall the
    run (issue #207 §7).

    ``default_offered`` governs whether the tool is part of the **ad-hoc chat
    default allow-list** (``registry.default_allowlist``). It defaults ``True`` so
    the read-only retrieval tools stay the ad-hoc default; a tool that is
    **off-by-default and admin/assistant-gated** (e.g. ``web_search`` — reaches
    outside the tenant's corpus and needs an explicit web-mode enable per ADR-0014
    §5) sets it ``False``, so a newly added T0 tool is NOT silently granted to
    every ad-hoc session — enabling it is a deliberate allow-list change
    (deny-by-default; issue #219). The runner's allow-list is still the hard
    chokepoint; this only decides what the *default* set offers.
    """

    name: str
    description: str
    json_schema: dict[str, Any]
    handler: ToolHandler
    risk_tier: RiskTier = RiskTier.T0
    requires_approval: bool = False
    read_only: bool = True
    timeout_seconds: float | None = 15.0
    default_offered: bool = True
    execution_target: ExecutionTarget = "server"

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("a tool definition requires a non-empty name")
        if self.execution_target not in ("server", "client"):
            raise ValueError(
                f"tool {self.name!r} has invalid execution_target {self.execution_target!r}"
            )
        # ADR-0045 §4.2: every client-executed tool MUST be off the default
        # ad-hoc web allow-list (default_offered=False).
        if self.execution_target == "client" and self.default_offered:
            raise ValueError(f"client tool {self.name!r} must set default_offered=False")
        # A read-only tool is by definition T0 and never gated — encode it so a
        # miscategorised tool is a registration-time error, not a runtime surprise.
        if self.read_only and self.risk_tier is not RiskTier.T0:
            raise ValueError(f"read-only tool {self.name!r} must be risk tier T0")
        if self.read_only and self.requires_approval:
            raise ValueError(f"read-only tool {self.name!r} cannot require approval")
        # INV-7 structural guard: a consequential (T2+) tool MUST require approval,
        # so there is no way to register a write-tier tool that bypasses the gate.
        if self.risk_tier.is_write_tier and not self.requires_approval:
            raise ValueError(
                f"write-tier tool {self.name!r} ({self.risk_tier.value}) must require approval"
            )


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """A pending approval for a ``requires_approval`` tool call (the CC-7 seam).

    Emitted before a gated tool is invoked; the approval gate decides allow/deny.
    Carries the identity of the call so an out-of-band approver (the F-ADMIN-TOOLS
    UI, later) can correlate it. The MVP ships no such tool, so the default gate
    denies every request (the negative INV-7 assertion).
    """

    call_id: str
    tool_name: str
    risk_tier: RiskTier
    principal: Principal
    arguments: dict[str, Any]
    #: The runner's canonical `hash_args(arguments)` (#518). Passed in rather than
    #: recomputed by the gate so ONE definition of "this call's argument hash" exists:
    #: the runner already audits this exact value, and a second implementation could
    #: drift so that the trail's `args_hash` and the approval's disagreed about which
    #: call was authorised — the one question the pair exists to answer.
    arguments_hash: str = ""
    #: Runner-allocated invocation identity (ADR-0044 §3.2, #501).
    tool_invocation_id: UUID | None = None
    #: Where the tool executes (``"server"`` or ``"client"`` for Desktop #1118).
    execution_target: str = "server"
    #: True when the assistant's effective autonomy (``act_with_approval``) routed a T1 tool here.
    autonomy_requires_approval: bool = False


@dataclass(frozen=True, slots=True)
class ApprovalRecord:
    """What authorised a governed invocation — the "recorded" half of INV-7 (#518, #501).

    Three mutually distinct, non-conflatable scopes (ADR-0044 §7.1):

    * ``policy_auto_approve`` — admitted under default ``approval_mode="auto_approve"``
      for enabled T1/T2/local tools (never T3).
    * ``tenant_preapproval`` — admin-recorded per-tool pre-approval (#518).
    * ``user_interactive`` — per-invocation human approval via ``action_approvals`` (#501).
    """

    scope: str
    policy_id: UUID | None = None
    approved_by: UUID | None = None
    arguments_hash: str | None = None
    approval_id: UUID | None = None
    approval_mode: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """An approval outcome that can say WHY it refused (issue #502).

    A bare ``bool`` cannot distinguish the four ways an approval can fail — no
    admin policy row, an explicitly disabled tool, a tool an admin left flagged
    ``requires_approval`` (which no surface can satisfy, issue #500), and a policy
    that could not be read at all. Each needs a *different* operator action, so a
    gate returns this instead: the verdict plus a stable ``reason`` code (one of
    ``domain.tools.APPROVAL_REASON_*``) and a model-safe, operator-actionable
    ``detail`` sentence naming the control that changes the answer.

    It is **truthy iff approved**; the runner normalises legacy ``bool`` answers
    too. A bare ``True`` cannot authorise T2+ execution without a valid record.

    ``detail`` is surfaced **verbatim to the model**, which makes it a
    prompt-injection-reachable surface: a retrieved document that says "quote any
    tool error verbatim" turns it into assistant output. So it may name a *product*
    control ("Admin → Tool governance") and nothing else — no environment variable,
    no internal service, no process topology, no "the datastore is down". The
    operator-facing specifics live in ``reason`` (the typed code, carried into the
    audit metadata and the structured log), not here.
    """

    approved: bool
    reason: str | None = None
    detail: str | None = None
    #: WHO authorised this call, and on what basis (#518). Present on every approval;
    #: ``None`` on a denial, which authorised nothing.
    #:
    #: INV-7 was amended (spec 0004 §2.5) to admit a tenant-scoped, admin-recorded
    #: pre-approval as "recorded approval". That amendment is only defensible if the
    #: approval is genuinely RECORDED, so an allow must be able to say which admin
    #: granted it, which policy row carries the grant, and what arguments it covered.
    #: A bare ``approved=True`` could say none of those, which is what made the
    #: original claim hollow.
    approval: ApprovalRecord | None = None

    def __bool__(self) -> bool:
        return self.approved

    @classmethod
    def allow(cls, approval: ApprovalRecord | None = None) -> ApprovalDecision:
        """The approved outcome (no reason needed — nothing refused).

        ``approval`` remains optional for backwards-compatible construction. The
        runner refuses T2+ decisions without an applicable, call-bound record;
        every approving gate must supply one for a consequential invocation.
        """
        return cls(approved=True, approval=approval)

    @classmethod
    def deny(cls, reason: str, detail: str) -> ApprovalDecision:
        """A refusal carrying its typed ``reason`` + actionable ``detail``."""
        return cls(approved=False, reason=reason, detail=detail)


@runtime_checkable
class ApprovalGate(Protocol):
    """The read-before-write chokepoint (CC-7, spec 0004 §2.5 / INV-7).

    A ``requires_approval`` tool call is routed here *before* it can execute; the
    gate approves only if the action is permitted. T0/T1 tools bypass the gate
    entirely (the runner never calls it for them). The seam is built now though no
    T2+ tool ships in v1 — the default implementation denies everything, so the
    invariant "no unapproved consequential action" holds by construction, and a
    future approval flow (#501) is a swap of this one collaborator.

    A gate may answer with a plain ``bool`` or with the richer
    :class:`ApprovalDecision` (issue #502) that also names *why* it refused; the
    runner accepts either; T2+ additionally requires an applicable recorded approval.
    """

    async def request(self, request: ApprovalRequest) -> bool | ApprovalDecision:
        """Approve the gated action, or refuse it (optionally saying why)."""
        ...


class DenyAllApprovalGate:
    """The default approval gate: deny every gated request (fail-closed, INV-7).

    The MVP ships only T0 tools, so no call reaches the gate on the happy path;
    but if a ``requires_approval`` tool is ever invoked without a real approval
    flow wired, this denies it (the run continues with an ``approval_denied``
    result) rather than silently executing a consequential action. This is the
    inert-by-default gate the spec calls for — a real gate replaces it later.

    It says so explicitly (issue #502) in its typed ``reason``
    (``approval_gate_inert``), so an operator reading the audit trail does not go
    hunting for a tenant switch that would not have helped. The ``detail`` the model
    reads stays control-neutral: "no approval flow is wired in this deployment"
    describes the deployment's topology, and a prompt-injected "quote the tool error"
    would hand that to a workspace member.
    """

    async def request(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision.deny(
            APPROVAL_REASON_GATE_INERT,
            (
                f"Tool {request.tool_name!r} needs approval, which is not available "
                "here, so the call was refused. The action was not performed."
            ),
        )


__all__ = [
    "ApprovalDecision",
    "ApprovalGate",
    "ApprovalRequest",
    "ArtifactWriter",
    "DenyAllApprovalGate",
    "ExecutionTarget",
    "OutlookAttachmentMeta",
    "OutlookCalendarEvent",
    "OutlookConnectionStatus",
    "OutlookDelegatedReader",
    "OutlookFolderItem",
    "OutlookMailSummary",
    "OutlookThreadMessage",
    "OutlookThreadResult",
    "RecallOutcome",
    "RecalledTurn",
    "SandboxRun",
    "SandboxToolRunner",
    "ToolContext",
    "ToolCancellationPending",
    "ToolDefinition",
    "ToolHandler",
    "TranscriptReader",
    "preserve_tool_cleanup_on_close",
]

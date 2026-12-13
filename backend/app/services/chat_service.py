"""Chat sessions + messages use-cases (CC-6 #24 / CC-11 #26).

The orchestration layer for the ``/chat`` surface (ADR-0004: ``services/``
compose adapters; routers call exactly one service). It pairs the tenant-scoped
``db/`` chat repositories (the only SQL) with the #47 model allow-list and turns
the storage-faithful entities into the wire projections the contract requires
(``message_count`` computed here; citations hydrated for history).

**Tenancy + ownership (spec 0004 §2.1/§2.2, INV-1/INV-2 — deny by default).**
Every operation is scoped to the caller's tenant (the repository) *and* the
caller's ownership (this service). A session in another tenant — or owned by
another user — is treated as **non-existent**: the read/update returns ``None``
and the router maps that to **404** (existence non-disclosure; never 403). The
``owner_id``/``tenant_id`` come from the resolved principal, never request input.

**Send (the 202 contract).** :meth:`send_message` validates the (optional)
per-turn ``model`` against the allow-list (unknown → 422, INV-8), persists the
**user** message, and returns the persisted message + a fresh ``stream_id``. The
*answer* is produced asynchronously by the :class:`~app.services.chat_runtime`
runtime and streamed over the WS backplane keyed by that id — this service owns
only the synchronous, transactional part (the user turn); the router launches the
runtime after committing.

Cursor pagination mirrors the collections/documents keyset: an opaque cursor
encodes the boundary row **id**; the repository resolves its timestamp in-DB. A
malformed cursor is rejected fail-closed (422).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, DependencyError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.evidence_handles import WebCitationRepository
from app.db.repositories import (
    AssistantRepository,
    AssistantVersionRepository,
    ChatSessionRepository,
    CitationRepository,
    CitationView,
    CodeRunRepository,
    GroupRepository,
    LlmProviderRepository,
    LlmUsageRepository,
    MessageRepository,
    SessionSummaryRepository,
    ToolInvocationRepository,
    UserPreferenceRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.chat import WebCitation
from app.domain.entities import (
    AssistantStatus,
    AuditOutcome,
    ChatSession,
    LlmUsageRecord,
    LlmUsageTotals,
    Message,
    MessageRole,
    ToolInvocation,
)
from app.domain.llm import ChatMessage, Role
from app.domain.session_title import derive_session_title
from app.domain.summary import stored_summary_text
from app.llm.context import ContextConfig, history_token_floor, input_budget_for_model
from app.realtime.backplane import Backplane, StreamOwner
from app.retrieval.permissions import AllowSet
from app.services.assistant_runtime import AssistantRunConfig, assemble_run_config
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource
from app.services.citation_access import enforce_citation_permissions, resolve_permitted_documents
from app.services.knowledge_scope import (
    EffectiveKnowledgeScope,
    effective_scope_from_version,
)
from app.services.models_service import is_allowed_model
from app.services.provider_models import (
    is_allowed_provider_model,
    is_provider_model_id,
    parse_provider_model_id,
)

_MIN_LIMIT = 1
_MAX_LIMIT = 100
_DEFAULT_LIMIT = 20

log = get_logger(__name__)

# History is no longer pre-sliced to a fixed count here (#424 re-review): the
# prior messages are handed to the runtime's token-budgeted context assembler
# (ADR-0016 §1 / #410), which keeps as many recent turns as the model's input
# window allows and trims the rest oldest-first, *logging* what it drops. A
# fixed slice here would silently discard turns that would have fit.
#
# The LOAD is bounded by that same budget (#428): history is read newest-first
# in pages and the read stops once the turns already held provably exceed the
# model's whole input budget (``history_token_floor`` is a lower bound on what
# the assembler charges per turn). Every older turn would be trimmed by the
# assembler anyway, so the assembled prompt is identical — the assembler stays
# the semantic limiter; this only bounds the query and the memory.
# Page sizes for that read: the first page covers ordinary sessions in ONE
# query; later pages double (capped) so a long session needs few round trips
# while over-fetch past the stop point stays bounded by one page.
_HISTORY_FIRST_PAGE = 100
_HISTORY_MAX_PAGE = 400
_PROMPT_ROLES = {MessageRole.USER: Role.USER, MessageRole.ASSISTANT: Role.ASSISTANT}


@dataclass(frozen=True, slots=True)
class SessionView:
    """A chat session projected for the wire (contract ``ChatSession``).

    ``effective_scope`` is the PINNED assistant version's governing scope
    (#581, contract ``EffectiveKnowledgeScope``); ``None`` for ad-hoc chat.
    """

    session: ChatSession
    message_count: int
    effective_scope: EffectiveKnowledgeScope | None = None
    fork_origin: tuple[UUID, UUID] | None = None


@dataclass(frozen=True, slots=True)
class SessionPage:
    """One page of sessions + the opaque cursor for the next page."""

    items: list[SessionView]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class MessageView:
    """A message + its hydrated citations and tool trace (contract ``Message``).

    ``tool_invocations`` (#377) carries the governed tool calls behind an
    assistant message (oldest first; ``[]`` for user messages) so a settled
    answer's tool activity stays visible in the thread, not only in the audit log.
    """

    message: Message
    citations: list[CitationView]
    tool_invocations: list[ToolInvocation] = field(default_factory=list)
    web_citations: list[WebCitation] = field(default_factory=list)
    code_run_ids: dict[UUID, UUID] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MessagePage:
    """One page of messages (oldest → newest) + the next cursor."""

    items: list[MessageView]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class MessageSearchHit:
    """One matching message: bounded excerpt + offsets of the match inside it."""

    message_id: UUID
    session_id: UUID
    session_title: str
    role: str
    created_at: datetime
    snippet: str
    match_start: int
    match_end: int


@dataclass(frozen=True, slots=True)
class MessageSearchPage:
    items: list[MessageSearchHit]
    total: int
    has_more: bool


_SNIPPET_RADIUS = 80


def _excerpt(content: str, query: str) -> tuple[str, int, int]:
    """A bounded excerpt around the first case-insensitive match (plain text)."""
    idx = content.lower().find(query.lower())
    if idx < 0:  # casefold length drift: fall back to the head, no highlight
        return content[: 2 * _SNIPPET_RADIUS], 0, 0
    start = max(0, idx - _SNIPPET_RADIUS)
    end = min(len(content), idx + len(query) + _SNIPPET_RADIUS)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(content) else ""
    body = content[start:end]
    mstart = len(prefix) + idx - start
    return prefix + body + suffix, mstart, mstart + len(query)


@dataclass(frozen=True, slots=True)
class SessionUsageView:
    """A session's token/context accounting for the wire (spec 0007 #429).

    ``totals`` sums every produced answer's usage; ``last`` is the most recent
    answer's record (``None`` before the first answer); ``input_budget_tokens``
    is the assembler's input budget for the session's model (window − output
    headroom − safety margin) with ``window_known=False`` when the model was
    absent from the model map and the configured fallback window was used.
    """

    model: str
    totals: LlmUsageTotals
    last: LlmUsageRecord | None
    input_budget_tokens: int
    window_known: bool
    tool_counts: list[tuple[str, int, int]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class SendResult:
    """The outcome of a send: the persisted user message + the answer stream id.

    The router serialises ``user_message`` into the 202 ``SendMessageResponse``
    and uses ``stream_id`` / ``model`` / ``history`` to launch the answer runtime.
    ``assistant_config`` is the assembled run config when the session is pinned to
    an assistant version (ADR-0011 §2), else ``None`` (ad-hoc chat).
    ``custom_instructions`` is the asking user's per-account preamble (from their
    preferences, resolved here where the principal + session are already held); the
    runtime prepends it to the system prompt before the grounding contract.
    """

    user_message: Message
    stream_id: str
    model: str
    history: tuple[Message, ...]
    assistant_config: AssistantRunConfig | None = None
    custom_instructions: str | None = None
    #: The session's rolling summary text (#416) — ``None`` until the async
    #: summarizer has produced one. ``history`` then contains only turns NEWER
    #: than the summary's coverage.
    summary: str | None = None
    #: The previous answer's cited-evidence digest — ID pairs only; the runtime
    #: rehydrates them under the requester's CURRENT permissions (INV-2).
    evidence: tuple[tuple[UUID, UUID], ...] = ()
    #: {document_id: name} the summary text mentions — the runtime redacts the
    #: names of no-longer-permitted documents before the text reaches a prompt.
    mentioned_documents: tuple[tuple[UUID, str], ...] = ()
    #: Exact cursor used to select history; None means no compaction this answer.
    compaction_cursor: tuple[datetime, UUID] | None = None


# --- Cursor codec (opaque; carries the boundary row id) ---------------------

_SESSION_CURSOR_PREFIX = "chs:"
_MESSAGE_CURSOR_PREFIX = "msg:"


def _encode_cursor(prefix: str, row_id: UUID) -> str:
    raw = f"{prefix}{row_id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_cursor(prefix: str, cursor: str) -> UUID:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ValidationError("Invalid pagination cursor.", code="invalid_cursor") from exc
    if not raw.startswith(prefix):
        raise ValidationError("Invalid pagination cursor.", code="invalid_cursor")
    try:
        return UUID(raw[len(prefix) :])
    except ValueError as exc:
        raise ValidationError("Invalid pagination cursor.", code="invalid_cursor") from exc


def _clamp_limit(limit: int | None) -> int:
    if limit is None:
        return _DEFAULT_LIMIT
    return max(_MIN_LIMIT, min(_MAX_LIMIT, limit))


class SandboxLifecycle(Protocol):
    """Narrow deletion hook; the sandbox module owns container lifecycle."""

    async def close(self, chat_session_id: UUID) -> None: ...


class ChatService:
    """Create / list / get / update / delete sessions + send/list messages.

    Constructed per-request with the session, the resolved ``tenant_id`` /
    ``owner_id`` (both from the token), and the process ``Settings`` (the model
    allow-list + default model). All ownership/tenancy enforcement lives here.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        owner_id: UUID,
        settings: Settings,
        sandbox_lifecycle: SandboxLifecycle | None = None,
        audit: AuditSink | None = None,
        denials: PermissionDeniedContext,
    ) -> None:
        self._sessions = ChatSessionRepository(session, tenant_id)
        self._messages = MessageRepository(session, tenant_id)
        self._citations = CitationRepository(session, tenant_id)
        self._tool_invocations = ToolInvocationRepository(session, tenant_id)
        self._prefs = UserPreferenceRepository(session, tenant_id)
        self._summaries = SessionSummaryRepository(session, tenant_id)
        self._assistants = AssistantRepository(session, tenant_id)
        self._versions = AssistantVersionRepository(session, tenant_id)
        # The tenant's LLM providers — the DB half of the model allow-list: a
        # ``provider:`` model id is valid only if it resolves to an enabled provider
        # in this tenant with the raw id in its discovered snapshot (PR 2a, INV-1).
        self._providers = LlmProviderRepository(session, tenant_id)
        self._usage = LlmUsageRepository(session, tenant_id)
        self._groups = GroupRepository(session, tenant_id)
        self._session = session
        self._tenant_id = tenant_id
        self._owner_id = owner_id
        self._settings = settings
        self._sandbox_lifecycle = sandbox_lifecycle
        # The ordinary sink stays optional because only citation withholding uses
        # it.  The durable denial recorder and origin context are mandatory:
        # every authenticated direct-resource 404 guard below must be auditable
        # even when a service is constructed outside the HTTP router.
        self._audit = audit
        denials.assert_user(tenant_id, owner_id)
        self._denials = denials
        self._request_id = denials.request_id
        self._source_ip = denials.source_ip
        self._allow_set_cache: AllowSet | None = None

    # --- model selection ----------------------------------------------------

    def _default_model(self) -> str:
        for m in self._settings.chat_model_registry:
            if m.is_default:
                return m.id
        # The settings validator guarantees exactly one default; this is belt-and
        # braces for the type-checker.
        return self._settings.chat_model_registry[0].id

    async def _is_allowed(self, model_id: str) -> bool:
        """Whether ``model_id`` is a config OR a valid tenant provider model (PR 2a).

        A ``provider:`` id is checked against the tenant's enabled providers + their
        discovered snapshot (unknown / disabled / cross-tenant → False); any other
        id falls back to the pure config allow-list — so a built-in model still
        validates without a DB hit.
        """
        if is_provider_model_id(model_id):
            return await is_allowed_provider_model(model_id, self._providers)
        return is_allowed_model(model_id, self._settings)

    async def _resolve_model(self, requested: str | None) -> str:
        """Validate the requested model against the allow-list, or use the default.

        ``None`` ⇒ the configured server default. A non-empty unknown id is
        rejected (422, INV-8) before any session is created or message persisted.
        A ``provider:`` id is validated against the tenant's enabled providers
        (PR 2a) so a discovered provider model is selectable.
        """
        if requested is None:
            return self._default_model()
        if not await self._is_allowed(requested):
            raise ValidationError(f"Unknown model {requested!r}.", code="unknown_model")
        return requested

    async def _resolved_default_model(self) -> str:
        """The caller's effective default for a NEW session (spec 0005 AC-P4).

        Their stored preference default if set *and* still in the registry;
        otherwise the server default. Fail-closed: a stored model that has since
        left the registry is ignored rather than erroring, so a removed model
        never strands a new chat.
        """
        prefs = await self._prefs.get(self._owner_id)
        if (
            prefs is not None
            and prefs.default_model is not None
            and await self._is_allowed(prefs.default_model)
        ):
            return prefs.default_model
        return self._default_model()

    # --- ownership ----------------------------------------------------------

    def _owns(self, session: ChatSession) -> bool:
        return session.owner_id == self._owner_id

    async def _visible_session(
        self,
        session_id: UUID,
        *,
        attempted_action: str,
    ) -> ChatSession | None:
        """Resolve one owned session or durably audit its non-disclosing 404."""
        session = await self._sessions.get(session_id)
        if session is not None and self._owns(session):
            # An authorized snapshot is independent of the original chat, but
            # never outlives a source grant. Preserve the owner's deletion path.
            if attempted_action == "chat.session.delete" or await self._can_reuse_sources(
                session.fork_source_document_ids or ()
            ):
                return session
        await self._denials.emit(
            resource_type="chat_session",
            resource_id=str(session_id),
            attempted_action=attempted_action,
            reason="not_visible",
        )
        return None

    async def _resolve_scope(self, session: ChatSession) -> EffectiveKnowledgeScope | None:
        """The pinned version's effective scope, or ``None`` for ad-hoc chat.

        The version load is tenant-scoped (INV-1) and only runs for a session
        already proven visible to the caller, so scope inherits the session's
        own 404 rules. A pinned version that no longer resolves in this
        tenant degrades to ``None`` rather than fabricating a scope.
        """
        if session.assistant_id is None or session.assistant_version_id is None:
            return None
        version = await self._versions.get(session.assistant_version_id)
        if version is None or version.assistant_id != session.assistant_id:
            return None
        return effective_scope_from_version(assistant_id=session.assistant_id, version=version)

    async def _view(self, session: ChatSession) -> SessionView:
        count = await self._sessions.count_messages(session.id)
        origin = None
        if session.fork_origin_session_id and session.fork_origin_message_id:
            parent = await self._sessions.get(session.fork_origin_session_id)
            if (
                parent
                and self._owns(parent)
                and await self._can_reuse_sources(parent.fork_source_document_ids or ())
            ):
                target = await self._messages.get(session.fork_origin_message_id)
                if (
                    target
                    and target.session_id == parent.id
                    and target.role is MessageRole.ASSISTANT
                ):
                    origin = (parent.id, target.id)
        return SessionView(
            fork_origin=origin,
            session=session,
            message_count=count,
            effective_scope=await self._resolve_scope(session),
        )

    # --- session use-cases --------------------------------------------------

    async def _can_reuse_sources(self, ids: tuple[UUID, ...]) -> bool:
        if not ids:
            return True
        permitted = await resolve_permitted_documents(
            self._session, allow_set=await self._resolve_allow_set(), document_ids=ids
        )
        return permitted == set(ids)

    async def _authorize_fork(self, parent: ChatSession, sources: tuple[UUID, ...]) -> None:
        if not self._owns(parent) or parent.tenant_id != self._tenant_id:
            raise NotFoundError("Chat answer not found.")
        if not await self._is_allowed(parent.model):
            raise ConflictError("Choose an available model for this conversation before forking.")
        if parent.assistant_bound or parent.assistant_id or parent.assistant_version_id:
            assistant = (
                await self._assistants.get(parent.assistant_id) if parent.assistant_id else None
            )
            if (
                assistant is None
                or assistant.owner_id != self._owner_id
                or assistant.status is not AssistantStatus.PUBLISHED
                or await self._resolve_scope(parent) is None
            ):
                raise ConflictError("This assistant version is no longer available.")
        if not await self._can_reuse_sources((*sources, *(parent.fork_source_document_ids or ()))):
            raise ConflictError("The selected history can no longer be copied.")

    @audited_resource("chat.session.fork", "chat_session", "session_id", missing_result=True)
    async def fork_session(self, session_id: UUID, *, message_id: UUID) -> SessionView | None:
        """Copy approved history and record the child in the same transaction."""
        from app.db.chat_forks import ChatForkRepository

        if self._audit is None:
            raise DependencyError("Fork audit is unavailable.")
        branch = await ChatForkRepository(self._session, self._tenant_id).fork(
            owner_id=self._owner_id,
            session_id=session_id,
            message_id=message_id,
            authorize=self._authorize_fork,
        )
        if branch is None:
            await self._denials.emit(
                resource_type="chat_session",
                resource_id=str(session_id),
                attempted_action="chat.session.fork",
                reason="not_visible",
            )
            return None
        await self._audit.emit(
            action=AuditAction.CHAT_SESSION_FORKED,
            actor=AuditActor.user(self._owner_id),
            resource_type="chat_session",
            resource_id=str(branch.session.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "message_count": branch.message_count,
                "citation_count": branch.citation_count,
            },
        )
        return SessionView(
            session=branch.session,
            message_count=branch.message_count,
            fork_origin=(session_id, message_id),
            effective_scope=await self._resolve_scope(branch.session),
        )

    @audited_resource("chat.session.create", "assistant", "assistant_id")
    async def create_session(
        self, *, title: str | None, model: str | None, assistant_id: UUID | None = None
    ) -> SessionView:
        """Create a session owned by the caller.

        With no explicit ``model`` the caller's saved **default-model preference**
        seeds it (spec 0005 AC-P4), falling back to the server default; an explicit
        model is validated against the allow-list (unknown → 422, INV-8).

        With an ``assistant_id`` (ADR-0011 §5) the server resolves the assistant
        (cross-tenant / non-owned / non-granted → 404, existence non-disclosure),
        **pins its current published version** (a non-published / disabled
        assistant → 422), and stamps both FKs on the session. The assistant's
        model default seeds the session model when the caller supplied none. Ad-hoc
        (no ``assistant_id``) is unchanged.
        """
        if assistant_id is None:
            resolved = (
                await self._resolved_default_model()
                if model is None
                else await self._resolve_model(model)
            )
            session = await self._sessions.create(
                owner_id=self._owner_id, model=resolved, title=title or ""
            )
            return SessionView(session=session, message_count=0)

        assistant = await self._assistants.get(assistant_id)
        if assistant is None or assistant.owner_id != self._owner_id:
            # Cross-tenant / non-owned / non-granted → 404 (INV-1/INV-2). Sharing
            # via grants is a follow-up (ADR-0011 §1); for now only the owner may
            # start a session from an assistant.
            await self._denials.emit(
                resource_type="assistant",
                resource_id=str(assistant_id),
                attempted_action="chat.session.create",
                reason="not_visible",
            )
            raise NotFoundError("Assistant not found.")
        if assistant.status is not AssistantStatus.PUBLISHED:
            raise ValidationError(
                "Only a published assistant can start a session.",
                code="assistant_not_published",
            )
        head = await self._versions.get_head(assistant.id)
        if head is None:  # pragma: no cover — published implies a version exists
            raise ValidationError(
                "The assistant has no published version.", code="assistant_not_published"
            )
        # Model precedence: an explicit request model wins; else the assistant's
        # frozen model default; else the caller's / server default (fail-closed).
        if model is not None:
            resolved = await self._resolve_model(model)
        else:
            frozen_model = head.config.get("model")
            resolved = (
                frozen_model
                if isinstance(frozen_model, str)
                and frozen_model
                and await self._is_allowed(frozen_model)
                else await self._resolved_default_model()
            )
        session = await self._sessions.create(
            owner_id=self._owner_id,
            model=resolved,
            title=title or "",
            assistant_id=assistant.id,
            assistant_version_id=head.id,
        )
        return SessionView(
            session=session,
            message_count=0,
            effective_scope=effective_scope_from_version(assistant_id=assistant.id, version=head),
        )

    async def list_sessions(self, *, cursor: str | None, limit: int | None) -> SessionPage:
        """A keyset page of the caller's own sessions (newest-updated first)."""
        page_size = _clamp_limit(limit)
        after_id = _decode_cursor(_SESSION_CURSOR_PREFIX, cursor) if cursor else None
        rows = await self._sessions.list_for_owner_page(
            self._owner_id, limit=page_size + 1, after_id=after_id
        )
        has_more = len(rows) > page_size
        page = rows[:page_size]
        next_cursor = (
            _encode_cursor(_SESSION_CURSOR_PREFIX, page[-1].id) if has_more and page else None
        )
        # One grouped count for the whole page (no per-row COUNT — #396); the
        # single-session paths keep `_view`.
        counts = await self._sessions.count_for_sessions([s.id for s in page])
        # Pinned scopes for the whole page in one query (#581, no N+1).
        versions = await self._versions.get_many(
            [s.assistant_version_id for s in page if s.assistant_version_id is not None]
        )
        items = []
        for s in page:
            scope: EffectiveKnowledgeScope | None = None
            if s.assistant_id is not None and s.assistant_version_id is not None:
                version = versions.get(s.assistant_version_id)
                if version is not None and version.assistant_id == s.assistant_id:
                    scope = effective_scope_from_version(
                        assistant_id=s.assistant_id, version=version
                    )
            items.append(
                SessionView(session=s, message_count=counts.get(s.id, 0), effective_scope=scope)
            )
        return SessionPage(items=items, next_cursor=next_cursor)

    async def search_messages(self, *, query: str, limit: int, offset: int) -> MessageSearchPage:
        """Search the caller's OWN message bodies (#977); audited without raw text."""
        rows, total = await self._messages.search_for_owner(
            self._owner_id, query=query, limit=limit, offset=offset
        )
        items = []
        for message, title in rows:
            snippet, ms, me = _excerpt(message.content, query)
            items.append(
                MessageSearchHit(
                    message_id=message.id,
                    session_id=message.session_id,
                    session_title=title,
                    role=message.role.value,
                    created_at=message.created_at,
                    snippet=snippet,
                    match_start=ms,
                    match_end=me,
                )
            )
        if self._audit is not None:
            query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()
            await self._audit.emit(
                action=AuditAction.RETRIEVAL_QUERY,
                actor=AuditActor.user(self._owner_id),
                resource_type="chat_message_search",
                resource_id=query_hash,
                outcome=AuditOutcome.ALLOWED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={"query_hash": query_hash, "hit_count": len(items), "total": total},
            )
        return MessageSearchPage(items=items, total=total, has_more=offset + len(items) < total)

    @audited_resource("chat.session.read", "chat_session", "session_id", missing_result=True)
    async def get_session(self, session_id: UUID) -> SessionView | None:
        """Fetch one of the caller's sessions, or ``None`` if not visible (→ 404)."""
        session = await self._visible_session(
            session_id,
            attempted_action="chat.session.read",
        )
        if session is None:
            return None
        return await self._view(session)

    @audited_resource("chat.session.usage", "chat_session", "session_id", missing_result=True)
    async def session_usage(self, session_id: UUID) -> SessionUsageView | None:
        """The session's token/context accounting (spec 0007 #429), or ``None`` (→ 404).

        Sums the session's ``llm_usage`` rows (#409) and reports the input-token
        budget the assembler would grant the session's model — the SAME formula
        answers are actually assembled under (``input_budget_for_model``), so the
        meter can show "last prompt vs window" without a parallel approximation.
        Visibility first (tenant + ownership → 404, INV-1/INV-2); a session with
        no answers yields all-zero totals, never an error.
        """
        session = await self._visible_session(
            session_id,
            attempted_action="chat.session.usage",
        )
        if session is None:
            return None
        totals = await self._usage.totals_for_session(session_id)
        last = await self._usage.last_for_session(session_id)
        # The budget follows the model that ACTUALLY produced the last answer
        # (#434 NEW-2): a per-turn model override records its id on the usage
        # row, so the meter must budget against that — the session default only
        # covers a fresh session with no answers yet. And it resolves a
        # per-tenant ``provider:`` id to its RAW model id before the window
        # lookup (#434 finding 3) — exactly like the runtime's route — so a
        # known-window provider model never falls back to the conservative
        # window. The response's ``model`` is the id the budget was computed
        # for, in its public form.
        source_model = last.model if last is not None else session.model
        budget, window_known = self._answer_input_budget(source_model)
        return SessionUsageView(
            model=source_model,
            totals=totals,
            last=last,
            input_budget_tokens=budget,
            window_known=window_known,
            tool_counts=await self._tool_invocations.counts_for_session(session_id),
        )

    @audited_resource("chat.session.update", "chat_session", "session_id", missing_result=True)
    async def update_session(
        self, session_id: UUID, *, title: str | None, model: str | None
    ) -> SessionView | None:
        """Rename / change the default model of one of the caller's sessions.

        Visibility (tenant + ownership) is established before any write so a
        non-owner's session is never mutated and is reported as 404 (INV-2). A
        supplied ``model`` is validated against the allow-list (422 if unknown).
        """
        existing = await self._visible_session(
            session_id,
            attempted_action="chat.session.update",
        )
        if existing is None:
            return None
        resolved_model = await self._resolve_model(model) if model is not None else None
        updated = await self._sessions.update(session_id, title=title, model=resolved_model)
        if updated is None:
            return None
        return await self._view(updated)

    @audited_resource("chat.session.delete", "chat_session", "session_id", missing_result=True)
    async def delete_session(self, session_id: UUID) -> bool:
        """Delete one of the caller's sessions (cascades to messages/citations)."""
        existing = await self._visible_session(
            session_id,
            attempted_action="chat.session.delete",
        )
        if existing is None:
            return False
        if self._sandbox_lifecycle is not None:
            try:
                await self._sandbox_lifecycle.close(session_id)
            except DependencyError as exc:
                # Deleting user data must not depend on runner availability. The DB
                # cascade removes the lifecycle row; the labelled container is safe to
                # reap later because it has no host mounts, socket, secrets, or network.
                log.warning(
                    "chat.sandbox_cleanup_deferred",
                    chat_session_id=str(session_id),
                    error_type=type(exc).__name__,
                )
        return await self._sessions.delete(session_id)

    # --- message use-cases --------------------------------------------------

    async def _resolve_allow_set(self) -> AllowSet:
        """The requester's read allow-set, including their group principals.

        Mirrors ``DocumentService._resolve_allow_set``: membership is resolved per
        request and never cached across them, so removing someone from a group
        revokes on the next read. A user in no groups narrows to ownership plus
        their own user grants — fail closed.
        """
        if self._allow_set_cache is None:
            group_ids, external_group_ids = await self._groups.user_group_principals(self._owner_id)
            self._allow_set_cache = AllowSet.for_user(
                tenant_id=self._tenant_id,
                user_id=self._owner_id,
                group_ids=group_ids,
                external_group_ids=external_group_ids,
            )
        return self._allow_set_cache

    async def _filter_citations(
        self,
        citations_by_message: dict[uuid.UUID, list[CitationView]],
        *,
        session_id: UUID,
    ) -> dict[uuid.UUID, list[CitationView]]:
        """Re-check every hydrated citation against CURRENT permissions (#536, INV-2).

        The rule itself lives in ``services.citation_access``: the agent-run detail
        serves the same stored evidence and must withhold the same things (#558),
        and a second copy here is how the two would drift.
        """
        return await enforce_citation_permissions(
            self._session,
            allow_set=await self._resolve_allow_set(),
            citations_by_key=citations_by_message,
            surface="transcript",
            resource_type="session",
            resource_id=str(session_id),
            actor_id=self._owner_id,
            audit=self._audit,
            request_id=self._request_id,
            source_ip=self._source_ip,
        )

    @audited_resource("chat.messages.read", "chat_session", "session_id", missing_result=True)
    async def list_messages(
        self, session_id: UUID, *, cursor: str | None, limit: int | None
    ) -> MessagePage | None:
        """A keyset page of a session's messages (oldest → newest) with citations.

        Returns ``None`` if the session is not visible to the caller (→ 404).
        Citations are hydrated in one batched join (no N+1); assistant messages
        carry their passage-level citations, user messages carry ``[]``.
        """
        session = await self._visible_session(
            session_id,
            attempted_action="chat.messages.read",
        )
        if session is None:
            return None
        page_size = _clamp_limit(limit)
        after_id = _decode_cursor(_MESSAGE_CURSOR_PREFIX, cursor) if cursor else None
        rows = await self._messages.list_for_session_page(
            session_id, limit=page_size + 1, after_id=after_id
        )
        has_more = len(rows) > page_size
        page = rows[:page_size]
        next_cursor = (
            _encode_cursor(_MESSAGE_CURSOR_PREFIX, page[-1].id) if has_more and page else None
        )
        citations_by_message = await self._citations.list_for_messages_hydrated(
            [m.id for m in page]
        )
        # INV-2 on the READ, not only at write time (#536).
        citations_by_message = await self._filter_citations(
            citations_by_message, session_id=session_id
        )
        # The governed tool trace per assistant message (#377) — batched like
        # citations (no N+1); user messages simply have no rows.
        tools_by_message = await self._tool_invocations.list_for_messages([m.id for m in page])
        code_run_ids = await CodeRunRepository(
            self._session, self._tenant_id
        ).visible_ids_for_invocations(
            owner_id=self._owner_id,
            session_id=session_id,
            invocation_ids=[
                tool.id
                for tools in tools_by_message.values()
                for tool in tools
                if tool.tool_name == "run_python"
            ],
        )
        web_by_message = await WebCitationRepository(
            self._session, self._tenant_id
        ).list_for_messages([m.id for m in page])
        items = [
            MessageView(
                message=m,
                citations=citations_by_message.get(m.id, []),
                tool_invocations=tools_by_message.get(m.id, []),
                web_citations=web_by_message.get(m.id, []),
                code_run_ids=code_run_ids,
            )
            for m in page
        ]
        return MessagePage(items=items, next_cursor=next_cursor)

    @audited_resource("chat.message.send", "chat_session", "session_id", missing_result=True)
    async def send_message(
        self, session_id: UUID, *, content: str, model: str | None, backplane: Backplane
    ) -> SendResult | None:
        """Persist a user message and prepare the answer stream (the 202 path).

        Returns ``None`` if the session is not visible to the caller (→ 404). The
        per-turn ``model`` (or the session default) is validated against the
        allow-list (422 if unknown) *before* anything is persisted. On success the
        user message is added, the session is touched (re-sorts the list), and a
        fresh ``stream_id`` + the recent history are returned for the runtime. The
        caller commits, then launches the runtime.

        The minted ``stream_id`` is **bound to the asking principal** (owner +
        tenant) on the backplane before it is handed back (INV-1/INV-2): a bare
        random id carries no identity, so without this binding any authenticated
        — even cross-tenant — client that learned the id could subscribe and read
        another user's answer (incl. permitted-only citation snippets). The WS
        consumer verifies this binding before relaying a single envelope.
        """
        session = await self._visible_session(
            session_id,
            attempted_action="chat.message.send",
        )
        if session is None:
            return None
        # Per-turn override validated against the allow-list; else the session's
        # default (itself a validated allow-list id at create/update time).
        resolved_model = await self._resolve_model(model) if model is not None else session.model
        # If the session is pinned to an assistant version, assemble its run config
        # (ADR-0011 §2): instructions → system prompt, tool_allowlist → allowed set,
        # knowledge_scope → the narrowing retrieval filter. Load the exact pinned
        # version so the run is reproducible even after the assistant is edited.
        assistant_config = await self._load_assistant_config(session)
        # The asking user's per-account custom instructions (spec: user settings). Read
        # from THEIR preferences row (tenant-scoped, keyed off the resolved owner — never
        # request input); threaded to the runtime, which prepends it to the system prompt
        # before the grounding contract. A fresh user / cleared value is ``None`` (ad-hoc
        # chat, unchanged). Resolved here where the principal + session are already held,
        # not inside the gateway.
        custom_instructions = await self._resolve_custom_instructions()
        # Rolling-summary window (#416, ADR-0016 §3.2): turns the summary
        # already covers are NOT resent verbatim — the runtime gets
        # [summary] + [newer turns], filtered IN SQL by the durable coverage
        # cursor ((created_at, id), #446 finding 5 — valid even after the
        # boundary row is pruned, and never a full-conversation Python scan).
        # No summary/cursor ⇒ the full prior list — today's behavior (AC-4).
        summary_row = await self._summaries.get_for_session(session_id)
        summary_text: str | None = None
        evidence: tuple[tuple[UUID, UUID], ...] = ()
        mentioned: tuple[tuple[UUID, str], ...] = ()
        compaction_cursor: tuple[datetime, UUID] | None = None
        if summary_row is not None:
            evidence = summary_row.evidence
            mentioned = summary_row.mentioned_documents
            # #573 validate-on-read: a stored summary is untrusted data. A row
            # that fails the strict schema / bounded leakage checks is treated
            # as ABSENT — no summary text and no compaction cursor, so this
            # turn falls back to the full verbatim history below. Only a
            # sanitized reason code is logged, never the stored payload.
            summary_text, invalid_reason = stored_summary_text(summary_row.summary)
            if summary_row.summary and summary_text is None:
                log.warning(
                    "chat.summary_rejected_on_read",
                    session_id=str(session_id),
                    reason=invalid_reason,
                )
                mentioned = ()
        if (
            summary_row is not None
            and summary_text
            and summary_row.covers_through_created_at is not None
            and summary_row.covers_through_message_id is not None
        ):
            compaction_cursor = (
                summary_row.covers_through_created_at,
                summary_row.covers_through_message_id,
            )
        prior = await self._load_history(
            session_id,
            model=resolved_model,
            after=compaction_cursor,
        )
        user_message = await self._messages.add(
            session_id=session_id,
            role=MessageRole.USER,
            content=content,
            model=None,
        )
        await self._sessions.touch(session_id, auto_title=self._auto_title(session, prior, content))
        stream_id = uuid.uuid4().hex
        await backplane.bind_owner(
            stream_id,
            StreamOwner(owner_id=self._owner_id, tenant_id=self._tenant_id),
        )
        return SendResult(
            user_message=user_message,
            stream_id=stream_id,
            model=resolved_model,
            history=tuple(prior),
            assistant_config=assistant_config,
            custom_instructions=custom_instructions,
            summary=summary_text,
            evidence=evidence,
            mentioned_documents=mentioned,
            compaction_cursor=compaction_cursor,
        )

    @staticmethod
    def _auto_title(session: ChatSession, prior: list[Message], content: str) -> str | None:
        """The title an UNTITLED session takes from its first user message (#379).

        ``None`` when the session already has a title — a user-set title (at
        create or by rename) is never replaced. Otherwise the deterministic
        truncation of the conversation's first user turn: the earliest user
        message in the already-loaded history (a legacy untitled session keeps its
        opening question), else the message being sent. No extra query: the
        repository re-checks "still untitled" inside the touch UPDATE itself.
        """
        if session.title.strip():
            return None
        first = next((m.content for m in prior if m.role is MessageRole.USER), content)
        return derive_session_title(first) or None

    async def _load_history(
        self,
        session_id: UUID,
        *,
        model: str,
        after: tuple[datetime, UUID] | None,
    ) -> list[Message]:
        """The prior turns the assembler can use, oldest → newest, loaded in bounded pages.

        Pages newest-first (``list_for_session_newest_first``) and stops as soon
        as the summed :func:`history_token_floor` of the user/assistant turns held
        exceeds the model's input budget — the SAME budget
        ``assemble_context`` applies for this model. Because each floor is a
        lower bound on the turn's real assembled cost, the assembler would trim
        every older turn regardless, so the result assembles the identical prompt
        while never materialising the rest of a long session. A session within
        budget is returned whole (one query when it fits in the first page). ``after``
        is the rolling-summary coverage cursor (#416): only newer turns qualify.
        """
        budget, _known = self._answer_input_budget(model)
        newest_first: list[Message] = []
        floor = 0
        before_id: UUID | None = None
        page_size = _HISTORY_FIRST_PAGE
        while True:
            page = await self._messages.list_for_session_newest_first(
                session_id,
                limit=page_size,
                before_id=before_id,
                after_created_at=after[0] if after is not None else None,
                after_message_id=after[1] if after is not None else None,
            )
            for message in page:
                newest_first.append(message)
                role = _PROMPT_ROLES.get(message.role)
                if role is None:
                    continue  # never projected into the prompt; costs nothing there
                floor += history_token_floor(ChatMessage(role=role, content=message.content))
                if floor > budget:
                    newest_first.reverse()
                    return newest_first
            if len(page) < page_size:
                newest_first.reverse()
                return newest_first
            before_id = page[-1].id
            page_size = min(page_size * 2, _HISTORY_MAX_PAGE)

    def _answer_input_budget(self, model: str) -> tuple[int, bool]:
        """The input-token budget answers for ``model`` are assembled under — ``(budget, known)``.

        Resolves a per-tenant ``provider:`` id to its RAW model id first, exactly
        like the runtime's route (#434 finding 3), so the window lookup matches
        the one ``assemble_context`` performs. Shared with :meth:`session_usage`.
        """
        parsed = parse_provider_model_id(model)
        budget_model = parsed[1] if parsed is not None else model
        return input_budget_for_model(
            budget_model,
            ContextConfig(
                fallback_max_input_tokens=self._settings.context_fallback_max_input_tokens,
                output_headroom_tokens=self._settings.context_output_headroom_tokens,
            ),
        )

    async def _resolve_custom_instructions(self) -> str | None:
        """The asking user's stored custom instructions for this turn, or ``None``.

        Reads the caller's own preferences row (tenant-scoped repository, keyed off
        the resolved ``owner_id``). A fresh user (no row) or a cleared value yields
        ``None`` — the runtime then composes the system prompt exactly as ad-hoc chat.
        """
        prefs = await self._prefs.get(self._owner_id)
        if prefs is None:
            return None
        return prefs.custom_instructions

    async def _load_assistant_config(self, session: ChatSession) -> AssistantRunConfig | None:
        """Assemble the run config for a session's pinned assistant version (or None).

        Tenant-scoped (the repository); a version pinned in this tenant is loaded
        and assembled into the run inputs, stamped with its assistant/version ids
        for the answer audit (INV-6).

        **Fail closed (#581).** A session that was started from an assistant —
        evidence: a live pin, or the durable ``assistant_bound`` marker that
        survives ``ON DELETE SET NULL`` — whose pinned config can no longer be
        loaded (assistant/version deleted, or the pin nulled) raises a typed
        **422** ``assistant_config_unavailable`` here, using the send endpoint's
        existing validation-problem response, before the user message
        is persisted and before any retrieval or model call. It NEVER silently
        falls back to unrestricted ad-hoc chat: the published knowledge scope
        is a governance boundary, not an availability hint. A genuinely ad-hoc
        session (never bound) returns ``None`` exactly as before.
        """
        bound = (
            session.assistant_bound
            or session.assistant_id is not None
            or session.assistant_version_id is not None
        )
        if not bound:
            return None
        version = (
            await self._versions.get(session.assistant_version_id)
            if session.assistant_version_id is not None
            else None
        )
        if version is None:
            raise ValidationError(
                "This conversation was started from an assistant whose published "
                "configuration is no longer available, so it cannot continue. "
                "Start a new conversation to chat without that assistant.",
                code="assistant_config_unavailable",
            )
        return assemble_run_config(
            version.config,
            assistant_id=version.assistant_id,
            assistant_version_id=version.id,
        )


__all__ = [
    "ChatService",
    "MessagePage",
    "MessageView",
    "SendResult",
    "SessionPage",
    "SessionView",
]

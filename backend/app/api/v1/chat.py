"""Chat routes — sessions CRUD + history + send (CC-6 #24 / CC-11 #26).

Contract-first: shapes match ``contracts/openapi.yaml`` (``ChatSessionCreate`` /
``ChatSessionUpdate`` → ``ChatSession``; ``MessageList``; ``SendMessageRequest`` →
202 ``SendMessageResponse``). Routers validate in → call **one** service → shape
out (ADR-0004): ownership/tenancy enforcement, the model allow-list, the cursor
codec, and persistence all live in ``services.chat_service``; the *answer* is
produced by ``services.chat_runtime`` and streamed over the WS backplane.

**Tenancy + ownership (spec 0004 §2.1/§2.2).** A session in another tenant or
owned by another user is reported as **404** (existence non-disclosure,
INV-1/INV-2): the service returns ``None`` and this router maps that to
``NotFoundError``, never 403. Every route requires the bearer token; an unknown
model on create/update/send is **422** (INV-8). Send returns **202** and kicks
off the agentic answer as a background task that streams over WS keyed by the
returned ``stream_id``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response, status
from pydantic import BaseModel, Field, field_validator, model_validator

from app.api.deps import (
    AuditSinkFactory,
    BackplaneDep,
    CurrentTenant,
    CurrentUser,
    DbSession,
    SettingsDep,
    authenticated_denial_context,
    extract_request_id,
    get_llm_gateway,
)
from app.core.config import Settings
from app.core.errors import DependencyError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.repositories import CitationView, TenantRepository, UserPreferenceRepository
from app.db.session import get_sessionmaker
from app.domain.answer_limits import AnswerLimitKind, limit_disclosure
from app.domain.chat import AskUserQuestion
from app.domain.client_tools import (
    ClientCapabilities,
    ClientPlatform,
    LocalApprovalMode,
    LocalSandboxMode,
    WorkspaceRootInfo,
    is_safe_workspace_label,
)
from app.domain.entities import KnowledgeMode, Message, MessageRole, SandboxSession, ToolInvocation
from app.domain.llm import ChatMessage, Role
from app.domain.tools import (
    ApprovalMode,
    narrow_approval_mode,
    validate_approval_mode_narrowing,
)
from app.realtime.backplane import Backplane
from app.sandbox.runner import HttpSandboxRunner
from app.sandbox.service import SandboxDisabledError, SandboxSessionService
from app.services.approval_service import StreamApprovalService
from app.services.chat_composition import ChatCompositionOptions, build_chat_runtime
from app.services.chat_runtime import ChatRuntime
from app.services.chat_service import (
    ChatService,
    MessagePage,
    MessageSearchPage,
    MessageView,
    SendResult,
    SessionPage,
    SessionView,
)
from app.services.stream_cancellation import StreamCancellationService
from app.services.stream_registry import StreamRegistry
from app.tasks.summarize import enqueue_summarize

log = get_logger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"])


# --- Wire models (mirror contracts/openapi.yaml) ---------------------------


class ChatSessionCreate(BaseModel):
    """``#/components/schemas/ChatSessionCreate``."""

    model_config = {"extra": "forbid"}

    title: str | None = Field(default=None, max_length=200)
    model: str | None = None
    # Optional (additive; ADR-0011 §5): start the session from an assistant. The
    # server resolves it, pins its current published version, and injects its
    # instructions/tool-allowlist/knowledge-scope into the existing chat runtime.
    # Omitted ⇒ an ad-hoc session, unchanged.
    assistant_id: UUID | None = None


class ChatSessionUpdate(BaseModel):
    """``#/components/schemas/ChatSessionUpdate`` — partial; at least one field."""

    model_config = {"extra": "forbid"}

    title: str | None = Field(default=None, max_length=200)
    model: str | None = None

    @model_validator(mode="after")
    def _require_at_least_one_field(self) -> ChatSessionUpdate:
        if not self.model_fields_set:
            raise ValueError("At least one field must be provided.")
        return self


class SandboxSessionResponse(BaseModel):
    """``#/components/schemas/SandboxSession``."""

    model_config = {"extra": "forbid"}

    status: Literal["not_created", "active", "closed", "error"]
    enabled: bool
    root_access: Literal[True] = True
    sandbox_session_id: UUID | None = None
    generation: int | None = None
    image_digest: str | None = None
    created_at: datetime | None = None
    last_used_at: datetime | None = None
    closed_at: datetime | None = None


class EffectiveKnowledgeScopeAdjustableResponse(BaseModel):
    """``#/components/schemas/EffectiveKnowledgeScopeAdjustable`` (#581)."""

    model_config = {"extra": "forbid"}

    modes: Literal[False]
    collection_ids: Literal[False]
    source_ids: Literal[False]


class EffectiveKnowledgeScopeResponse(BaseModel):
    """``#/components/schemas/EffectiveKnowledgeScope`` (#581)."""

    model_config = {"extra": "forbid"}

    assistant_id: UUID
    assistant_version_id: UUID
    modes: list[KnowledgeMode]
    collection_ids: list[UUID]
    source_ids: list[UUID]
    adjustable: EffectiveKnowledgeScopeAdjustableResponse


class ForkOriginResponse(BaseModel):
    model_config = {"extra": "forbid"}

    session_id: UUID
    message_id: UUID


class ChatSessionResponse(BaseModel):
    """``#/components/schemas/ChatSession``."""

    model_config = {"extra": "forbid"}

    id: UUID
    title: str
    model: str
    owner_id: UUID
    message_count: int
    created_at: datetime
    updated_at: datetime
    fork_origin: ForkOriginResponse | None = None
    # The pinned version's effective scope (#581); null for ad-hoc chat.
    effective_scope: EffectiveKnowledgeScopeResponse | None = None


class MessageSearchHitResponse(BaseModel):
    """``#/components/schemas/ChatMessageSearchHit``."""

    model_config = {"extra": "forbid"}

    message_id: UUID
    session_id: UUID
    session_title: str
    role: Literal["user", "assistant"]
    created_at: datetime
    snippet: str
    match_start: int
    match_end: int


class MessageSearchResponse(BaseModel):
    """``#/components/schemas/ChatMessageSearchResult``."""

    model_config = {"extra": "forbid"}

    items: list[MessageSearchHitResponse]
    total: int
    has_more: bool


def _search_to_response(page: MessageSearchPage) -> MessageSearchResponse:
    return MessageSearchResponse(
        items=[
            MessageSearchHitResponse(
                message_id=h.message_id,
                session_id=h.session_id,
                session_title=h.session_title,
                role=h.role,
                created_at=h.created_at,
                snippet=h.snippet,
                match_start=h.match_start,
                match_end=h.match_end,
            )
            for h in page.items
        ],
        total=page.total,
        has_more=page.has_more,
    )


class ChatSessionListResponse(BaseModel):
    """``#/components/schemas/ChatSessionList``."""

    model_config = {"extra": "forbid"}

    items: list[ChatSessionResponse]
    next_cursor: str | None = None


class CitationResponse(BaseModel):
    """``#/components/schemas/Citation``."""

    model_config = {"extra": "forbid"}

    id: UUID
    document_id: UUID
    document_name: str
    chunk_id: UUID
    snippet: str
    char_start: int
    char_end: int
    time_start_ms: int | None = None
    time_end_ms: int | None = None
    transcript_segment_id: UUID | None = None
    speaker_id: str | None = None
    speaker_name: str | None = None
    score: float | None = None
    handle: str | None = None
    #: True when the caller may no longer retrieve the cited document (#536), in
    #: which case `snippet` and `document_name` are empty. The row is kept so a
    #: settled claim's provenance stays visible instead of silently disappearing.
    redacted: bool = False


class WebCitationResponse(BaseModel):
    """A model-visible web excerpt, without invented corpus identifiers."""

    model_config = {"extra": "forbid"}

    id: UUID
    handle: str
    url: str
    title: str
    snippet: str


class MessageToolInvocationResponse(BaseModel):
    """``#/components/schemas/MessageToolInvocation`` (#377).

    Tool name + outcome only — call arguments are never stored raw (the trace
    keeps a non-reversible hash, spec 0004 §2.4 discipline), so none are exposed.
    """

    model_config = {"extra": "forbid"}

    id: UUID
    tool_name: str
    code_run_id: UUID | None = None
    ok: bool
    error: str | None = None
    result_summary: str | None = None
    duration_ms: int
    created_at: datetime


class AskUserOptionResponse(BaseModel):
    """``#/components/schemas/AskUserOption`` (spec 0006 #429)."""

    model_config = {"extra": "forbid"}

    label: str
    description: str | None = None


class AskUserQuestionResponse(BaseModel):
    """``#/components/schemas/AskUserQuestion`` (spec 0006 #429).

    The clarifying question an assistant turn ended with; the UI re-renders the
    clickable options from here after reload (active only while it is the
    conversation's last message).
    """

    model_config = {"extra": "forbid"}

    question: str
    options: list[AskUserOptionResponse]
    allow_free_text: bool


class AnswerLimitResponse(BaseModel):
    """The server-owned research limitation (spec 0028)."""

    model_config = {"extra": "forbid"}

    kind: AnswerLimitKind
    message: str


class MessageResponse(BaseModel):
    """``#/components/schemas/Message``."""

    model_config = {"extra": "forbid"}

    id: UUID
    session_id: UUID
    role: MessageRole
    content: str
    model: str | None = None
    citations: list[CitationResponse]
    web_citations: list[WebCitationResponse] = Field(default_factory=list)
    tool_invocations: list[MessageToolInvocationResponse]
    question: AskUserQuestionResponse | None = None
    finish_reason: str | None = None
    limit: AnswerLimitResponse | None = None
    created_at: datetime


class MessageListResponse(BaseModel):
    """``#/components/schemas/MessageList``."""

    model_config = {"extra": "forbid"}

    items: list[MessageResponse]
    next_cursor: str | None = None


class SessionUsageTotalsResponse(BaseModel):
    """``#/components/schemas/SessionUsageTotals`` (spec 0007 #429)."""

    model_config = {"extra": "forbid"}

    answers: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_prompt_tokens: int
    cache_write_tokens: int


class SessionUsageLastResponse(BaseModel):
    """``#/components/schemas/SessionUsageLast`` (spec 0007 #429)."""

    model_config = {"extra": "forbid"}

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_prompt_tokens: int
    cache_write_tokens: int
    # Final-turn window occupancy (#434 NEW-1): what the model's window
    # actually held, vs prompt_tokens' billing sum across loop turns. Absent
    # for legacy rows / providers that reported no usage.
    context_prompt_tokens: int | None = None


class ToolCountResponse(BaseModel):
    model_config = {"extra": "forbid"}

    tool_name: str
    invocations: int
    failures: int


class SessionUsageResponse(BaseModel):
    """``#/components/schemas/SessionUsage`` (spec 0007 #429)."""

    model_config = {"extra": "forbid"}

    model: str
    totals: SessionUsageTotalsResponse
    last: SessionUsageLastResponse | None = None
    input_budget_tokens: int
    window_known: bool
    tool_counts: list[ToolCountResponse] = Field(default_factory=list)


class WorkspaceRootCapability(BaseModel):
    """One mounted desktop workspace root advertised on a turn (never an OS path)."""

    model_config = {"extra": "forbid"}

    id: str = Field(min_length=1, max_length=128)
    label: str = Field(min_length=1, max_length=200)
    read_only: bool = False

    @field_validator("label")
    @classmethod
    def _validate_label(cls, value: str) -> str:
        if not is_safe_workspace_label(value):
            raise ValueError("Workspace root label must be a display basename, not an OS path.")
        return value


class ClientCapabilitiesRequest(BaseModel):
    """Desktop client tool capabilities advertised for an interactive turn (ADR-0045 §4.3)."""

    model_config = {"extra": "forbid"}

    device_id: str = Field(min_length=1, max_length=128)
    platform: ClientPlatform | None = None
    client_surface: Literal["desktop"] = "desktop"
    protocol_version: int = Field(default=1, ge=1, le=1)
    advertised_tools: list[str] = Field(default_factory=list, max_length=100)
    mounted_workspace_labels: list[str] = Field(default_factory=list, max_length=50)
    workspace_roots: list[WorkspaceRootCapability] = Field(default_factory=list, max_length=50)
    local_approval_mode: LocalApprovalMode = "auto_approve"
    local_sandbox_mode: LocalSandboxMode = "workspace_scoped"

    @field_validator("mounted_workspace_labels")
    @classmethod
    def _validate_labels(cls, values: list[str]) -> list[str]:
        for label in values:
            if not is_safe_workspace_label(label):
                raise ValueError(
                    "mounted_workspace_labels must contain display basenames, not OS paths."
                )
        return values

    def to_domain(self) -> ClientCapabilities:
        return ClientCapabilities(
            device_id=self.device_id,
            platform=self.platform,
            client_surface=self.client_surface,
            protocol_version=self.protocol_version,
            advertised_tools=frozenset(self.advertised_tools),
            mounted_workspace_labels=tuple(self.mounted_workspace_labels),
            workspace_roots=tuple(
                WorkspaceRootInfo(id=r.id, label=r.label, read_only=r.read_only)
                for r in self.workspace_roots
            ),
            local_approval_mode=self.local_approval_mode,
            local_sandbox_mode=self.local_sandbox_mode,
        )


class SendMessageRequest(BaseModel):
    """``#/components/schemas/SendMessageRequest``."""

    model_config = {"extra": "forbid"}

    content: str = Field(min_length=1)
    model: str | None = None
    collection_ids: list[UUID] | None = None
    # Pinned documents (spec 0007 #429): retrieval for THIS answer narrows to
    # these ids (an additional filter over the caller's allow-set — INV-2 still
    # applies inside retrieval/; an id the caller can't access contributes
    # nothing and discloses nothing). Additive; None/[] ⇒ unchanged behavior.
    document_ids: list[UUID] | None = Field(default=None, max_length=20)
    # Interactive desktop client capabilities (ADR-0045 §4.3, #1118).
    # Omitted for web browser chat ⇒ zero client-executed tools offered.
    client_capabilities: ClientCapabilitiesRequest | None = None
    # Optional per-turn narrowing approval posture (ADR-0044, #501).
    approval_mode: ApprovalMode | None = None


class ChatApprovalDecisionRequest(BaseModel):
    """``#/components/schemas/ChatApprovalDecisionRequest`` (ADR-0044, #501)."""

    model_config = {"extra": "forbid"}

    decision: Literal["approve", "deny"]
    args_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str | None = Field(default=None, max_length=500)


class ChatApprovalDecisionResponse(BaseModel):
    """``#/components/schemas/ChatApprovalDecisionResponse`` (ADR-0044, #501)."""

    model_config = {"extra": "forbid"}

    approval_id: UUID
    stream_id: str
    status: Literal["approved", "denied"]
    decided_at: datetime


class SendMessageResponse(BaseModel):
    """``#/components/schemas/SendMessageResponse`` — the persisted user msg + id."""

    model_config = {"extra": "forbid"}

    message: MessageResponse
    stream_id: str


class CancelStreamResponse(BaseModel):
    """``#/components/schemas/CancelStreamResponse`` (#574)."""

    model_config = {"extra": "forbid"}

    stream_id: str
    status: Literal["cancelled", "already_completed"]
    terminal: dict[str, Any]


# --- Serialisation helpers --------------------------------------------------


def _session_to_response(view: SessionView) -> ChatSessionResponse:
    s = view.session
    scope = view.effective_scope
    return ChatSessionResponse(
        id=s.id,
        title=s.title,
        model=s.model,
        owner_id=s.owner_id,
        message_count=view.message_count,
        fork_origin=(
            ForkOriginResponse(session_id=view.fork_origin[0], message_id=view.fork_origin[1])
            if view.fork_origin is not None
            else None
        ),
        created_at=s.created_at,
        updated_at=s.updated_at,
        effective_scope=(
            EffectiveKnowledgeScopeResponse(
                assistant_id=scope.assistant_id,
                assistant_version_id=scope.assistant_version_id,
                modes=list(scope.modes),
                collection_ids=list(scope.collection_ids),
                source_ids=list(scope.source_ids),
                adjustable=EffectiveKnowledgeScopeAdjustableResponse(
                    modes=False, collection_ids=False, source_ids=False
                ),
            )
            if scope is not None
            else None
        ),
    )


def _session_list_to_response(page: SessionPage) -> ChatSessionListResponse:
    return ChatSessionListResponse(
        items=[_session_to_response(v) for v in page.items],
        next_cursor=page.next_cursor,
    )


def _citation_to_response(view: CitationView) -> CitationResponse:
    # Defense in depth: even if a caller hands this serializer a stale/unredacted
    # view, revoked citations never disclose media seek/speaker provenance.
    disclose_media = not view.redacted
    return CitationResponse(
        id=view.id,
        document_id=view.document_id,
        document_name=view.document_name,
        chunk_id=view.chunk_id,
        snippet=view.snippet,
        char_start=view.char_start,
        char_end=view.char_end,
        time_start_ms=view.time_start_ms if disclose_media else None,
        time_end_ms=view.time_end_ms if disclose_media else None,
        transcript_segment_id=view.transcript_segment_id if disclose_media else None,
        speaker_id=view.speaker_id if disclose_media else None,
        speaker_name=view.speaker_name if disclose_media else None,
        score=view.score,
        handle=view.handle,
        redacted=view.redacted,
    )


def _tool_invocation_to_response(
    inv: ToolInvocation, code_run_id: UUID | None = None
) -> MessageToolInvocationResponse:
    return MessageToolInvocationResponse(
        id=inv.id,
        tool_name=inv.tool_name,
        code_run_id=code_run_id,
        ok=inv.ok,
        error=inv.error,
        result_summary=inv.result_summary,
        duration_ms=inv.duration_ms,
        created_at=inv.created_at,
    )


def _question_to_response(
    question: AskUserQuestion | None,
) -> AskUserQuestionResponse | None:
    if question is None:
        return None
    return AskUserQuestionResponse(
        question=question.question,
        options=[
            AskUserOptionResponse(label=o.label, description=o.description)
            for o in question.options
        ],
        allow_free_text=question.allow_free_text,
    )


def _message_to_response(view: MessageView) -> MessageResponse:
    m = view.message
    return MessageResponse(
        id=m.id,
        session_id=m.session_id,
        role=m.role,
        content=m.content,
        model=m.model,
        citations=[_citation_to_response(c) for c in view.citations],
        web_citations=[
            WebCitationResponse(
                id=c.id, handle=c.handle, url=c.url, title=c.title, snippet=c.snippet
            )
            for c in view.web_citations
        ],
        tool_invocations=[
            _tool_invocation_to_response(t, view.code_run_ids.get(t.id))
            for t in view.tool_invocations
        ],
        question=_question_to_response(m.question),
        finish_reason=m.finish_reason,
        limit=AnswerLimitResponse.model_validate(limit_disclosure(m.limit_kind))
        if m.limit_kind is not None
        else None,
        created_at=m.created_at,
    )


def _message_list_to_response(page: MessagePage) -> MessageListResponse:
    return MessageListResponse(
        items=[_message_to_response(v) for v in page.items],
        next_cursor=page.next_cursor,
    )


def _bare_message_to_response(message: Message) -> MessageResponse:
    """The persisted user message for the 202 body (no citations/tools yet)."""
    return MessageResponse(
        id=message.id,
        session_id=message.session_id,
        role=message.role,
        content=message.content,
        model=message.model,
        citations=[],
        tool_invocations=[],
        question=_question_to_response(message.question),
        created_at=message.created_at,
    )


def _to_chat_messages(history: tuple[Message, ...]) -> list[ChatMessage]:
    """Project persisted history into gateway chat messages for the prompt.

    System turns are skipped (the runtime prepends its own grounded system
    prompt); user/assistant turns carry through as conversation context.
    """
    role_map = {MessageRole.USER: Role.USER, MessageRole.ASSISTANT: Role.ASSISTANT}
    out: list[ChatMessage] = []
    for m in history:
        role = role_map.get(m.role)
        if role is None:
            continue
        out.append(
            ChatMessage(
                role=role,
                content=m.content,
                source_document_ids=m.source_document_ids if role is Role.ASSISTANT else (),
            )
        )
    return out


def _build_service(
    *,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    request: Request,
    make_audit_sink: AuditSinkFactory,
) -> ChatService:
    """Assemble the per-request chat service.

    Request correlation plus the canonical durable recorder are mandatory at
    construction: every authenticated direct-resource guard owns its denial
    audit, including the six session/message 404 paths (INV-1/INV-2/INV-6).
    """
    lifecycle = SandboxSessionService(
        session,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        runner=HttpSandboxRunner(settings.sandbox_runner_url, token=settings.sandbox_runner_token),
        settings=settings,
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
    )
    return ChatService(
        session,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        settings=settings,
        sandbox_lifecycle=lifecycle,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
    )


def _build_sandbox_service(
    *,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    request: Request,
    make_audit_sink: AuditSinkFactory,
) -> SandboxSessionService:
    """Assemble the per-request sandbox lifecycle service.

    Every lifecycle route receives the tenant-bound principal, canonical denial
    capability, and request correlation/origin in one mandatory context.
    """
    return SandboxSessionService(
        session,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        runner=HttpSandboxRunner(settings.sandbox_runner_url, token=settings.sandbox_runner_token),
        settings=settings,
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
    )


def _sandbox_response(value: SandboxSession | None, *, enabled: bool) -> SandboxSessionResponse:
    if value is None:
        return SandboxSessionResponse(status="not_created", enabled=enabled)
    return SandboxSessionResponse(
        status=value.status.value,
        enabled=enabled,
        sandbox_session_id=value.id,
        generation=value.generation,
        image_digest=value.image_digest,
        created_at=value.created_at,
        last_used_at=value.last_used_at,
        closed_at=value.closed_at,
    )


# --- Session routes ---------------------------------------------------------


@router.get("/sessions", response_model=ChatSessionListResponse)
async def list_sessions(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ChatSessionListResponse:
    """List the caller's own chat sessions (cursor-paginated, newest first)."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    page = await service.list_sessions(cursor=cursor, limit=limit)
    return _session_list_to_response(page)


@router.get("/messages/search", response_model=MessageSearchResponse)
async def search_messages(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
) -> MessageSearchResponse:
    """Find messages in the caller's OWN sessions only (INV-1/INV-2, #977)."""
    query = q.strip()
    if not query:
        raise ValidationError("Search query must not be blank.")
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    page = await service.search_messages(query=query, limit=limit, offset=offset)
    await session.commit()
    return _search_to_response(page)


@router.post(
    "/sessions",
    response_model=ChatSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_session(
    body: ChatSessionCreate,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> ChatSessionResponse:
    """Create a chat session owned by the caller (unknown model → 422)."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    view = await service.create_session(
        title=body.title, model=body.model, assistant_id=body.assistant_id
    )
    await session.commit()
    return _session_to_response(view)


@router.post(
    "/sessions/{session_id}/messages/{message_id}/fork",
    response_model=ChatSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def fork_chat_session(
    session_id: UUID,
    message_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> ChatSessionResponse:
    """Fork a completed answer without starting a model or tool call."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    view = await service.fork_session(session_id, message_id=message_id)
    if view is None:
        raise NotFoundError("Chat answer not found.")
    result = _session_to_response(view)
    await session.commit()
    return result


@router.get(
    "/sessions/{session_id}",
    response_model=ChatSessionResponse,
)
async def get_session(
    session_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> ChatSessionResponse:
    """Get one of the caller's sessions; not visible → 404 (INV-1/INV-2)."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    view = await service.get_session(session_id)
    if view is None:
        raise NotFoundError("Chat session not found.")
    return _session_to_response(view)


@router.get(
    "/sessions/{session_id}/usage",
    response_model=SessionUsageResponse,
    response_model_exclude_none=True,
)
async def get_session_usage(
    session_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> SessionUsageResponse:
    """The session's token/context accounting (spec 0007 #429); not visible → 404.

    Powers the conversation context meter: ``totals`` is the session-wide SUM
    over every llm_usage scope (#409 — answer scopes plus message-less
    failover/salvage and suggestions rows), while ``last`` is only the most
    recent MESSAGE-BEARING answer scope (context-meter semantics, not that
    answer's full spend; ADR-0016 §2.6). Plus the input-token budget the
    assembler grants the session's model (the same formula answers are
    assembled under — never a parallel approximation).
    """
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    view = await service.session_usage(session_id)
    if view is None:
        raise NotFoundError("Chat session not found.")
    return SessionUsageResponse(
        model=view.model,
        totals=SessionUsageTotalsResponse(
            answers=view.totals.answers,
            prompt_tokens=view.totals.prompt_tokens,
            completion_tokens=view.totals.completion_tokens,
            total_tokens=view.totals.total_tokens,
            cached_prompt_tokens=view.totals.cached_prompt_tokens,
            cache_write_tokens=view.totals.cache_write_tokens,
        ),
        last=(
            SessionUsageLastResponse(
                prompt_tokens=view.last.prompt_tokens,
                completion_tokens=view.last.completion_tokens,
                total_tokens=view.last.total_tokens,
                cached_prompt_tokens=view.last.cached_prompt_tokens,
                cache_write_tokens=view.last.cache_write_tokens,
                context_prompt_tokens=view.last.context_prompt_tokens,
            )
            if view.last is not None
            else None
        ),
        input_budget_tokens=view.input_budget_tokens,
        window_known=view.window_known,
        tool_counts=[
            ToolCountResponse(tool_name=name, invocations=count, failures=failed)
            for name, count, failed in view.tool_counts
        ],
    )


@router.patch(
    "/sessions/{session_id}",
    response_model=ChatSessionResponse,
)
async def update_session(
    session_id: UUID,
    body: ChatSessionUpdate,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> ChatSessionResponse:
    """Rename / re-model one of the caller's sessions; not visible → 404."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    view = await service.update_session(session_id, title=body.title, model=body.model)
    if view is None:
        raise NotFoundError("Chat session not found.")
    await session.commit()
    return _session_to_response(view)


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(
    session_id: UUID,
    request: Request,
    response: Response,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> Response:
    """Delete one of the caller's sessions (cascades); not visible → 404."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    deleted = await service.delete_session(session_id)
    if not deleted:
        raise NotFoundError("Chat session not found.")
    await session.commit()
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get(
    "/sessions/{session_id}/sandbox",
    response_model=SandboxSessionResponse,
    response_model_exclude_none=True,
)
async def get_sandbox_session(
    session_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> SandboxSessionResponse:
    """Inspect this visible chat's reusable sandbox state."""
    service = _build_sandbox_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    value = await service.get(session_id)
    return _sandbox_response(value, enabled=await service.is_enabled())


@router.post(
    "/sessions/{session_id}/sandbox/reset",
    response_model=SandboxSessionResponse,
    response_model_exclude_none=True,
)
async def reset_sandbox_session(
    session_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> SandboxSessionResponse:
    """Destroy prior state and start a clean sandbox generation."""
    service = _build_sandbox_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    try:
        value = await service.reset(session_id)
    except DependencyError:
        # The service already advanced the durable generation and marked it error.
        # Preserve that recovery signal even when the runner failed after destroying
        # the old container; rolling back would falsely report the old state active.
        await session.commit()
        raise
    except SandboxDisabledError:
        # The refusal IS the record (#510): `AuditSink.emit` flushes but never
        # commits — the caller owns the transaction — so without this the
        # `permission.denied` row unwinds with the request and a refused caller
        # leaves no trace, which is the entirety of what #510 fixes.
        await session.commit()
        raise
    await session.commit()
    return _sandbox_response(value, enabled=True)


@router.delete("/sessions/{session_id}/sandbox", status_code=status.HTTP_204_NO_CONTENT)
async def close_sandbox_session(
    session_id: UUID,
    request: Request,
    response: Response,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> Response:
    """Idempotently close and destroy a visible chat's reusable sandbox."""
    service = _build_sandbox_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    await service.close(session_id)
    await session.commit()
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


# --- Message routes ---------------------------------------------------------


@router.get(
    "/sessions/{session_id}/messages",
    response_model=MessageListResponse,
    response_model_exclude_none=True,
)
async def list_messages(
    session_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> MessageListResponse:
    """Message history for a session (oldest → newest), citations on assistant turns."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    page = await service.list_messages(session_id, cursor=cursor, limit=limit)
    if page is None:
        raise NotFoundError("Chat session not found.")
    # This read AUDITS when it withholds a citation the caller may no longer see
    # (#536). `AuditSink.emit` flushes but does not commit, so an audited read
    # has to close its own transaction or the row rolls back when the
    # request-scoped session ends — the same reason `search` and
    # `document.viewed` commit. The redaction happens either way; the INV-6
    # record is what is lost.
    await session.commit()
    return _message_list_to_response(page)


@router.post(
    "/sessions/{session_id}/messages",
    response_model=SendMessageResponse,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def send_message(
    session_id: UUID,
    body: SendMessageRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    backplane: BackplaneDep,
    make_audit_sink: AuditSinkFactory,
) -> SendMessageResponse:
    """Persist the user message (202) and kick off the streamed grounded answer.

    The unknown-model check (422) and the not-visible check (404) happen *before*
    anything is persisted. On success the user message is committed and the
    agentic answer runtime is launched as a detached, tracked ``asyncio.Task``
    (issue #156) that streams over the WS backplane keyed by the returned
    ``stream_id`` — off the request cycle, so a slow/hung answer neither delays
    the 202 nor blocks graceful shutdown.
    """
    if body.approval_mode is not None:
        tenant_row = await TenantRepository(session).get(tenant_id)
        prefs_row = await UserPreferenceRepository(session, tenant_id).get(principal.user_id)
        floor = narrow_approval_mode(
            settings.approval_mode,
            tenant_row.approval_mode if tenant_row is not None else None,
            prefs_row.approval_mode if prefs_row is not None else None,
        )
        try:
            validate_approval_mode_narrowing(body.approval_mode, floor=floor)
        except ValueError as exc:
            raise ValidationError(
                str(exc), code="approval_mode_less_restrictive_than_floor"
            ) from None

    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        request=request,
        make_audit_sink=make_audit_sink,
    )
    result = await service.send_message(
        session_id, content=body.content, model=body.model, backplane=backplane
    )
    if result is None:
        raise NotFoundError("Chat session not found.")
    await session.commit()

    _schedule_answer(
        backplane=backplane,
        principal=principal,
        request=request,
        session_id=session_id,
        result=result,
        collection_ids=body.collection_ids,
        document_ids=body.document_ids,
        client_capabilities=(
            body.client_capabilities.to_domain() if body.client_capabilities is not None else None
        ),
        approval_mode=body.approval_mode,
        settings=settings,
    )
    return SendMessageResponse(
        message=_bare_message_to_response(result.user_message),
        stream_id=result.stream_id,
    )


@router.post("/streams/{stream_id}/cancel", response_model=CancelStreamResponse)
async def cancel_chat_stream(
    stream_id: str,
    request: Request,
    principal: CurrentUser,
    backplane: BackplaneDep,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> CancelStreamResponse:
    """Cancel an in-flight answer stream (#574, spec 0028).

    Owner-checked via the same stream-owner binding the WS consumer uses:
    unknown and foreign/cross-tenant ids are the same 404 (INV-1/INV-2).
    Idempotent: a settled stream is the documented no-op. The local producer
    (if this replica owns it) is cancelled through the stream registry; the
    backplane signal interrupts an active await on another replica too;
    acknowledgement waits for the producer terminal. The runtime emits exactly one
    ``cancelled`` terminal and one ``answer.cancelled`` audit event.
    """
    terminal = await StreamCancellationService(
        backplane=backplane,
        registry=request.app.state.stream_registry,
        timeout_seconds=settings.chat_cancel_timeout_seconds,
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=principal.tenant_id, principal=principal, request=request
        ),
    ).cancel(stream_id=stream_id, principal=principal)
    return CancelStreamResponse(
        stream_id=stream_id,
        terminal=terminal,
        status="cancelled" if terminal["type"] == "cancelled" else "already_completed",
    )


@router.post(
    "/streams/{stream_id}/approvals/{approval_id}",
    response_model=ChatApprovalDecisionResponse,
)
async def decide_chat_stream_approval(
    stream_id: str,
    approval_id: UUID,
    body: ChatApprovalDecisionRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    backplane: BackplaneDep,
    make_audit_sink: AuditSinkFactory,
) -> ChatApprovalDecisionResponse:
    """Approve or deny a pending in-turn interactive tool approval (ADR-0044, #501)."""
    service = StreamApprovalService(
        session,
        tenant_id=tenant_id,
        backplane=backplane,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    outcome = await service.decide(
        stream_id=stream_id,
        approval_id=approval_id,
        principal=principal,
        decision=body.decision,
        args_hash=body.args_hash,
        reason=body.reason,
    )
    return ChatApprovalDecisionResponse(
        approval_id=outcome.approval_id,
        stream_id=outcome.stream_id,
        status=outcome.status,
        decided_at=outcome.decided_at,
    )


def _schedule_answer(
    *,
    backplane: Backplane,
    principal: CurrentUser,
    request: Request,
    session_id: UUID,
    result: SendResult,
    collection_ids: list[UUID] | None,
    document_ids: list[UUID] | None = None,
    client_capabilities: ClientCapabilities | None = None,
    approval_mode: ApprovalMode | None = None,
    settings: Settings,
) -> None:
    """Launch the answer runtime as a tracked task detached from the response.

    The runtime owns its **own** DB session (the request session is closed once
    the response is returned), so it is built with the sessionmaker, not the
    request session. It streams over the injected backplane (overridable in
    tests). ``default_max_tool_turns`` is the configured system default budget;
    the runtime applies the tenant's per-tenant override over it (issue #148).

    Rather than a Starlette ``BackgroundTask`` (which runs inside the response
    cycle and so keeps the request — and graceful shutdown — alive until it
    finishes, issue #156), the producer is scheduled as an ``asyncio.Task``
    registered in the app's process-wide ``answer_tasks`` set. The lifespan
    teardown cancels and drains that set under a bounded grace window; the
    ``add_done_callback`` discards a finished task so the set self-empties.

    The #231 ``run_python`` sandbox seam is wired via a factory the runtime only
    invokes when a run's allow-list actually offers ``run_python`` (an admin/
    assistant-gated, off-by-default tool). The deny-by-default enable/package gate lives
    inside the sandbox service the seam composes (``SANDBOX_ENABLED`` / the #233
    per-tenant enable), so a disabled tenant's run is refused there and surfaces as a
    typed ``ok=False`` tool result — never an exception.
    """
    request_id = extract_request_id(request) or "unknown"
    source_ip = request.client.host if request.client else "unknown"
    # The ONE composition (#576): model route, MCP, sandbox, artifact
    # writer, context + interactive deadlines all wired there.
    # `runtime_factory=ChatRuntime` preserves the module-level test seam.
    runtime = build_chat_runtime(
        mode="interactive",
        principal=principal,
        backplane=backplane,
        settings=settings,
        sessionmaker=get_sessionmaker(),
        gateway=get_llm_gateway(),
        request_id=request_id,
        source_ip=source_ip,
        options=ChatCompositionOptions(runtime_factory=ChatRuntime),
    )
    history = _to_chat_messages(result.history)

    async def _produce() -> None:
        answered = await runtime.run(
            stream_id=result.stream_id,
            session_id=session_id,
            question=result.user_message.content,
            model=result.model,
            history=history,
            collection_ids=collection_ids,
            document_ids=document_ids,
            assistant_config=result.assistant_config,
            custom_instructions=result.custom_instructions,
            summary=result.summary,
            evidence=result.evidence,
            mentioned_documents=result.mentioned_documents,
            compaction_cursor=result.compaction_cursor,
            client_capabilities=client_capabilities,
            approval_mode=approval_mode,
        )
        # Rolling-summary refresh (#416, ADR-0016 §3.2): enqueued AFTER a
        # successful answer, off the event loop (the #401 lesson — a Celery
        # send is blocking I/O), and best-effort: an enqueue failure must
        # never fail an answer that already streamed (AC-4). The task itself
        # no-ops when the uncovered tail is shorter than the verbatim window.
        if settings.chat_summary_enabled and answered:
            # Only a SUCCESSFUL answer feeds memory (#446 finding 7): an
            # errored turn must not fold an unanswered question into the
            # summary. The enqueue helper is owned by ``tasks/`` (api/ never
            # speaks to the broker directly).
            try:
                await asyncio.to_thread(enqueue_summarize, principal.tenant_id, session_id)
            except Exception as exc:  # noqa: BLE001 — nicety, never the answer
                log.warning("chat.summarize_enqueue_failed", error_type=type(exc).__name__)

    registry: StreamRegistry = request.app.state.stream_registry
    task = asyncio.create_task(_produce())
    registry.register(result.stream_id, task=task, runtime=runtime)

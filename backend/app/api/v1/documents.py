"""Document metadata/text routes plus retired v1 byte-transfer endpoints.

Contract-first shapes match ``contracts/openapi.yaml``. Routers validate in,
call one service, and shape out (ADR-0004); ownership, tenancy, audit, and cursor
orchestration stay in ``services.document_service``. Binary ``POST /documents``
and ``GET /documents/{id}/content`` authenticate and return 410 without parsing
or streaming bytes. Clients use the v2 direct multipart and signed-access APIs.

**Tenancy + ownership (spec 0004 §2.1/§2.2).** The document's ``tenant_id`` and
``owner_id`` come from the resolved principal (``current_user`` / ``current_tenant``
— the token, never request input). A document in another tenant or owned by
another user is reported as **404**
(existence non-disclosure, INV-1/INV-2): the service returns ``None``/``False``
and this router maps that to ``NotFoundError``, never 403. Every route requires
the bearer token (contract ``bearerAuth``); unauthenticated → 401 via
``current_user`` (INV-4).

The retired binary routes return authenticated 410 responses with stable error
codes; they intentionally declare no body/file parameter, so FastAPI never
materializes upload bytes.

``POST /documents/{id}/summarize`` (spec 0057, #981) is the bounded full-read
summary. It calls ``services.document_summary_service`` and carries the same
visibility rules plus an explicit evidence-coverage record.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response, status
from pydantic import BaseModel, Field

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    LLMGatewayDep,
    ObjectStoreDep,
    SettingsDep,
    authenticated_denial_context,
    extract_request_id,
)
from app.core.errors import GoneError, NotFoundError
from app.domain.document_summary import DocumentSummary, UncoveredReason
from app.domain.entities import DocumentKind, DocumentStatus
from app.domain.ingestion import ExtractionOutcome, SourceLocation
from app.services.document_service import (
    DocumentPage,
    DocumentService,
    DocumentView,
)
from app.services.document_summary_service import DocumentSummaryLimits, DocumentSummaryService

router = APIRouter(prefix="/documents", tags=["documents"])


# --- Wire models (mirror contracts/openapi.yaml) ---------------------------


class SourceLocationResponse(BaseModel):
    model_config = {"extra": "forbid"}

    kind: Literal["page", "slide", "sheet"]
    name: str
    number: int = Field(ge=1)
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)


class IngestionFingerprintResponse(BaseModel):
    model_config = {"extra": "forbid"}

    schema_version: Literal[1]
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    mime_type: str
    parser_version: str
    parser_code_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    parser_dependencies: dict[str, str]
    chunker_version: str
    chunker_code_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    chunk_size: int = Field(ge=1)
    chunk_overlap: int = Field(ge=0)
    embedding_model: str | None = None
    embedding_dimension: int | None = Field(default=None, ge=1)


class ExtractionDiagnosticsResponse(BaseModel):
    model_config = {"extra": "forbid"}

    character_count: int = Field(ge=0)
    replacement_characters: int = Field(ge=0)
    suspicious_controls: int = Field(ge=0)
    source_part_kind: Literal["page", "slide", "sheet"] | None = None
    total_parts: int | None = Field(default=None, ge=0)
    parts_with_text: int | None = Field(default=None, ge=0)
    blank_parts: list[int]
    table_probe: Literal["native_tables", "sheet_cells", "unavailable"]
    table_regions: int | None = Field(default=None, ge=0)
    table_cells: int | None = Field(default=None, ge=0)
    missing_table_cells: int | None = Field(default=None, ge=0)
    warnings: list[str]


class DocumentResponse(BaseModel):
    """``#/components/schemas/Document`` — the wire projection of a document."""

    model_config = {"extra": "forbid"}

    id: UUID
    filename: str
    mime_type: str
    size_bytes: int
    collection_id: UUID
    owner_id: UUID
    kind: DocumentKind
    duration_ms: int | None
    status: DocumentStatus
    error: str | None = None
    chunk_count: int
    created_at: datetime
    updated_at: datetime
    source_locations: list[SourceLocationResponse] = Field(default_factory=list)
    ingestion_outcome: ExtractionOutcome | None = None
    searchable: bool = False
    ingestion_fingerprint: IngestionFingerprintResponse | None = None
    extraction_diagnostics: ExtractionDiagnosticsResponse | None = None


class DocumentListResponse(BaseModel):
    """``#/components/schemas/DocumentList`` — a cursor-paginated page."""

    model_config = {"extra": "forbid"}

    items: list[DocumentResponse]
    next_cursor: str | None = None


class DocumentTextResponse(BaseModel):
    """``#/components/schemas/DocumentText`` — extracted plain text (#244)."""

    model_config = {"extra": "forbid"}

    text: str
    chunk_count: int
    truncated: bool


class DocumentSummarizeRequest(BaseModel):
    """``#/components/schemas/DocumentSummarizeRequest`` (spec 0057)."""

    model_config = {"extra": "forbid"}

    focus: str | None = Field(default=None, max_length=2000)
    max_chunks: int | None = Field(default=None, ge=1)


class SummaryLocationResponse(BaseModel):
    """A page/slide/sheet a citation or uncovered range touches."""

    model_config = {"extra": "forbid"}

    kind: Literal["page", "slide", "sheet"]
    name: str
    number: int = Field(ge=1)


class DocumentSummaryCitationResponse(BaseModel):
    model_config = {"extra": "forbid"}

    chunk_id: UUID
    ord: int = Field(ge=0)
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)
    snippet: str
    locations: list[SummaryLocationResponse]


class DocumentSummaryStatementResponse(BaseModel):
    model_config = {"extra": "forbid"}

    text: str
    citation_chunk_ids: list[UUID] = Field(min_length=1)


class DocumentSummarySectionResponse(BaseModel):
    model_config = {"extra": "forbid"}

    heading: str
    statements: list[DocumentSummaryStatementResponse]
    citations: list[DocumentSummaryCitationResponse]


class DocumentSummaryUncoveredRangeResponse(BaseModel):
    model_config = {"extra": "forbid"}

    start_ord: int = Field(ge=0)
    end_ord: int = Field(ge=0)
    chunk_count: int = Field(ge=1)
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)
    reason: UncoveredReason
    locations: list[SummaryLocationResponse]


class DocumentSummarySectionCoverageResponse(BaseModel):
    model_config = {"extra": "forbid"}

    kind: Literal["page", "slide", "sheet"]
    name: str
    number: int = Field(ge=1)
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)
    status: Literal["covered", "partial", "uncovered", "no_text"]


class DocumentSummaryCoverageResponse(BaseModel):
    model_config = {"extra": "forbid"}

    complete: bool
    total_chunks: int = Field(ge=0)
    covered_chunks: int = Field(ge=0)
    coverage_ratio: float = Field(ge=0.0, le=1.0)
    extraction_complete: bool
    windows_planned: int = Field(ge=0)
    windows_completed: int = Field(ge=0)
    uncovered_ranges: list[DocumentSummaryUncoveredRangeResponse]
    sections: list[DocumentSummarySectionCoverageResponse]


class DocumentSummaryRevisionResponse(BaseModel):
    model_config = {"extra": "forbid"}

    updated_at: datetime
    source_sha256: str | None = None


class DocumentSummaryUsageResponse(BaseModel):
    model_config = {"extra": "forbid"}

    model_calls: int = Field(ge=0)
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)


class DocumentSummaryResponse(BaseModel):
    """``#/components/schemas/DocumentSummary`` — a full-read summary (spec 0057)."""

    model_config = {"extra": "forbid"}

    document_id: UUID
    filename: str
    mode: Literal["full_read"]
    prompt_version: str
    model: str | None
    revision: DocumentSummaryRevisionResponse
    sections: list[DocumentSummarySectionResponse]
    coverage: DocumentSummaryCoverageResponse
    synthesis_status: Literal["synthesized", "fallback", "empty"]
    usage: DocumentSummaryUsageResponse
    elapsed_ms: int = Field(ge=0)


# --- Serialisation helpers --------------------------------------------------


def _to_response(view: DocumentView) -> DocumentResponse:
    d = view.document
    return DocumentResponse(
        id=d.id,
        filename=d.filename,
        mime_type=d.mime_type,
        size_bytes=d.size_bytes,
        collection_id=d.collection_id,
        owner_id=d.owner_id,
        kind=d.kind,
        duration_ms=d.duration_ms,
        status=d.status,
        ingestion_outcome=d.ingestion_outcome,
        searchable=view.searchable,
        error=d.error,
        chunk_count=view.chunk_count,
        created_at=d.created_at,
        updated_at=d.updated_at,
        source_locations=[
            SourceLocationResponse(
                kind=location.kind,
                name=location.name,
                number=location.number,
                char_start=location.char_start,
                char_end=location.char_end,
            )
            for location in d.source_locations
        ],
        ingestion_fingerprint=(
            IngestionFingerprintResponse.model_validate(d.ingestion_fingerprint)
            if d.ingestion_fingerprint is not None
            else None
        ),
        extraction_diagnostics=(
            ExtractionDiagnosticsResponse.model_validate(view.extraction_diagnostics.to_dict())
            if view.extraction_diagnostics is not None
            else None
        ),
    )


def _to_list_response(page: DocumentPage) -> DocumentListResponse:
    return DocumentListResponse(
        items=[_to_response(v) for v in page.items],
        next_cursor=page.next_cursor,
    )


def _summary_locations(locations: tuple[SourceLocation, ...]) -> list[SummaryLocationResponse]:
    return [
        SummaryLocationResponse(kind=loc.kind, name=loc.name, number=loc.number)
        for loc in locations
    ]


def _to_summary_response(summary: DocumentSummary) -> DocumentSummaryResponse:
    coverage = summary.coverage
    return DocumentSummaryResponse(
        document_id=summary.document_id,
        filename=summary.filename,
        mode="full_read",
        prompt_version=summary.prompt_version,
        model=summary.model,
        revision=DocumentSummaryRevisionResponse(
            updated_at=summary.revision_updated_at, source_sha256=summary.source_sha256
        ),
        sections=[
            DocumentSummarySectionResponse(
                heading=section.heading,
                statements=[
                    DocumentSummaryStatementResponse(
                        text=statement.text,
                        citation_chunk_ids=list(statement.citation_chunk_ids),
                    )
                    for statement in section.statements
                ],
                citations=[
                    DocumentSummaryCitationResponse(
                        chunk_id=citation.chunk_id,
                        ord=citation.ord,
                        char_start=citation.char_start,
                        char_end=citation.char_end,
                        snippet=citation.snippet,
                        locations=_summary_locations(citation.locations),
                    )
                    for citation in section.citations
                ],
            )
            for section in summary.sections
        ],
        coverage=DocumentSummaryCoverageResponse(
            complete=coverage.complete,
            total_chunks=coverage.total_chunks,
            covered_chunks=coverage.covered_chunks,
            coverage_ratio=coverage.coverage_ratio,
            extraction_complete=coverage.extraction_complete,
            windows_planned=coverage.windows_planned,
            windows_completed=coverage.windows_completed,
            uncovered_ranges=[
                DocumentSummaryUncoveredRangeResponse(
                    start_ord=r.start_ord,
                    end_ord=r.end_ord,
                    chunk_count=r.chunk_count,
                    char_start=r.char_start,
                    char_end=r.char_end,
                    reason=r.reason,
                    locations=_summary_locations(r.locations),
                )
                for r in coverage.uncovered_ranges
            ],
            sections=[
                DocumentSummarySectionCoverageResponse(
                    kind=s.location.kind,
                    name=s.location.name,
                    number=s.location.number,
                    char_start=s.location.char_start,
                    char_end=s.location.char_end,
                    status=s.status,
                )
                for s in coverage.sections
            ],
        ),
        synthesis_status=summary.synthesis_status,
        usage=DocumentSummaryUsageResponse(
            model_calls=summary.usage.model_calls,
            prompt_tokens=summary.usage.prompt_tokens,
            completion_tokens=summary.usage.completion_tokens,
        ),
        elapsed_ms=summary.elapsed_ms,
    )


def _build_service(
    *,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
    request: Request,
) -> DocumentService:
    """Assemble the per-request service from the identity + adapter + audit seams.

    The object store is the injected #22 adapter (the only object-store caller).
    The audit sink is bound to the caller's tenant; ``request_id``/``source_ip``
    thread the correlation context into audit envelopes without the service
    touching the request.
    """
    return DocumentService(
        session,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        roles=principal.roles,
        object_store=object_store,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink,
            tenant_id=tenant_id,
            principal=principal,
            request=request,
        ),
        # The audit envelope requires a non-empty request_id / source_ip (spec
        # 0004 §2.4); fall back to a sentinel when the client supplied neither.
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )


# --- Routes -----------------------------------------------------------------


@router.get("", response_model=DocumentListResponse)
async def list_documents(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
    collection_id: Annotated[UUID | None, Query()] = None,
    status_filter: Annotated[DocumentStatus | None, Query(alias="status")] = None,
    q: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> DocumentListResponse:
    """List the caller's own documents (cursor-paginated, newest first).

    Optional filters mirror the contract: ``collection_id`` restricts to one
    collection, ``status`` to one lifecycle state, ``q`` to a filename substring
    (lexical, not semantic).
    """
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        object_store=object_store,
        request=request,
    )
    page = await service.list_page(
        cursor=cursor,
        limit=limit,
        collection_id=collection_id,
        status=status_filter,
        filename_query=q,
    )
    await session.commit()
    return _to_list_response(page)


@router.post("")
async def upload_document_legacy(_principal: CurrentUser) -> None:
    """Retired binary ingress: authenticate, then fail before reading a body."""
    raise GoneError(
        "Binary uploads through FastAPI are retired; use POST /api/v2/document-uploads.",
        code="document_upload_retired",
    )


@router.get("/{document_id}", response_model=DocumentResponse)
async def get_document(
    document_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
) -> DocumentResponse:
    """Get one of the caller's documents (incl. ingestion status); else 404."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        object_store=object_store,
        request=request,
    )
    view = await service.get(document_id)
    if view is None:
        raise NotFoundError("Document not found.")
    await session.commit()
    return _to_response(view)


@router.get("/{document_id}/content")
async def get_document_content_legacy(document_id: UUID, _principal: CurrentUser) -> None:
    """Retired backend byte/redirect path; v2 returns a JSON capability."""
    del document_id
    raise GoneError(
        "Backend document bytes are retired; use POST /api/v2/documents/{id}/access-url.",
        code="document_content_retired",
    )


@router.get("/{document_id}/text", response_model=DocumentTextResponse)
async def get_document_text(
    document_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
    settings: SettingsDep,
) -> DocumentTextResponse:
    """The extracted plain text of a ready document (contract 0.6.0, #244).

    The viewer's text surface for formats a browser cannot render natively
    (DOCX/PPTX/XLSX). Visibility identical to ``/content`` (INV-1/INV-2 → 404);
    a visible document that is not ``ready`` → 409 ``document_not_ready``
    (INV-8), raised by the service as a typed ``ConflictError``.
    """
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        object_store=object_store,
        request=request,
    )
    result = await service.get_text(document_id, max_bytes=settings.document_text_max_bytes)
    if result is None:
        raise NotFoundError("Document not found.")
    await session.commit()
    return DocumentTextResponse(
        text=result.text,
        chunk_count=result.chunk_count,
        truncated=result.truncated,
    )


@router.post("/{document_id}/summarize", response_model=DocumentSummaryResponse)
async def summarize_document(
    document_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    gateway: LLMGatewayDep,
    settings: SettingsDep,
    body: DocumentSummarizeRequest | None = None,
) -> DocumentSummaryResponse:
    """Summarize a whole ready document with explicit evidence coverage (spec 0057).

    A bounded full read, not top-ranked passage search. Visibility is the same
    as ``/text`` (INV-1/INV-2 → 404). Not ready → 409 (INV-8). A budget above the
    deployment ceiling → 422. No model route → 503. Audited ``document.summarized``
    (INV-6).
    """
    service = DocumentSummaryService(
        session,
        tenant_id=tenant_id,
        user_id=principal.user_id,
        gateway=gateway,
        limits=DocumentSummaryLimits.from_settings(settings),
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink,
            tenant_id=tenant_id,
            principal=principal,
            request=request,
        ),
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    options = body or DocumentSummarizeRequest()
    summary = await service.summarize(
        document_id, focus=options.focus, max_chunks=options.max_chunks
    )
    if summary is None:
        raise NotFoundError("Document not found.")
    await session.commit()
    return _to_summary_response(summary)


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: UUID,
    request: Request,
    response: Response,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
) -> Response:
    """Delete one of the caller's documents (row + chunks + object); else 404."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        object_store=object_store,
        request=request,
    )
    deleted = await service.delete(document_id)
    if not deleted:
        raise NotFoundError("Document not found.")
    await session.commit()
    response.status_code = status.HTTP_204_NO_CONTENT
    return response

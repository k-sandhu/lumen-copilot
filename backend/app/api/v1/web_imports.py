"""Bounded, goal-directed web import routes (spec 0054, #958).

Auto-discovered by ``app.api.v1`` (ADR-0008 §3). Thin router: validates wire
shapes, calls :class:`~app.services.web_import.WebImportService`, commits the
request transaction on success, and maps ``None`` -> 404 (INV-1/INV-2).

RBAC (INV-4 / INV-5): requires an authenticated ``member`` or ``admin``
principal (unauthenticated -> 401; wrong role e.g. ``security`` -> 403 with
durable ``permission.denied`` audit).
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, Field

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    ObjectStoreDep,
    SettingsDep,
    WebImportHttpClientDep,
    authenticated_denial_context,
    require_roles,
)
from app.core.errors import NotFoundError
from app.domain.entities import Role
from app.domain.web_import import (
    WEB_IMPORT_DEFAULT_MAX_BYTES_PER_PAGE,
    WEB_IMPORT_DEFAULT_MAX_DEPTH,
    WEB_IMPORT_DEFAULT_MAX_PAGES,
    WEB_IMPORT_DEFAULT_MAX_TOTAL_BYTES,
    WEB_IMPORT_MAX_SEEDS,
    CommittedWebItem,
    DiscoveredWebItem,
    FailedWebUrl,
    SkippedWebUrl,
    WebImportCommitResult,
    WebImportDiscoveryResult,
    WebImportStats,
)
from app.services.web_import import WebImportService

router = APIRouter(
    prefix="/web-imports",
    tags=["web-imports"],
    dependencies=[Depends(require_roles(Role.MEMBER, Role.ADMIN))],
)


# --- Wire models (INV-8: extra="forbid") ------------------------------------


class WebImportDiscoverRequest(BaseModel):
    """Request body for ``POST /api/v1/web-imports/discover``."""

    model_config = {"extra": "forbid"}

    seed_urls: list[str] = Field(min_length=1, max_length=WEB_IMPORT_MAX_SEEDS)
    goal: str | None = Field(default=None, max_length=1000)
    max_depth: int = Field(default=WEB_IMPORT_DEFAULT_MAX_DEPTH, ge=0)
    max_pages: int = Field(default=WEB_IMPORT_DEFAULT_MAX_PAGES, ge=1)
    max_bytes_per_page: int | None = Field(default=None, ge=1024)
    max_total_bytes: int | None = Field(default=None, ge=1024)
    same_origin_only: bool = True
    allowed_domains: list[str] = Field(default_factory=list, max_length=50)
    allowed_file_types: list[str] | None = Field(default=None, max_length=20)
    respect_robots_txt: bool = True


class DiscoveredWebItemResponse(BaseModel):
    model_config = {"extra": "forbid"}

    url: str
    final_url: str
    title: str
    content_type: str
    file_type: str
    size_bytes: int
    depth: int
    discovered_from: str | None
    redirect_chain: list[str]
    relevance_score: float
    matched_terms: list[str]
    snippet: str
    content_sha256: str
    link_count: int
    render_mode: Literal["static"] = "static"


class SkippedWebUrlResponse(BaseModel):
    model_config = {"extra": "forbid"}

    url: str
    reason: str
    detail: str
    depth: int
    discovered_from: str | None


class FailedWebUrlResponse(BaseModel):
    model_config = {"extra": "forbid"}

    url: str
    code: str
    detail: str
    depth: int
    discovered_from: str | None


class WebImportStatsResponse(BaseModel):
    model_config = {"extra": "forbid"}

    seed_count: int
    fetched_pages: int
    discovered_items: int
    skipped_count: int
    failed_count: int
    total_bytes_fetched: int
    max_depth_reached: int
    budget_exhausted: bool
    budget_exhausted_reason: str | None
    cancelled: bool
    mode: Literal["goal_directed", "deterministic"]


class WebImportDiscoverResponse(BaseModel):
    model_config = {"extra": "forbid"}

    items: list[DiscoveredWebItemResponse]
    skipped: list[SkippedWebUrlResponse]
    failures: list[FailedWebUrlResponse]
    stats: WebImportStatsResponse


class WebImportCommitRequest(BaseModel):
    """Request body for ``POST /api/v1/web-imports/commit``."""

    model_config = {"extra": "forbid"}

    collection_id: UUID
    urls: list[str] = Field(min_length=1, max_length=200)
    goal: str | None = Field(default=None, max_length=1000)
    seed_urls: list[str] = Field(default_factory=list, max_length=WEB_IMPORT_MAX_SEEDS)
    same_origin_only: bool = True
    allowed_domains: list[str] = Field(default_factory=list, max_length=50)
    max_bytes_per_page: int | None = Field(default=None, ge=1024)
    max_total_bytes: int | None = Field(default=None, ge=1024)
    allowed_file_types: list[str] | None = Field(default=None, max_length=20)
    respect_robots_txt: bool = True


class CommittedWebItemResponse(BaseModel):
    model_config = {"extra": "forbid"}

    url: str
    final_url: str
    document_id: UUID
    filename: str
    title: str
    content_type: str
    size_bytes: int
    status: Literal["created", "updated", "unchanged"]
    content_sha256: str


class WebImportCommitResponse(BaseModel):
    model_config = {"extra": "forbid"}

    collection_id: UUID
    imported: list[CommittedWebItemResponse]
    failed: list[FailedWebUrlResponse]
    skipped_duplicates: int
    total_bytes_imported: int


# --- Projection helpers -----------------------------------------------------


def _service(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    object_store: ObjectStoreDep,
    make_audit_sink: AuditSinkFactory,
    settings: SettingsDep,
    http_client: WebImportHttpClientDep,
) -> WebImportService:
    denials = authenticated_denial_context(
        make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
    )
    return WebImportService(
        session,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        object_store=object_store,
        audit=make_audit_sink(tenant_id),
        denials=denials,
        settings=settings,
        http_client=http_client,
    )


def _to_discovered_item(item: DiscoveredWebItem) -> DiscoveredWebItemResponse:
    return DiscoveredWebItemResponse(
        url=item.url,
        final_url=item.final_url,
        title=item.title,
        content_type=item.content_type,
        file_type=item.file_type,
        size_bytes=item.size_bytes,
        depth=item.depth,
        discovered_from=item.discovered_from,
        redirect_chain=list(item.redirect_chain),
        relevance_score=item.relevance_score,
        matched_terms=list(item.matched_terms),
        snippet=item.snippet,
        content_sha256=item.content_sha256,
        link_count=item.link_count,
        render_mode=item.render_mode,
    )


def _to_skipped(entry: SkippedWebUrl) -> SkippedWebUrlResponse:
    return SkippedWebUrlResponse(
        url=entry.url,
        reason=entry.reason,
        detail=entry.detail,
        depth=entry.depth,
        discovered_from=entry.discovered_from,
    )


def _to_failed(entry: FailedWebUrl) -> FailedWebUrlResponse:
    return FailedWebUrlResponse(
        url=entry.url,
        code=entry.code,
        detail=entry.detail,
        depth=entry.depth,
        discovered_from=entry.discovered_from,
    )


def _to_stats(stats: WebImportStats) -> WebImportStatsResponse:
    return WebImportStatsResponse(
        seed_count=stats.seed_count,
        fetched_pages=stats.fetched_pages,
        discovered_items=stats.discovered_items,
        skipped_count=stats.skipped_count,
        failed_count=stats.failed_count,
        total_bytes_fetched=stats.total_bytes_fetched,
        max_depth_reached=stats.max_depth_reached,
        budget_exhausted=stats.budget_exhausted,
        budget_exhausted_reason=stats.budget_exhausted_reason,
        cancelled=stats.cancelled,
        mode=stats.mode,
    )


def _to_discover_response(result: WebImportDiscoveryResult) -> WebImportDiscoverResponse:
    return WebImportDiscoverResponse(
        items=[_to_discovered_item(item) for item in result.items],
        skipped=[_to_skipped(entry) for entry in result.skipped],
        failures=[_to_failed(entry) for entry in result.failures],
        stats=_to_stats(result.stats),
    )


def _to_committed_item(item: CommittedWebItem) -> CommittedWebItemResponse:
    return CommittedWebItemResponse(
        url=item.url,
        final_url=item.final_url,
        document_id=item.document_id,
        filename=item.filename,
        title=item.title,
        content_type=item.content_type,
        size_bytes=item.size_bytes,
        status=item.status,
        content_sha256=item.content_sha256,
    )


def _to_commit_response(result: WebImportCommitResult) -> WebImportCommitResponse:
    return WebImportCommitResponse(
        collection_id=result.collection_id,
        imported=[_to_committed_item(item) for item in result.imported],
        failed=[_to_failed(entry) for entry in result.failed],
        skipped_duplicates=result.skipped_duplicates,
        total_bytes_imported=result.total_bytes_imported,
    )


# --- Routes -----------------------------------------------------------------


@router.post("/discover", response_model=WebImportDiscoverResponse)
async def discover_web_import(
    body: WebImportDiscoverRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    object_store: ObjectStoreDep,
    make_audit_sink: AuditSinkFactory,
    settings: SettingsDep,
    http_client: WebImportHttpClientDep,
) -> WebImportDiscoverResponse:
    """Preview linked pages and files discovered within strict bounds."""
    service = _service(
        request,
        session,
        principal,
        tenant_id,
        object_store,
        make_audit_sink,
        settings,
        http_client,
    )
    result = await service.discover(
        seed_urls=body.seed_urls,
        goal=body.goal,
        max_depth=body.max_depth,
        max_pages=body.max_pages,
        max_bytes_per_page=body.max_bytes_per_page
        if body.max_bytes_per_page is not None
        else min(WEB_IMPORT_DEFAULT_MAX_BYTES_PER_PAGE, settings.web_import_max_bytes_per_page),
        max_total_bytes=body.max_total_bytes
        if body.max_total_bytes is not None
        else min(WEB_IMPORT_DEFAULT_MAX_TOTAL_BYTES, settings.web_import_max_total_bytes),
        same_origin_only=body.same_origin_only,
        allowed_domains=body.allowed_domains,
        allowed_file_types=body.allowed_file_types,
        respect_robots_txt=body.respect_robots_txt,
    )
    await session.commit()
    return _to_discover_response(result)


@router.post(
    "/commit",
    response_model=WebImportCommitResponse,
    status_code=status.HTTP_201_CREATED,
)
async def commit_web_import(
    body: WebImportCommitRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    object_store: ObjectStoreDep,
    make_audit_sink: AuditSinkFactory,
    settings: SettingsDep,
    http_client: WebImportHttpClientDep,
) -> WebImportCommitResponse:
    """Import selected discovered URLs into an authorized Collection/Space."""
    service = _service(
        request,
        session,
        principal,
        tenant_id,
        object_store,
        make_audit_sink,
        settings,
        http_client,
    )
    result = await service.commit(
        collection_id=body.collection_id,
        urls=body.urls,
        goal=body.goal,
        seed_urls=body.seed_urls,
        same_origin_only=body.same_origin_only,
        allowed_domains=body.allowed_domains,
        max_bytes_per_page=body.max_bytes_per_page,
        max_total_bytes=body.max_total_bytes,
        allowed_file_types=body.allowed_file_types,
        respect_robots_txt=body.respect_robots_txt,
    )
    if result is None:
        raise NotFoundError("Collection not found.", code="collection_not_found")
    await session.commit()
    return _to_commit_response(result)

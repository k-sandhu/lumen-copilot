"""Authenticated, permission-filtered Home document feeds (spec 0034)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    SettingsDep,
    extract_request_id,
)
from app.services.home_document_service import HomeDocumentService, HomeFeed

router = APIRouter(prefix="/home", tags=["documents"])


class HomeDocument(BaseModel):
    model_config = {"extra": "forbid", "from_attributes": True}

    id: UUID
    filename: str
    created_at: datetime


class HomeDocumentPage(BaseModel):
    model_config = {"extra": "forbid"}

    items: list[HomeDocument]
    next_cursor: str | None


@router.get("/documents", response_model=HomeDocumentPage)
async def list_home_documents(
    request: Request,
    response: Response,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    settings: SettingsDep,
    feed: HomeFeed,
    cursor: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    limit: Annotated[int, Query(ge=1, le=20)] = 8,
) -> HomeDocumentPage:
    service = HomeDocumentService(
        session,
        principal=principal,
        audit=make_audit_sink(tenant_id),
        cursor_secret=settings.jwt_secret,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    page = await service.list_page(feed=feed, cursor=cursor, limit=limit)
    await session.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return HomeDocumentPage(
        items=[HomeDocument.model_validate(row) for row in page.items],
        next_cursor=page.next_cursor,
    )

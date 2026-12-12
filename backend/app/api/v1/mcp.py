"""Governed read-only Lumen Copilot MCP Server route — ``POST /api/v1/mcp`` (#1131).

Auto-discovered by ``api/v1/__init__.py`` (ADR-0008 §3): exposing a module-level
``router`` mounts ``/api/v1/mcp`` with zero edits to any aggregator.

Layering (ADR-0004 / ADR-0012): this router resolves identity via ``app/auth/``
(``CurrentUser`` / ``CurrentTenant``), delegates to **one** service
(:class:`~app.services.lumen_mcp_service.LumenMcpServerService`), commits the
request transaction, and shapes the Streamable-HTTP JSON-RPC 2.0 response. It
never imports ``app.mcp`` or the third-party ``mcp`` SDK.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    LLMGatewayDep,
    SettingsDep,
    authenticated_denial_context,
)
from app.domain.mcp_server import MCP_PROTOCOL_HEADER
from app.retrieval import RetrievalService
from app.services.lumen_mcp_service import LumenMcpServerService

router = APIRouter(prefix="/mcp", tags=["mcp"])


def get_mcp_retrieval_service(session: DbSession, gateway: LLMGatewayDep) -> RetrievalService:
    """The retrieval chokepoint injected for the MCP server route.

    Exposed as a FastAPI dependency so offline tests can supply a retrieval
    fake without touching the real ``RetrievalService`` wiring in production.
    """
    return RetrievalService(session, gateway=gateway)


McpRetrievalDep = Annotated[RetrievalService, Depends(get_mcp_retrieval_service)]


@router.post("")
async def handle_mcp_request(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
    retrieval: McpRetrievalDep,
) -> Response:
    """Handle one authenticated Streamable-HTTP MCP JSON-RPC 2.0 request.

    Requires a valid Lumen bearer JWT (``INV-4``; missing/invalid → 401).
    Executes only governed T0 read-only corpus tools under the caller's
    permissions (``INV-1``/``INV-2``), emits canonical audit events (``INV-6``),
    and enforces ``settings.mcp_server_enabled`` fail-closed.
    """
    denials = authenticated_denial_context(
        make_audit_sink,
        tenant_id=tenant_id,
        principal=principal,
        request=request,
    )
    service = LumenMcpServerService(
        session,
        principal=principal,
        settings=settings,
        retrieval=retrieval,
        audit=make_audit_sink(tenant_id),
        denials=denials,
    )
    mcp_response = await service.handle_raw_request(
        await request.body(),
        protocol_header=request.headers.get(MCP_PROTOCOL_HEADER),
    )
    await session.commit()

    headers = {
        MCP_PROTOCOL_HEADER: mcp_response.protocol_version,
        "Cache-Control": "private, no-store",
    }
    if mcp_response.payload is None:
        return Response(status_code=mcp_response.http_status, headers=headers)
    return JSONResponse(
        status_code=mcp_response.http_status,
        content=mcp_response.payload,
        headers=headers,
    )

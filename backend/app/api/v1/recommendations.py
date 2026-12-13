"""Integration recommendation route — ``POST /recommendations/integrations`` (#1018).

Auto-discovered by ``app.api.v1`` (ADR-0008 §3). Thin router (ADR-0004): validates
the wire shape (INV-8, ``extra="forbid"``), calls **one** service
(:class:`~app.services.integration_recommendations_service.IntegrationRecommendationService`),
commits the request transaction so the ``integration.recommended`` audit event is
durable (INV-6), and shapes the response to ``contracts/openapi.yaml``
(``IntegrationRecommendationList``, spec 0058).

Bearer-protected via ``current_user`` (missing/invalid token → 401, INV-4); the
tenant, user and roles come from the token, never request input (INV-1). Read-only
and advisory: it installs, links and probes nothing.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    authenticated_denial_context,
    extract_request_id,
)
from app.domain.integration_recommendations import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_SCOPE_SOURCE_IDS,
    TASK_MAX_CHARS,
    Recommendation,
)
from app.services.integration_recommendations_service import (
    IntegrationRecommendationResult,
    IntegrationRecommendationService,
)

router = APIRouter(prefix="/recommendations", tags=["recommendations"])


# --- Wire models (mirror contracts/openapi.yaml) -----------------------------


class IntegrationRecommendationRequest(BaseModel):
    """``#/components/schemas/IntegrationRecommendationRequest``."""

    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=1, max_length=TASK_MAX_CHARS)
    connected_source_ids: list[UUID] = Field(default_factory=list, max_length=MAX_SCOPE_SOURCE_IDS)
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, strict=True)

    @field_validator("task")
    @classmethod
    def _task_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("task must not be blank")
        return value


class IntegrationRecommendationResponse(BaseModel):
    """``#/components/schemas/IntegrationRecommendation``."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["connector", "mcp_server"]
    id: str
    name: str
    publisher: str | None
    purpose: str
    scopes: list[str]
    already_connected: bool
    approval_status: Literal["connected", "available", "admin_required"]
    connection_issue: Literal["reauthorize_required", "connection_failed", "consent_pending"] | None
    reason: str
    matched_capabilities: list[str]
    score: int


class IntegrationRecommendationListResponse(BaseModel):
    """``#/components/schemas/IntegrationRecommendationList``."""

    model_config = ConfigDict(extra="forbid")

    recommendation_id: UUID
    items: list[IntegrationRecommendationResponse]


def _item(rec: Recommendation) -> IntegrationRecommendationResponse:
    return IntegrationRecommendationResponse(
        kind=rec.kind.value,
        id=rec.id,
        name=rec.name,
        publisher=rec.publisher,
        purpose=rec.purpose,
        scopes=list(rec.scopes),
        already_connected=rec.already_connected,
        approval_status=rec.approval_status.value,
        connection_issue=rec.connection_issue.value if rec.connection_issue else None,
        reason=rec.reason,
        matched_capabilities=list(rec.matched_capabilities),
        score=rec.score,
    )


def _to_wire(result: IntegrationRecommendationResult) -> IntegrationRecommendationListResponse:
    return IntegrationRecommendationListResponse(
        recommendation_id=result.recommendation_id,
        items=[_item(rec) for rec in result.items],
    )


# --- Routes ------------------------------------------------------------------


@router.post("/integrations", response_model=IntegrationRecommendationListResponse)
async def recommend_integrations(
    body: IntegrationRecommendationRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> IntegrationRecommendationListResponse:
    """Rank approved connectors and the caller's usable MCP servers for a task.

    401 without a valid token (INV-4); 404 ``source_not_found`` for an invisible
    ``connected_source_ids`` entry (INV-1/INV-2, durable denial); 422 for malformed
    input (INV-8). Every success is audited ``integration.recommended`` (INV-6).
    """
    service = IntegrationRecommendationService(
        session,
        tenant_id=tenant_id,
        user_id=principal.user_id,
        roles=principal.roles,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    result = await service.recommend(
        task=body.task,
        connected_source_ids=body.connected_source_ids,
        limit=body.limit,
    )
    await session.commit()
    return _to_wire(result)

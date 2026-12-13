"""Authenticated, schema-validated extraction (#953)."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, field_validator

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    LLMGatewayDep,
    authenticated_denial_context,
)
from app.domain.structured_answers import validate_schema
from app.retrieval import RetrievalService
from app.services.structured_answers import StructuredAnswer, StructuredAnswerService

router = APIRouter(tags=["search"])
Scope = Annotated[list[UUID], Field(min_length=1, max_length=20)]


class StructuredAnswerRequest(BaseModel):
    model_config = {"extra": "forbid"}

    prompt: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    output_schema: dict[str, Any]
    collection_ids: Scope | None = None
    source_ids: Scope | None = None
    min_citations_per_field: int = Field(default=1, ge=1, le=3, strict=True)

    @field_validator("output_schema")
    @classmethod
    def bounded_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_schema(value)


@router.post("/answers/structured", operation_id="generateStructuredAnswer")
async def generate_structured_answer(
    body: StructuredAnswerRequest,
    request: Request,
    response: Response,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    session: DbSession,
    gateway: LLMGatewayDep,
    make_audit_sink: AuditSinkFactory,
) -> StructuredAnswer:
    response.headers["Cache-Control"] = "private, no-store"
    service = StructuredAnswerService(
        principal=principal,
        retrieval=RetrievalService(session, gateway=gateway),
        gateway=gateway,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
    )
    return await service.generate(
        prompt=body.prompt,
        output_schema=body.output_schema,
        collection_ids=body.collection_ids,
        source_ids=body.source_ids,
        min_citations_per_field=body.min_citations_per_field,
    )

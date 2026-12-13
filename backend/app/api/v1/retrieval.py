"""Scoped retrieval-only API (#952)."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, StrictBool, StrictInt

from app.api.deps import AuditSinkFactory, CurrentTenant, CurrentUser, DbSession, extract_request_id
from app.api.v1.documents import SourceLocationResponse
from app.api.v1.search import RetrievalDep
from app.domain.retrieval import PassageScope
from app.retrieval.service import MAX_K
from app.services.passage_retrieval_service import PassageRetrievalService

router = APIRouter(tags=["retrieval"])

ScopeIds = Annotated[list[UUID], Field(max_length=100)]
ConnectorType = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,49}$")]
StageMs = Annotated[int, Field(ge=0, le=60_000, multiple_of=10)]
Rank = Annotated[int, Field(ge=1)]


class ScopedPassageRequest(BaseModel):
    model_config = {"extra": "forbid"}

    query: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    mode: Literal["hybrid"] = "hybrid"
    collection_ids: ScopeIds | None = None
    space_ids: ScopeIds | None = None
    document_ids: ScopeIds | None = None
    source_ids: ScopeIds | None = None
    connector_types: Annotated[list[ConnectorType], Field(max_length=100)] | None = None
    top_k: StrictInt = Field(default=10, ge=1, le=MAX_K)
    rerank: StrictBool = False

    def scope(self) -> PassageScope:
        collections = self.collection_ids
        if self.space_ids is not None:
            collections = (
                self.space_ids
                if collections is None
                else sorted(set(collections) & set(self.space_ids))
            )
        return PassageScope(collections, self.document_ids, self.source_ids, self.connector_types)


class RankedPassageResponse(BaseModel):
    model_config = {"extra": "forbid"}

    document_id: UUID
    chunk_id: UUID
    text: str
    score: float = Field(allow_inf_nan=False)
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)
    source_locations: list[SourceLocationResponse]
    time_start_ms: Annotated[int, Field(ge=0)] | None
    time_end_ms: Annotated[int, Field(ge=0)] | None
    transcript_segment_id: UUID | None
    lexical_rank: Rank | None
    vector_rank: Rank | None
    rerank_rank: Rank | None


class PassageTimingResponse(BaseModel):
    model_config = {"extra": "forbid", "from_attributes": True}

    embed_ms: StageMs
    lexical_ms: StageMs
    vector_ms: StageMs
    fusion_ms: StageMs
    rerank_ms: StageMs
    acl_filter_ms: StageMs
    total_ms: StageMs


class ScopedPassageResponse(BaseModel):
    model_config = {"extra": "forbid"}

    passages: list[RankedPassageResponse] = Field(max_length=MAX_K)
    timing_ms: PassageTimingResponse


@router.post(
    "/retrieval/passages", response_model=ScopedPassageResponse, operation_id="retrievePassages"
)
async def retrieve_passages(
    request: Request,
    body: ScopedPassageRequest,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    session: DbSession,
    make_audit_sink: AuditSinkFactory,
    retrieval: RetrievalDep,
) -> ScopedPassageResponse:
    service = PassageRetrievalService(session, retrieval, make_audit_sink(tenant_id))
    result = await service.retrieve(
        principal=principal,
        query=body.query,
        k=body.top_k,
        scope=body.scope(),
        rerank=body.rerank,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    return ScopedPassageResponse(
        passages=[
            RankedPassageResponse(
                document_id=item.passage.document_id,
                chunk_id=item.passage.chunk_id,
                text=item.passage.text,
                score=item.passage.score,
                char_start=item.passage.char_start,
                char_end=item.passage.char_end,
                source_locations=[
                    SourceLocationResponse.model_validate(location, from_attributes=True)
                    for location in item.passage.source_locations
                ],
                time_start_ms=item.passage.time_start_ms,
                time_end_ms=item.passage.time_end_ms,
                transcript_segment_id=item.passage.transcript_segment_id,
                lexical_rank=item.lexical_rank,
                vector_rank=item.vector_rank,
                rerank_rank=item.rerank_rank,
            )
            for item in result.passages
        ],
        timing_ms=PassageTimingResponse.model_validate(result.timing_ms),
    )

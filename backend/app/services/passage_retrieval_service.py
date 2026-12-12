"""Retrieval-only use case with fail-closed audit delivery."""

from hashlib import sha256

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.core.errors import DependencyError
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome
from app.domain.retrieval import PassageScope, ScopedPassageResult
from app.retrieval import RetrievalService
from app.services.audit import AuditSink


class PassageRetrievalService:
    def __init__(
        self, session: AsyncSession, retrieval: RetrievalService, audit: AuditSink
    ) -> None:
        self._session = session
        self._retrieval = retrieval
        self._audit = audit

    async def retrieve(
        self,
        *,
        principal: Principal,
        query: str,
        k: int,
        scope: PassageScope,
        rerank: bool,
        request_id: str,
        source_ip: str,
    ) -> ScopedPassageResult:
        query_hash = sha256(query.encode("utf-8")).hexdigest()
        try:
            result = await self._retrieval.scoped_passages(
                principal=principal, query=query, k=k, scope=scope, rerank=rerank
            )
        except DependencyError:
            await self._record(principal, request_id, source_ip, query_hash, None)
            raise DependencyError("Passage retrieval is temporarily unavailable.") from None
        await self._record(principal, request_id, source_ip, query_hash, result)
        return result

    async def _record(
        self,
        principal: Principal,
        request_id: str,
        source_ip: str,
        query_hash: str,
        result: ScopedPassageResult | None,
    ) -> None:
        passages = result.passages if result is not None else []
        await self._audit.emit(
            action=AuditAction.RETRIEVAL_QUERY,
            actor=AuditActor.user(principal.user_id),
            resource_type="passage_retrieval",
            resource_id=query_hash,
            outcome=AuditOutcome.ALLOWED if result is not None else AuditOutcome.ERROR,
            request_id=request_id,
            source_ip=source_ip,
            metadata={
                "query_hash": query_hash,
                "document_ids": sorted({str(item.passage.document_id) for item in passages}),
                "model": result.embedding_model if result is not None else None,
                "citation_count": len(passages),
            },
        )
        await self._session.commit()

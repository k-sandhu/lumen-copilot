"""Opt-in rerank round-trip against isolated Postgres and OpenSearch, with no provider calls."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import replace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from tests.test_retrieval_service import (
    _EMBED_DIM,
    _OS_URL,
    _PG_URL,
    _TEST_FP,
    _FakeGateway,
    _live,
    _principal,
    _seed_user_with_document,
    _to_indexed,
    _unit_vector,
)

from app.db.base import Base
from app.db.repositories import ChunkRepository, DocumentRepository, TenantRepository
from app.retrieval import RetrievalService
from app.search import IndexedChunk, OpenSearchStore

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("RUN_RANKING_LIVE") != "1", reason="opt-in ranking live test"
    ),
    _live,
]


class _Scorer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    async def rerank(self, query: str, passages: tuple[str, ...]) -> Sequence[float]:
        self.calls.append((query, passages))
        return tuple(float("approved playbook" in p) for p in passages)


async def _indexable(
    session: AsyncSession,
    tenant: UUID,
    user: UUID,
    document: UUID,
    vector: tuple[float, ...],
) -> list[IndexedChunk]:
    doc = await DocumentRepository(session, tenant).get(document)
    assert doc is not None and doc.collection_id is not None
    chunks = await ChunkRepository(session, tenant).list_for_document(document)
    return [
        replace(entry, embedding=vector)
        for entry in _to_indexed(chunks, owner_id=user, collection_id=doc.collection_id)
    ]


async def test_live_scoring_receives_only_current_scoped_passages_with_exact_offsets() -> None:
    engine = create_async_engine(_PG_URL)
    run_id = uuid4().hex
    schema = f"ranking_{run_id}"
    index = f"lumen-ranking-{run_id}"
    store = OpenSearchStore(
        base_url=_OS_URL,
        index=index,
        dimensions=_EMBED_DIM,
        embedding_fingerprint=_TEST_FP,
        timeout_seconds=30.0,
    )
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text(f'SET search_path TO "{schema}", public'))
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as session:
            await session.execute(text(f'SET search_path TO "{schema}", public'))
            tenant = (await TenantRepository(session).create(name="Ranking A")).id
            foreign = (await TenantRepository(session).create(name="Ranking B")).id
            first = "Mercury contingency status summary. "
            best = "Mercury contingency approved playbook."
            owner, wanted_doc = await _seed_user_with_document(
                session,
                tenant_id=tenant,
                email="owner@fixture.test",
                filename="wanted.txt",
                chunk_texts=[first, best],
            )
            denied, denied_doc = await _seed_user_with_document(
                session,
                tenant_id=tenant,
                email="denied@fixture.test",
                filename="denied.txt",
                chunk_texts=["Mercury contingency same tenant denied"],
            )
            other, other_doc = await _seed_user_with_document(
                session,
                tenant_id=foreign,
                email="foreign@fixture.test",
                filename="foreign.txt",
                chunk_texts=["Mercury contingency other tenant denied"],
            )
            vector = _unit_vector(_EMBED_DIM, 7)
            indexed = [
                *await _indexable(session, tenant, owner, wanted_doc, tuple(vector)),
                *await _indexable(session, tenant, denied, denied_doc, tuple(vector)),
                *await _indexable(session, foreign, other, other_doc, tuple(vector)),
            ]
            await session.commit()
            await store.ensure_index()
            await store.upsert_chunks(indexed, refresh=True)
            scorer = _Scorer()
            service = RetrievalService(
                session, gateway=_FakeGateway(vector), store=store, rerank_gateway=scorer
            )
            principal = _principal(owner, tenant)
            query = "Mercury contingency"
            hybrid = await service.search_text(principal=principal, query=query, k=20, rerank=False)
            assert {p.text for p in hybrid} == {first, best}
            ranked = await service.search_text(principal=principal, query=query, k=20)
            assert {p.document_id for p in ranked} == {wanted_doc}
            assert scorer.calls == [(query, tuple(p.text for p in hybrid))]
            assert [p.text for p in ranked] == [best, first]
            for passage in ranked:
                assert (first + best)[passage.char_start : passage.char_end] == passage.text
            fresh = await service.read_passages(
                principal=principal, chunk_ids=[p.chunk_id for p in ranked]
            )
            assert {p.chunk_id: p for p in fresh} == {
                p.chunk_id: replace(p, score=0.0) for p in ranked
            }
    finally:
        async with httpx.AsyncClient(base_url=_OS_URL, timeout=15.0) as cleanup:
            await cleanup.delete(f"/{index}")
            await cleanup.delete(f"/_search/pipeline/{index}-hybrid")
        await store.aclose()
        try:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        finally:
            await engine.dispose()

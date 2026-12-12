"""Evaluation-only ranking mechanics with real ACL hydration and fake external calls."""

from __future__ import annotations

import asyncio
import json
import math
import statistics
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_retrieval_service import (
    _TEST_FP,
    _FakeGateway,
    _principal,
    _seed_user_with_document,
)
from tests.test_retrieval_service import session as _session_fixture
from tests.test_retrieval_service import two_tenants as _two_tenants_fixture

from app.auth.principal import Principal
from app.core.errors import DependencyError
from app.db.repositories import (
    ChunkRepository,
    DocumentRepository,
    GrantRepository,
    GroupRepository,
)
from app.domain.entities import GrantPrincipalType, GrantResourceType, GrantRole
from app.domain.tool_schema import legacy_arguments, validate_arguments
from app.retrieval import RetrievalService
from app.search import SearchAllowFilter, SearchHit
from app.services.tools.registry import get_tool
from app.services.tools.types import ToolContext

session = _session_fixture
two_tenants = _two_tenants_fixture
_QUERY = "¿Dónde está Mercury?"


class _Gateway(_FakeGateway):
    def __init__(self) -> None:
        super().__init__()
        self.reranks: list[tuple[str, tuple[str, ...]]] = []
        self.embeds: list[str] = []
        self.scores: Sequence[float] = (0.05, 0.9)
        self.during_rerank: Callable[[], Awaitable[None]] | None = None

    async def embed(self, inputs: list[str], *, cache_namespace: str | None = None) -> list[Any]:
        self.embeds.extend(inputs)
        return await super().embed(inputs, cache_namespace=cache_namespace)

    async def rerank(self, query: str, passages: tuple[str, ...]) -> Sequence[float]:
        self.reranks.append((query, passages))
        if self.during_rerank is not None:
            await self.during_rerank()
        return self.scores


class _Engine:
    def __init__(self) -> None:
        self.by_query: dict[str, list[SearchHit]] = {}
        self.during_search: Callable[[], Awaitable[None]] | None = None
        self.calls: list[tuple[str, SearchAllowFilter, list[UUID] | None, list[UUID] | None]] = []

    async def ensure_index(self) -> None:
        pass

    async def hybrid_search(
        self,
        *,
        query_text: str,
        embedding: list[float],
        allow: SearchAllowFilter,
        k: int,
        collection_ids: list[UUID] | None,
        document_ids: list[UUID] | None,
    ) -> list[SearchHit]:
        self.calls.append((query_text, allow, collection_ids, document_ids))
        if self.during_search is not None:
            await self.during_search()
        return self.by_query.get(query_text, [])[:k]


@dataclass
class _Corpus:
    principal: Principal
    service: RetrievalService
    gateway: _Gateway
    engine: _Engine
    own_doc: UUID
    own_hits: list[SearchHit]
    other_hits: list[SearchHit]


@pytest.fixture
async def corpus(session: AsyncSession, two_tenants: tuple[UUID, UUID]) -> _Corpus:
    tenant, foreign_tenant = two_tenants
    own_user, own_doc = await _seed_user_with_document(
        session,
        tenant_id=tenant,
        email="owner@example.test",
        filename="mercury.txt",
        chunk_texts=["Mercury sponsorship", "Plan de contingencia y recuperación", "Cierre"],
    )
    _, denied = await _seed_user_with_document(
        session,
        tenant_id=tenant,
        email="other@example.test",
        filename="denied.txt",
        chunk_texts=["DENIED SAME TENANT"],
    )
    _, foreign = await _seed_user_with_document(
        session,
        tenant_id=foreign_tenant,
        email="foreign@example.test",
        filename="foreign.txt",
        chunk_texts=["DENIED CROSS TENANT"],
    )

    async def hits(tenant_id: UUID, doc_id: UUID) -> list[SearchHit]:
        chunks = await ChunkRepository(session, tenant_id).list_for_document(doc_id)
        return [
            SearchHit(
                chunk_id=chunk.id,
                document_id=doc_id,
                score=1 / (i + 1),
                ingestion_attempt=0,
                embedding_fingerprint=_TEST_FP,
            )
            for i, chunk in enumerate(chunks)
        ]

    engine = _Engine()
    gateway = _Gateway()
    return _Corpus(
        principal=_principal(own_user, tenant),
        service=RetrievalService(
            session, gateway=gateway, store=engine, rerank_gateway=gateway, rerank_timeout=0.1
        ),  # type: ignore[arg-type]
        gateway=gateway,
        engine=engine,
        own_doc=own_doc,
        own_hits=await hits(tenant, own_doc),
        other_hits=[*(await hits(tenant, denied)), *(await hits(foreign_tenant, foreign))],
    )


async def test_rerank_scopes_model_input_preserves_exact_evidence_and_deduplicates(
    corpus: _Corpus,
) -> None:
    first, best, _ = corpus.own_hits
    corpus.engine.by_query[_QUERY] = [first, *corpus.other_hits, first, best]
    baseline = await corpus.service.search(principal=corpus.principal, query=_QUERY, k=10)
    assert baseline[0] == baseline[1]  # Default hybrid output remains the control.

    ranked = await corpus.service.search_text(principal=corpus.principal, query=_QUERY, k=10)
    assert ranked == [baseline[2], baseline[0]]
    assert corpus.gateway.reranks == [(_QUERY, (baseline[0].text, baseline[2].text))]
    assert corpus.gateway.embeds == [_QUERY, _QUERY]


async def test_rerank_false_executes_only_the_agent_supplied_query(corpus: _Corpus) -> None:
    first, shared, new = corpus.own_hits
    combined = _QUERY + " plan de contingencia Mercurio"
    corpus.engine.by_query[combined] = [*corpus.other_hits, shared, first, new]
    actual = await corpus.service.search_text(
        principal=corpus.principal,
        query=combined,
        k=8,
        document_ids=[corpus.own_doc],
        rerank=False,
    )
    assert [p.chunk_id for p in actual] == [shared.chunk_id, first.chunk_id, new.chunk_id]
    assert corpus.gateway.reranks == []
    assert corpus.gateway.embeds == [combined]
    [(query, allow, _, document_ids)] = corpus.engine.calls
    assert query == combined
    assert allow.tenant_id == corpus.principal.tenant_id
    assert document_ids == [corpus.own_doc]


@pytest.mark.parametrize("fail_with", ["timeout", "not_finite", "missing"])
async def test_rerank_falls_back_once_to_original(corpus: _Corpus, fail_with: str) -> None:
    first, best, _ = corpus.own_hits
    corpus.engine.by_query[_QUERY] = [first, best]
    entered = asyncio.Event()
    if fail_with == "timeout":

        async def blocked() -> None:
            entered.set()
            await asyncio.Event().wait()

        corpus.gateway.during_rerank = blocked
    elif fail_with == "not_finite":
        corpus.gateway.scores = (0.5, float("nan"))
    else:
        corpus.gateway.scores = (0.5,)
    actual = await asyncio.wait_for(
        corpus.service.search_text(principal=corpus.principal, query=_QUERY, k=8), timeout=3
    )
    if fail_with == "timeout":
        assert entered.is_set()
    assert [p.chunk_id for p in actual] == [first.chunk_id, best.chunk_id]
    assert len(corpus.gateway.reranks) == len(corpus.engine.calls) == 1


async def test_revocation_during_rerank_drops_evidence_from_fallback(
    corpus: _Corpus, session: AsyncSession
) -> None:
    first, best, _ = corpus.own_hits
    corpus.engine.by_query[_QUERY] = [first, best, *corpus.other_hits]

    async def revoke_then_fail() -> None:
        documents = DocumentRepository(session, corpus.principal.tenant_id)
        assert await documents.delete(corpus.own_doc)
        raise DependencyError("fixture provider failure")

    corpus.gateway.during_rerank = revoke_then_fail
    actual = await corpus.service.search_text(principal=corpus.principal, query=_QUERY, k=8)
    assert actual == []
    assert len(corpus.gateway.reranks) == 1


async def test_empty_source_scope_makes_no_model_or_engine_call(corpus: _Corpus) -> None:
    corpus.engine.by_query[_QUERY] = list(corpus.own_hits)
    actual = await corpus.service.search_text(
        principal=corpus.principal, query=_QUERY, k=8, source_ids=[uuid4()]
    )
    assert actual == []
    assert not corpus.gateway.embeds
    assert not corpus.gateway.reranks
    assert not corpus.engine.calls


@pytest.mark.parametrize("name", ["search_passages", "search_text"])
def test_agent_tools_advertise_optional_strict_rerank_boolean(name: str) -> None:
    schema = get_tool(name).json_schema
    assert schema["properties"]["rerank"]["type"] == "boolean"
    assert schema["properties"]["rerank"]["default"] is True
    assert "rerank" not in schema["required"]
    args = legacy_arguments({"query": _QUERY, "rerank": False}, schema, omit_placeholders=True)
    assert args["rerank"] is False
    assert validate_arguments(args, schema) is None
    assert validate_arguments({"query": _QUERY, "rerank": "false"}, schema) is not None


@pytest.mark.parametrize("name", ["search_passages", "search_text"])
async def test_agent_tools_honor_explicit_bypass_within_existing_scope(
    name: str, corpus: _Corpus
) -> None:
    first, best, _ = corpus.own_hits
    corpus.engine.by_query[_QUERY] = [first, best, *corpus.other_hits]
    ctx = ToolContext(
        principal=corpus.principal, retrieval=corpus.service, document_ids=[corpus.own_doc]
    )
    registered = get_tool(name)
    original = await registered.handler({"query": _QUERY, "rerank": False}, ctx)
    ranked = await registered.handler({"query": _QUERY}, ctx)
    assert original.ok and ranked.ok
    assert [p.chunk_id for p in original.passages] == [first.chunk_id, best.chunk_id]
    assert ranked.passages == tuple(reversed(original.passages))
    assert [call[0] for call in corpus.engine.calls] == [_QUERY, _QUERY]
    assert len(corpus.gateway.reranks) == 1


async def test_unconfigured_reranker_keeps_hybrid_path(
    corpus: _Corpus, session: AsyncSession
) -> None:
    corpus.engine.by_query[_QUERY] = [*corpus.own_hits, *corpus.other_hits]
    service = RetrievalService(session, gateway=corpus.gateway, store=corpus.engine)  # type: ignore[arg-type]
    actual = await service.search_text(principal=corpus.principal, query=_QUERY, k=8)
    assert [p.chunk_id for p in actual] == [h.chunk_id for h in corpus.own_hits]
    assert corpus.gateway.reranks == []


async def test_cancellation_is_not_converted_into_fallback(corpus: _Corpus) -> None:
    corpus.engine.by_query[_QUERY] = list(corpus.own_hits)
    entered = asyncio.Event()

    async def blocked() -> None:
        entered.set()
        await asyncio.Event().wait()

    corpus.gateway.during_rerank = blocked
    task = asyncio.create_task(
        corpus.service.search_text(principal=corpus.principal, query=_QUERY, k=8)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@dataclass(frozen=True)
class _HoldoutCase:
    queries: tuple[str, str, str]
    hybrid_orders: tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]
    recorded_scores: tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...]]
    relevance: tuple[int, int, int]
    supporting_passages: frozenset[int]


# Each case has an original question, a separately chosen alternative, and
# separately chosen combined terms. Grades and recorded responses are fixed
# fixture data. The scorer never sees grades or answer-support labels.
_HOLDOUT = (
    _HoldoutCase(
        ("¿Cómo sigue Mercury ante un desastre?", "Mercury continuidad", "Mercury contingencia"),
        ((0, 2, 1), (1, 0, 2), (1, 2, 0)),
        ((0.2, 0.7, 0.4), (0.1, 0.8, 0.3), (0.1, 0.9, 0.8)),
        (0, 2, 1),
        frozenset({1, 2}),
    ),
    _HoldoutCase(
        ("Qui appuie Mercury ?", "Mercury parrainage", "Mercury appui du sponsor"),
        ((1, 2, 0), (0, 1, 2), (0, 2, 1)),
        ((0.8, 0.4, 0.2), (0.9, 0.2, 0.1), (0.6, 0.1, 0.7)),
        (2, 0, 0),
        frozenset({0}),
    ),
    _HoldoutCase(
        ("Mercuryはどう終わった？", "Mercury 終了", "Mercury プロジェクト 終了 Cierre"),
        ((0, 1, 2), (2, 1), (2, 1, 0)),
        ((0.2, 0.3, 0.7), (0.1, 0.8, 0.4), (0.2, 0.4, 0.8)),
        (0, 0, 2),
        frozenset({2}),
    ),
    _HoldoutCase(
        ("Mercury sponsor or closeout", "Mercury sponsorship", "Mercury sponsorship closeout"),
        ((1, 2, 0), (0, 1), (0, 2, 1)),
        ((0.8, 0.1, 0.8), (0.6, 0.2, 0.1), (0.7, 0.8, 0.6)),
        (2, 0, 2),
        frozenset({0, 2}),
    ),
    _HoldoutCase(
        ("Was ist der Notfallplan für Mercury?", "Mercury Notfall", "Mercury Notfall recuperación"),
        ((0, 2, 1), (1, 2, 0), (1, 0)),
        ((0.7, 0.6, 0.8), (0.1, 0.8, 0.2), (0.1, 0.8, 0.6)),
        (0, 2, 1),
        frozenset({1}),
    ),
    _HoldoutCase(
        ("هل انتهى مشروع ميركوري أم ما زال مستمراً؟", "ميركوري إغلاق", "Mercury إغلاق Cierre"),
        ((1, 0, 2), (2, 0, 1), (2, 1, 0)),
        ((0.2, 0.4, 0.7), (0.7, 0.4, 0.5), (0.3, 0.8, 0.6)),
        (0, 1, 2),
        frozenset({2}),
    ),
)


def _holdout_metrics(rank: list[int], case: _HoldoutCase) -> dict[str, float]:
    cutoff = 2
    first = rank[:cutoff]
    relevant = {index for index, grade in enumerate(case.relevance) if grade > 0}

    def dcg(grades: list[int]) -> float:
        return sum(
            (2**grade - 1) / math.log2(position + 2) for position, grade in enumerate(grades)
        )

    return {
        "recall_at_2": len(set(first) & relevant) / len(relevant),
        "ndcg_at_2": dcg([case.relevance[i] for i in first])
        / dcg(sorted(case.relevance, reverse=True)[:cutoff]),
        "mrr": next((1 / (i + 1) for i, index in enumerate(rank) if index in relevant), 0.0),
        "answer_evidence_at_2": float(case.supporting_passages.issubset(first)),
    }


async def test_frozen_holdout_comparison(corpus: _Corpus) -> None:
    """Run with pytest -s to print a content-free, reproducible fixture report."""
    ids = {hit.chunk_id: i for i, hit in enumerate(corpus.own_hits)}
    report = []
    for i, form in enumerate(("original", "alternative", "combined")):
        for rerank in (False, True):
            runtimes_ms = []
            rows = []
            for case in _HOLDOUT:
                query = case.queries[i]
                order = case.hybrid_orders[i]
                corpus.engine.by_query[query] = [
                    *(corpus.own_hits[index] for index in order),
                    *corpus.other_hits,
                ]
                corpus.gateway.scores = tuple(case.recorded_scores[i][index] for index in order)
                search_count = len(corpus.engine.calls)
                calls_before = len(corpus.gateway.reranks)
                started = time.perf_counter()
                passages = await corpus.service.search_text(
                    principal=corpus.principal, query=query, k=20, rerank=rerank
                )
                runtimes_ms.append((time.perf_counter() - started) * 1_000)
                assert len(corpus.engine.calls) == search_count + 1
                assert len(corpus.gateway.reranks) == calls_before + int(rerank)
                assert corpus.engine.calls[-1][0] == query
                rows.append(_holdout_metrics([ids[p.chunk_id] for p in passages], case))
            means = {m: round(statistics.mean(row[m] for row in rows), 3) for m in rows[0]}
            p95 = sorted(runtimes_ms)[math.ceil(0.95 * len(runtimes_ms)) - 1]
            report.append(
                {
                    "form": form,
                    "rerank": rerank,
                    "tasks": len(rows),
                    **means,
                    "p95_local_ms": round(p95, 2),
                    "fixture_billed_usd_per_task": 0.0,
                }
            )
    print(json.dumps(report, indent=2))


async def test_stable_ties_and_configured_candidate_limit(
    corpus: _Corpus, session: AsyncSession
) -> None:
    corpus.gateway.scores = (0.5, 0.5)
    corpus.engine.by_query[_QUERY] = list(corpus.own_hits)
    service = RetrievalService(
        session,
        gateway=corpus.gateway,
        store=corpus.engine,
        rerank_gateway=corpus.gateway,
        rerank_candidates=2,
    )
    expected = await service.search(principal=corpus.principal, query=_QUERY, k=8)
    actual = await service.search_text(principal=corpus.principal, query=_QUERY, k=8)
    assert actual == expected
    assert corpus.gateway.reranks == [(_QUERY, (expected[0].text, expected[1].text))]


async def test_group_revoked_during_engine_search_is_excluded_from_scorer(
    corpus: _Corpus, session: AsyncSession
) -> None:
    first, best, _ = corpus.own_hits
    same_tenant, _ = corpus.other_hits
    tenant, member = corpus.principal.tenant_id, corpus.principal.user_id
    groups = GroupRepository(session, tenant)
    group = await groups.create(name="Ranking fixture group", created_by=None)
    await groups.add_member(group_id=group.id, user_id=member, added_by=None)
    await GrantRepository(session, tenant).create(
        resource_type=GrantResourceType.DOCUMENT,
        resource_id=same_tenant.document_id,
        principal_type=GrantPrincipalType.GROUP,
        principal_id=group.id,
        role=GrantRole.VIEWER,
        granted_by=None,
    )
    corpus.engine.by_query[_QUERY] = [first, same_tenant, best]

    async def revoke_group() -> None:
        assert await groups.remove_member(group_id=group.id, user_id=member)

    corpus.engine.during_search = revoke_group
    actual = await corpus.service.search_text(principal=corpus.principal, query=_QUERY, k=8)
    assert [p.chunk_id for p in actual] == [best.chunk_id, first.chunk_id]
    assert corpus.gateway.reranks == [(_QUERY, (actual[1].text, actual[0].text))]

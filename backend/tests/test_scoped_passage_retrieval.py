"""Exercise the authenticated route, authoritative ACL, and durable audit boundary."""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_db_session
from app.api.v1.search import get_retrieval_service
from app.auth.tokens import mint_access_token
from app.core.config import get_settings
from app.core.errors import DependencyError
from app.db.repositories import (
    AuditEventRepository,
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    GrantRepository,
    SourceRepository,
    UserRepository,
)
from app.domain.entities import (
    DocumentStatus,
    GrantPrincipalType,
    GrantResourceType,
    GrantRole,
    Role,
)
from app.domain.ingestion import SourceLocation
from app.main import create_app
from app.retrieval import RetrievalService
from app.search import SearchAllowFilter, SearchHit
from app.services.audit import AuditSink
from tests.retrieval.test_ranking_experiment import _Engine, _Gateway
from tests.test_retrieval_service import _TEST_FP, _principal
from tests.test_retrieval_service import session as _session
from tests.test_retrieval_service import two_tenants as _two_tenants
from tests.test_search_store import _DIMS, _SHARDS, _store

session = _session
two_tenants = _two_tenants
_PATH = "/api/v1/retrieval/passages"
_QUERY = "private query"
_STAGES = {
    "embed_ms",
    "lexical_ms",
    "vector_ms",
    "fusion_ms",
    "rerank_ms",
    "acl_filter_ms",
    "total_ms",
}


class _Store(_Engine):
    async def passage_leg_ranks(self, *, chunk_ids, **kwargs):
        return list(chunk_ids), list(reversed(chunk_ids)), 0.001, 0.002


@dataclass
class _Case:
    client: AsyncClient
    factory: async_sessionmaker[AsyncSession]
    tenant: UUID
    actor: UUID
    source: UUID
    collection: UUID
    own: list[SearchHit]
    denied: SearchHit
    foreign: SearchHit
    engine: _Store
    gateway: _Gateway
    service: RetrievalService

    async def query(self, **kwargs):
        return await self.client.post(_PATH, json={"query": _QUERY, **kwargs})


@pytest.fixture
async def case(session, two_tenants):
    tenant, outside = two_tenants
    actor = await UserRepository(session, tenant).create(
        email="alice@example.test", password_hash="h", roles=[Role.MEMBER]
    )

    async def seed(tenant_id, *, owner=None, source_id=None, texts=("restricted passage",)):
        if owner is None:
            user = await UserRepository(session, tenant_id).create(
                email="other@example.test", password_hash="h", roles=[Role.MEMBER]
            )
            owner = user.id
        collection = await CollectionRepository(session, tenant_id).create(
            owner_id=owner, name="Evidence"
        )
        doc = await DocumentRepository(session, tenant_id).create(
            owner_id=owner,
            collection_id=collection.id,
            source_id=source_id,
            filename="evidence.pdf",
            mime_type="application/pdf",
            size_bytes=100,
            storage_key="fixture",
            acl_enforced=False,
            status=DocumentStatus.READY,
        )
        offset = 3
        entries = []
        for value in texts:
            end = offset + len(value)
            entries.append(
                ChunkInput(
                    text=value,
                    char_start=offset,
                    char_end=end,
                    embedding_fingerprint=_TEST_FP,
                    source_locations=(SourceLocation("page", "Page 2", 2, 0, 150),),
                )
            )
            offset = end
        chunks = await ChunkRepository(session, tenant_id).replace_for_document(doc.id, entries)
        return collection.id, [
            SearchHit(c.id, doc.id, 1 / (index + 1), 0, _TEST_FP) for index, c in enumerate(chunks)
        ]

    source = await SourceRepository(session, tenant).create(
        owner_id=actor.id,
        type="web",
        config={"opaque": "fixture-secret"},
    )
    collection, own = await seed(
        tenant, owner=actor.id, source_id=source.id, texts=("first evidence", "second evidence")
    )
    _, (denied,) = await seed(tenant)
    _, (foreign,) = await seed(outside)
    await session.commit()
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    engine, gateway = _Store(), _Gateway()
    # Simulate derived-index drift: SQL permissions must hold despite the injected hits.
    engine.by_query[_QUERY] = [denied, own[0], foreign, own[0], own[1]]
    service = RetrievalService(session, gateway=gateway, store=engine, rerank_gateway=gateway)
    app = create_app()
    app.dependency_overrides[get_db_session] = lambda: session
    app.dependency_overrides[get_retrieval_service] = lambda: service
    token = mint_access_token(_principal(actor.id, tenant), get_settings()).token
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://localhost",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield _Case(
            client,
            factory,
            tenant,
            actor.id,
            source.id,
            collection,
            own,
            denied,
            foreign,
            engine,
            gateway,
            service,
        )


async def test_scoped_ranked_evidence_and_timings(case):
    response = await case.query(
        collection_ids=[str(case.collection)],
        space_ids=[str(case.collection), str(uuid4())],
        document_ids=[str(case.own[0].document_id), str(case.denied.document_id)],
        source_ids=[str(case.source)],
        connector_types=["web"],
        mode="hybrid",
        top_k=10,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    contract_path = Path(__file__).resolve().parents[2] / "contracts" / "openapi.yaml"
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    response_schema = contract["paths"]["/retrieval/passages"]["post"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    Draft202012Validator({**response_schema, "components": contract["components"]}).validate(body)
    assert set(body) == {"passages", "timing_ms"}
    first, second = body["passages"]
    assert [p["chunk_id"] for p in (first, second)] == [str(h.chunk_id) for h in case.own]
    assert [p["score"] for p in (first, second)] == [h.score for h in case.own]
    assert first["document_id"] == str(case.own[0].document_id)
    assert first["text"] == "first evidence"
    assert (first["char_start"], first["char_end"]) == (3, 17)
    assert first["source_locations"] == [
        {"kind": "page", "name": "Page 2", "number": 2, "char_start": 0, "char_end": 150}
    ]
    assert first["lexical_rank"] == second["vector_rank"] == 1
    assert first["vector_rank"] == second["lexical_rank"] == 2
    assert first["rerank_rank"] is None
    assert not case.gateway.reranks
    assert set(body["timing_ms"]) == _STAGES
    assert all(0 <= value <= 60_000 and value % 10 == 0 for value in body["timing_ms"].values())
    assert body["timing_ms"]["lexical_ms"] > 0
    assert body["timing_ms"]["vector_ms"] > 0
    assert body["timing_ms"]["total_ms"] > 0
    assert body["timing_ms"]["rerank_ms"] == 0
    _, allow, collections, documents = case.engine.calls[0]
    assert allow.tenant_id == case.tenant
    assert collections == [case.collection]
    assert documents == [case.own[0].document_id]


@pytest.mark.parametrize("scope", ["document_ids", "source_ids", "space_ids", "connector_types"])
async def test_scopes_intersect(case, scope):
    wrong = "gdrive" if scope == "connector_types" else str(uuid4())
    response = await case.query(**{scope: [wrong]}, collection_ids=[str(case.collection)])
    assert response.status_code == 200
    assert response.json() == {"passages": [], "timing_ms": dict.fromkeys(_STAGES, 0)}
    assert not case.engine.calls


@pytest.mark.parametrize("target", ["foreign", "denied"])
async def test_restricted_scope_and_empty_scope_are_indistinguishable(case, target):
    restricted = getattr(case, target)
    denied = await case.query(document_ids=[str(restricted.document_id)], rerank=True)
    missing = await case.query(document_ids=[str(uuid4())], rerank=True)
    empty = await case.query(document_ids=[], rerank=True)
    assert denied.status_code == missing.status_code == empty.status_code == 200
    assert denied.json() == missing.json() == empty.json()
    assert not case.gateway.embeds and not case.engine.calls
    async with case.factory() as reader:
        events = await AuditEventRepository(reader, case.tenant).list_recent()
    assert len(events) == 3
    assert all(event.metadata["document_ids"] == [] for event in events)


async def test_rerank_and_shared_hybrid_parity(case):
    response = await case.query(rerank=True)
    assert response.status_code == 200, response.text
    response_passages = response.json()["passages"]
    assert [p["chunk_id"] for p in response_passages] == [
        str(case.own[1].chunk_id),
        str(case.own[0].chunk_id),
    ]
    assert [p["rerank_rank"] for p in response_passages] == [1, 2]
    assert case.gateway.reranks == [(_QUERY, ("first evidence", "second evidence"))]
    hybrid = await case.query(rerank=False)
    shared = await case.service.search(
        principal=_principal(case.actor, case.tenant), query=_QUERY, k=10
    )
    assert [p["chunk_id"] for p in hybrid.json()["passages"]] == list(
        dict.fromkeys(str(p.chunk_id) for p in shared)
    )


async def test_revocation_during_failed_rerank(case):
    async with case.factory() as transaction, transaction.begin():
        grants = GrantRepository(transaction, case.tenant)
        await grants.create(
            resource_type=GrantResourceType.DOCUMENT,
            resource_id=case.denied.document_id,
            principal_type=GrantPrincipalType.USER,
            principal_id=case.actor,
            role=GrantRole.VIEWER,
            granted_by=None,
        )

    async def revoke():
        async with case.factory() as transaction, transaction.begin():
            await GrantRepository(transaction, case.tenant).revoke(
                resource_type=GrantResourceType.DOCUMENT,
                resource_id=case.denied.document_id,
                principal_type=GrantPrincipalType.USER,
                principal_id=case.actor,
            )
        raise DependencyError("fixture hostname and secret")

    case.gateway.during_rerank = revoke
    response = await case.query(rerank=True)
    assert response.status_code == 200, response.text
    assert [p["chunk_id"] for p in response.json()["passages"]] == [
        str(h.chunk_id) for h in case.own
    ]
    assert all(p["rerank_rank"] is None for p in response.json()["passages"])
    assert "restricted passage" not in response.text
    assert "fixture hostname" not in response.text


async def test_retrieval_audit_is_committed_without_query_or_passage_body(case):
    response = await case.query()
    assert response.status_code == 200
    async with case.factory() as reader:
        (event,) = await AuditEventRepository(reader, case.tenant).list_recent()
    assert event.action == "retrieval.query"
    assert event.actor_id == case.actor
    assert event.metadata["query_hash"] == sha256(_QUERY.encode()).hexdigest()
    assert event.metadata["citation_count"] == 2
    assert event.metadata["document_ids"] == [str(case.own[0].document_id)]
    assert _QUERY not in str(event.metadata)
    assert "first evidence" not in str(event.metadata)


async def test_search_failure_is_audited_and_sanitized(case):
    async def fail():
        raise DependencyError("private engine hostname and credentials")

    case.engine.ensure_index = fail
    response = await case.query()
    assert response.status_code == 503
    assert "private engine" not in response.text
    async with case.factory() as reader:
        (event,) = await AuditEventRepository(reader, case.tenant).list_recent()
    assert event.action == "retrieval.query"
    assert event.outcome.value == "error"
    assert event.metadata["citation_count"] == 0


async def test_engine_leg_probes_require_tenant_acl_and_hydrated_chunks():
    tenant, owner, allowed_chunk, foreign_chunk = (uuid4() for _ in range(4))
    requests = []

    def respond(request):
        requests.append((request.url.params, json.loads(request.content)))
        hits = [{"_source": {"chunk_id": str(chunk)}} for chunk in (foreign_chunk, allowed_chunk)]
        return httpx.Response(
            200, json={"_shards": _SHARDS, "hits": {"hits": hits}, "timed_out": False}
        )

    allow = SearchAllowFilter(tenant_id=tenant, owner_ids=frozenset({owner}))
    store = _store(httpx.MockTransport(respond))
    try:
        lexical, vector, lexical_seconds, vector_seconds = await store.passage_leg_ranks(
            query_text="evidence", embedding=[1.0] * _DIMS, allow=allow, chunk_ids=[allowed_chunk]
        )
    finally:
        await store.aclose()
    assert lexical == vector == [allowed_chunk]
    assert lexical_seconds >= 0 and vector_seconds >= 0
    [lexical_request, vector_request] = [body["query"] for _, body in requests]
    for filters in (
        lexical_request["bool"]["filter"],
        vector_request["knn"]["embedding"]["filter"]["bool"]["filter"],
    ):
        assert {"terms": {"chunk_id": [str(allowed_chunk)]}} in filters
        assert {"term": {"tenant_id": str(tenant)}} in filters
        assert str(owner) in json.dumps(filters)
    assert all(query_params["routing"] == str(tenant) for query_params, _ in requests)
    assert all(body["track_total_hits"] is False for _, body in requests)


async def test_audit_failure_prevents_evidence_delivery(case, monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(AuditSink, "emit", fail)
    response = await case.query()
    assert response.status_code == 500
    assert "first evidence" not in response.text


async def test_unauthenticated_retrieval_is_401(case):
    case.client.headers.pop("Authorization")
    response = await case.query()
    assert response.status_code == 401
    assert not case.engine.calls


@pytest.mark.parametrize(
    "invalid",
    [
        {"query": "   "},
        {"query": "x" * 2001},
        {"mode": "lexical"},
        {"top_k": 0},
        {"top_k": 101},
        {"top_k": "3"},
        {"rerank": "true"},
        {"source_ids": ["bad"]},
        {"document_ids": [str(UUID(int=0))] * 101},
        {"connector_types": ["invalid/type"]},
        {"tenant_id": str(UUID(int=0))},
    ],
)
async def test_invalid_scope_mode_or_bounds_is_422(case, invalid):
    response = await case.query(**invalid)
    assert response.status_code == 422, response.text
    assert not case.engine.calls

"""Offline integration + security-invariant tests for the Lumen MCP Server (#1131).

Exercises ``POST /api/v1/mcp`` end-to-end against the real FastAPI app over an
in-memory SQLite database with the real ``RetrievalService`` permission
chokepoint (``app/retrieval/discovery.py`` + ``app/retrieval/queries.py``),
real ``ToolRunner`` governance + ``tool_invocations`` trace, real JWT authn
(``app/auth/``), and real ``AuditSink`` + ``durable_audit_ledger`` (``INV-6``).

Covers:

* MCP Streamable-HTTP JSON-RPC 2.0 lifecycle: ``initialize``,
  ``notifications/initialized``, ``ping``, ``tools/list``, ``tools/call``;
* Governed T0 read-only corpus tools: ``search_passages``, ``find_documents``,
  ``read_document``, ``list_spaces`` (including user-grant and group-grant
  visibility);
* Audit trail (``INV-6``): ``tool.invoked``, ``tool.result``,
  ``retrieval.query`` (query hash only — never raw query text),
  ``document.viewed``, and durable ``permission.denied`` rows;
* Negative tests (spec 0004 invariants):
  - ``INV-4``: missing / invalid / expired bearer token → 401;
  - ``INV-1`` / ``INV-2``: cross-tenant and unauthorized same-tenant documents
    are excluded from ``search_passages``/``find_documents``/``list_spaces`` and
    return an identical non-disclosing not-found (404) error on
    ``read_document`` + durable ``permission.denied``;
  - ``INV-7``: unknown tools and write/non-read-only tools (``write_file``,
    ``run_python``, ``web_search``) are refused and audited;
  - ``INV-8``: malformed JSON, invalid JSON-RPC envelopes, and bad params
    return structured JSON-RPC errors;
  - Kill-switch: ``MCP_SERVER_ENABLED=false`` refuses authenticated requests
    fail-closed with 403 + durable ``permission.denied``, while unauthenticated
    requests still return 401.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import DbSession, get_db_session, get_settings_dep
from app.api.v1.mcp import get_mcp_retrieval_service
from app.auth import hash_password
from app.core.config import Settings, get_settings
from app.db.repositories import (
    AuditEventRepository,
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    GrantRepository,
    GroupRepository,
    TenantRepository,
    TenantToolPolicyRepository,
    UserRepository,
)
from app.domain.entities import (
    AuditOutcome,
    DocumentStatus,
    GrantPrincipalType,
    GrantResourceType,
    GrantRole,
    Role,
)
from app.domain.llm import Embedding
from app.domain.mcp_server import (
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    MCP_PROTOCOL_HEADER,
)
from app.main import create_app
from app.retrieval import RetrievalService
from app.search.filters import SearchAllowFilter
from app.search.store import SearchHit
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema

from app.db import models as db_models  # noqa: F401  isort: skip

_PASSWORD = "devpassword"


class _Seeded:
    def __init__(
        self,
        *,
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        alice_id: uuid.UUID,
        bob_id: uuid.UUID,
        carol_id: uuid.UUID,
        alice_space_id: uuid.UUID,
        bob_private_space_id: uuid.UUID,
        bob_shared_space_id: uuid.UUID,
        carol_space_id: uuid.UUID,
        alice_doc_id: uuid.UUID,
        alice_chunk_id: uuid.UUID,
        bob_private_doc_id: uuid.UUID,
        bob_private_chunk_id: uuid.UUID,
        bob_shared_doc_id: uuid.UUID,
        bob_shared_chunk_id: uuid.UUID,
        carol_doc_id: uuid.UUID,
        carol_chunk_id: uuid.UUID,
        embedding_fingerprint: str,
    ) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice_id = alice_id
        self.bob_id = bob_id
        self.carol_id = carol_id
        self.alice_email = "alice@acme.test"
        self.bob_email = "bob@acme.test"
        self.carol_email = "carol@globex.test"
        self.alice_space_id = alice_space_id
        self.bob_private_space_id = bob_private_space_id
        self.bob_shared_space_id = bob_shared_space_id
        self.carol_space_id = carol_space_id
        self.alice_doc_id = alice_doc_id
        self.alice_chunk_id = alice_chunk_id
        self.bob_private_doc_id = bob_private_doc_id
        self.bob_private_chunk_id = bob_private_chunk_id
        self.bob_shared_doc_id = bob_shared_doc_id
        self.bob_shared_chunk_id = bob_shared_chunk_id
        self.carol_doc_id = carol_doc_id
        self.carol_chunk_id = carol_chunk_id
        self.embedding_fingerprint = embedding_fingerprint


class _FakeEmbeddingGateway:
    """Minimal embedding-only gateway so RetrievalService runs fully offline."""

    async def embed(
        self,
        inputs: list[str],
        *,
        cache_namespace: str | None = None,
    ) -> list[Embedding]:
        return [Embedding(vector=[0.1, 0.2, 0.3], model="fake-embed") for _ in inputs]


class _OverBroadFakeSearchStore:
    """Deliberately returns ALL seeded hits regardless of tenant/owner.

    This proves that ``RetrievalService``'s real SQL hydration chokepoint
    (``app.retrieval.queries.load_passages``) still enforces INV-1 and INV-2
    defense-in-depth and drops unauthorized/cross-tenant hits before they can
    reach the MCP response.
    """

    def __init__(self, hits: list[SearchHit]) -> None:
        self._hits = hits
        self.seen_allows: list[SearchAllowFilter] = []

    async def ensure_index(self) -> None:
        return None

    async def hybrid_search(
        self,
        *,
        query_text: str,
        embedding: Sequence[float],
        allow: SearchAllowFilter,
        k: int,
        collection_ids: Sequence[uuid.UUID] | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
    ) -> list[SearchHit]:
        self.seen_allows.append(allow)
        hits = self._hits
        if document_ids is not None:
            allowed_docs = set(document_ids)
            hits = [h for h in hits if h.document_id in allowed_docs]
        return hits[:k]


@pytest_asyncio.fixture
async def sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        fingerprint = get_settings().embedding_space_fingerprint
        async with factory() as seed:
            ta = await TenantRepository(seed).create(name="Acme")
            tb = await TenantRepository(seed).create(name="Globex")

            alice = await UserRepository(seed, ta.id).create(
                email="alice@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            bob = await UserRepository(seed, ta.id).create(
                email="bob@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            carol = await UserRepository(seed, tb.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )

            alice_space = await CollectionRepository(seed, ta.id).create(
                owner_id=alice.id,
                name="Engineering Runbooks",
                description="Primary architecture and incident runbooks",
            )
            bob_private_space = await CollectionRepository(seed, ta.id).create(
                owner_id=bob.id,
                name="Bob Private Notes",
                description="Strictly private",
            )
            bob_shared_space = await CollectionRepository(seed, ta.id).create(
                owner_id=bob.id,
                name="Shared Product Specs",
                description="Shared with Engineering group",
            )
            carol_space = await CollectionRepository(seed, tb.id).create(
                owner_id=carol.id,
                name="Globex Confidential",
                description="Tenant B space",
            )

            # Grant Alice access to Bob's shared space via a group membership.
            eng_group = await GroupRepository(seed, ta.id).create(
                name="Engineering", created_by=bob.id
            )
            await GroupRepository(seed, ta.id).add_member(
                group_id=eng_group.id, user_id=alice.id, added_by=bob.id
            )
            await GrantRepository(seed, ta.id).create(
                resource_type=GrantResourceType.COLLECTION,
                resource_id=bob_shared_space.id,
                principal_type=GrantPrincipalType.GROUP,
                principal_id=eng_group.id,
                role=GrantRole.VIEWER,
                granted_by=bob.id,
            )

            alice_doc = await DocumentRepository(seed, ta.id).create(
                owner_id=alice.id,
                collection_id=alice_space.id,
                filename="incident-runbook.md",
                title="Incident Response Runbook",
                mime_type="text/markdown",
                size_bytes=120,
                storage_key=f"{ta.id}/incident-runbook.md",
                acl_enforced=False,
                status=DocumentStatus.READY,
            )
            alice_chunks = await ChunkRepository(seed, ta.id).replace_for_document(
                alice_doc.id,
                [
                    ChunkInput(
                        text="Page the on-call SRE within 5 minutes for Sev-1 outages.",
                        char_start=0,
                        char_end=58,
                    )
                ],
            )

            bob_private_doc = await DocumentRepository(seed, ta.id).create(
                owner_id=bob.id,
                collection_id=bob_private_space.id,
                filename="bob-compensation.md",
                title="Bob Private Compensation",
                mime_type="text/markdown",
                size_bytes=80,
                storage_key=f"{ta.id}/bob-compensation.md",
                acl_enforced=False,
                status=DocumentStatus.READY,
            )
            bob_private_chunks = await ChunkRepository(seed, ta.id).replace_for_document(
                bob_private_doc.id,
                [
                    ChunkInput(
                        text="SECRET_BOB_PRIVATE_DATA: confidential salary draft.",
                        char_start=0,
                        char_end=51,
                    )
                ],
            )

            bob_shared_doc = await DocumentRepository(seed, ta.id).create(
                owner_id=bob.id,
                collection_id=bob_shared_space.id,
                filename="q4-roadmap.md",
                title="Q4 Product Roadmap",
                mime_type="text/markdown",
                size_bytes=95,
                storage_key=f"{ta.id}/q4-roadmap.md",
                acl_enforced=False,
                status=DocumentStatus.READY,
            )
            bob_shared_chunks = await ChunkRepository(seed, ta.id).replace_for_document(
                bob_shared_doc.id,
                [
                    ChunkInput(
                        text="Q4 priority: ship governed MCP server for IDE integrations.",
                        char_start=0,
                        char_end=59,
                    )
                ],
            )

            carol_doc = await DocumentRepository(seed, tb.id).create(
                owner_id=carol.id,
                collection_id=carol_space.id,
                filename="globex-merger.md",
                title="Globex Secret Merger",
                mime_type="text/markdown",
                size_bytes=90,
                storage_key=f"{tb.id}/globex-merger.md",
                acl_enforced=False,
                status=DocumentStatus.READY,
            )
            carol_chunks = await ChunkRepository(seed, tb.id).replace_for_document(
                carol_doc.id,
                [
                    ChunkInput(
                        text="SECRET_TENANT_B_DATA: Globex acquisition terms.",
                        char_start=0,
                        char_end=47,
                    )
                ],
            )

            await seed.execute(update(db_models.Chunk).values(embedding_fingerprint=fingerprint))
            await seed.commit()

        factory.lumen_seeded = _Seeded(  # type: ignore[attr-defined]
            tenant_a=ta.id,
            tenant_b=tb.id,
            alice_id=alice.id,
            bob_id=bob.id,
            carol_id=carol.id,
            alice_space_id=alice_space.id,
            bob_private_space_id=bob_private_space.id,
            bob_shared_space_id=bob_shared_space.id,
            carol_space_id=carol_space.id,
            alice_doc_id=alice_doc.id,
            alice_chunk_id=alice_chunks[0].id,
            bob_private_doc_id=bob_private_doc.id,
            bob_private_chunk_id=bob_private_chunks[0].id,
            bob_shared_doc_id=bob_shared_doc.id,
            bob_shared_chunk_id=bob_shared_chunks[0].id,
            carol_doc_id=carol_doc.id,
            carol_chunk_id=carol_chunks[0].id,
            embedding_fingerprint=fingerprint,
        )
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.lumen_seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture
def fake_store(seeded: _Seeded) -> _OverBroadFakeSearchStore:
    fp = seeded.embedding_fingerprint
    return _OverBroadFakeSearchStore(
        hits=[
            SearchHit(
                chunk_id=seeded.alice_chunk_id,
                document_id=seeded.alice_doc_id,
                score=0.95,
                ingestion_attempt=0,
                embedding_fingerprint=fp,
            ),
            SearchHit(
                chunk_id=seeded.bob_shared_chunk_id,
                document_id=seeded.bob_shared_doc_id,
                score=0.90,
                ingestion_attempt=0,
                embedding_fingerprint=fp,
            ),
            SearchHit(
                chunk_id=seeded.bob_private_chunk_id,
                document_id=seeded.bob_private_doc_id,
                score=0.88,
                ingestion_attempt=0,
                embedding_fingerprint=fp,
            ),
            SearchHit(
                chunk_id=seeded.carol_chunk_id,
                document_id=seeded.carol_doc_id,
                score=0.85,
                ingestion_attempt=0,
                embedding_fingerprint=fp,
            ),
        ]
    )


@pytest.fixture
def app(
    sessionmaker: async_sessionmaker[AsyncSession],
    fake_store: _OverBroadFakeSearchStore,
) -> Iterator[FastAPI]:
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    def _retrieval_dep(session: DbSession) -> RetrievalService:
        return RetrievalService(
            session,
            gateway=_FakeEmbeddingGateway(),  # type: ignore[arg-type]
            store=fake_store,  # type: ignore[arg-type]
        )

    application.dependency_overrides[get_db_session] = _override_session
    application.dependency_overrides[get_mcp_retrieval_service] = _retrieval_dep
    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _login(client: AsyncClient, email: str) -> str:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _rpc(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    req_id: str | int | None = 1,
    include_id: bool = True,
) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if include_id:
        body["id"] = req_id
    if params is not None:
        body["params"] = params
    return body


# --- Config default ---------------------------------------------------------


def test_mcp_server_enabled_defaults_true() -> None:
    """Sponsor lax-by-default directive: MCP server is enabled unless switched off."""
    settings = get_settings()
    assert settings.mcp_server_enabled is True


# --- Protocol lifecycle: initialize / initialized / ping --------------------


async def test_initialize_notifications_and_ping(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)

    init_resp = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "cursor", "version": "1.0.0"},
            },
            req_id="init-1",
        ),
    )
    assert init_resp.status_code == 200, init_resp.text
    assert init_resp.headers[MCP_PROTOCOL_HEADER] == "2025-06-18"
    assert init_resp.headers["cache-control"] == "private, no-store"
    body = init_resp.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == "init-1"
    result = body["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "lumen-copilot"
    assert result["capabilities"] == {"tools": {"listChanged": False}}

    notif_resp = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc("notifications/initialized", include_id=False),
    )
    assert notif_resp.status_code == 202
    assert notif_resp.content == b""

    ping_resp = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc("ping", req_id=42),
    )
    assert ping_resp.status_code == 200
    assert ping_resp.json() == {"jsonrpc": "2.0", "id": 42, "result": {}}


# --- tools/list -------------------------------------------------------------


async def test_tools_list_exposes_only_four_read_only_corpus_tools(
    client: AsyncClient, seeded: _Seeded
) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc("tools/list", req_id=2),
    )
    assert resp.status_code == 200, resp.text
    tools = resp.json()["result"]["tools"]
    names = [t["name"] for t in tools]
    assert names == ["find_documents", "list_spaces", "read_document", "search_passages"]
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False
    # Write / non-corpus tools must never be advertised.
    assert not (set(names) & {"write_file", "run_python", "web_search", "ask_user"})


async def test_tools_list_and_call_honor_tenant_tool_policy_disable(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    async with sessionmaker() as s:
        await TenantToolPolicyRepository(s, seeded.tenant_a).upsert(
            tool_name="search_passages",
            enabled=False,
            requires_approval=False,
            updated_by=seeded.alice_id,
        )
        await s.commit()

    alice_token = await _login(client, seeded.alice_email)
    carol_token = await _login(client, seeded.carol_email)

    # Tenant A omits search_passages and refuses calls to it.
    list_a = await client.post(
        "/api/v1/mcp", headers=_auth(alice_token), json=_rpc("tools/list", req_id=1)
    )
    assert [t["name"] for t in list_a.json()["result"]["tools"]] == [
        "find_documents",
        "list_spaces",
        "read_document",
    ]
    call_a = await client.post(
        "/api/v1/mcp",
        headers=_auth(alice_token),
        json=_rpc("tools/call", {"name": "search_passages", "arguments": {"query": "SRE"}}),
    )
    assert call_a.status_code == 200
    assert call_a.json()["error"]["code"] == JSONRPC_INVALID_PARAMS

    # Tenant B is completely unaffected (INV-1).
    list_b = await client.post(
        "/api/v1/mcp", headers=_auth(carol_token), json=_rpc("tools/list", req_id=2)
    )
    assert "search_passages" in {t["name"] for t in list_b.json()["result"]["tools"]}


# --- tools/call: list_spaces, find_documents, search_passages, read_document


async def test_list_spaces_enforces_ownership_grants_and_tenant_isolation(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc("tools/call", {"name": "list_spaces", "arguments": {}}, req_id=10),
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["isError"] is False
    spaces = result["structuredContent"]["spaces"]
    space_ids = {s["id"] for s in spaces}

    # Alice sees her own space + Bob's group-granted space, never Bob's private or Carol's.
    assert str(seeded.alice_space_id) in space_ids
    assert str(seeded.bob_shared_space_id) in space_ids
    assert str(seeded.bob_private_space_id) not in space_ids
    assert str(seeded.carol_space_id) not in space_ids
    assert all(s["document_count"] == 1 for s in spaces)

    async with sessionmaker() as s:
        events = await AuditEventRepository(s, seeded.tenant_a).list_recent()
        actions = {e.action for e in events if e.actor_id == seeded.alice_id}
        assert {"tool.invoked", "tool.result"} <= actions
        invocations = (
            (
                await s.execute(
                    select(db_models.ToolInvocation).where(
                        db_models.ToolInvocation.tenant_id == seeded.tenant_a
                    )
                )
            )
            .scalars()
            .all()
        )
        assert any(i.tool_name == "list_spaces" and i.ok for i in invocations)


async def test_find_documents_enforces_permissions_and_emits_audit(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc("tools/call", {"name": "find_documents", "arguments": {"query": ""}}, req_id=11),
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["isError"] is False
    doc_ids = set(result["structuredContent"]["document_ids"])

    assert str(seeded.alice_doc_id) in doc_ids
    assert str(seeded.bob_shared_doc_id) in doc_ids
    assert str(seeded.bob_private_doc_id) not in doc_ids
    assert str(seeded.carol_doc_id) not in doc_ids
    text = result["content"][0]["text"]
    assert "Bob Private Compensation" not in text
    assert "Globex Secret Merger" not in text

    async with sessionmaker() as s:
        events = await AuditEventRepository(s, seeded.tenant_a).list_recent()
        actions = {e.action for e in events if e.actor_id == seeded.alice_id}
        assert {"tool.invoked", "tool.result", "retrieval.query"} <= actions


async def test_search_passages_excludes_unauthorized_and_hashes_query_in_audit(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    fake_store: _OverBroadFakeSearchStore,
    seeded: _Seeded,
) -> None:
    token = await _login(client, seeded.alice_email)
    secret_query = "Sev-1 outages and roadmap"
    resp = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc(
            "tools/call",
            {"name": "search_passages", "arguments": {"query": secret_query, "k": 10}},
            req_id=12,
        ),
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["isError"] is False
    passages = result["structuredContent"]["passages"]
    returned_doc_ids = {p["document_id"] for p in passages}

    # Even though _OverBroadFakeSearchStore returned all 4 chunks, real SQL hydration
    # inside RetrievalService enforced INV-1/INV-2 and kept ONLY Alice's + group-granted!
    assert returned_doc_ids == {str(seeded.alice_doc_id), str(seeded.bob_shared_doc_id)}
    rendered = result["content"][0]["text"]
    assert "SECRET_BOB_PRIVATE_DATA" not in rendered
    assert "SECRET_TENANT_B_DATA" not in rendered
    assert fake_store.seen_allows[-1].tenant_id == seeded.tenant_a

    # INV-6: retrieval.query records SHA-256 hash, never raw query string.
    expected_hash = hashlib.sha256(secret_query.encode("utf-8")).hexdigest()
    async with sessionmaker() as s:
        events = await AuditEventRepository(s, seeded.tenant_a).list_recent()
        retrieval_events = [e for e in events if e.action == "retrieval.query"]
        assert len(retrieval_events) == 1
        ev = retrieval_events[0]
        assert ev.actor_id == seeded.alice_id
        assert ev.resource_id == expected_hash
        assert ev.metadata["query_hash"] == expected_hash
        assert secret_query not in str(ev.metadata)
        audited_doc_ids = ev.metadata["document_ids"]
        assert isinstance(audited_doc_ids, list)
        assert set(audited_doc_ids) == {
            str(seeded.alice_doc_id),
            str(seeded.bob_shared_doc_id),
        }


async def test_read_document_permitted_succeeds_and_audits(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc(
            "tools/call",
            {"name": "read_document", "arguments": {"handle": str(seeded.alice_doc_id)}},
            req_id=13,
        ),
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["isError"] is False
    assert "Page the on-call SRE" in result["content"][0]["text"]
    assert result["structuredContent"]["document_id"] == str(seeded.alice_doc_id)

    async with sessionmaker() as s:
        events = await AuditEventRepository(s, seeded.tenant_a).list_recent()
        actions = {e.action for e in events if e.actor_id == seeded.alice_id}
        assert {"tool.invoked", "tool.result", "document.viewed"} <= actions


# --- Negative tests: INV-4 (authentication) ---------------------------------


async def test_unauthenticated_invalid_and_expired_tokens_return_401(
    client: AsyncClient, seeded: _Seeded
) -> None:
    payload = _rpc("initialize", {"protocolVersion": "2025-03-26"})

    # Missing bearer token → 401
    missing = await client.post("/api/v1/mcp", json=payload)
    assert missing.status_code == 401

    # Malformed / wrong-signature bearer token → 401
    bad = await client.post("/api/v1/mcp", headers=_auth("not-a-valid-jwt"), json=payload)
    assert bad.status_code == 401

    # Expired JWT → 401
    settings = get_settings()
    expired_claims = {
        "sub": str(seeded.alice_id),
        "tenant_id": str(seeded.tenant_a),
        "roles": ["member"],
        "iss": settings.jwt_issuer,
        "iat": int((datetime.now(UTC) - timedelta(hours=2)).timestamp()),
        "exp": int((datetime.now(UTC) - timedelta(hours=1)).timestamp()),
    }
    expired_token = jwt.encode(
        expired_claims, settings.jwt_secret, algorithm=settings.jwt_algorithm
    )
    expired = await client.post("/api/v1/mcp", headers=_auth(expired_token), json=payload)
    assert expired.status_code == 401


# --- Negative tests: INV-1 / INV-2 (unauthorized & cross-tenant read) -------


async def test_read_document_unauthorized_and_cross_tenant_return_identical_404_and_audit(
    client: AsyncClient,
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    token = await _login(client, seeded.alice_email)
    missing_id = uuid.uuid4()

    responses: dict[str, dict[str, Any]] = {}
    for label, target_id in (
        ("same_tenant_unshared", seeded.bob_private_doc_id),
        ("cross_tenant", seeded.carol_doc_id),
        ("missing", missing_id),
    ):
        resp = await client.post(
            "/api/v1/mcp",
            headers=_auth(token),
            json=_rpc(
                "tools/call",
                {"name": "read_document", "arguments": {"handle": str(target_id)}},
                req_id=label,
            ),
        )
        assert resp.status_code == 200, resp.text
        result = resp.json()["result"]
        assert result["isError"] is True
        assert result["structuredContent"] == {"error": "not_found", "status": 404}
        assert "SECRET_BOB_PRIVATE_DATA" not in result["content"][0]["text"]
        assert "SECRET_TENANT_B_DATA" not in result["content"][0]["text"]
        responses[label] = result

    # Existence non-disclosure: identical message for unshared, cross-tenant, and missing.
    assert (
        responses["same_tenant_unshared"]["content"]
        == responses["cross_tenant"]["content"]
        == responses["missing"]["content"]
    )

    # Durable permission.denied emitted for all three attempts, attributed to Alice.
    denials = [
        e
        for e in durable_audit_ledger.events
        if e.action == "permission.denied" and e.resource_type == "document"
    ]
    assert len(denials) == 3
    assert all(e.tenant_id == seeded.tenant_a and e.actor_id == seeded.alice_id for e in denials)
    assert {e.resource_id for e in denials} == {
        str(seeded.bob_private_doc_id),
        str(seeded.carol_doc_id),
        str(missing_id),
    }


# --- Negative tests: INV-7 (unknown & write tools refused) ------------------


@pytest.mark.parametrize(
    "forbidden_tool",
    ["write_file", "run_python", "web_search", "ask_user", "delete_all_documents"],
)
async def test_unknown_and_write_tool_attempts_are_refused_and_audited(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
    forbidden_tool: str,
) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc(
            "tools/call",
            {"name": forbidden_tool, "arguments": {"path": "x.txt", "content": "nope"}},
            req_id=99,
        ),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "error" in body
    assert body["error"]["code"] == JSONRPC_INVALID_PARAMS
    assert "not permitted" in body["error"]["message"].lower()

    # Audited in both ToolRunner (tool.invoked/tool.result DENIED) and durable permission.denied.
    async with sessionmaker() as s:
        events = await AuditEventRepository(s, seeded.tenant_a).list_recent()
        denied_tool_events = [
            e
            for e in events
            if e.action in {"tool.invoked", "tool.result"}
            and e.resource_id == forbidden_tool
            and e.outcome == AuditOutcome.DENIED
        ]
        assert {e.action for e in denied_tool_events} == {"tool.invoked", "tool.result"}

    assert any(
        e.action == "permission.denied"
        and e.resource_type == "mcp_tool"
        and e.resource_id == forbidden_tool
        and e.actor_id == seeded.alice_id
        for e in durable_audit_ledger.events
    )


# --- Negative tests: INV-8 (malformed JSON-RPC) -----------------------------


async def test_malformed_json_and_jsonrpc_envelopes_return_structured_errors(
    client: AsyncClient, seeded: _Seeded
) -> None:
    token = await _login(client, seeded.alice_email)

    # 1. Invalid JSON bytes → 400 + -32700 Parse Error
    bad_json = await client.post(
        "/api/v1/mcp",
        headers={**_auth(token), "Content-Type": "application/json"},
        content=b"{not valid json",
    )
    assert bad_json.status_code == 400
    assert bad_json.json()["error"]["code"] == JSONRPC_PARSE_ERROR

    # 2. Non-object JSON (array) → 400 + -32600 Invalid Request
    arr = await client.post("/api/v1/mcp", headers=_auth(token), json=[1, 2, 3])
    assert arr.status_code == 400
    assert arr.json()["error"]["code"] == JSONRPC_INVALID_REQUEST

    # 3. Wrong jsonrpc version → 400 + -32600 Invalid Request
    wrong_ver = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json={"jsonrpc": "1.0", "id": 1, "method": "ping"},
    )
    assert wrong_ver.status_code == 400
    assert wrong_ver.json()["error"]["code"] == JSONRPC_INVALID_REQUEST

    # 4. Bool id → 400 + -32600 Invalid Request
    bool_id = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json={"jsonrpc": "2.0", "id": True, "method": "ping"},
    )
    assert bool_id.status_code == 400
    assert bool_id.json()["error"]["code"] == JSONRPC_INVALID_REQUEST

    # 5. Non-object params → 400 + -32602 Invalid Params
    bad_params = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": ["bad"]},
    )
    assert bad_params.status_code == 400
    assert bad_params.json()["error"]["code"] == JSONRPC_INVALID_PARAMS

    # 6. Unknown method → 200 + -32601 Method Not Found
    unknown_method = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc("resources/delete", {}, req_id=8),
    )
    assert unknown_method.status_code == 200
    assert unknown_method.json()["error"]["code"] == JSONRPC_METHOD_NOT_FOUND

    # 7. tools/call missing name → 200 + -32602 Invalid Params
    missing_name = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc("tools/call", {"arguments": {}}, req_id=9),
    )
    assert missing_name.status_code == 200
    assert missing_name.json()["error"]["code"] == JSONRPC_INVALID_PARAMS


# --- Negative tests: Kill-switch disabled -----------------------------------


async def test_kill_switch_disabled_refuses_authenticated_and_keeps_401_for_unauth(
    app: FastAPI,
    client: AsyncClient,
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    token = await _login(client, seeded.alice_email)
    disabled_settings: Settings = get_settings().model_copy(update={"mcp_server_enabled": False})
    app.dependency_overrides[get_settings_dep] = lambda: disabled_settings

    # Unauthenticated still gets 401 (INV-4 runs before kill-switch).
    unauth = await client.post("/api/v1/mcp", json=_rpc("initialize"))
    assert unauth.status_code == 401

    # Authenticated request fails closed with 403 + durable permission.denied.
    blocked = await client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json=_rpc("tools/list", req_id=55),
    )
    assert blocked.status_code == 403
    assert blocked.json()["code"] == "mcp_server_disabled"

    assert any(
        e.action == "permission.denied"
        and e.resource_type == "mcp_server"
        and e.resource_id == "/api/v1/mcp"
        and e.actor_id == seeded.alice_id
        and e.tenant_id == seeded.tenant_a
        for e in durable_audit_ledger.events
    )

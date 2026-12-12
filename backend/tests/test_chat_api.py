"""Chat API + WS tests — the /chat contract, the 202 send, the answer stream.

End-to-end against the real FastAPI app over an offline in-memory SQLite DB and an
in-memory backplane (no Postgres / Redis / model), mirroring the collections API
test. Covers:

* sessions CRUD happy paths + the contract shapes;
* the 202 send → ``SendMessageResponse`` (persisted user message + stream_id),
  the assistant answer then reloading via ``GET .../messages`` with citations
  (CC-11);
* the WS answer stream: auth gate (INV-4), relayed envelope sequence, exactly-one
  terminal, isolation by stream_id;
* negatives: unknown model → 422 (INV-8); cross-tenant / other-owner session →
  404 (INV-1/INV-2); no/bad token → 401 (INV-4).

The answer runtime is driven by a scripted fake gateway + fake retrieval wired in
via monkeypatch, so the full REST→persist→stream path runs without a live model.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

import app.api.v1.chat as chat_module
from app.api.deps import get_backplane_dep, get_db_session
from app.auth import hash_password
from app.core.config import Settings, get_settings
from app.db.repositories import (
    AuditEventRepository,
    ChunkInput,
    ChunkRepository,
    CitationRepository,
    CollectionRepository,
    DocumentRepository,
    LlmProviderRepository,
    MessageRepository,
    TenantRepository,
    ToolInvocationRepository,
    UserRepository,
)
from app.domain.entities import DocumentStatus, LlmProviderStatus, MessageRole, Role, SecretKind
from app.domain.llm import StreamEvent, ToolCall
from app.domain.retrieval import DocumentMatch, DocumentText, RetrievedPassage
from app.main import _drain_answer_tasks, create_app, lifespan
from app.realtime.backplane import InMemoryBackplane, StreamOwner
from app.retrieval import RetrievalService
from app.services.audit import AuditSink
from app.services.provider_models import make_provider_model_id
from app.services.secrets_service import build_secrets_service
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema
from tests._retrieval_helpers import UUIDDocumentResolver

import app.db.models  # noqa: F401  isort: skip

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
        alice_doc: uuid.UUID,
        alice_chunk: uuid.UUID,
    ) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice_id = alice_id
        self.bob_id = bob_id
        self.carol_id = carol_id
        self.alice_email = "alice@acme.test"
        self.bob_email = "bob@acme.test"
        self.carol_email = "carol@globex.test"
        self.alice_doc = alice_doc
        self.alice_chunk = alice_chunk


# --- Scripted fakes for the answer runtime ---------------------------------


class _ScriptedGateway:
    def __init__(self, passage_chunk_id: uuid.UUID) -> None:
        self._chunk_id = passage_chunk_id

    async def stream_tools(
        self,
        messages: object,
        *,
        tools: object,
        model: object = None,
        tool_choice: object = None,
        api_key: object = None,
        api_base: object = None,
        tenant_id: object = None,
        user_id: object = None,
        session_id: object = None,
        max_tokens: object = None,
    ) -> AsyncIterator[StreamEvent]:
        # Turn shape is decided by whether the transcript already has a tool turn:
        # a real gateway streams; here we infer the turn from message count.
        msgs = list(messages)  # type: ignore[arg-type]
        has_tool_result = any(getattr(m, "role", None).value == "tool" for m in msgs)
        if not has_tool_result:
            yield StreamEvent(
                tool_calls=(
                    ToolCall(id="c1", name="search_text", arguments={"query": "deduction"}),
                ),
                finish_reason="tool_calls",
            )
        else:
            tool_text = "\n".join(
                getattr(message, "content", "")
                for message in msgs
                if getattr(getattr(message, "role", None), "value", "") == "tool"
            )
            handle = re.search(r"\[S\d+\]", tool_text)
            if handle is None:
                yield StreamEvent(
                    text="I couldn't find anything in your sources that answers that."
                )
            else:
                yield StreamEvent(text=f"The 2024 standard deduction is $14,600. {handle.group(0)}")
            yield StreamEvent(finish_reason="stop")


class _CapturingGateway:
    """A gateway that records the credential kwargs of each ``stream_tools`` call.

    Answers in a single tool-free turn (so the runtime loop makes exactly one
    gateway call) and captures ``(model, api_key, api_base)`` — the routing seam
    PR 2a threads down. ``calls[0]`` is the first (and only) turn's kwargs.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def stream_tools(
        self,
        messages: object,
        *,
        tools: object,
        model: object = None,
        tool_choice: object = None,
        api_key: object = None,
        api_base: object = None,
        tenant_id: object = None,
        user_id: object = None,
        session_id: object = None,
        max_tokens: object = None,
    ) -> AsyncIterator[StreamEvent]:
        self.calls.append({"model": model, "api_key": api_key, "api_base": api_base})
        yield StreamEvent(text="Routed answer.")
        yield StreamEvent(finish_reason="stop")


class _FakeRetrieval(UUIDDocumentResolver):
    def __init__(
        self,
        passage: RetrievedPassage,
        session: AsyncSession,
    ) -> None:
        self._passage = passage
        self._session = session

    async def search_text(
        self,
        *,
        principal: object,
        query: str,
        k: int,
        collection_ids: object = None,
        document_ids: object = None,
    ) -> list[RetrievedPassage]:
        return [self._passage]

    async def search_documents(
        self, *, principal: object, name_or_query: str, k: int = 10
    ) -> list[DocumentMatch]:
        return []

    async def get_document(self, *, principal: object, document_id: object) -> DocumentText | None:
        return None

    async def read_passages(
        self,
        *,
        principal: object,
        chunk_ids: list[uuid.UUID],
        collection_ids: list[uuid.UUID] | None = None,
        document_ids: list[uuid.UUID] | None = None,
    ) -> list[RetrievedPassage]:
        # Final citation read-back uses the real permissioned SQL chokepoint;
        # the fake only scripts the initial search result.
        return await RetrievalService(self._session, gateway=None).read_passages(
            principal=principal,  # type: ignore[arg-type]
            chunk_ids=chunk_ids,
            collection_ids=collection_ids,
            document_ids=document_ids,
        )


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
        async with factory() as seed:
            ta = await TenantRepository(seed).create(name="Acme")
            tb = await TenantRepository(seed).create(name="Globex")
            alice = await UserRepository(seed, ta.id).create(
                email="alice@acme.test", password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
            )
            bob = await UserRepository(seed, ta.id).create(
                email="bob@acme.test", password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
            )
            carol = await UserRepository(seed, tb.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            coll = await CollectionRepository(seed, ta.id).create(owner_id=alice.id, name="c")
            doc = await DocumentRepository(seed, ta.id).create(
                owner_id=alice.id,
                collection_id=coll.id,
                filename="taxes.pdf",
                mime_type="application/pdf",
                size_bytes=10,
                storage_key=f"{ta.id}/taxes.pdf",
                acl_enforced=False,
                status=DocumentStatus.READY,
            )
            chunks = await ChunkRepository(seed, ta.id).replace_for_document(
                doc.id,
                [ChunkInput(text="2024 standard deduction is $14,600.", char_start=0, char_end=34)],
            )
            await seed.commit()
            factory.lumen_seeded = _Seeded(  # type: ignore[attr-defined]
                tenant_a=ta.id,
                tenant_b=tb.id,
                alice_id=alice.id,
                bob_id=bob.id,
                carol_id=carol.id,
                alice_doc=doc.id,
                alice_chunk=chunks[0].id,
            )
            yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.lumen_seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture
def backplane() -> InMemoryBackplane:
    return InMemoryBackplane()


@pytest.fixture
def app(
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[FastAPI]:
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session
    application.dependency_overrides[get_backplane_dep] = lambda: backplane

    # The runtime is built inside the router with module-level singletons; point
    # them at the test sessionmaker + scripted gateway + fake retrieval so the
    # answer path runs offline. The WS endpoint pulls the backplane via
    # get_backplane(); override that too.
    passage = RetrievedPassage(
        chunk_id=seeded.alice_chunk,
        document_id=seeded.alice_doc,
        document_name="taxes.pdf",
        ord=0,
        text="2024 standard deduction is $14,600.",
        char_start=0,
        char_end=34,
        score=0.9,
    )
    gateway = _ScriptedGateway(seeded.alice_chunk)
    monkeypatch.setattr(chat_module, "get_sessionmaker", lambda: sessionmaker)
    monkeypatch.setattr(chat_module, "get_llm_gateway", lambda: gateway)
    # Inject the fake retrieval factory + the test backplane into the runtime.
    real_runtime_cls = chat_module.ChatRuntime

    def _runtime_factory(**kwargs: object) -> object:
        kwargs["retrieval_factory"] = lambda runtime_session: _FakeRetrieval(
            passage, runtime_session
        )
        kwargs["backplane"] = backplane
        return real_runtime_cls(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(chat_module, "ChatRuntime", _runtime_factory)
    import app.realtime.chat_ws as ws_module

    monkeypatch.setattr(ws_module, "get_backplane", lambda: backplane)

    # The sync TestClient runs the app lifespan, which best-effort calls
    # ``ensure_bucket`` (MinIO). Stub the object store so startup never reaches
    # the network (mirrors test_health_api). Harmless for the async httpx client
    # (ASGITransport skips lifespan).
    import app.main as main_module

    class _NoopStore:
        async def ensure_bucket(self) -> None:
            return None

    monkeypatch.setattr(main_module, "get_object_store", lambda: _NoopStore())

    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    # The ASGITransport client skips the app lifespan, so the lifespan's
    # answer-task drain (#156) never runs; cancel any detached producer still in
    # flight here so it doesn't outlive this loop and leak (mirrors the lifespan
    # teardown). The runtime turns CancelledError into its terminal envelope.
    tasks = app.state.stream_registry.tasks()
    for task in list(tasks):
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _login(client: AsyncClient, email: str) -> str:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- Sessions CRUD ----------------------------------------------------------


async def test_create_and_get_session(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post("/api/v1/chat/sessions", headers=_auth(token), json={"title": "Q3"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert set(body) >= {"id", "title", "model", "owner_id", "message_count", "created_at"}
    assert body["message_count"] == 0
    got = await client.get(f"/api/v1/chat/sessions/{body['id']}", headers=_auth(token))
    assert got.status_code == 200
    assert got.json()["id"] == body["id"]


async def test_create_session_unknown_model_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/chat/sessions", headers=_auth(token), json={"model": "bogus/model"}
    )
    assert resp.status_code == 422


async def test_patch_and_delete_session(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post("/api/v1/chat/sessions", headers=_auth(token), json={"title": "a"})
    sid = created.json()["id"]
    patched = await client.patch(
        f"/api/v1/chat/sessions/{sid}", headers=_auth(token), json={"title": "b"}
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "b"
    deleted = await client.delete(f"/api/v1/chat/sessions/{sid}", headers=_auth(token))
    assert deleted.status_code == 204
    gone = await client.get(f"/api/v1/chat/sessions/{sid}", headers=_auth(token))
    assert gone.status_code == 404


async def test_patch_empty_body_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post("/api/v1/chat/sessions", headers=_auth(token), json={"title": "a"})
    sid = created.json()["id"]
    resp = await client.patch(f"/api/v1/chat/sessions/{sid}", headers=_auth(token), json={})
    assert resp.status_code == 422


# --- Negatives: tenancy / ownership / auth ---------------------------------


async def test_get_cross_tenant_session_is_404(client: AsyncClient, seeded: _Seeded) -> None:
    carol = await _login(client, seeded.carol_email)
    created = await client.post("/api/v1/chat/sessions", headers=_auth(carol), json={"title": "c"})
    sid = created.json()["id"]
    alice = await _login(client, seeded.alice_email)
    resp = await client.get(f"/api/v1/chat/sessions/{sid}", headers=_auth(alice))
    assert resp.status_code == 404


async def test_get_other_owner_session_is_404(client: AsyncClient, seeded: _Seeded) -> None:
    bob = await _login(client, seeded.bob_email)
    created = await client.post("/api/v1/chat/sessions", headers=_auth(bob), json={"title": "b"})
    sid = created.json()["id"]
    alice = await _login(client, seeded.alice_email)
    resp = await client.get(f"/api/v1/chat/sessions/{sid}", headers=_auth(alice))
    assert resp.status_code == 404


@pytest.mark.parametrize(
    ("method", "suffix", "payload", "attempted_action"),
    [
        ("GET", "", None, "chat.session.read"),
        ("GET", "/usage", None, "chat.session.usage"),
        ("PATCH", "", {"title": "must not change"}, "chat.session.update"),
        ("DELETE", "", None, "chat.session.delete"),
        ("GET", "/messages", None, "chat.messages.read"),
        ("POST", "/messages", {"content": "must not persist"}, "chat.message.send"),
    ],
)
@pytest.mark.parametrize("target_owner", ["same_tenant", "cross_tenant"])
async def test_every_authenticated_chat_404_route_records_one_safe_denial(
    client: AsyncClient,
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
    method: str,
    suffix: str,
    payload: dict[str, str] | None,
    attempted_action: str,
    target_owner: str,
) -> None:
    """R2-001: route wiring cannot omit request context or duplicate service auditing."""
    owner_email = seeded.bob_email if target_owner == "same_tenant" else seeded.carol_email
    owner = await _login(client, owner_email)
    created = await client.post(
        "/api/v1/chat/sessions",
        headers=_auth(owner),
        json={"title": f"hidden-{target_owner}"},
    )
    assert created.status_code == 201, created.text
    target_id = str(created.json()["id"])
    alice = await _login(client, seeded.alice_email)
    durable_audit_ledger.events.clear()

    kwargs: dict[str, object] = {"headers": _auth(alice)}
    if payload is not None:
        kwargs["json"] = payload
    response = await client.request(
        method,
        f"/api/v1/chat/sessions/{target_id}{suffix}",
        **kwargs,  # type: ignore[arg-type]
    )

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")
    assert len(durable_audit_ledger.events) == 1
    event = durable_audit_ledger.events[0]
    assert event.tenant_id == seeded.tenant_a
    assert event.actor_id == seeded.alice_id
    assert event.action == "permission.denied"
    assert event.resource_type == "chat_session"
    assert event.resource_id == target_id
    assert event.request_id not in (None, "", "unknown")
    assert event.source_origin == "client"
    assert event.source_ip is not None
    # The same closed metadata is emitted whether the target exists in this
    # tenant or only in another tenant; no existence/detail bit can leak.
    assert event.metadata == {
        "attempted_action": attempted_action,
        "reason": "not_visible",
    }


@pytest.mark.parametrize(
    ("method", "suffix", "payload"),
    [
        ("GET", "", None),
        ("GET", "/usage", None),
        ("PATCH", "", {"title": "x"}),
        ("DELETE", "", None),
        ("GET", "/messages", None),
        ("POST", "/messages", {"content": "x"}),
    ],
)
async def test_unauthenticated_chat_direct_resource_routes_emit_no_tenant_denial(
    client: AsyncClient,
    durable_audit_ledger: RecordingDurableAuditTransactions,
    method: str,
    suffix: str,
    payload: dict[str, str] | None,
) -> None:
    """R2-001/INV-4: a 401 has no trusted tenant/actor to put in the product ledger."""
    kwargs: dict[str, object] = {}
    if payload is not None:
        kwargs["json"] = payload
    response = await client.request(
        method,
        f"/api/v1/chat/sessions/{uuid.uuid4()}{suffix}",
        **kwargs,  # type: ignore[arg-type]
    )

    assert response.status_code == 401
    assert durable_audit_ledger.events == []


async def test_list_sessions_without_token_is_401(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/chat/sessions")
    assert resp.status_code == 401
    assert resp.headers["content-type"].startswith("application/problem+json")


async def test_send_to_unknown_session_is_404(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        f"/api/v1/chat/sessions/{uuid.uuid4()}/messages",
        headers=_auth(token),
        json={"content": "hi"},
    )
    assert resp.status_code == 404


async def test_send_unknown_model_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post("/api/v1/chat/sessions", headers=_auth(token), json={"title": "s"})
    sid = created.json()["id"]
    resp = await client.post(
        f"/api/v1/chat/sessions/{sid}/messages",
        headers=_auth(token),
        json={"content": "hi", "model": "nope/model"},
    )
    assert resp.status_code == 422


async def test_send_empty_content_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post("/api/v1/chat/sessions", headers=_auth(token), json={"title": "s"})
    sid = created.json()["id"]
    resp = await client.post(
        f"/api/v1/chat/sessions/{sid}/messages", headers=_auth(token), json={"content": ""}
    )
    assert resp.status_code == 422


# --- 202 send: returns the user message + stream_id ------------------------


async def test_send_returns_202_with_user_message_and_stream_id(
    client: AsyncClient, seeded: _Seeded
) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post("/api/v1/chat/sessions", headers=_auth(token), json={"title": "s"})
    sid = created.json()["id"]
    resp = await client.post(
        f"/api/v1/chat/sessions/{sid}/messages",
        headers=_auth(token),
        json={"content": "What is the 2024 standard deduction?"},
    )
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["message"]["role"] == "user"
    assert body["message"]["content"] == "What is the 2024 standard deduction?"
    assert isinstance(body["stream_id"], str) and body["stream_id"]


# --- WS streaming -----------------------------------------------------------


def _with_ws_peer(application, peer):
    async def with_peer(scope, receive, send):
        if scope["type"] == "websocket":
            scope = {**scope, "client": peer}
        await application(scope, receive, send)

    return with_peer


@pytest.mark.parametrize("target", ["private", "cross_tenant", "unknown"])
def test_ws_denial_has_exactly_one_durable_safe_event(
    app: FastAPI,
    backplane: InMemoryBackplane,
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
    target: str,
) -> None:
    """R5-002: authenticated stream guards own product audit before handshake rejection."""
    stream_id = "r6-hidden-stream"
    if target != "unknown":
        _bind_owner(backplane, stream_id, owner_id=seeded.alice_id, tenant_id=seeded.tenant_a)
    email = seeded.carol_email if target == "cross_tenant" else seeded.bob_email
    actor_id = seeded.carol_id if target == "cross_tenant" else seeded.bob_id
    tenant_id = seeded.tenant_b if target == "cross_tenant" else seeded.tenant_a
    with TestClient(_with_ws_peer(app, ("203.0.113.79", 50000))) as client:
        login = client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
        assert login.status_code == 200
        token = login.json()["access_token"]
        before = len(durable_audit_ledger.events)
        with pytest.raises(WebSocketDisconnect) as denied:
            with client.websocket_connect(
                f"/ws/chat/{stream_id}?access_token={token}&secret=must-not-be-audited",
                headers={"x-request-id": "r6-ws-denial", "x-tenant-id": str(seeded.tenant_a)},
            ):
                pytest.fail("hidden stream was accepted")
        assert denied.value.code == 1008
        rows = durable_audit_ledger.events[before:]
        assert len(rows) == 1
        event = rows[0]
        assert event.tenant_id == tenant_id
        assert event.actor_id == actor_id
        assert event.action == "permission.denied"
        assert event.outcome.value == "denied"
        assert event.resource_type == "chat_stream"
        assert event.resource_id == stream_id
        assert event.request_id == "r6-ws-denial"
        assert event.source_origin == "client"
        assert event.source_ip == "203.0.113.79"
        assert event.metadata == {
            "attempted_action": "chat.stream.subscribe",
            "reason": "not_visible",
        }
        assert token not in repr(event)
        assert "must-not-be-audited" not in repr(event)


@pytest.mark.parametrize("token", ["", "not-a-token"])
def test_ws_unauthenticated_denial_has_zero_audit_events(
    app: FastAPI, durable_audit_ledger: RecordingDurableAuditTransactions, token: str
) -> None:
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/ws/chat/unknown?access_token={token}"):
                pytest.fail("invalid token was accepted")
    assert durable_audit_ledger.events == []


def test_ws_denial_sink_failure_is_observable(
    app: FastAPI,
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/login", json={"email": seeded.bob_email, "password": _PASSWORD}
        ).json()["access_token"]
        durable_audit_ledger.fail_with = RuntimeError("r6 audit unavailable")
        with pytest.raises(RuntimeError, match="r6 audit unavailable"):
            with client.websocket_connect(f"/ws/chat/unknown?access_token={token}"):
                pytest.fail("unaudited rejection was accepted")
    assert durable_audit_ledger.events == []


def test_ws_denial_mints_correlation_and_uses_unknown_peer_origin(
    app: FastAPI,
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    with TestClient(_with_ws_peer(app, None)) as client:
        token = client.post(
            "/api/v1/auth/login", json={"email": seeded.bob_email, "password": _PASSWORD}
        ).json()["access_token"]
        for _ in range(2):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(f"/ws/chat/unknown?access_token={token}"):
                    pytest.fail("hidden stream accepted")
    first, second = durable_audit_ledger.events
    assert first.request_id != second.request_id
    assert all(event.request_id and event.request_id != "unknown" for event in (first, second))
    assert all(
        event.source_origin == "unknown" and event.source_ip is None for event in (first, second)
    )


def test_ws_rejects_missing_token(app: FastAPI) -> None:
    with TestClient(app) as client:
        with pytest.raises(Exception):  # noqa: B017 — starlette raises on policy close
            with client.websocket_connect("/ws/chat/some-stream"):
                pass


def test_ws_missing_token_denied_before_accept_no_envelope(app: FastAPI) -> None:
    """A missing token is denied **before accept** — handshake rejected, no leak.

    Pins the documented client-visible outcome (issue #158): the endpoint closes
    the socket before ``accept``. Over a real transport that surfaces as an HTTP
    403 rejection of the WebSocket upgrade; the in-process ``TestClient``
    short-circuits the close into a ``WebSocketDisconnect`` (it never reaches the
    HTTP-403 translation a network client sees). Either way the socket is never
    accepted and **no envelope** is delivered — so this asserts the disconnect is
    raised and nothing was received, keeping the corrected docstrings honest.
    """
    with TestClient(app) as client:
        leaked: dict[str, object] | None = None
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/chat/some-stream") as ws:
                # Reaching the body means the socket was accepted — any receive is
                # a leak. The denial path must raise before yielding an envelope.
                leaked = ws.receive_json()
        assert leaked is None, f"envelope leaked on a pre-accept denial: {leaked!r}"


def _fill_replay(backplane: InMemoryBackplane, envs: list[dict[str, object]]) -> None:
    """Synchronously seed the in-memory backplane's replay with ``envs``.

    Publishing only appends to the replay buffer (no subscriber exists yet), so it
    is safe to run on a throwaway loop; the WS consumer then replays it. Note: the
    WS tests are **sync** (``TestClient`` runs its own portal loop) — calling the
    sync WS client from inside an ``async def`` test would deadlock, so these are
    deliberately not async.
    """

    async def _run() -> None:
        for env in envs:
            await backplane.publish(str(env["streamId"]), env)

    asyncio.run(_run())


def _bind_owner(
    backplane: InMemoryBackplane, stream_id: str, *, owner_id: uuid.UUID, tenant_id: uuid.UUID
) -> None:
    """Synchronously bind a stream's owner (the 202 does this in real flow).

    The replay-based WS tests publish envelopes directly without going through the
    202 send, so they must seed the owner binding too — the consumer now refuses
    to relay a stream that is not bound to the connecting principal (INV-1/INV-2).
    """

    async def _run() -> None:
        await backplane.bind_owner(stream_id, StreamOwner(owner_id=owner_id, tenant_id=tenant_id))

    asyncio.run(_run())


def test_ws_relays_published_envelopes(
    app: FastAPI, backplane: InMemoryBackplane, seeded: _Seeded
) -> None:
    # Publish a full lifecycle first; the backplane's replay buffer lets the WS
    # consumer (connecting after) relay it and stop on the terminal — the
    # realistic "connect right after the 202" flow.
    from app.realtime import envelopes

    stream_id = "ws-test-1"
    _bind_owner(backplane, stream_id, owner_id=seeded.alice_id, tenant_id=seeded.tenant_a)
    _fill_replay(
        backplane,
        [
            envelopes.start(stream_id, 0, data={"model": "m"}),
            envelopes.delta(stream_id, 1, {"text": "hi"}),
            envelopes.done(stream_id, 2, data={"citationCount": 0}),
        ],
    )

    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/login", json={"email": "alice@acme.test", "password": _PASSWORD}
        ).json()["access_token"]
        with client.websocket_connect(f"/ws/chat/{stream_id}?access_token={token}") as ws:
            received = [ws.receive_json(), ws.receive_json(), ws.receive_json()]

    assert [e["type"] for e in received] == ["start", "delta", "done"]
    assert received[-1]["data"]["citationCount"] == 0


def test_ws_relays_post_terminal_suggestions(
    app: FastAPI, backplane: InMemoryBackplane, seeded: _Seeded
) -> None:
    """#489 AC-2: a ``done(pendingSuggestions=true)`` does not close the relay —
    the WS keeps relaying and delivers the one post-terminal ``event:suggestions``
    before the socket closes."""
    from app.realtime import envelopes

    stream_id = "ws-test-pending"
    _bind_owner(backplane, stream_id, owner_id=seeded.alice_id, tenant_id=seeded.tenant_a)
    _fill_replay(
        backplane,
        [
            envelopes.start(stream_id, 0, data={"model": "m"}),
            envelopes.delta(stream_id, 1, {"text": "hi"}),
            envelopes.done(
                stream_id,
                2,
                data={"messageId": "m", "citationCount": 0, "pendingSuggestions": True},
            ),
            envelopes.event(
                stream_id, 3, name="suggestions", data={"messageId": "m", "suggestions": ["Next?"]}
            ),
        ],
    )

    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/login", json={"email": "alice@acme.test", "password": _PASSWORD}
        ).json()["access_token"]
        with client.websocket_connect(f"/ws/chat/{stream_id}?access_token={token}") as ws:
            received = [ws.receive_json() for _ in range(4)]

    assert [e["type"] for e in received] == ["start", "delta", "done", "event"]
    assert received[2]["data"]["pendingSuggestions"] is True
    assert received[-1]["name"] == "suggestions"
    assert received[-1]["data"]["suggestions"] == ["Next?"]


def test_ws_terminal_error_is_terminal(
    app: FastAPI, backplane: InMemoryBackplane, seeded: _Seeded
) -> None:
    from app.realtime import envelopes

    stream_id = "ws-test-err"
    _bind_owner(backplane, stream_id, owner_id=seeded.alice_id, tenant_id=seeded.tenant_a)
    _fill_replay(
        backplane,
        [
            envelopes.start(stream_id, 0),
            envelopes.error(stream_id, 1, {"title": "Boom", "status": 503, "code": "x"}),
        ],
    )

    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/login", json={"email": "alice@acme.test", "password": _PASSWORD}
        ).json()["access_token"]
        with client.websocket_connect(f"/ws/chat/{stream_id}?access_token={token}") as ws:
            start = ws.receive_json()
            err = ws.receive_json()

    assert start["type"] == "start"
    assert err["type"] == "error"
    assert err["problem"]["status"] == 503


def _assert_ws_denied_no_leak(client: TestClient, stream_id: str, token: str) -> None:
    """Connect to ``stream_id`` and assert the consumer denied it with no leak.

    A denied stream closes **before accept**, so the ``TestClient`` raises
    ``WebSocketDisconnect`` on connect. The leak we guard against is the opposite:
    the server accepts and relays an envelope — so if any ``receive_json``
    succeeds, that envelope leaked and the test must fail. ``WebSocketDisconnect``
    is *not* an ``AssertionError``, so a real leak (our explicit failure) is never
    swallowed by the disconnect handling.
    """
    leaked: dict[str, object] | None = None
    try:
        with client.websocket_connect(f"/ws/chat/{stream_id}?access_token={token}") as ws:
            # Reaching here means the socket was accepted; any envelope received is
            # a cross-user leak of the answer stream.
            leaked = ws.receive_json()
    except WebSocketDisconnect:
        pass  # Closed before/without delivering anything — the correct deny path.
    assert leaked is None, f"answer-stream envelope leaked to a foreign subscriber: {leaked!r}"


def test_ws_denies_same_tenant_other_owner(
    app: FastAPI, backplane: InMemoryBackplane, seeded: _Seeded
) -> None:
    # Alice's answer stream (bound to alice at the 202) carries permitted-only
    # citation snippets. A *second* authenticated user in the same tenant (bob)
    # who learned the stream_id must be denied — the socket closes (policy code)
    # and NO envelope leaks (INV-1/INV-2).
    from app.realtime import envelopes

    stream_id = "alice-stream-bob-attacks"
    _bind_owner(backplane, stream_id, owner_id=seeded.alice_id, tenant_id=seeded.tenant_a)
    _fill_replay(
        backplane,
        [
            envelopes.start(stream_id, 0, data={"model": "m"}),
            envelopes.delta(stream_id, 1, {"text": "secret answer for alice"}),
            envelopes.done(stream_id, 2, data={"citationCount": 1}),
        ],
    )

    with TestClient(app) as client:
        bob_token = client.post(
            "/api/v1/auth/login", json={"email": seeded.bob_email, "password": _PASSWORD}
        ).json()["access_token"]
        _assert_ws_denied_no_leak(client, stream_id, bob_token)


def test_ws_denies_cross_tenant_subscriber(
    app: FastAPI, backplane: InMemoryBackplane, seeded: _Seeded
) -> None:
    # A cross-tenant authenticated user (carol, tenant B) connecting to alice's
    # (tenant A) stream_id is denied identically — closed, no envelope (INV-1).
    from app.realtime import envelopes

    stream_id = "alice-stream-carol-attacks"
    _bind_owner(backplane, stream_id, owner_id=seeded.alice_id, tenant_id=seeded.tenant_a)
    _fill_replay(
        backplane,
        [
            envelopes.start(stream_id, 0, data={"model": "m"}),
            envelopes.delta(stream_id, 1, {"text": "secret answer for alice"}),
            envelopes.done(stream_id, 2, data={"citationCount": 1}),
        ],
    )

    with TestClient(app) as client:
        carol_token = client.post(
            "/api/v1/auth/login", json={"email": seeded.carol_email, "password": _PASSWORD}
        ).json()["access_token"]
        _assert_ws_denied_no_leak(client, stream_id, carol_token)


def test_send_then_stream_then_history_reloads_citations(app: FastAPI, seeded: _Seeded) -> None:
    # The integration headline (all on the sync TestClient's one loop): POST send
    # (202) runs the scripted answer runtime as a background task — which streams
    # to the backplane and persists the assistant message + citation — then the WS
    # relays the lifecycle and GET .../messages reloads the assistant turn WITH
    # its citation (CC-11).
    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/login", json={"email": seeded.alice_email, "password": _PASSWORD}
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        sid = client.post("/api/v1/chat/sessions", headers=headers, json={"title": "s"}).json()[
            "id"
        ]
        sent = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            headers=headers,
            json={"content": "What is the 2024 standard deduction?"},
        )
        assert sent.status_code == 202, sent.text
        stream_id = sent.json()["stream_id"]

        # The background task published the full stream into the replay buffer; relay
        # it over the WS and assert the lifecycle + a citation event.
        with client.websocket_connect(f"/ws/chat/{stream_id}?access_token={token}") as ws:
            events: list[dict[str, object]] = []
            for _ in range(50):
                env = ws.receive_json()
                events.append(env)
                if env["type"] in ("done", "error"):
                    break
        types = [e["type"] for e in events]
        assert types[0] == "start"
        assert types[-1] == "done"
        assert "citation" in [e.get("name") for e in events if e["type"] == "event"]

        # History reloads the assistant message WITH its citation (CC-11).
        history = client.get(f"/api/v1/chat/sessions/{sid}/messages", headers=headers)
        assert history.status_code == 200
        items = history.json()["items"]
        assistant = [m for m in items if m["role"] == "assistant"]
        assert len(assistant) == 1
        citations = assistant[0]["citations"]
        assert len(citations) == 1
        assert citations[0]["document_name"] == "taxes.pdf"
        assert citations[0]["chunk_id"] == str(seeded.alice_chunk)
        # The contract Message now carries the governed tool trace (#377): the
        # retrieval tool this turn ran is visible on the reloaded message, with
        # name + outcome only (arguments stay hashed, never exposed).
        invocations = assistant[0]["tool_invocations"]
        assert isinstance(invocations, list) and len(invocations) >= 1
        expected_keys = {"id", "tool_name", "ok", "duration_ms", "created_at"}
        assert all(set(t) >= expected_keys for t in invocations)
        assert all("args" not in t and "args_hash" not in t for t in invocations)
        # User messages carry an empty trace.
        user_items = [m for m in items if m["role"] == "user"]
        assert all(m["tool_invocations"] == [] for m in user_items)


# --- Graceful shutdown: detached, tracked answer tasks (issue #156) ----------


class _BlockingRuntime:
    """A runtime whose ``run`` never completes until cancelled.

    Models a hung/slow answer producer: it parks on a never-set ``asyncio.Event``
    so the only way the task ends is the lifespan cancelling it. ``started`` lets
    the test wait until the producer is actually executing before asserting.
    """

    def __init__(self, **_kwargs: object) -> None:
        self.started = asyncio.Event()

    async def run(self, **_kwargs: object) -> None:
        self.started.set()
        await asyncio.Event().wait()  # blocks forever unless cancelled


class _BlockingGateway:
    """A gateway whose ``stream_tools`` parks forever until cancelled.

    Drives the REAL :class:`ChatRuntime` into an in-flight state: ``run`` publishes
    ``start`` and then blocks inside the first completion turn, so a shutdown
    cancellation lands *after* ``start`` but *before* any terminal — exactly the
    SIGTERM-mid-answer window the #156 drain creates.
    """

    def __init__(self) -> None:
        self.entered = asyncio.Event()

    async def stream_tools(
        self,
        messages: object,
        *,
        tools: object,
        model: object = None,
        tool_choice: object = None,
        api_key: object = None,
        api_base: object = None,
        tenant_id: object = None,
        user_id: object = None,
        session_id: object = None,
        max_tokens: object = None,
    ) -> AsyncIterator[StreamEvent]:
        self.entered.set()
        await asyncio.Event().wait()  # blocks forever unless cancelled
        yield StreamEvent(finish_reason="stop")  # pragma: no cover — unreachable


async def test_shutdown_cancellation_emits_single_retryable_terminal(
    app: FastAPI, backplane: InMemoryBackplane, seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    # REGRESSION (#156): the lifespan drain cancels every in-flight answer producer
    # on SIGTERM. The REAL ChatRuntime.run must convert that asyncio.CancelledError
    # (a BaseException in 3.12 — it bypasses the AppError/Exception arms) into
    # exactly ONE terminal `error` envelope before re-raising, or the Redis replay
    # buffer hands a reconnecting client a start-but-no-terminal stream to wait on
    # forever. Pre-fix: the replay holds `start` and NO terminal (this asserts ==1).
    gateway = _BlockingGateway()
    monkeypatch.setattr(chat_module, "get_llm_gateway", lambda: gateway)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token = await _login(client, seeded.alice_email)
        sid = (
            await client.post("/api/v1/chat/sessions", headers=_auth(token), json={"title": "s"})
        ).json()["id"]
        sent = await client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            headers=_auth(token),
            json={"content": "What is the 2024 standard deduction?"},
        )
        assert sent.status_code == 202, sent.text
        stream_id = sent.json()["stream_id"]

        # The producer is genuinely in-flight: `start` is published and the runtime
        # is parked inside the first completion turn.
        await asyncio.wait_for(gateway.entered.wait(), timeout=5)
        tasks = app.state.stream_registry.tasks()
        assert len(tasks) == 1
        answer_task = next(iter(tasks))

        # Drive the shutdown drain: cancel + await the in-flight producer.
        await _drain_answer_tasks(app, grace_seconds=5)
        assert answer_task.cancelled()

    # Drain the backplane replay for this stream: it must end with exactly one
    # terminal, and that terminal is a RETRYABLE `error` (not a `done`).
    replay = list(backplane._replay.get(stream_id, ()))
    assert replay, "producer published nothing"
    assert replay[0]["type"] == "start"
    terminals = [e for e in replay if e["type"] in ("done", "error")]
    assert len(terminals) == 1, f"expected exactly one terminal, got {[e['type'] for e in replay]}"
    terminal = terminals[0]
    assert terminal["type"] == "error"
    problem = terminal["problem"]
    assert problem["status"] == 503  # retryable; clients treat `error` as retryable
    assert problem["code"] == "dependency_unavailable"


async def test_hung_answer_does_not_block_send_or_shutdown(
    app: FastAPI, seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    # REGRESSION (#156): a hung answer producer must NOT keep the 202 alive nor
    # block lifespan shutdown. Pre-fix the producer was a Starlette BackgroundTask
    # tied to the response and the lifespan could neither reach nor cancel it, so
    # uvicorn graceful shutdown wedged. Now the producer is a tracked asyncio.Task
    # that the lifespan cancels and drains within chat_shutdown_grace_seconds.
    blocking = _BlockingRuntime()
    monkeypatch.setattr(chat_module, "ChatRuntime", lambda **kwargs: blocking)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with lifespan(app):
            token = await _login(client, seeded.alice_email)
            sid = (
                await client.post(
                    "/api/v1/chat/sessions", headers=_auth(token), json={"title": "s"}
                )
            ).json()["id"]
            # The POST returns 202 immediately even though the producer hangs —
            # proof it is detached, not run inside the response cycle.
            sent = await asyncio.wait_for(
                client.post(
                    f"/api/v1/chat/sessions/{sid}/messages",
                    headers=_auth(token),
                    json={"content": "What is the 2024 standard deduction?"},
                ),
                timeout=5,
            )
            assert sent.status_code == 202, sent.text

            # The producer is tracked on app.state and is genuinely running.
            await asyncio.wait_for(blocking.started.wait(), timeout=5)
            tasks = app.state.stream_registry.tasks()
            assert len(tasks) == 1
            answer_task = next(iter(tasks))
            assert not answer_task.done()
        # Exiting the lifespan cancelled + drained the hung task within the grace
        # window rather than hanging; the set self-empties via the done callback.
        await asyncio.sleep(0)  # let the discard done-callback run
        assert answer_task.cancelled()
        assert app.state.stream_registry.tasks() == []


def test_send_tracks_and_self_empties_answer_task(app: FastAPI, seeded: _Seeded) -> None:
    # POSITIVE (#156): a normal scripted answer is tracked on app.state.stream_registry.tasks()
    # while in flight and the set self-empties (via add_done_callback) once it
    # completes. Uses the sync TestClient (its one loop runs startup/shutdown).
    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/login", json={"email": seeded.alice_email, "password": _PASSWORD}
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        sid = client.post("/api/v1/chat/sessions", headers=headers, json={"title": "s"}).json()[
            "id"
        ]
        sent = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            headers=headers,
            json={"content": "What is the 2024 standard deduction?"},
        )
        assert sent.status_code == 202, sent.text
        stream_id = sent.json()["stream_id"]

        # Draining the WS lets the scripted producer run to its terminal envelope;
        # once done the task discards itself from the tracking set (via the
        # add_done_callback, which the loop runs on a subsequent tick).
        with client.websocket_connect(f"/ws/chat/{stream_id}?access_token={token}") as ws:
            for _ in range(50):
                if ws.receive_json()["type"] in ("done", "error"):
                    break
        for _ in range(50):
            if not app.state.stream_registry.tasks():
                break
            time.sleep(0.02)
        assert app.state.stream_registry.tasks() == []


# --- Provider chat routing (PR 2a) -----------------------------------------


async def _seed_enabled_provider(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    base_url: str,
    raw_model_id: str,
    api_key: str,
) -> uuid.UUID:
    """Seed an ENABLED provider (a real vault secret for its key) + a discovered model.

    Stores the API key via the real CC-C secrets vault (the dev cipher over SQLite),
    attaches the ref to a READY llm_providers row with ``raw_model_id`` discovered.
    Returns the provider id, so the test can build the namespaced model id and assert
    the resolver decrypts the SAME key.
    """
    async with sessionmaker() as session:
        audit = AuditSink(AuditEventRepository(session, tenant_id))
        secrets = build_secrets_service(
            session,
            settings=get_settings(),
            tenant_id=tenant_id,
            owner_id=owner_id,
            roles=(Role.ADMIN,),
            audit=audit,
            request_id="seed",
            source_ip="127.0.0.1",
        )
        ref = await secrets.store_secret(
            name="llm-provider-key:seed", kind=SecretKind.OTHER, plaintext=api_key
        )
        repo = LlmProviderRepository(session, tenant_id)
        provider = await repo.create(
            owner_id=owner_id,
            name="Acme OpenAI",
            provider_type="openai_compatible",
            base_url=base_url,
            api_key_secret_ref=ref.id,
            secret_hint=ref.hint,
        )
        await repo.set_discovery(
            provider.id,
            status=LlmProviderStatus.READY,
            discovered_models=[{"id": raw_model_id, "label": "GPT-4o"}],
            last_error=None,
            last_discovery_at=None,
        )
        await session.commit()
        return provider.id


async def _drain_answer_task(app: FastAPI) -> None:
    """Await the in-flight answer producer(s) so the gateway has been called."""
    tasks = app.state.stream_registry.tasks()
    if tasks:
        await asyncio.gather(*list(tasks), return_exceptions=True)


async def test_send_with_provider_model_routes_through_provider(
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A ``provider:{id}:{raw}`` model id must reach the gateway with the RAW model id
    # + the provider's base_url as api_base + its DECRYPTED key as api_key (the real
    # resolver loads the provider + reads the CC-C vault). Never the namespaced id.
    base_url = "https://provider-a.example.com/v1"
    raw_model = "openai/gpt-4o"
    api_key = "sk-provider-secret-value-abcdef"
    pid = await _seed_enabled_provider(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice_id,
        base_url=base_url,
        raw_model_id=raw_model,
        api_key=api_key,
    )
    gateway = _CapturingGateway()
    monkeypatch.setattr(chat_module, "get_llm_gateway", lambda: gateway)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token = await _login(client, seeded.alice_email)
        model_id = make_provider_model_id(pid, raw_model)
        sid = (
            await client.post(
                "/api/v1/chat/sessions",
                headers=_auth(token),
                json={"title": "s", "model": model_id},
            )
        ).json()["id"]
        sent = await client.post(
            f"/api/v1/chat/sessions/{sid}/messages", headers=_auth(token), json={"content": "hi"}
        )
        assert sent.status_code == 202, sent.text
        await _drain_answer_task(app)

    assert gateway.calls, "the gateway was never called"
    first = gateway.calls[0]
    assert first["model"] == raw_model  # RAW id, not the namespaced public id
    assert first["api_key"] == api_key  # the decrypted provider key
    assert first["api_base"] == base_url


async def test_send_with_config_model_uses_default_credentials(
    app: FastAPI,
    seeded: _Seeded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A plain config model id routes unchanged: the gateway gets the config id and NO
    # api_key/api_base override (None ⇒ the gateway's default OpenRouter credentials).
    gateway = _CapturingGateway()
    monkeypatch.setattr(chat_module, "get_llm_gateway", lambda: gateway)
    config_model = next(m.id for m in get_settings().chat_model_registry if m.is_default)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token = await _login(client, seeded.alice_email)
        sid = (
            await client.post(
                "/api/v1/chat/sessions",
                headers=_auth(token),
                json={"title": "s", "model": config_model},
            )
        ).json()["id"]
        sent = await client.post(
            f"/api/v1/chat/sessions/{sid}/messages", headers=_auth(token), json={"content": "hi"}
        )
        assert sent.status_code == 202, sent.text
        await _drain_answer_task(app)

    assert gateway.calls, "the gateway was never called"
    first = gateway.calls[0]
    assert first["model"] == config_model
    assert first["api_key"] is None
    assert first["api_base"] is None


async def test_send_with_disabled_provider_model_is_422(
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    # A session cannot even be created with a DISABLED provider's model id → 422
    # at the send/create path (INV-8), before any answer runs.
    pid = await _seed_enabled_provider(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice_id,
        base_url="https://provider-a.example.com/v1",
        raw_model_id="openai/gpt-4o",
        api_key="sk-x",
    )
    async with sessionmaker() as session:
        await LlmProviderRepository(session, seeded.tenant_a).update(pid, enabled=False)
        await session.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token = await _login(client, seeded.alice_email)
        resp = await client.post(
            "/api/v1/chat/sessions",
            headers=_auth(token),
            json={"model": make_provider_model_id(pid, "openai/gpt-4o")},
        )
        assert resp.status_code == 422


async def test_send_with_cross_tenant_provider_model_is_422(
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    # Carol's (tenant B) provider id used by alice (tenant A) → unknown model → 422
    # (INV-1: alice's tenant-scoped repository never sees it).
    pid = await _seed_enabled_provider(
        sessionmaker,
        tenant_id=seeded.tenant_b,
        owner_id=seeded.carol_id,
        base_url="https://provider-b.example.com/v1",
        raw_model_id="openai/gpt-4o",
        api_key="sk-y",
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token = await _login(client, seeded.alice_email)
        resp = await client.post(
            "/api/v1/chat/sessions",
            headers=_auth(token),
            json={"model": make_provider_model_id(pid, "openai/gpt-4o")},
        )
        assert resp.status_code == 422


# Minimal valid base env so Settings constructs; the test overrides one field.
_SETTINGS_BASE = {
    "DATABASE_URL": "postgresql+asyncpg://t:t@localhost/t",
    "REDIS_URL": "redis://localhost",
    "CELERY_BROKER_URL": "redis://localhost",
    "CELERY_RESULT_BACKEND": "redis://localhost",
    "S3_ENDPOINT_URL": "http://localhost:9000",
    "S3_ACCESS_KEY": "t",
    "S3_SECRET_KEY": "tt",
    "S3_BUCKET": "b",
}


@pytest.mark.parametrize("bad", [0, -1, -0.5])
def test_chat_shutdown_grace_must_be_positive(bad: float) -> None:
    # NEGATIVE (#156): a non-positive grace would disable the shutdown bound, so
    # Settings refuses to construct (mirrors the chat_max_tool_turns band guard).
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **_SETTINGS_BASE, CHAT_SHUTDOWN_GRACE_SECONDS=bad)


def test_chat_shutdown_grace_default_is_positive() -> None:
    s = Settings(_env_file=None, **_SETTINGS_BASE)
    assert s.chat_shutdown_grace_seconds > 0


def test_interactive_timeout_rejects_a_value_that_blows_the_30s_bound() -> None:
    """BE-7 (#489 AC-4): LLM_INTERACTIVE_TIMEOUT_SECONDS must reserve a margin for
    terminal publication under the 30s worst-case-to-terminal ceiling. A 30s
    override (previously accepted at ``le=30``) would overshoot once the terminal
    publish is added, so Settings now refuses to construct it."""
    from app.core.config import (
        _INTERACTIVE_TERMINAL_PUBLISH_MARGIN_SECONDS,
        _INTERACTIVE_WORST_CASE_CEILING_SECONDS,
        _MAX_INTERACTIVE_TIMEOUT_SECONDS,
    )

    # The accepted maximum plus the terminal-publish margin stays within 30s — so
    # a deadline set at the boundary still lands the typed terminal under budget.
    assert (
        _MAX_INTERACTIVE_TIMEOUT_SECONDS + _INTERACTIVE_TERMINAL_PUBLISH_MARGIN_SECONDS
        <= _INTERACTIVE_WORST_CASE_CEILING_SECONDS
    )
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            **_SETTINGS_BASE,
            LLM_INTERACTIVE_TIMEOUT_SECONDS=_INTERACTIVE_WORST_CASE_CEILING_SECONDS,
        )


def test_interactive_timeout_accepts_the_reserved_maximum() -> None:
    """BE-7: the largest SAFE override — the 30s ceiling minus the terminal-publish
    margin — still constructs, so the enforcement caps at the boundary, not below."""
    from app.core.config import _MAX_INTERACTIVE_TIMEOUT_SECONDS

    s = Settings(
        _env_file=None,
        **_SETTINGS_BASE,
        LLM_INTERACTIVE_TIMEOUT_SECONDS=_MAX_INTERACTIVE_TIMEOUT_SECONDS,
    )
    assert s.llm_interactive_timeout_seconds == _MAX_INTERACTIVE_TIMEOUT_SECONDS


# --- Spec 0007 (#432): session usage endpoint --------------------------------


async def test_session_usage_empty_then_404_foreign(client: AsyncClient, seeded: _Seeded) -> None:
    """AC-1/AC-N1: a fresh session reports zero totals and no `last`; a foreign
    (other-tenant) session id is a 404 (INV-1/INV-2 non-disclosure)."""
    token = await _login(client, seeded.alice_email)
    resp = await client.post("/api/v1/chat/sessions", headers=_auth(token), json={"title": "usage"})
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["id"]

    usage = await client.get(f"/api/v1/chat/sessions/{session_id}/usage", headers=_auth(token))
    assert usage.status_code == 200, usage.text
    body = usage.json()
    assert body["totals"] == {
        "answers": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cached_prompt_tokens": 0,
        "cache_write_tokens": 0,
    }
    assert body["tool_counts"] == []
    assert "last" not in body  # response_model_exclude_none drops the null
    assert body["input_budget_tokens"] > 0
    assert isinstance(body["window_known"], bool)
    assert body["model"]

    # Another tenant's caller sees 404, never 403 (existence non-disclosure).
    carol = await _login(client, seeded.carol_email)
    foreign = await client.get(f"/api/v1/chat/sessions/{session_id}/usage", headers=_auth(carol))
    assert foreign.status_code == 404


async def test_send_accepts_pinned_document_ids(client: AsyncClient, seeded: _Seeded) -> None:
    """Spec 0007 AC-4: document_ids is additive on send (202) and over-limit → 422."""
    token = await _login(client, seeded.alice_email)
    resp = await client.post("/api/v1/chat/sessions", headers=_auth(token), json={"title": "pins"})
    session_id = resp.json()["id"]

    ok = await client.post(
        f"/api/v1/chat/sessions/{session_id}/messages",
        headers=_auth(token),
        json={"content": "scoped?", "document_ids": [str(seeded.alice_doc)]},
    )
    assert ok.status_code == 202, ok.text

    too_many = await client.post(
        f"/api/v1/chat/sessions/{session_id}/messages",
        headers=_auth(token),
        json={"content": "x", "document_ids": [str(uuid.uuid4()) for _ in range(21)]},
    )
    assert too_many.status_code == 422


async def test_session_tool_totals_span_message_pages(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: _Seeded, client: AsyncClient
) -> None:
    owner = _auth(await _login(client, seeded.alice_email))
    created = await client.post("/api/v1/chat/sessions", headers=owner, json={})
    assert created.status_code == 201
    session_id = uuid.UUID(created.json()["id"])
    async with sessionmaker() as db:
        messages = MessageRepository(db, seeded.tenant_a)
        invocations = ToolInvocationRepository(db, seeded.tenant_a)
        for succeeded in (True, False):
            message = await messages.add(
                session_id=session_id, role=MessageRole.ASSISTANT, content="Fixture answer"
            )
            await invocations.record(
                session_id=session_id,
                message_id=message.id,
                tool_name="run_python",
                args_hash="identical args",
                ok=succeeded,
                duration_ms=5,
            )
        await db.commit()
    page = await client.get(f"/api/v1/chat/sessions/{session_id}/messages?limit=1", headers=owner)
    assert page.status_code == 200
    assert len(page.json()["items"]) == 1 and page.json()["next_cursor"]
    usage = await client.get(f"/api/v1/chat/sessions/{session_id}/usage", headers=owner)
    assert usage.status_code == 200
    assert usage.json()["tool_counts"] == [
        {"tool_name": "run_python", "invocations": 2, "failures": 1}
    ]
    for email in (seeded.bob_email, seeded.carol_email):
        response = await client.get(
            f"/api/v1/chat/sessions/{session_id}/usage",
            headers=_auth(await _login(client, email)),
        )
        assert response.status_code == 404


async def test_session_usage_budget_resolves_provider_model_window(
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    client: AsyncClient,
) -> None:
    """#434 review finding 3: a ``provider:{id}:{raw}`` session model resolves to
    its RAW id before the window lookup, so a known-window provider model never
    reports the conservative fallback budget."""
    raw_model = "gpt-4o"  # present in LiteLLM's local model map (known window)
    pid = await _seed_enabled_provider(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice_id,
        base_url="https://provider-a.example.com/v1",
        raw_model_id=raw_model,
        api_key="sk-provider-secret-value-abcdef",
    )
    provider_model = make_provider_model_id(pid, raw_model)
    token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/chat/sessions",
        headers=_auth(token),
        json={"title": "provider budget", "model": provider_model},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    usage = await client.get(f"/api/v1/chat/sessions/{session_id}/usage", headers=_auth(token))
    assert usage.status_code == 200, usage.text
    body = usage.json()
    # The PUBLIC id still rides the response; the budget came from the RAW id.
    assert body["model"] == provider_model
    assert body["window_known"] is True
    settings = get_settings()
    fallback_budget = (
        settings.context_fallback_max_input_tokens - settings.context_output_headroom_tokens - 1024
    )
    assert body["input_budget_tokens"] != fallback_budget


async def test_session_usage_budget_follows_last_answer_model(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    client: AsyncClient,
) -> None:
    """#434 NEW-2: with answers present, the budget/model follow the model that
    actually produced the LAST answer (per-turn override), not the session
    default."""
    from app.db.repositories import LlmUsageRepository

    token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/chat/sessions", headers=_auth(token), json={"title": "override"}
    )
    session_id = created.json()["id"]
    default_model = created.json()["model"]

    # A per-turn override recorded its own model on the usage row. Since #413
    # the "last answer" read considers only MESSAGE-BEARING rows (a failed
    # route scope must never describe the most recent answer), so the seeded
    # row is attached to a real assistant message like production writes are.
    async with sessionmaker() as db:
        from app.db.repositories import MessageRepository
        from app.domain.entities import MessageRole

        msg = await MessageRepository(db, seeded.tenant_a).add(
            session_id=uuid.UUID(session_id), role=MessageRole.ASSISTANT, content="a"
        )
        await LlmUsageRepository(db, seeded.tenant_a).record(
            model="gpt-4o",
            prompt_tokens=100,
            completion_tokens=10,
            total_tokens=110,
            context_prompt_tokens=80,
            session_id=uuid.UUID(session_id),
            answer_id=msg.id,
            message_id=msg.id,
        )
        await db.commit()

    usage = await client.get(f"/api/v1/chat/sessions/{session_id}/usage", headers=_auth(token))
    assert usage.status_code == 200, usage.text
    body = usage.json()
    assert body["model"] == "gpt-4o"
    assert body["model"] != default_model
    assert body["window_known"] is True  # gpt-4o is in the local model map
    assert body["last"]["context_prompt_tokens"] == 80


# --- Audited routes must COMMIT their audit row (#536 / #510) ---------------
#
# `AuditSink.emit` flushes but does not commit — the caller owns the transaction
# (see its docstring). A route that audits and then returns without committing
# loses the row when the request-scoped session closes, and the INV-6 half of the
# feature silently does not exist in production.
#
# These two tests are deliberately ROUTE-level and read through a SEPARATE
# session opened after the response. That is the only way to observe this class:
# a unit test that commits by hand, or reads back through the same session, sees
# the flushed row either way and stays green while the real path drops it.


async def test_transcript_withholding_audit_survives_the_request(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    """#536: the withholding record must outlive the request that made it."""
    token = await _login(client, seeded.alice_email)
    created = await client.post("/api/v1/chat/sessions", json={}, headers=_auth(token))
    assert created.status_code == 201, created.text
    chat_id = created.json()["id"]

    # A document nobody may retrieve: `acl_enforced=True` with no mirrored
    # principals admits no one, the owner included (ADR-0019 §2). Citing it makes
    # the transcript read withhold, which is what audits.
    async with sessionmaker() as setup:
        coll = await CollectionRepository(setup, seeded.tenant_a).create(
            owner_id=seeded.alice_id, name="managed"
        )
        doc = await DocumentRepository(setup, seeded.tenant_a).create(
            owner_id=seeded.alice_id,
            collection_id=coll.id,
            filename="managed.pdf",
            mime_type="application/pdf",
            size_bytes=10,
            storage_key=f"{seeded.tenant_a}/managed.pdf",
            acl_enforced=True,
        )
        chunks = await ChunkRepository(setup, seeded.tenant_a).replace_for_document(
            doc.id,
            [ChunkInput(text="TOP SECRET rate table.", char_start=0, char_end=22)],
        )
        message = await MessageRepository(setup, seeded.tenant_a).add(
            session_id=uuid.UUID(chat_id), role=MessageRole.ASSISTANT, content="answer"
        )
        await CitationRepository(setup, seeded.tenant_a).add(
            message_id=message.id, chunk_id=chunks[0].id, char_start=0, char_end=22
        )
        await setup.commit()

    resp = await client.get(f"/api/v1/chat/sessions/{chat_id}/messages", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    citations = [c for item in resp.json()["items"] for c in item["citations"]]
    assert citations, "the seeded citation did not come back at all"
    assert citations[0]["redacted"] is True
    assert citations[0]["snippet"] == ""
    assert "TOP SECRET" not in resp.text

    # The point of the test: a FRESH session, after the request-scoped one closed.
    # Without the route's commit the flushed row rolled back and this is empty.
    async with sessionmaker() as after:
        events = await AuditEventRepository(after, seeded.tenant_a).list_recent(limit=50)
    withheld = [e for e in events if e.metadata.get("surface") == "transcript"]
    assert withheld, "the withholding audit row did not survive the request"
    assert withheld[0].metadata["redacted_citations"] == 1
    # Counts only — the trail must never carry the text it just withheld.
    assert "TOP SECRET" not in str(withheld[0].metadata)


async def test_sandbox_lifecycle_refusal_audit_survives_the_request(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    """#510: the refusal IS the record, so it has to commit before the 409.

    `SandboxDisabledError` is a `ConflictError`, which the route's
    `except DependencyError` never caught — so the trailing commit was skipped
    and the `permission.denied` row unwound with the request. Sandbox execution
    is off by default in the suite's env, so this is the ordinary path.
    """
    token = await _login(client, seeded.alice_email)
    created = await client.post("/api/v1/chat/sessions", json={}, headers=_auth(token))
    assert created.status_code == 201, created.text
    chat_id = created.json()["id"]

    resp = await client.post(f"/api/v1/chat/sessions/{chat_id}/sandbox/reset", headers=_auth(token))
    assert resp.status_code == 409, resp.text

    async with sessionmaker() as after:
        events = await AuditEventRepository(after, seeded.tenant_a).list_recent(limit=50)
    denials = [e for e in events if e.action == "permission.denied"]
    assert denials, "the refusal audit row did not survive the request"
    denial = denials[0]
    assert denial.outcome.value == "denied"
    assert denial.resource_type == "sandbox_session"
    assert denial.resource_id == chat_id
    assert denial.metadata["lifecycle"] == "reset"
    # The real correlation context, not the background-task sentinels: an
    # operator has to be able to tie the refusal to the request that caused it.
    assert denial.request_id != "sandbox-request"


# --- #574: stream cancellation endpoint --------------------------------------


async def test_cancel_stream_owner_checked_idempotent(
    client: AsyncClient, seeded: _Seeded, backplane: InMemoryBackplane
) -> None:
    """Owner may cancel; foreign/unknown ids are the same 404; repeats are safe."""
    alice = await _login(client, seeded.alice_email)
    bob = await _login(client, seeded.bob_email)
    stream_id = uuid.uuid4().hex
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=seeded.alice_id, tenant_id=seeded.tenant_a)
    )

    # A same-tenant non-owner and a cross-tenant user both get 404, and the
    # cancel signal is NOT recorded for them (no side effect on denial).
    resp = await client.post(f"/api/v1/chat/streams/{stream_id}/cancel", headers=_auth(bob))
    assert resp.status_code == 404
    carol = await _login(client, seeded.carol_email)
    resp = await client.post(f"/api/v1/chat/streams/{stream_id}/cancel", headers=_auth(carol))
    assert resp.status_code == 404
    assert await backplane.is_cancelled(stream_id) is False

    # Unknown id: identical 404 (existence non-disclosure).
    resp = await client.post(
        f"/api/v1/chat/streams/{uuid.uuid4().hex}/cancel", headers=_auth(alice)
    )
    assert resp.status_code == 404

    # No token -> 401 (INV-4).
    resp = await client.post(f"/api/v1/chat/streams/{stream_id}/cancel")
    assert resp.status_code == 401

    signal_seen = asyncio.Event()
    cleanup_allowed = asyncio.Event()

    async def remote_producer() -> None:
        await backplane.wait_cancel(stream_id)
        signal_seen.set()
        await cleanup_allowed.wait()
        await backplane.publish(
            stream_id,
            {
                "type": "cancelled",
                "streamId": stream_id,
                "seq": 1,
                "data": {
                    "messageId": str(uuid.uuid4()),
                    "finishReason": "cancelled",
                    "citationCount": 0,
                },
            },
        )

    producer = asyncio.create_task(remote_producer())
    # The owner waits for acknowledgement from a producer on another replica.
    cancelling = asyncio.create_task(
        client.post(f"/api/v1/chat/streams/{stream_id}/cancel", headers=_auth(alice))
    )
    await asyncio.wait_for(signal_seen.wait(), timeout=30)
    assert not cancelling.done()
    cleanup_allowed.set()
    resp = await cancelling
    await producer
    assert resp.status_code == 200, resp.text
    assert resp.json()["stream_id"] == stream_id
    assert resp.json()["status"] == "cancelled"
    assert resp.json()["terminal"]["type"] == "cancelled"
    assert await backplane.is_cancelled(stream_id) is True
    resp = await client.post(f"/api/v1/chat/streams/{stream_id}/cancel", headers=_auth(alice))
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"


async def test_late_stop_of_completed_stream_is_noop(
    client: AsyncClient, seeded: _Seeded, backplane: InMemoryBackplane
) -> None:
    token = await _login(client, seeded.alice_email)
    stream_id = uuid.uuid4().hex
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=seeded.alice_id, tenant_id=seeded.tenant_a)
    )
    await backplane.publish(
        stream_id, {"type": "done", "streamId": stream_id, "seq": 1, "data": {}}
    )
    response = await client.post(f"/api/v1/chat/streams/{stream_id}/cancel", headers=_auth(token))
    assert response.status_code == 200
    assert response.json()["status"] == "already_completed"
    assert not await backplane.is_cancelled(stream_id)


def test_websocket_stop_withholds_the_candidate_and_keeps_one_cancelled_turn(
    app: FastAPI,
    seeded: _Seeded,
    backplane: InMemoryBackplane,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class PartialGateway(_BlockingGateway):
        async def stream_tools(
            self, messages: object, **kwargs: object
        ) -> AsyncIterator[StreamEvent]:
            yield StreamEvent(text="Unverified partial [S999].")
            self.entered.set()
            await asyncio.Event().wait()
            yield StreamEvent(text="Late output")  # pragma: no cover

    gateway = PartialGateway()
    enqueued: list[object] = []
    monkeypatch.setattr(chat_module, "get_llm_gateway", lambda: gateway)
    monkeypatch.setattr(chat_module, "enqueue_summarize", lambda *args: enqueued.append(args))
    monkeypatch.setattr(app.state.settings, "chat_summary_enabled", True)
    monkeypatch.setattr(app.state.settings, "chat_text_coalesce_chars", 1)
    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/login", json={"email": seeded.alice_email, "password": _PASSWORD}
        ).json()["access_token"]
        headers = _auth(token)
        sid = client.post("/api/v1/chat/sessions", headers=headers, json={"title": "s"}).json()[
            "id"
        ]
        sent = client.post(
            f"/api/v1/chat/sessions/{sid}/messages", headers=headers, json={"content": "q"}
        )
        assert sent.status_code == 202
        stream_id = sent.json()["stream_id"]
        assert client.portal is not None
        client.portal.call(asyncio.wait_for, gateway.entered.wait(), 30)
        with client.websocket_connect(f"/ws/chat/{stream_id}?access_token={token}") as ws:
            response = client.post(f"/api/v1/chat/streams/{stream_id}/cancel", headers=headers)
            assert response.status_code == 200
            assert response.json()["status"] == "cancelled"
            received: list[dict[str, object]] = []
            while True:
                envelope = ws.receive_json()
                received.append(envelope)
                if envelope["type"] in ("done", "error", "cancelled"):
                    break
            assert [
                env["type"] for env in received if env["type"] in ("done", "error", "cancelled")
            ] == ["cancelled"]
            assert not [env for env in received if env["type"] == "delta"]
            assert "Unverified partial" not in str(received)
        again = client.post(f"/api/v1/chat/streams/{stream_id}/cancel", headers=headers)
        assert again.json() == response.json()
        client.portal.call(_drain_answer_task, app)
        assert enqueued == []
        history = client.get(f"/api/v1/chat/sessions/{sid}/messages", headers=headers).json()[
            "items"
        ]
        partials = [message for message in history if message["role"] == "assistant"]
        assert len(partials) == 1
        assert partials[0]["content"] == ""
        assert partials[0]["finish_reason"] == "cancelled"
        assert partials[0]["citations"] == []
        assert [
            env["type"]
            for env in backplane._replay[stream_id]
            if env["type"] in ("done", "error", "cancelled")
        ] == ["cancelled"]


async def _fork_fixture(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    sources: list[uuid.UUID] | None,
) -> tuple[dict[str, str], str, str, str]:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from app.db.models import Message as MessageRow

    auth = _auth(await _login(client, seeded.alice_email))
    created = await client.post(
        "/api/v1/chat/sessions", headers=auth, json={"title": "Never import a later title"}
    )
    sid = uuid.UUID(created.json()["id"])
    async with sessionmaker() as db:
        repo = MessageRepository(db, seeded.tenant_a)
        question = await repo.add(session_id=sid, role=MessageRole.USER, content="First question")
        answer = await repo.add_with_id(
            session_id=sid,
            message_id=uuid.uuid4(),
            role=MessageRole.ASSISTANT,
            content="Permitted answer",
            model=created.json()["model"],
            source_document_ids=sources,
        )
        later = await repo.add(
            session_id=sid, role=MessageRole.USER, content="Never copy this later turn"
        )
        # Deterministic chronology even on SQLite's second-resolution clock.
        for i, item in enumerate([question, answer, later]):
            await db.execute(
                update(MessageRow)
                .where(MessageRow.id == item.id)
                .values(created_at=datetime(2025, 1, 1, tzinfo=UTC) + timedelta(seconds=i))
            )
        await db.commit()
    return auth, f"/api/v1/chat/sessions/{sid}", str(answer.id), str(question.id)


async def test_fork_copies_the_exact_completed_prefix_and_audits_once(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    auth, parent, mid, _ = await _fork_fixture(client, seeded, sessionmaker, [])
    result = await client.post(f"{parent}/messages/{mid}/fork", headers=auth)
    assert result.status_code == 201, result.text
    body = result.json()
    assert result.headers.get("cache-control") == "private, no-store"
    assert body["fork_origin"] == {"session_id": parent.split("/")[-1], "message_id": mid}
    assert body["message_count"] == 2 and "later" not in body["title"]
    child = "/api/v1/chat/sessions/" + body["id"]
    assert child != parent
    receipt = await client.get(child, headers=auth)
    assert receipt.headers.get("cache-control") == "private, no-store"
    assert receipt.json()["fork_origin"] == body["fork_origin"]
    rows = (await client.get(child + "/messages", headers=auth)).json()["items"]
    assert [row["content"] for row in rows] == ["First question", "Permitted answer"]
    assert rows[1]["id"] != mid
    assert (await client.delete(parent, headers=auth)).status_code == 204
    assert (await client.get(child, headers=auth)).json().get("fork_origin") is None
    assert (await client.get(child + "/messages", headers=auth)).json()["items"] == rows
    async with sessionmaker() as db:
        events = await AuditEventRepository(db, seeded.tenant_a).list_recent(limit=50)
        logs = [e for e in events if e.action == "chat.session.forked"]
        assert len(logs) == 1 and logs[0].resource_id == body["id"]
        assert logs[0].metadata == {"message_count": 2, "citation_count": 0}


async def test_fork_enforces_exact_owner_session_and_terminal_boundary(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    auth, parent, mid, qid = await _fork_fixture(client, seeded, sessionmaker, [])
    path = f"{parent}/messages/{mid}/fork"
    assert (await client.post(path)).status_code == 401
    for email in (seeded.bob_email, seeded.carol_email):
        assert (
            await client.post(path, headers=_auth(await _login(client, email)))
        ).status_code == 404
    assert (
        await client.post(path.replace(mid, str(uuid.uuid4())), headers=auth)
    ).status_code == 404
    assert (await client.post(path.replace(mid, "wrong"), headers=auth)).status_code == 422
    assert (await client.post(path.replace(mid, qid), headers=auth)).status_code == 409
    assert len((await client.get("/api/v1/chat/sessions", headers=auth)).json()["items"]) == 1


@pytest.mark.parametrize("unknown", [True, False])
async def test_fork_refuses_unknown_or_revoked_sources(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    unknown: bool,
) -> None:
    auth, parent, mid, _ = await _fork_fixture(
        client, seeded, sessionmaker, None if unknown else [uuid.uuid4()]
    )
    result = await client.post(f"{parent}/messages/{mid}/fork", headers=auth)
    assert result.status_code == 409 and "Permitted answer" not in result.text
    assert len((await client.get("/api/v1/chat/sessions", headers=auth)).json()["items"]) == 1


async def test_fork_source_deletion_blocks_transcript_and_reuse_but_not_cleanup(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    auth, parent, mid, _ = await _fork_fixture(client, seeded, sessionmaker, [seeded.alice_doc])
    result = await client.post(f"{parent}/messages/{mid}/fork", headers=auth)
    assert result.status_code == 201, result.text
    child = "/api/v1/chat/sessions/" + result.json()["id"]
    assert (await client.get(child + "/messages", headers=auth)).status_code == 200
    async with sessionmaker() as db:
        assert await DocumentRepository(db, seeded.tenant_a).delete(seeded.alice_doc)
        await db.commit()
    for route in [child, child + "/messages", child + "/usage"]:
        response = await client.get(route, headers=auth)
        assert response.status_code == 404 and "Permitted answer" not in response.text
        assert response.headers.get("cache-control") == "private, no-store"
    assert (
        await client.post(child + "/messages", headers=auth, json={"content": "Continue"})
    ).status_code == 404
    assert (await client.delete(child, headers=auth)).status_code == 204


async def test_fork_audit_failure_leaves_no_child(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from app.core.errors import DependencyError
    from app.services.audit import AuditSink

    auth, parent, mid, _ = await _fork_fixture(client, seeded, sessionmaker, [])
    with monkeypatch.context() as patch:
        patch.setattr(
            AuditSink, "emit", AsyncMock(side_effect=DependencyError("Audit unavailable."))
        )
        result = await client.post(f"{parent}/messages/{mid}/fork", headers=auth)
    assert result.status_code == 503
    rows = (await client.get("/api/v1/chat/sessions", headers=auth)).json()["items"]
    assert [row["id"] for row in rows] == [parent.split("/")[-1]]


async def test_fork_rechecks_current_group_access(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    from app.db.repositories import GrantRepository, GroupRepository
    from app.domain.entities import GrantPrincipalType, GrantResourceType, GrantRole

    async with sessionmaker() as db:
        groups = GroupRepository(db, seeded.tenant_a)
        group = await groups.create(name="Reviewers", created_by=seeded.bob_id)
        await groups.add_member(group_id=group.id, user_id=seeded.alice_id, added_by=seeded.bob_id)
        shared = await CollectionRepository(db, seeded.tenant_a).create(
            owner_id=seeded.bob_id, name="Review"
        )
        doc = await DocumentRepository(db, seeded.tenant_a).create(
            owner_id=seeded.bob_id,
            collection_id=shared.id,
            filename="shared.pdf",
            mime_type="application/pdf",
            size_bytes=10,
            storage_key=f"{seeded.tenant_a}/shared.pdf",
            acl_enforced=False,
            status=DocumentStatus.READY,
        )
        await GrantRepository(db, seeded.tenant_a).create(
            resource_type=GrantResourceType.DOCUMENT,
            resource_id=doc.id,
            principal_type=GrantPrincipalType.GROUP,
            principal_id=group.id,
            role=GrantRole.VIEWER,
            granted_by=seeded.bob_id,
        )
        await db.commit()
    auth, parent, mid, _ = await _fork_fixture(client, seeded, sessionmaker, [doc.id])
    path = f"{parent}/messages/{mid}/fork"
    result = await client.post(path, headers=auth)
    assert result.status_code == 201, result.text
    child = "/api/v1/chat/sessions/" + result.json()["id"]
    assert (await client.get(child + "/messages", headers=auth)).status_code == 200
    async with sessionmaker() as db:
        await GroupRepository(db, seeded.tenant_a).remove_member(
            group_id=group.id, user_id=seeded.alice_id
        )
        await db.commit()
    assert (await client.get(child + "/messages", headers=auth)).status_code == 404
    assert (await client.post(path, headers=auth)).status_code == 409

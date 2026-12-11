"""Chat service tests — sessions CRUD + send + history (CC-6 #24 / CC-11 #26).

Offline (in-memory SQLite). Exercises the orchestration directly: model
allow-list validation (unknown → 422, INV-8), ownership/tenancy (other-owner /
cross-tenant → ``None`` → 404, INV-1/INV-2), the 202 send (user message
persisted, stream_id minted), and message-history pagination with hydrated
citations.
"""

from __future__ import annotations

import inspect
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import Settings, get_settings
from app.core.errors import NotFoundError, ValidationError
from app.db import models as db_models
from app.db.repositories import (
    AssistantRepository,
    AuditEventRepository,
    ChatSessionRepository,
    ChunkRepository,
    CitationRepository,
    CollectionRepository,
    DocumentRepository,
    GrantRepository,
    LlmProviderRepository,
    MessageRepository,
    SessionSummaryRepository,
    TenantRepository,
    ToolInvocationRepository,
    UserPreferenceRepository,
    UserRepository,
)
from app.domain.entities import (
    AutonomyLevel,
    GrantPrincipalType,
    GrantResourceType,
    GrantRole,
    KnowledgeScope,
    LlmProviderStatus,
    Message,
    MessageRole,
    Role,
)
from app.domain.summary import RollingSummary, serialize_summary
from app.realtime.backplane import InMemoryBackplane
from app.services.audit import AuditSink
from app.services.chat_service import ChatService
from app.services.provider_models import make_provider_model_id
from tests._audit_helpers import (
    RecordingDurableAuditTransactions,
    denial_context_from_session,
)
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip


class _World:
    def __init__(
        self,
        *,
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        alice: uuid.UUID,
        bob: uuid.UUID,
        carol: uuid.UUID,
    ) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice = alice
        self.bob = bob
        self.carol = carol


@pytest_asyncio.fixture
async def world_and_factory(
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> AsyncIterator[tuple[_World, async_sessionmaker[AsyncSession]]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(
            bind=engine,
            expire_on_commit=False,
            info={"durable_audit_ledger": durable_audit_ledger},
        )
        async with factory() as seed:
            ta = await TenantRepository(seed).create(name="Acme")
            tb = await TenantRepository(seed).create(name="Globex")
            alice = await UserRepository(seed, ta.id).create(
                email="alice@acme.test", password_hash="x", roles=[Role.MEMBER]
            )
            bob = await UserRepository(seed, ta.id).create(
                email="bob@acme.test", password_hash="x", roles=[Role.MEMBER]
            )
            carol = await UserRepository(seed, tb.id).create(
                email="carol@globex.test", password_hash="x", roles=[Role.MEMBER]
            )
            await seed.commit()
            yield (
                _World(
                    tenant_a=ta.id,
                    tenant_b=tb.id,
                    alice=alice.id,
                    bob=bob.id,
                    carol=carol.id,
                ),
                factory,
            )
    finally:
        await engine.dispose()


def _settings() -> Settings:
    return get_settings()


def _service(session: AsyncSession, *, tenant_id: uuid.UUID, owner_id: uuid.UUID) -> ChatService:
    return ChatService(
        session,
        tenant_id=tenant_id,
        owner_id=owner_id,
        settings=_settings(),
        denials=denial_context_from_session(
            session, tenant_id, owner_id, request_id="test-chat", source_ip="203.0.113.9"
        ),
    )


# --- create / model validation ---------------------------------------------


async def test_create_session_defaults_model(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        view = await svc.create_session(title="hello", model=None)
        await session.commit()
    # The default model is the registry's is_default entry.
    default = next(m.id for m in _settings().chat_model_registry if m.is_default)
    assert view.session.model == default
    assert view.message_count == 0


async def test_create_session_private_and_unknown_assistants_each_audit_once(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """R1-002: same-tenant private and unknown assistant ids share a safe 404."""
    world, factory = world_and_factory
    unknown_id = uuid.uuid4()
    async with factory() as session:
        private = await AssistantRepository(session, world.tenant_a).create(
            owner_id=world.bob,
            name="Bob's private assistant",
            knowledge_scope=KnowledgeScope.empty(),
            tool_allowlist=(),
            autonomy_level=AutonomyLevel.SUGGEST,
        )
        await session.commit()
        service = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        with pytest.raises(NotFoundError):
            await service.create_session(title=None, model=None, assistant_id=private.id)
        with pytest.raises(NotFoundError):
            await service.create_session(title=None, model=None, assistant_id=unknown_id)

        denied = session.info["durable_audit_ledger"].events
        assert len(denied) == 2
        assert {event.resource_id for event in denied} == {str(private.id), str(unknown_id)}
        assert all(event.actor_id == world.alice for event in denied)
        assert all(
            event.metadata == {"attempted_action": "chat.session.create", "reason": "not_visible"}
            for event in denied
        )


async def test_create_session_denial_propagates_audit_failure(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        ledger = session.info["durable_audit_ledger"]
        ledger.fail_with = RuntimeError("audit unavailable")
        service = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        with pytest.raises(RuntimeError, match="audit unavailable"):
            await service.create_session(title=None, model=None, assistant_id=uuid.uuid4())


async def test_create_session_unknown_model_is_422(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        with pytest.raises(ValidationError):
            await svc.create_session(title="x", model="totally/unknown-model")


# --- per-tenant provider model allow-list (PR 2a) ---------------------------


async def _seed_provider(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    models: list[dict[str, object]],
    enabled: bool = True,
) -> uuid.UUID:
    """Seed one READY llm_providers row with a discovered-model snapshot."""
    repo = LlmProviderRepository(session, tenant_id)
    provider = await repo.create(
        owner_id=owner_id,
        name="Prov",
        provider_type="openai_compatible",
        base_url="https://prov.example.com/v1",
        api_key_secret_ref=None,
        secret_hint=None,
    )
    await repo.set_discovery(
        provider.id,
        status=LlmProviderStatus.READY,
        discovered_models=models,
        last_error=None,
        last_discovery_at=None,
    )
    if not enabled:
        await repo.update(provider.id, enabled=False)
    return provider.id


async def test_create_session_accepts_valid_provider_model(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        pid = await _seed_provider(
            session,
            tenant_id=world.tenant_a,
            owner_id=world.alice,
            models=[{"id": "openai/gpt-4o", "label": "GPT-4o"}],
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        model_id = make_provider_model_id(pid, "openai/gpt-4o")
        view = await svc.create_session(title="x", model=model_id)
        await session.commit()
    # The namespaced id is a valid model: the session persists it verbatim.
    assert view.session.model == model_id


async def test_create_session_disabled_provider_model_is_422(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        pid = await _seed_provider(
            session,
            tenant_id=world.tenant_a,
            owner_id=world.alice,
            models=[{"id": "openai/gpt-4o", "label": "GPT-4o"}],
            enabled=False,
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        with pytest.raises(ValidationError):
            await svc.create_session(title="x", model=make_provider_model_id(pid, "openai/gpt-4o"))


async def test_create_session_unknown_raw_model_is_422(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        pid = await _seed_provider(
            session,
            tenant_id=world.tenant_a,
            owner_id=world.alice,
            models=[{"id": "openai/gpt-4o", "label": "GPT-4o"}],
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        # The provider is enabled but does not list this raw model → 422.
        unknown = make_provider_model_id(pid, "openai/not-real")
        with pytest.raises(ValidationError):
            await svc.create_session(title="x", model=unknown)


async def test_create_session_cross_tenant_provider_model_is_422(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        # A provider registered in tenant B, referenced by a tenant-A caller.
        pid = await _seed_provider(
            session,
            tenant_id=world.tenant_b,
            owner_id=world.carol,
            models=[{"id": "openai/gpt-4o", "label": "GPT-4o"}],
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        with pytest.raises(ValidationError):
            await svc.create_session(title="x", model=make_provider_model_id(pid, "openai/gpt-4o"))


async def test_create_session_malformed_provider_id_is_422(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        # A ``provider:`` prefix with a non-UUID id is unknown, not a crash.
        with pytest.raises(ValidationError):
            await svc.create_session(title="x", model="provider:not-a-uuid:openai/gpt-4o")


# --- ownership / tenancy ----------------------------------------------------


async def test_get_other_owner_session_is_none(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        bob_session = await ChatSessionRepository(session, world.tenant_a).create(
            owner_id=world.bob, model="anthropic/claude-opus-4.8"
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        # Alice cannot see Bob's session (same tenant) → None → 404 (INV-2).
        assert await svc.get_session(bob_session.id) is None


async def test_get_cross_tenant_session_is_none(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        carol_session = await ChatSessionRepository(session, world.tenant_b).create(
            owner_id=world.carol, model="anthropic/claude-opus-4.8"
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        assert await svc.get_session(carol_session.id) is None


async def _invoke_hidden_session_operation(
    service: ChatService,
    operation: str,
    session_id: uuid.UUID,
) -> object:
    """Drive one direct-resource guard without moving denial ownership to the router."""
    if operation == "read":
        return await service.get_session(session_id)
    if operation == "usage":
        return await service.session_usage(session_id)
    if operation == "update":
        return await service.update_session(session_id, title="must not change", model=None)
    if operation == "delete":
        return await service.delete_session(session_id)
    if operation == "messages.read":
        return await service.list_messages(session_id, cursor=None, limit=20)
    if operation == "message.send":
        return await service.send_message(
            session_id,
            content="must not persist",
            model=None,
            backplane=InMemoryBackplane(),
        )
    raise AssertionError(f"Unhandled test operation: {operation}")


@pytest.mark.parametrize(
    ("operation", "attempted_action"),
    [
        ("read", "chat.session.read"),
        ("usage", "chat.session.usage"),
        ("update", "chat.session.update"),
        ("delete", "chat.session.delete"),
        ("messages.read", "chat.messages.read"),
        ("message.send", "chat.message.send"),
    ],
)
@pytest.mark.parametrize("target", ["same_tenant_other_owner", "cross_tenant"])
async def test_every_hidden_chat_resource_guard_records_exactly_one_safe_denial(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
    operation: str,
    attempted_action: str,
    target: str,
) -> None:
    """R2-001: all six authenticated chat 404 guards own one durable denial."""
    world, factory = world_and_factory
    async with factory() as session:
        bob_session = await ChatSessionRepository(session, world.tenant_a).create(
            owner_id=world.bob,
            model="anthropic/claude-opus-4.8",
        )
        carol_session = await ChatSessionRepository(session, world.tenant_b).create(
            owner_id=world.carol,
            model="anthropic/claude-opus-4.8",
        )
        await session.commit()
        target_id = bob_session.id if target == "same_tenant_other_owner" else carol_session.id
        service = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)

        result = await _invoke_hidden_session_operation(service, operation, target_id)

        assert result in (None, False)
        denied = session.info["durable_audit_ledger"].events
        assert len(denied) == 1
        event = denied[0]
        assert event.tenant_id == world.tenant_a
        assert event.actor_id == world.alice
        assert event.resource_type == "chat_session"
        assert event.resource_id == str(target_id)
        assert event.request_id == "test-chat"
        assert event.source_origin == "client"
        assert event.source_ip == "203.0.113.9"
        assert event.metadata == {
            "attempted_action": attempted_action,
            "reason": "not_visible",
        }


@pytest.mark.parametrize(
    "operation",
    ["read", "usage", "update", "delete", "messages.read", "message.send"],
)
async def test_every_hidden_chat_resource_guard_fails_closed_when_audit_is_unavailable(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
    operation: str,
) -> None:
    """R2-001/INV-6: no chat 404 may escape after its durable sink fails."""
    world, factory = world_and_factory
    async with factory() as session:
        ledger = session.info["durable_audit_ledger"]
        ledger.fail_with = RuntimeError("durable audit unavailable")
        service = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)

        with pytest.raises(RuntimeError, match="durable audit unavailable"):
            await _invoke_hidden_session_operation(service, operation, uuid.uuid4())


async def test_chat_service_requires_explicit_denial_and_origin_context(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """R2-001: a direct/headless constructor cannot silently disable guard auditing."""
    world, factory = world_and_factory
    parameters = inspect.signature(ChatService).parameters
    assert parameters["denials"].default is inspect.Parameter.empty
    assert "request_id" not in parameters
    assert "source_ip" not in parameters
    async with factory() as session:
        with pytest.raises(TypeError):
            ChatService(  # type: ignore[call-arg]
                session,
                tenant_id=world.tenant_a,
                owner_id=world.alice,
                settings=_settings(),
            )


async def test_list_sessions_only_callers_own(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        await ChatSessionRepository(session, world.tenant_a).create(
            owner_id=world.alice, model="anthropic/claude-opus-4.8", title="mine"
        )
        await ChatSessionRepository(session, world.tenant_a).create(
            owner_id=world.bob, model="anthropic/claude-opus-4.8", title="bobs"
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        page = await svc.list_sessions(cursor=None, limit=20)
    titles = {v.session.title for v in page.items}
    assert titles == {"mine"}


async def test_list_sessions_batches_message_counts_no_n_plus_one(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """The page's message counts come from ONE grouped query, not one per row (#396).

    Counts are asserted per session (correctness) AND the SELECT count during
    ``list_sessions`` is pinned to a constant (the sessions page + the grouped
    count), so a reintroduced per-row ``count_messages`` fails here.
    """
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        repo = MessageRepository(session, world.tenant_a)
        expected: dict[str, int] = {}
        for i in range(5):
            created = await svc.create_session(title=f"s{i}", model=None)
            for j in range(i):
                await repo.add(
                    session_id=created.session.id, role=MessageRole.USER, content=f"m{j}"
                )
            expected[f"s{i}"] = i
        await session.commit()

        select_count = 0

        def _count_selects(  # noqa: ANN001 — SQLAlchemy event signature
            conn, cursor, statement, parameters, context, executemany
        ) -> None:
            nonlocal select_count
            if statement.lstrip().upper().startswith("SELECT"):
                select_count += 1

        sync_engine = session.get_bind()  # the sync Engine driving the async session
        event.listen(sync_engine, "before_cursor_execute", _count_selects)
        try:
            page = await svc.list_sessions(cursor=None, limit=20)
        finally:
            event.remove(sync_engine, "before_cursor_execute", _count_selects)

    assert {v.session.title: v.message_count for v in page.items} == expected
    # One page query + one grouped count — NOT 1 + N. A small buffer (<=3) keeps
    # the pin robust to an extra cursor/metadata query without hiding an N+1
    # (which would cost 6 SELECTs for these 5 sessions).
    assert select_count <= 3, f"expected a batched count, saw {select_count} SELECTs"


async def test_count_for_sessions_excludes_foreign_tenant_rows(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """INV-1: the batched count never counts (or even names) another tenant's
    sessions — a tenant-A repository asked about a tenant-B session id returns
    no entry for it, so its messages can't leak into a count."""
    world, factory = world_and_factory
    async with factory() as session:
        a_repo = ChatSessionRepository(session, world.tenant_a)
        b_repo = ChatSessionRepository(session, world.tenant_b)
        a_session = await a_repo.create(owner_id=world.alice, model="anthropic/claude-opus-4.8")
        b_session = await b_repo.create(owner_id=world.carol, model="anthropic/claude-opus-4.8")
        await MessageRepository(session, world.tenant_a).add(
            session_id=a_session.id, role=MessageRole.USER, content="a"
        )
        await MessageRepository(session, world.tenant_b).add(
            session_id=b_session.id, role=MessageRole.USER, content="b"
        )
        await session.commit()

        counts = await a_repo.count_for_sessions([a_session.id, b_session.id])

    assert counts == {a_session.id: 1}
    assert b_session.id not in counts


async def test_update_other_owner_session_is_none(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        bob_session = await ChatSessionRepository(session, world.tenant_a).create(
            owner_id=world.bob, model="anthropic/claude-opus-4.8"
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        assert await svc.update_session(bob_session.id, title="hijack", model=None) is None


# --- send -------------------------------------------------------------------


async def test_send_persists_user_message_and_returns_stream_id(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    backplane = InMemoryBackplane()
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        await session.commit()
        result = await svc.send_message(
            created.session.id, content="hi there", model=None, backplane=backplane
        )
        await session.commit()
    assert result is not None
    assert result.user_message.role == MessageRole.USER
    assert result.user_message.content == "hi there"
    assert result.stream_id  # a non-empty stream id
    # The model resolves to the session default.
    assert result.model == created.session.model
    # The stream is bound to the asking principal (owner + tenant) so the WS
    # consumer can authorize it (INV-1/INV-2, spec 0004 §2.1/§2.2).
    owner = await backplane.get_owner(result.stream_id)
    assert owner is not None
    assert owner.owner_id == world.alice
    assert owner.tenant_id == world.tenant_a


async def test_send_threads_users_custom_instructions(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """The asking user's stored custom instructions ride the SendResult to the runtime."""
    world, factory = world_and_factory
    async with factory() as session:
        # Alice sets custom instructions on her own preferences row.
        await UserPreferenceRepository(session, world.tenant_a).set_custom_instructions(
            world.alice, "You are Alice's assistant."
        )
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        await session.commit()
        result = await svc.send_message(
            created.session.id, content="hi", model=None, backplane=InMemoryBackplane()
        )
        await session.commit()
    assert result is not None
    assert result.custom_instructions == "You are Alice's assistant."


async def test_send_without_preferences_has_no_custom_instructions(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """A user with no preferences row sends with custom_instructions=None (ad-hoc)."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        await session.commit()
        result = await svc.send_message(
            created.session.id, content="hi", model=None, backplane=InMemoryBackplane()
        )
        await session.commit()
    assert result is not None
    assert result.custom_instructions is None


async def test_send_unknown_model_is_422_before_persist(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        await session.commit()
        with pytest.raises(ValidationError):
            await svc.send_message(
                created.session.id,
                content="hi",
                model="nope/nope",
                backplane=InMemoryBackplane(),
            )
        # Nothing was persisted (the validation precedes the write).
        msgs = await MessageRepository(session, world.tenant_a).list_for_session(created.session.id)
    assert msgs == []


async def test_send_to_other_owner_session_is_none(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        bob_session = await ChatSessionRepository(session, world.tenant_a).create(
            owner_id=world.bob, model="anthropic/claude-opus-4.8"
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        assert (
            await svc.send_message(
                bob_session.id, content="hi", model=None, backplane=InMemoryBackplane()
            )
            is None
        )


# --- #492: request-phase round-trip trimming --------------------------------


class _StatementLog:
    """Records every SQL statement a session emits (via ``before_cursor_execute``).

    Used to pin the round-trip count on the synchronous send path (#492 AC-1/AC-2)
    — the offline SQLite engine issues one cursor execute per statement, so a
    reintroduced read-before-write (touch) or an extra serial read is caught here.
    """

    def __init__(self) -> None:
        self.statements: list[str] = []

    def __call__(  # noqa: ANN001 — SQLAlchemy event signature
        self, conn, cursor, statement, parameters, context, executemany
    ) -> None:
        self.statements.append(statement)

    @property
    def verbs(self) -> list[str]:
        """The leading SQL keyword of each non-blank statement (SELECT/INSERT/…)."""
        return [s.lstrip().split(None, 1)[0].upper() for s in self.statements if s.strip()]


@contextmanager
def _record_statements(session: AsyncSession) -> Iterator[_StatementLog]:
    log = _StatementLog()
    engine = session.get_bind()  # the sync Engine driving the async session
    event.listen(engine, "before_cursor_execute", log)
    try:
        yield log
    finally:
        event.remove(engine, "before_cursor_execute", log)


async def test_touch_is_a_single_statement(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """AC-2 (#492): ``touch`` bumps ``updated_at`` in ONE statement — an UPDATE.

    Previously a SELECT-then-UPDATE: the SELECT redundantly reloaded the very row
    the send path already holds for its ownership gate. Collapsed to a single
    tenant-scoped ``UPDATE`` (the predicate now rides the write, closing the
    SELECT→UPDATE TOCTOU window).
    """
    world, factory = world_and_factory
    async with factory() as session:
        created = await ChatSessionRepository(session, world.tenant_a).create(
            owner_id=world.alice, model="anthropic/claude-opus-4.8"
        )
        await session.commit()
        repo = ChatSessionRepository(session, world.tenant_a)
        with _record_statements(session) as log:
            await repo.touch(created.id)
    assert log.verbs == ["UPDATE"], log.statements


async def test_touch_is_a_noop_for_a_foreign_or_missing_id(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """AC-2 correctness: the single-UPDATE ``touch`` matches zero rows for a
    foreign/missing id (INV-1) — no error, no cross-tenant write. A tenant-B
    session id touched through a tenant-A repository leaves it untouched."""
    world, factory = world_and_factory
    async with factory() as session:
        b_session = await ChatSessionRepository(session, world.tenant_b).create(
            owner_id=world.carol, model="anthropic/claude-opus-4.8"
        )
        await session.commit()
        before = await ChatSessionRepository(session, world.tenant_b).get(b_session.id)
        assert before is not None
        a_repo = ChatSessionRepository(session, world.tenant_a)
        await a_repo.touch(b_session.id)  # foreign id → no-op
        await a_repo.touch(uuid.uuid4())  # unknown id → no-op
        await session.commit()
        after = await ChatSessionRepository(session, world.tenant_b).get(b_session.id)
    assert after is not None
    assert after.updated_at == before.updated_at


async def test_send_bumps_updated_at_and_resorts_session_to_head(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """AC-2 correctness (previously untested): a send's ``touch`` raises
    ``updated_at`` so the conversation re-sorts to the head of the session list
    (``ORDER BY updated_at DESC``). Proves the single-UPDATE still has the
    observable effect the SELECT-then-UPDATE had."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        older = await svc.create_session(title="older", model=None)
        newer = await svc.create_session(title="newer", model=None)
        # Fix distinct ``updated_at`` values so ordering is deterministic
        # regardless of SQLite's second-resolution server clock (both were created
        # in the same second above). ``newer`` is the most recent → the head.
        base = datetime(2020, 1, 1, tzinfo=UTC)
        for offset, sess in ((0, older), (1, newer)):
            await session.execute(
                sa_update(db_models.ChatSession)
                .where(db_models.ChatSession.id == sess.session.id)
                .values(updated_at=base + timedelta(minutes=offset))
            )
        await session.commit()
        head_before = (await svc.list_sessions(cursor=None, limit=20)).items[0]
        assert head_before.session.id == newer.session.id
        # Sending to the OLDER session touches it (updated_at → now()) → it jumps
        # ahead of ``newer``'s fixed 2020 timestamp to the head.
        result = await svc.send_message(
            older.session.id, content="hi", model=None, backplane=InMemoryBackplane()
        )
        await session.commit()
        assert result is not None
        head_after = (await svc.list_sessions(cursor=None, limit=20)).items[0]
    assert head_after.session.id == older.session.id


async def test_send_trims_request_phase_round_trips(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """AC-1 (#492): the synchronous send path executes fewer statements before
    the 202. A plain ad-hoc send (built-in model, no pinned assistant, no rolling
    summary) performs exactly: session SELECT, preferences SELECT, summary SELECT,
    history SELECT, message INSERT, and ONE touch UPDATE — six statements, down
    from seven (the prior touch SELECT+UPDATE re-read a row already loaded). The
    RLS GUC bind is a no-op off Postgres, so it does not appear here.

    Pinned so a reintroduced read-before-write, or an extra serial read hoisted
    onto the request session, fails here.
    """
    world, factory = world_and_factory
    backplane = InMemoryBackplane()
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        await session.commit()
        with _record_statements(session) as log:
            result = await svc.send_message(
                created.session.id, content="hi", model=None, backplane=backplane
            )
        await session.commit()
    assert result is not None
    # touch is a single write, and nothing re-reads the session row after the gate.
    assert log.verbs.count("UPDATE") == 1, log.statements
    assert log.verbs.count("INSERT") == 1, log.statements
    # Total statements are strictly below the pre-#492 baseline of seven.
    assert len(log.verbs) == 6, log.statements


# --- history ----------------------------------------------------------------


async def test_send_hands_full_history_to_runtime_not_a_fixed_slice(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """#424 third re-review, major 2: send_message no longer pre-slices history to
    a fixed count — it hands ALL prior messages to the runtime, where the
    token-budgeted assembler decides what fits. Proves the service path, not just
    assemble_context directly."""
    world, factory = world_and_factory
    backplane = InMemoryBackplane()
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        # 30 prior short turns — beyond the old fixed-20 slice that used to drop them.
        # Distinct timestamps: history is read in (created_at, id) order (#428).
        await _seed_turns(session, world, created.session.id, [f"turn {i}" for i in range(30)])
        await session.commit()

        result = await svc.send_message(
            created.session.id, content="the newest question", model=None, backplane=backplane
        )
        await session.commit()

    assert result is not None
    # Every one of the 30 prior turns rides the SendResult to the runtime — none
    # were silently dropped before the assembler saw them.
    assert len(result.history) == 30
    assert [m.content for m in result.history] == [f"turn {i}" for i in range(30)]


# --- #428: history load is paged newest-first and bounded by the budget ------


async def _seed_turns(
    session: AsyncSession,
    world: _World,
    session_id: uuid.UUID,
    contents: list[str],
) -> list[uuid.UUID]:
    """Persist alternating user/assistant turns with DISTINCT, increasing
    timestamps (a real session spans seconds; SQLite stamps are 1s-resolution)."""
    repo = MessageRepository(session, world.tenant_a)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ids: list[uuid.UUID] = []
    for i, content in enumerate(contents):
        role = MessageRole.USER if i % 2 == 0 else MessageRole.ASSISTANT
        message = await repo.add(session_id=session_id, role=role, content=content)
        await session.execute(
            sa_update(db_models.Message)
            .where(db_models.Message.id == message.id)
            .values(created_at=base + timedelta(seconds=i))
        )
        ids.append(message.id)
    return ids


def _word_counter(text: str) -> int:
    # The TIGHTEST counter the floor admits (one token per whitespace word):
    # the hardest case for a lossless early stop.
    return max(1, len(text.split()))


def _assembled_history(history: tuple[Message, ...], *, max_input: int) -> list[object]:
    from app.api.v1.chat import _to_chat_messages
    from app.llm.context import ContextConfig, assemble_context

    built = assemble_context(
        model="anthropic/claude-opus-4.8",
        system_prompt="You are grounded.",
        history=_to_chat_messages(history),
        question="the newest question",
        config=ContextConfig(fallback_max_input_tokens=max_input),
        counter=_word_counter,
        max_input_resolver=lambda _m: max_input,
    )
    return [(m.role, m.content) for m in built.messages]


async def test_send_pages_history_newest_first_and_stops_at_the_budget(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#428: a long session no longer materialises every row on send. History is
    read newest-first in bounded pages and the read stops once the turns loaded
    already exceed the model's whole input budget — and the prompt the
    assembler builds from that partial load is IDENTICAL to the one built from
    the full history (the assembler stays the semantic limiter)."""
    import app.llm.context as ctx_mod

    max_input = 20_000  # budget = 20_000 - 8_000 headroom - 1_024 margin = 10_976
    monkeypatch.setattr(ctx_mod, "litellm_max_input_tokens", lambda _model: max_input)
    world, factory = world_and_factory
    turn = " ".join(["word"] * 200)  # ~200-token turns: ~55 fit the budget
    total = 600
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        await _seed_turns(session, world, created.session.id, [f"{i} {turn}" for i in range(total)])
        await session.commit()
        full = tuple(
            await MessageRepository(session, world.tenant_a).list_for_session(created.session.id)
        )
        with _record_statements(session) as log:
            result = await svc.send_message(
                created.session.id,
                content="the newest question",
                model=None,
                backplane=InMemoryBackplane(),
            )
        await session.commit()

    assert result is not None
    history_selects = [
        s for s in log.statements if s.lstrip().upper().startswith("SELECT") and "messages" in s
    ]
    # Bounded: far fewer than all 600 rows, in a handful of page reads.
    assert 0 < len(result.history) < total // 4
    assert len(history_selects) <= 2, history_selects
    # The loaded window is the NEWEST suffix, oldest → newest.
    assert [m.id for m in result.history] == [m.id for m in full[-len(result.history) :]]
    # And the assembled prompt is byte-identical to the unbounded load's.
    assert _assembled_history(result.history, max_input=max_input) == _assembled_history(
        full, max_input=max_input
    )


async def test_send_history_within_budget_is_loaded_whole_in_one_read(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """#428: a session that fits the budget is unchanged — every prior turn,
    chronological, from a single history SELECT."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        await _seed_turns(session, world, created.session.id, [f"turn {i}" for i in range(40)])
        await session.commit()
        full = await MessageRepository(session, world.tenant_a).list_for_session(created.session.id)
        with _record_statements(session) as log:
            result = await svc.send_message(
                created.session.id, content="q", model=None, backplane=InMemoryBackplane()
            )
        await session.commit()
    assert result is not None
    assert [m.id for m in result.history] == [m.id for m in full]
    assert [m.content for m in result.history] == [f"turn {i}" for i in range(40)]
    assert len(log.verbs) == 6, log.statements


async def test_newest_first_pages_are_a_row_value_keyset_and_keep_ties_exact(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """#428: the page cursor is a ROW-VALUE comparison ``(created_at, id) <
    (b, c)`` — the form that can seek into a ``(session_id, created_at, id)``
    index (the OR-expanded form cannot) — and paging with a tiny page size
    through runs of SAME-TIMESTAMP rows reproduces the full ``(created_at, id)``
    order exactly: no row skipped or repeated at a tie that straddles a page."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        repo = MessageRepository(session, world.tenant_a)
        base = datetime(2026, 1, 1, tzinfo=UTC)
        for i in range(23):
            message = await repo.add(
                session_id=created.session.id, role=MessageRole.USER, content=f"m{i}"
            )
            # Groups of 5 share one timestamp, so ties straddle every page of 3.
            await session.execute(
                sa_update(db_models.Message)
                .where(db_models.Message.id == message.id)
                .values(created_at=base + timedelta(seconds=i // 5))
            )
        await session.commit()
        expected = await repo.list_for_session_page(created.session.id, limit=100)
        assert len(expected) == 23

        newest_first: list[Message] = []
        before_id: uuid.UUID | None = None
        with _record_statements(session) as log:
            while True:
                page = await repo.list_for_session_newest_first(
                    created.session.id, limit=3, before_id=before_id
                )
                newest_first.extend(page)
                if len(page) < 3:
                    break
                before_id = page[-1].id

    assert [m.id for m in reversed(newest_first)] == [m.id for m in expected]
    keyset_reads = [s for s in log.statements if "messages.id = " in s]
    assert keyset_reads, log.statements
    for statement in keyset_reads:
        flat = " ".join(statement.split())
        assert "(messages.created_at, messages.id) <" in flat, flat
        assert " OR " not in flat, flat


async def test_send_summarized_history_is_paged_after_the_cursor(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#428: the rolling-summary path (turns after the coverage cursor) is bounded
    the same way and never reaches back past the cursor."""
    import app.llm.context as ctx_mod

    max_input = 20_000
    monkeypatch.setattr(ctx_mod, "litellm_max_input_tokens", lambda _model: max_input)
    world, factory = world_and_factory
    turn = " ".join(["word"] * 200)
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        ids = await _seed_turns(
            session, world, created.session.id, [f"{i} {turn}" for i in range(400)]
        )
        await session.commit()
        messages = MessageRepository(session, world.tenant_a)
        by_id = {m.id: m for m in await messages.list_for_session(created.session.id)}
        summaries = SessionSummaryRepository(session, world.tenant_a)
        await summaries.upsert_evidence(created.session.id, evidence=[])
        boundary = ids[9]
        accepted, _row = await summaries.upsert_summary(
            created.session.id,
            summary=serialize_summary(RollingSummary(facts=("Earlier turns.",))),
            covers_through_message_id=boundary,
            covered_created_at=by_id[boundary].created_at,
        )
        assert accepted is True
        await session.commit()
        after = await messages.list_for_session_after(
            created.session.id,
            after_created_at=by_id[boundary].created_at,
            after_message_id=boundary,
        )
        result = await svc.send_message(
            created.session.id, content="q", model=None, backplane=InMemoryBackplane()
        )
        await session.commit()
    assert result is not None
    assert result.summary is not None
    assert 0 < len(result.history) < len(after) // 4
    assert [m.id for m in result.history] == [m.id for m in after[-len(result.history) :]]
    assert _assembled_history(result.history, max_input=max_input) == _assembled_history(
        tuple(after), max_input=max_input
    )


async def test_list_messages_pagination_is_consistent_and_complete(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        repo = MessageRepository(session, world.tenant_a)
        for i in range(5):
            await repo.add(session_id=created.session.id, role=MessageRole.USER, content=f"m{i}")
        await session.commit()

        # Source of truth for the order (the keyset must agree with this single
        # full-list ORDER BY (created_at, id) ascending — robust to tied
        # second-precision SQLite timestamps).
        full = await repo.list_for_session_page(created.session.id, limit=100)
        expected_order = [m.content for m in full]

        seen: list[str] = []
        cursor: str | None = None
        for _ in range(10):
            page = await svc.list_messages(created.session.id, cursor=cursor, limit=2)
            assert page is not None
            assert len(page.items) <= 2
            seen.extend(v.message.content for v in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
    # No dupes, every message returned, and in the same order as the full query.
    assert seen == expected_order
    assert set(seen) == {"m0", "m1", "m2", "m3", "m4"}


async def test_list_messages_hydrates_tool_invocations(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """An assistant message carries its governed tool trace; others carry [] (#377)."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        repo = MessageRepository(session, world.tenant_a)
        user_msg = await repo.add(
            session_id=created.session.id, role=MessageRole.USER, content="list my docs"
        )
        answer = await repo.add(
            session_id=created.session.id, role=MessageRole.ASSISTANT, content="You have 13."
        )
        tools = ToolInvocationRepository(session, world.tenant_a)
        await tools.record(
            tool_name="list_documents",
            args_hash="h1",
            ok=True,
            duration_ms=12,
            session_id=created.session.id,
            message_id=answer.id,
            result_summary="13 documents",
            ordinal=0,
        )
        await tools.record(
            tool_name="run_python",
            args_hash="h2",
            ok=False,
            error="tool_denied",
            duration_ms=0,
            session_id=created.session.id,
            message_id=answer.id,
            ordinal=1,
        )
        await session.commit()

        page = await svc.list_messages(created.session.id, cursor=None, limit=20)
        assert page is not None
        by_id = {v.message.id: v for v in page.items}
        # The user message carries no tool trace.
        assert by_id[user_msg.id].tool_invocations == []
        # The assistant message carries BOTH invocations (success and denial) —
        # a denial is never silently dropped (CC-7) — in STRICT oldest-first
        # order. Both rows share one SQLite second-precision timestamp, so this
        # pins the per-message ordinal as the real ordering key (#397).
        got = by_id[answer.id].tool_invocations
        assert [t.tool_name for t in got] == ["list_documents", "run_python"]
        assert got[0].ok is True
        assert got[0].duration_ms == 12
        # The handler's result line round-trips (#377 "what it returned").
        assert got[0].result_summary == "13 documents"
        assert got[1].ok is False
        assert got[1].error == "tool_denied"
        assert got[1].result_summary is None


async def test_list_messages_orders_tool_invocations_by_ordinal_within_a_tie(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """Insertion order out of arrival order: the ordinal wins within a timestamp tie (#397)."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        repo = MessageRepository(session, world.tenant_a)
        answer = await repo.add(
            session_id=created.session.id, role=MessageRole.ASSISTANT, content="a"
        )
        tools = ToolInvocationRepository(session, world.tenant_a)
        # Recorded out of logical order — the ordinal, not insertion order or the
        # random UUID id, must drive what the caller sees.
        for name, ordinal in [("third", 2), ("first", 0), ("second", 1)]:
            await tools.record(
                tool_name=name,
                args_hash="h",
                ok=True,
                duration_ms=1,
                session_id=created.session.id,
                message_id=answer.id,
                ordinal=ordinal,
            )
        # Force the premise deterministically: pin every row to ONE created_at so
        # the primary sort key ties by construction (an insert crossing a second
        # boundary would otherwise legitimately order 'third' first and flake).
        await session.execute(
            sa_update(db_models.ToolInvocation).values(
                created_at=datetime(2026, 7, 15, 12, 0, 0, tzinfo=UTC)
            )
        )
        await session.commit()

        page = await svc.list_messages(created.session.id, cursor=None, limit=20)
        assert page is not None
        got = page.items[-1].tool_invocations
        assert [t.tool_name for t in got] == ["first", "second", "third"]


async def test_list_for_messages_excludes_foreign_tenant_rows(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """INV-1: a foreign-tenant invocation is invisible — even one whose
    ``message_id`` points at OUR message (the non-composite FK permits that
    hostile/corrupt shape, so the tenant predicate must do the work)."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        repo = MessageRepository(session, world.tenant_a)
        answer = await repo.add(
            session_id=created.session.id, role=MessageRole.ASSISTANT, content="a"
        )
        await ToolInvocationRepository(session, world.tenant_a).record(
            tool_name="ours",
            args_hash="h",
            ok=True,
            duration_ms=1,
            session_id=created.session.id,
            message_id=answer.id,
        )
        # Hostile shape: a TENANT-B invocation row referencing tenant A's message.
        await ToolInvocationRepository(session, world.tenant_b).record(
            tool_name="theirs",
            args_hash="h",
            ok=True,
            duration_ms=1,
            message_id=answer.id,
        )
        await session.commit()

        by_message = await ToolInvocationRepository(session, world.tenant_a).list_for_messages(
            [answer.id]
        )
        assert [t.tool_name for t in by_message.get(answer.id, [])] == ["ours"]


async def test_list_messages_other_owner_is_none(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        bob_session = await ChatSessionRepository(session, world.tenant_a).create(
            owner_id=world.bob, model="anthropic/claude-opus-4.8"
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        assert await svc.list_messages(bob_session.id, cursor=None, limit=20) is None


async def test_invalid_cursor_is_rejected(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        with pytest.raises(ValidationError):
            await svc.list_sessions(cursor="not-a-real-cursor!!!", limit=20)


# --- #416: the send path consumes the rolling summary ------------------------


async def test_send_filters_summarized_history_and_threads_the_summary(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """With a summary covering the older turns, ``SendResult.history`` contains
    only NEWER messages, and the summary text + evidence ids ride along for
    the runtime (#416, ADR-0016 §3.2)."""
    import uuid as _uuid

    from app.db.repositories import MessageRepository, SessionSummaryRepository
    from app.domain.entities import MessageRole as _Role

    world, factory = world_and_factory
    doc_id, chunk_id = _uuid.uuid4(), _uuid.uuid4()
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        messages = MessageRepository(session, world.tenant_a)
        ids = []
        for i in range(6):
            m = await messages.add(
                session_id=created.session.id,
                role=_Role.USER if i % 2 == 0 else _Role.ASSISTANT,
                content=f"old turn {i}",
            )
            ids.append(m.id)
        summaries = SessionSummaryRepository(session, world.tenant_a)
        await summaries.upsert_evidence(created.session.id, evidence=[(doc_id, chunk_id)])
        row = await summaries.get_for_session(created.session.id)
        assert row is not None
        # Give the covered turns DISTINCT older timestamps (SQLite stamps are
        # second-resolution and the cursor's tie rule conservatively RESENDS
        # same-second peers — a real session spans seconds).
        from datetime import datetime as _dt

        from sqlalchemy import update as _upd

        from app.db import models as _models

        for i, mid in enumerate(ids):
            await session.execute(
                _upd(_models.Message)
                .where(_models.Message.id == mid)
                .values(created_at=_dt(2000, 1, 1, 0, i))
            )
        await session.commit()
        # Cover the first four turns.
        boundary = ids[3]
        rows = await messages.list_for_session(created.session.id)
        by_id = {m.id: m for m in rows}
        accepted, _row = await summaries.upsert_summary(
            created.session.id,
            summary=serialize_summary(RollingSummary(facts=("They discussed old turns 0-3.",))),
            covers_through_message_id=boundary,
            covered_created_at=by_id[boundary].created_at,
        )
        assert accepted is True
        await session.commit()
        result = await svc.send_message(
            created.session.id, content="follow-up", model=None, backplane=InMemoryBackplane()
        )
        await session.commit()
    assert result is not None
    assert result.summary == serialize_summary(
        RollingSummary(facts=("They discussed old turns 0-3.",))
    )
    assert result.evidence == ((doc_id, chunk_id),)
    # History = only turns AFTER the coverage boundary (4, 5) — never the
    # summarized ones.
    contents = [m.content for m in result.history]
    assert contents == ["old turn 4", "old turn 5"]


async def test_send_without_summary_row_is_unchanged(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """AC-4 shape: no summary row ⇒ full history, no summary, no evidence —
    byte-for-byte today's behavior."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title="t", model=None)
        await session.commit()
        result = await svc.send_message(
            created.session.id, content="hi", model=None, backplane=InMemoryBackplane()
        )
        await session.commit()
    assert result is not None
    assert result.summary is None
    assert result.evidence == ()


# --- #536: a transcript read re-checks permission, it does not trust the row ---

#: The passage the fix must stop serving once the reader loses access.
_SECRET = "TOP SECRET: the 2026 compensation bands."


async def _cited_answer(
    session: AsyncSession, world: _World, *, svc: ChatService
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Bob owns a document, grants it to Alice, and Alice's answer cites it.

    Returns ``(chat_session_id, document_id, answer_message_id)``.
    """
    created = await svc.create_session(title="t", model=None)
    coll = await CollectionRepository(session, world.tenant_a).create(
        owner_id=world.bob, name="bob-private"
    )
    doc = await DocumentRepository(session, world.tenant_a).create(
        owner_id=world.bob,
        collection_id=coll.id,
        filename="bob-salaries.pdf",
        mime_type="application/pdf",
        size_bytes=10,
        storage_key=f"{world.tenant_a}/bob-salaries.pdf",
        acl_enforced=False,
    )
    chunk = await ChunkRepository(session, world.tenant_a).add(
        document_id=doc.id,
        ord=0,
        text=_SECRET,
        char_start=0,
        char_end=len(_SECRET),
    )
    await GrantRepository(session, world.tenant_a).create(
        resource_type=GrantResourceType.DOCUMENT,
        resource_id=doc.id,
        principal_type=GrantPrincipalType.USER,
        principal_id=world.alice,
        role=GrantRole.VIEWER,
        granted_by=world.bob,
    )
    answer = await MessageRepository(session, world.tenant_a).add(
        session_id=created.session.id, role=MessageRole.ASSISTANT, content="The bands are set."
    )
    await CitationRepository(session, world.tenant_a).add(
        message_id=answer.id, chunk_id=chunk.id, char_start=0, char_end=len(_SECRET), score=0.9
    )
    await session.commit()
    return created.session.id, doc.id, answer.id


async def test_a_revoked_grant_stops_the_transcript_disclosing_the_passage(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """INV-2 holds at READ time, not only when the citation was written (#536).

    A citation is only ever written for a passage the asker could retrieve. But
    that is a fact about write time: revoke the grant afterwards and the row stays.
    The hydration join is tenant-scoped only, so before this fix every subsequent
    transcript read kept serving the full `chunks.text` of a document the reader
    had lost access to — indefinitely, and with no audit trace.
    """
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        chat_id, doc_id, answer_id = await _cited_answer(session, world, svc=svc)

        # While the grant stands, Alice sees the passage — the fix must not
        # redact what she is still entitled to.
        page = await svc.list_messages(chat_id, cursor=None, limit=20)
        assert page is not None
        cite = next(c for v in page.items for c in v.citations)
        assert cite.snippet == _SECRET
        assert cite.document_name == "bob-salaries.pdf"
        assert cite.redacted is False

        # Bob revokes.
        assert await GrantRepository(session, world.tenant_a).revoke(
            resource_type=GrantResourceType.DOCUMENT,
            resource_id=doc_id,
            principal_type=GrantPrincipalType.USER,
            principal_id=world.alice,
        )
        await session.commit()

    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        page = await svc.list_messages(chat_id, cursor=None, limit=20)
        assert page is not None
        cite = next(c for v in page.items for c in v.citations)
        # The passage is gone…
        assert cite.snippet == ""
        # …and so is the filename, which is itself disclosing.
        assert cite.document_name == ""
        assert cite.redacted is True
        # …but the shell survives, so the answer's provenance is still visible
        # as "source no longer available" rather than the claim going bare.
        assert cite.id is not None
        assert cite.document_id == doc_id
        assert (cite.char_start, cite.char_end) == (0, len(_SECRET))


async def test_withholding_a_passage_is_audited(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """INV-6: a read that withheld content leaves a trace — counts, never content."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        chat_id, doc_id, _ = await _cited_answer(session, world, svc=svc)
        await GrantRepository(session, world.tenant_a).revoke(
            resource_type=GrantResourceType.DOCUMENT,
            resource_id=doc_id,
            principal_type=GrantPrincipalType.USER,
            principal_id=world.alice,
        )
        await session.commit()

    async with factory() as session:
        audited = ChatService(
            session,
            tenant_id=world.tenant_a,
            owner_id=world.alice,
            settings=_settings(),
            audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
            denials=denial_context_from_session(
                session, world.tenant_a, world.alice, request_id="req-1", source_ip="203.0.113.10"
            ),
        )
        await audited.list_messages(chat_id, cursor=None, limit=20)
        await session.commit()

        events = await AuditEventRepository(session, world.tenant_a).list_recent(limit=20)
        withheld = [e for e in events if e.metadata.get("surface") == "transcript"]
        assert withheld, "withholding a passage left no audit trace"
        assert withheld[0].metadata["redacted_citations"] == 1
        assert withheld[0].metadata["permitted_documents"] == 0
        # Counts only — the trail must never carry the text it just withheld.
        assert "TOP SECRET" not in str(withheld[0].metadata)


# --- #379: auto-title an untitled session from its first user message --------


async def test_send_auto_titles_an_untitled_session_from_the_first_message(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """An untitled session takes its title from the first user message (#379)."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title=None, model=None)
        await session.commit()
        assert created.session.title == ""
        await svc.send_message(
            created.session.id,
            content="  What is the 2024\nstandard deduction?  ",
            model=None,
            backplane=InMemoryBackplane(),
        )
        await session.commit()
        view = await svc.get_session(created.session.id)
    assert view is not None
    assert view.session.title == "What is the 2024 standard deduction?"


async def test_send_does_not_retitle_after_the_first_exchange(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """The auto-title is set once; later turns never replace it."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title=None, model=None)
        await session.commit()
        for content in ("first question", "a follow-up on something else"):
            await svc.send_message(
                created.session.id, content=content, model=None, backplane=InMemoryBackplane()
            )
            await session.commit()
        view = await svc.get_session(created.session.id)
    assert view is not None
    assert view.session.title == "first question"


async def test_send_never_overwrites_a_user_set_title(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """A title given at create time or by a rename is the user's — never replaced."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        named = await svc.create_session(title="Q3 planning", model=None)
        renamed = await svc.create_session(title=None, model=None)
        await svc.update_session(renamed.session.id, title="My rename", model=None)
        await session.commit()
        for sid in (named.session.id, renamed.session.id):
            await svc.send_message(
                sid, content="something unrelated", model=None, backplane=InMemoryBackplane()
            )
            await session.commit()
        named_view = await svc.get_session(named.session.id)
        renamed_view = await svc.get_session(renamed.session.id)
    assert named_view is not None and named_view.session.title == "Q3 planning"
    assert renamed_view is not None and renamed_view.session.title == "My rename"


async def test_send_titles_a_legacy_untitled_session_from_its_earliest_user_turn(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """A pre-existing untitled session with history is titled from its FIRST user
    message (the conversation's opening question), not from the turn being sent."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title=None, model=None)
        repo = MessageRepository(session, world.tenant_a)
        await repo.add(
            session_id=created.session.id, role=MessageRole.USER, content="opening question"
        )
        await repo.add(session_id=created.session.id, role=MessageRole.ASSISTANT, content="ans")
        await session.commit()
        await svc.send_message(
            created.session.id, content="newer turn", model=None, backplane=InMemoryBackplane()
        )
        await session.commit()
        view = await svc.get_session(created.session.id)
    assert view is not None
    assert view.session.title == "opening question"


async def test_send_with_a_blank_message_leaves_the_session_untitled(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title=None, model=None)
        await session.commit()
        await svc.send_message(
            created.session.id, content=" \n\t ", model=None, backplane=InMemoryBackplane()
        )
        await session.commit()
        view = await svc.get_session(created.session.id)
    assert view is not None
    assert view.session.title == ""


async def test_auto_title_rides_the_single_touch_update(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """#379 adds no round trip: an untitled send still executes the #492 budget of
    six statements — the title is written by the same single ``touch`` UPDATE."""
    world, factory = world_and_factory
    async with factory() as session:
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        created = await svc.create_session(title=None, model=None)
        await session.commit()
        with _record_statements(session) as log:
            result = await svc.send_message(
                created.session.id, content="hi", model=None, backplane=InMemoryBackplane()
            )
        await session.commit()
    assert result is not None
    assert log.verbs.count("UPDATE") == 1, log.statements
    assert len(log.verbs) == 6, log.statements


async def test_touch_auto_title_never_overwrites_a_title_set_concurrently(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """The untitled check rides the UPDATE itself, so a rename that lands between
    the send's session read and its touch is not clobbered by the auto-title."""
    world, factory = world_and_factory
    async with factory() as session:
        repo = ChatSessionRepository(session, world.tenant_a)
        created = await repo.create(owner_id=world.alice, model="anthropic/claude-opus-4.8")
        await session.commit()
        # A concurrent rename committed after the send loaded the (untitled) row.
        await session.execute(
            sa_update(db_models.ChatSession)
            .where(db_models.ChatSession.id == created.id)
            .values(title="Renamed meanwhile")
        )
        await session.commit()
        await repo.touch(created.id, auto_title="auto title")
        await session.commit()
        after = await repo.get(created.id)
    assert after is not None
    assert after.title == "Renamed meanwhile"


async def test_touch_auto_title_is_a_noop_across_tenants(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """INV-1: a tenant-A repository cannot auto-title a tenant-B session."""
    world, factory = world_and_factory
    async with factory() as session:
        b_session = await ChatSessionRepository(session, world.tenant_b).create(
            owner_id=world.carol, model="anthropic/claude-opus-4.8"
        )
        await session.commit()
        await ChatSessionRepository(session, world.tenant_a).touch(
            b_session.id, auto_title="injected"
        )
        await session.commit()
        after = await ChatSessionRepository(session, world.tenant_b).get(b_session.id)
    assert after is not None
    assert after.title == ""


async def test_send_to_other_owner_untitled_session_does_not_title_it(
    world_and_factory: tuple[_World, async_sessionmaker[AsyncSession]],
) -> None:
    """INV-2: a same-tenant non-owner's send is a 404 and writes no title."""
    world, factory = world_and_factory
    async with factory() as session:
        bob_session = await ChatSessionRepository(session, world.tenant_a).create(
            owner_id=world.bob, model="anthropic/claude-opus-4.8"
        )
        await session.commit()
        svc = _service(session, tenant_id=world.tenant_a, owner_id=world.alice)
        assert (
            await svc.send_message(
                bob_session.id, content="hijack", model=None, backplane=InMemoryBackplane()
            )
            is None
        )
        await session.commit()
        after = await ChatSessionRepository(session, world.tenant_a).get(bob_session.id)
    assert after is not None
    assert after.title == ""

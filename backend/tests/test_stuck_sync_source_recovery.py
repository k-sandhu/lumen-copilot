"""Regression tests for stuck ``syncing`` source recovery (#898, ADR-0009).

Verifies that a source left in ``syncing`` by a crashed worker (lapsed sync
lease, or an unclaimed ``syncing`` row past the lease window) no longer blocks
periodic polling or manual re-sync forever:

* Pure domain staleness policy (:meth:`Source.is_sync_stale`) handles live
  leases, expired leases, freshly enqueued unclaimed rows, and stale unclaimed
  rows (incl. SQLite naive datetimes).
* Periodic recovery (:func:`app.tasks.connector_poll.reap_stale_syncs_async`
  and :func:`app.tasks.connector_poll._poll_all`) transitions stale ``syncing``
  sources to ``error`` with a clear sanitized ``last_error``, clears the dead
  lease so a waking worker is fenced out (#476), emits a tenant-scoped
  ``source.synced`` audit event (INV-6), and enqueues connected managed sources
  for immediate re-sync — while leaving active/fresh ``syncing`` sources
  untouched.
* Manual re-sync (:meth:`app.services.sources_service.SourcesService.resync`
  and ``POST /api/v1/sources/{id}/sync``) atomically re-claims a stale
  ``syncing`` source (202 Accepted + audit event + enqueue) while keeping
  in-flight live syncs an idempotent 200 no-op.
* Negative security tests enforce cross-tenant isolation (INV-1), ownership
  non-disclosure (INV-2), managed admin gating (INV-5), and embedding contract
  admission (R2-002).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db_session, get_object_store_dep
from app.auth import hash_password
from app.connectors.base import ConnectorRun, FetchedDoc, FullSyncResult
from app.core.config import Settings, get_settings
from app.core.errors import DependencyError, ForbiddenError
from app.db import models
from app.db import session as db_session
from app.db.repositories import (
    AuditEventRepository,
    CollectionRepository,
    SourceReconcileRepository,
    SourceRepository,
    TenantRepository,
    UserRepository,
)
from app.db.tenant_context import bind_bypass
from app.domain.audit import AuditAction
from app.domain.entities import AuditOutcome, Role, Source, SourceStatus
from app.domain.llm import Embedding
from app.services.audit import AuditSink
from app.services.sources_service import (
    STALE_SYNC_ERROR,
    STALE_SYNC_REASON,
    SourcesService,
    reap_stale_sync,
)
from app.storage.keys import build_key
from app.storage.object_store import StoredObject
from app.tasks import connector_poll as poll_module
from tests._audit_helpers import RecordingDurableAuditTransactions, denial_context
from tests._db_helpers import copy_sqlite_schema

sync_source_module = import_module("app.tasks.sync_source")
index_sync_module = import_module("app.tasks.index_sync")

_PUBLIC = "93.184.216.34"
_PASSWORD = "devpassword"


class _FakeObjectStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []

    async def put(
        self, tenant_id: str, data: bytes, content_type: str, filename: str
    ) -> StoredObject:
        key = build_key(tenant_id, data, filename)
        self.objects[key] = data
        return StoredObject(
            key=key, sha256=key.split("/")[1], size_bytes=len(data), content_type=content_type
        )

    async def get(self, tenant_id: str, key: str) -> bytes:
        return self.objects[key]

    async def delete(self, tenant_id: str, key: str) -> None:
        self.deleted.append(key)
        self.objects.pop(key, None)


class _FakeGateway:
    async def embed(
        self,
        inputs: Sequence[str],
        *,
        model: str | None = None,
        cache_namespace: str | None = None,
    ) -> list[Embedding]:
        dims = get_settings().llm_embedding_dimensions
        return [Embedding(vector=[0.1] * dims, model="fake") for _ in inputs]


class _Seeded:
    def __init__(
        self,
        *,
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        alice: uuid.UUID,
        bob: uuid.UUID,
        carol: uuid.UUID,
        admin_a: uuid.UUID,
    ) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice = alice
        self.bob = bob
        self.carol = carol
        self.admin_a = admin_a


@pytest_asyncio.fixture
async def sessionmaker(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        monkeypatch.setattr(db_session, "_engine", engine)
        monkeypatch.setattr(db_session, "_sessionmaker", factory)
        async with factory() as seed:
            tenant_a = await TenantRepository(seed).create(name="Acme")
            tenant_b = await TenantRepository(seed).create(name="Globex")
            alice = await UserRepository(seed, tenant_a.id).create(
                email="alice@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            bob = await UserRepository(seed, tenant_a.id).create(
                email="bob@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            admin_a = await UserRepository(seed, tenant_a.id).create(
                email="admin@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.ADMIN],
            )
            carol = await UserRepository(seed, tenant_b.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.ADMIN],
            )
            await seed.commit()
        factory.seeded = _Seeded(  # type: ignore[attr-defined]
            tenant_a=tenant_a.id,
            tenant_b=tenant_b.id,
            alice=alice.id,
            bob=bob.id,
            carol=carol.id,
            admin_a=admin_a.id,
        )
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture(autouse=True)
def no_broker(monkeypatch: pytest.MonkeyPatch) -> list[tuple[uuid.UUID, uuid.UUID]]:
    calls: list[tuple[uuid.UUID, uuid.UUID]] = []
    monkeypatch.setattr(
        "app.tasks.enqueue_source_sync",
        lambda tid, sid: calls.append((tid, sid)),
    )
    monkeypatch.setattr(
        poll_module,
        "enqueue_source_sync",
        lambda tid, sid: calls.append((tid, sid)),
    )
    monkeypatch.setattr(
        "app.services.sources_service._dispatch_off_loop",
        lambda fn, *, name: fn(),
    )
    return calls


def _settings(*, lease_seconds: int = 900) -> Settings:
    return get_settings().model_copy(update={"connector_sync_lease_seconds": lease_seconds})


def _service(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    roles: tuple[Role, ...] = (Role.MEMBER,),
    sync_lease_seconds: int = 900,
) -> SourcesService:
    return SourcesService(
        session,
        tenant_id=tenant_id,
        owner_id=owner_id,
        roles=roles,
        object_store=_FakeObjectStore(),  # type: ignore[arg-type]
        audit=AuditSink(AuditEventRepository(session, tenant_id)),
        denials=denial_context(RecordingDurableAuditTransactions(), session, tenant_id, owner_id),
        request_id="req-898",
        source_ip="203.0.113.8",
        embedding_space_fingerprint=get_settings().embedding_space_fingerprint,
        sync_lease_seconds=sync_lease_seconds,
    )


async def _seed_source(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    source_type: str = "gdrive",
    status: SourceStatus = SourceStatus.SYNCING,
    auth_secret_ref: uuid.UUID | None = None,
    sync_lease_id: uuid.UUID | None = None,
    sync_lease_expires_at: datetime | None = None,
    updated_at: datetime | None = None,
    indexed_count: int = 0,
    sync_cursor: str | None = None,
) -> uuid.UUID:
    async with sessionmaker() as session:
        collection = await CollectionRepository(session, tenant_id).create(
            owner_id=owner_id,
            name=f"{source_type}-backing",
            description="test",
        )
        config: dict[str, object] = (
            {"url": f"http://{_PUBLIC}/page", "mode": "page", "collection_id": str(collection.id)}
            if source_type == "web"
            else {"mode": "my_drive", "collection_id": str(collection.id)}
        )
        src = await SourceRepository(session, tenant_id).create(
            owner_id=owner_id,
            type=source_type,
            config=config,
            status=status,
        )
        values: dict[str, object] = {
            "auth_secret_ref": auth_secret_ref,
            "sync_lease_id": sync_lease_id,
            "sync_lease_expires_at": sync_lease_expires_at,
            "indexed_count": indexed_count,
            "sync_cursor": sync_cursor,
        }
        if updated_at is not None:
            values["updated_at"] = updated_at
        await session.execute(
            update(models.Source).where(models.Source.id == src.id).values(**values)
        )
        await session.commit()
        return src.id


async def _fetch_row(
    sessionmaker: async_sessionmaker[AsyncSession], source_id: uuid.UUID
) -> models.Source:
    async with sessionmaker() as session:
        return (
            await session.execute(select(models.Source).where(models.Source.id == source_id))
        ).scalar_one()


async def _audit_events(
    sessionmaker: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, action: str
) -> list[models.AuditEvent]:
    async with sessionmaker() as session:
        return list(
            (
                await session.execute(
                    select(models.AuditEvent).where(
                        models.AuditEvent.tenant_id == tenant_id,
                        models.AuditEvent.action == action,
                    )
                )
            )
            .scalars()
            .all()
        )


# --- Pure domain policy (zero mocks) ----------------------------------------


def test_source_is_sync_stale_policy() -> None:
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)

    def _make(
        *,
        status: SourceStatus,
        lease_id: uuid.UUID | None = None,
        lease_expires_at: datetime | None = None,
        updated_at: datetime = now,
    ) -> Source:
        return Source(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            owner_id=uuid.uuid4(),
            type="gdrive",
            config={"mode": "my_drive"},
            status=status,
            indexed_count=0,
            last_synced_at=None,
            last_error=None,
            created_at=now - timedelta(hours=2),
            updated_at=updated_at,
            sync_lease_id=lease_id,
            sync_lease_expires_at=lease_expires_at,
        )

    # Non-syncing statuses are never stale.
    for resting in (
        SourceStatus.PENDING_AUTH,
        SourceStatus.PENDING,
        SourceStatus.READY,
        SourceStatus.ERROR,
    ):
        assert not _make(
            status=resting,
            lease_id=uuid.uuid4(),
            lease_expires_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=5),
        ).is_sync_stale(now=now, lease_seconds=900)

    # Active lease in the future -> NOT stale.
    assert not _make(
        status=SourceStatus.SYNCING,
        lease_id=uuid.uuid4(),
        lease_expires_at=now + timedelta(seconds=1),
    ).is_sync_stale(now=now, lease_seconds=900)

    # Expired lease (at or before now) -> STALE.
    assert _make(
        status=SourceStatus.SYNCING,
        lease_id=uuid.uuid4(),
        lease_expires_at=now,
    ).is_sync_stale(now=now, lease_seconds=900)
    assert _make(
        status=SourceStatus.SYNCING,
        lease_id=uuid.uuid4(),
        lease_expires_at=now - timedelta(seconds=30),
    ).is_sync_stale(now=now, lease_seconds=900)

    # Corrupted lease without expiry -> STALE.
    assert _make(
        status=SourceStatus.SYNCING,
        lease_id=uuid.uuid4(),
        lease_expires_at=None,
    ).is_sync_stale(now=now, lease_seconds=900)

    # Unclaimed manual resync still within lease window -> NOT stale.
    assert not _make(
        status=SourceStatus.SYNCING,
        lease_id=None,
        updated_at=now - timedelta(seconds=60),
    ).is_sync_stale(now=now, lease_seconds=900)

    # Unclaimed manual resync past lease window (dropped broker message) -> STALE.
    assert _make(
        status=SourceStatus.SYNCING,
        lease_id=None,
        updated_at=now - timedelta(seconds=900),
    ).is_sync_stale(now=now, lease_seconds=900)

    # Naive SQLite datetimes normalize cleanly to UTC without TypeError.
    naive_past = datetime(2026, 12, 12, 11, 59, 0)
    assert _make(
        status=SourceStatus.SYNCING,
        lease_id=uuid.uuid4(),
        lease_expires_at=naive_past,
    ).is_sync_stale(now=now, lease_seconds=900)


# --- Periodic poll + reaper recovery ----------------------------------------


async def test_crashed_managed_source_with_expired_lease_is_reaped_audited_and_polled(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:
    """Primary #898 regression: crashed worker with expired lease is picked up by next poll."""
    dead_lease = uuid.uuid4()
    source_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="gdrive",
        status=SourceStatus.SYNCING,
        auth_secret_ref=uuid.uuid4(),
        sync_lease_id=dead_lease,
        sync_lease_expires_at=datetime.now(UTC) - timedelta(seconds=60),
        indexed_count=7,
        sync_cursor="cur-5",
    )

    enqueued_count = await poll_module._poll_all(_settings())
    assert enqueued_count == 1
    assert no_broker == [(seeded.tenant_a, source_id)]

    row = await _fetch_row(sessionmaker, source_id)
    assert row.status == SourceStatus.ERROR.value
    assert row.last_error == STALE_SYNC_ERROR
    assert row.sync_lease_id is None
    assert row.sync_lease_expires_at is None
    # Retained sync state is preserved (never clobbered by recovery).
    assert row.indexed_count == 7
    assert row.sync_cursor == "cur-5"

    # INV-6: recovery emits a tenant-scoped audit event with the sanitized reason.
    events = await _audit_events(sessionmaker, seeded.tenant_a, AuditAction.SOURCE_SYNCED.value)
    assert len(events) == 1
    assert events[0].outcome == AuditOutcome.ERROR.value
    assert events[0].resource_id == str(source_id)
    assert events[0].event_metadata["reason"] == STALE_SYNC_REASON
    assert events[0].event_metadata["type"] == "gdrive"

    # Idempotency: a second reaper sweep does not double-audit.
    reaped_again = await poll_module.reap_stale_syncs_async(_settings())
    assert reaped_again == 0
    events_after = await _audit_events(
        sessionmaker, seeded.tenant_a, AuditAction.SOURCE_SYNCED.value
    )
    assert len(events_after) == 1


async def test_active_syncing_sources_are_untouched_by_reaper_poll_and_manual_resync(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:
    live_lease = uuid.uuid4()
    managed_live = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="gdrive",
        status=SourceStatus.SYNCING,
        auth_secret_ref=uuid.uuid4(),
        sync_lease_id=live_lease,
        sync_lease_expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    web_fresh = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        auth_secret_ref=None,
        sync_lease_id=None,
        sync_lease_expires_at=None,
        updated_at=datetime.now(UTC),
    )

    assert await poll_module.reap_stale_syncs_async(_settings()) == 0
    assert await poll_module._poll_all(_settings()) == 0
    assert no_broker == []

    managed_row = await _fetch_row(sessionmaker, managed_live)
    assert managed_row.status == SourceStatus.SYNCING.value
    assert managed_row.sync_lease_id == live_lease
    assert managed_row.last_error is None

    web_row = await _fetch_row(sessionmaker, web_fresh)
    assert web_row.status == SourceStatus.SYNCING.value
    assert web_row.last_error is None

    # Manual resync on both active/fresh sources remains an idempotent no-op.
    async with sessionmaker() as session:
        res_managed = await _service(
            session, tenant_id=seeded.tenant_a, owner_id=seeded.admin_a, roles=(Role.ADMIN,)
        ).resync(managed_live)
        res_web = await _service(
            session, tenant_id=seeded.tenant_a, owner_id=seeded.alice, roles=(Role.MEMBER,)
        ).resync(web_fresh)
        await session.commit()
    assert res_managed is not None and res_managed[1] is False
    assert res_web is not None and res_web[1] is False
    assert no_broker == []
    assert await _audit_events(sessionmaker, seeded.tenant_a, AuditAction.SOURCE_SYNCED.value) == []


async def test_crashed_web_source_is_reaped_to_error_without_poll_enqueue(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:
    web_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        auth_secret_ref=None,
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=datetime.now(UTC) - timedelta(minutes=2),
    )

    # _poll_all reaps stale web sources to ERROR, but does NOT periodically poll web sources.
    assert await poll_module._poll_all(_settings()) == 0
    assert no_broker == []

    row = await _fetch_row(sessionmaker, web_id)
    assert row.status == SourceStatus.ERROR.value
    assert row.last_error == STALE_SYNC_ERROR
    assert row.sync_lease_id is None

    events = await _audit_events(sessionmaker, seeded.tenant_a, AuditAction.SOURCE_SYNCED.value)
    assert len(events) == 1
    assert events[0].outcome == AuditOutcome.ERROR.value
    assert events[0].event_metadata["reason"] == STALE_SYNC_REASON


async def test_list_connected_pollable_includes_stale_syncing_and_skips_live_syncing(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    now = datetime.now(UTC)
    stale_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="gdrive",
        status=SourceStatus.SYNCING,
        auth_secret_ref=uuid.uuid4(),
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=now - timedelta(seconds=10),
    )
    await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="gdrive",
        status=SourceStatus.SYNCING,
        auth_secret_ref=uuid.uuid4(),
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=now + timedelta(minutes=10),
    )
    await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        auth_secret_ref=None,
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=now - timedelta(seconds=10),
    )

    async with sessionmaker() as session:
        await bind_bypass(session)
        pairs = await SourceReconcileRepository(session).list_connected_pollable(
            now=now, stale_before=now - timedelta(seconds=900)
        )
    assert pairs == [(seeded.tenant_a, stale_id)]


# --- Manual resync recovery -------------------------------------------------


async def test_manual_resync_reclaims_stale_syncing_source_and_audits(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:
    dead_lease = uuid.uuid4()
    source_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        sync_lease_id=dead_lease,
        sync_lease_expires_at=datetime.now(UTC) - timedelta(seconds=30),
    )

    async with sessionmaker() as session:
        result = await _service(session, tenant_id=seeded.tenant_a, owner_id=seeded.alice).resync(
            source_id
        )
        await session.commit()

    assert result is not None
    updated, enqueued = result
    assert enqueued is True
    assert updated.status == SourceStatus.SYNCING
    assert no_broker == [(seeded.tenant_a, source_id)]

    # Dead lease was cleared, breaking the crashed worker's fence (#476).
    row = await _fetch_row(sessionmaker, source_id)
    assert row.sync_lease_id is None
    assert row.sync_lease_expires_at is None
    async with sessionmaker() as session:
        assert (
            await SourceRepository(session, seeded.tenant_a).renew_sync_lease(
                source_id, dead_lease, expires_at=datetime.now(UTC) + timedelta(minutes=5)
            )
            is False
        )

    # Audit event records user-initiated stale recovery (INV-6).
    events = await _audit_events(sessionmaker, seeded.tenant_a, AuditAction.SOURCE_SYNCED.value)
    assert len(events) == 1
    assert events[0].outcome == AuditOutcome.ALLOWED.value
    assert events[0].event_metadata["reason"] == STALE_SYNC_REASON
    assert events[0].event_metadata["stale_sync_recovered"] is True

    # Immediate follow-up manual resync is now a fresh no-op (200) — no double enqueue.
    no_broker.clear()
    async with sessionmaker() as session:
        second = await _service(session, tenant_id=seeded.tenant_a, owner_id=seeded.alice).resync(
            source_id
        )
        await session.commit()
    assert second is not None and second[1] is False
    assert no_broker == []


async def test_manual_resync_reclaims_stale_unclaimed_syncing_source(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:
    """A manual resync whose broker publish was lost becomes reclaimable past the lease window."""
    source_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        sync_lease_id=None,
        sync_lease_expires_at=None,
        updated_at=datetime.now(UTC) - timedelta(hours=2),
    )

    async with sessionmaker() as session:
        result = await _service(session, tenant_id=seeded.tenant_a, owner_id=seeded.alice).resync(
            source_id
        )
        await session.commit()

    assert result is not None
    updated, enqueued = result
    assert enqueued is True
    assert updated.status == SourceStatus.SYNCING
    assert no_broker == [(seeded.tenant_a, source_id)]


async def test_manual_resync_stale_syncing_respects_embedding_admission_gate(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:
    from app.ingestion.contract import (
        mark_embedding_contract_invalid,
        mark_embedding_contract_valid,
    )

    dead_lease = uuid.uuid4()
    source_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        sync_lease_id=dead_lease,
        sync_lease_expires_at=datetime.now(UTC) - timedelta(seconds=30),
    )
    mark_embedding_contract_invalid("embedding_dimension_mismatch")
    try:
        async with sessionmaker() as session:
            with pytest.raises(DependencyError):
                await _service(session, tenant_id=seeded.tenant_a, owner_id=seeded.alice).resync(
                    source_id
                )
    finally:
        mark_embedding_contract_valid(get_settings().embedding_space_fingerprint)

    row = await _fetch_row(sessionmaker, source_id)
    assert row.sync_lease_id == dead_lease
    assert no_broker == []


# --- HTTP API end-to-end ----------------------------------------------------


@pytest.fixture
def api_app(sessionmaker: async_sessionmaker[AsyncSession]) -> Iterator[FastAPI]:
    from app.main import create_app

    app = create_app()
    store = _FakeObjectStore()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[get_object_store_dep] = lambda: store
    yield app
    app.dependency_overrides.clear()


async def test_api_resync_returns_202_for_stale_syncing_and_200_for_live_syncing(
    api_app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:
    stale_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    live_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    transport = ASGITransport(app=api_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        login = await client.post(
            "/api/v1/auth/login", json={"email": "alice@acme.test", "password": _PASSWORD}
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        # Live syncing -> 200 no-op
        live_resp = await client.post(f"/api/v1/sources/{live_id}/sync", headers=headers)
        assert live_resp.status_code == 200
        assert no_broker == []

        # Stale syncing -> 202 reclaimed + enqueued
        stale_resp = await client.post(f"/api/v1/sources/{stale_id}/sync", headers=headers)
        assert stale_resp.status_code == 202
        assert stale_resp.json()["status"] == "syncing"
        assert no_broker == [(seeded.tenant_a, stale_id)]

        # Immediate repeat -> 200 no-op
        repeat_resp = await client.post(f"/api/v1/sources/{stale_id}/sync", headers=headers)
        assert repeat_resp.status_code == 200


# --- Tenant isolation & authorization negatives (INV-1 / INV-2 / INV-5) -----


async def test_recovery_preserves_tenant_isolation_and_authz_invariants(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
) -> None:
    now = datetime.now(UTC)
    stale_a_web = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=now - timedelta(minutes=2),
    )
    stale_a_managed = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="gdrive",
        status=SourceStatus.SYNCING,
        auth_secret_ref=uuid.uuid4(),
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=now - timedelta(minutes=2),
    )
    live_b = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_b,
        owner_id=seeded.carol,
        source_type="gdrive",
        status=SourceStatus.SYNCING,
        auth_secret_ref=uuid.uuid4(),
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=now + timedelta(minutes=10),
    )
    stale_b = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_b,
        owner_id=seeded.carol,
        source_type="gdrive",
        status=SourceStatus.SYNCING,
        auth_secret_ref=uuid.uuid4(),
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=now - timedelta(minutes=2),
    )

    # INV-1: Tenant B repository cannot recover or reclaim Tenant A's stale source.
    async with sessionmaker() as session:
        repo_b = SourceRepository(session, seeded.tenant_b)
        assert (
            await repo_b.recover_stale_syncing(
                stale_a_web,
                now=now,
                stale_before=now - timedelta(seconds=900),
                last_error=STALE_SYNC_ERROR,
            )
            is None
        )
        assert (
            await repo_b.reclaim_stale_syncing(
                stale_a_web,
                now=now,
                stale_before=now - timedelta(seconds=900),
            )
            is None
        )
        # INV-1: Tenant B service gets None (-> 404) on Tenant A's stale source.
        assert (
            await _service(
                session, tenant_id=seeded.tenant_b, owner_id=seeded.carol, roles=(Role.ADMIN,)
            ).resync(stale_a_web)
            is None
        )
        # INV-2: Same-tenant non-owner (Bob) gets None (-> 404) on Alice's stale web source.
        assert (
            await _service(
                session, tenant_id=seeded.tenant_a, owner_id=seeded.bob, roles=(Role.MEMBER,)
            ).resync(stale_a_web)
            is None
        )
        # INV-5: Non-admin (Alice) gets ForbiddenError (-> 403) on stale managed source.
        with pytest.raises(ForbiddenError):
            await _service(
                session, tenant_id=seeded.tenant_a, owner_id=seeded.alice, roles=(Role.MEMBER,)
            ).resync(stale_a_managed)
        await session.commit()

    assert no_broker == []

    # Cross-tenant reaper recovers each tenant's stale rows into its OWN audit stream only.
    reaped = await poll_module.reap_stale_syncs_async(_settings(), now=now)
    assert reaped == 3

    assert (await _fetch_row(sessionmaker, stale_a_web)).status == SourceStatus.ERROR.value
    assert (await _fetch_row(sessionmaker, stale_a_managed)).status == SourceStatus.ERROR.value
    assert (await _fetch_row(sessionmaker, stale_b)).status == SourceStatus.ERROR.value
    assert (await _fetch_row(sessionmaker, live_b)).status == SourceStatus.SYNCING.value

    events_a = await _audit_events(sessionmaker, seeded.tenant_a, AuditAction.SOURCE_SYNCED.value)
    events_b = await _audit_events(sessionmaker, seeded.tenant_b, AuditAction.SOURCE_SYNCED.value)
    assert {e.resource_id for e in events_a} == {str(stale_a_web), str(stale_a_managed)}
    assert {e.resource_id for e in events_b} == {str(stale_b)}


# --- End-to-end crash -> poll -> sync_source_async recovery -----------------


async def test_crashed_run_recovers_to_ready_on_next_poll_and_sync_run(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: crashed source with expired lease -> poll enqueues -> worker finishes READY."""
    source_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="gdrive",
        status=SourceStatus.SYNCING,
        auth_secret_ref=uuid.uuid4(),
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=datetime.now(UTC) - timedelta(seconds=30),
    )

    enqueued = await poll_module._poll_all(_settings())
    assert enqueued == 1
    assert no_broker == [(seeded.tenant_a, source_id)]

    # Now drive the enqueued sync task to completion with a minimal fake connector.
    class _StubConnector:
        name = "gdrive"

        async def sync(self, source: Source, run: ConnectorRun) -> FullSyncResult:
            return FullSyncResult(
                docs=(
                    FetchedDoc(
                        url="https://drive.google.com/file/d/1",
                        title="Recovered Doc",
                        text="Content recovered after worker crash.",
                        external_id="file-1",
                    ),
                ),
                baseline_cursor="cur-recovered",
            )

    monkeypatch.setattr(sync_source_module, "get_connector", lambda _name: _StubConnector())
    monkeypatch.setattr(sync_source_module, "get_map_acl", lambda _c: None)
    monkeypatch.setattr(sync_source_module, "get_oauth_spec", lambda _c: None)
    monkeypatch.setattr(sync_source_module, "get_fetch_changes", lambda _c: None)
    # Keep search-index sync offline.
    ingest_module = import_module("app.tasks.ingest")

    async def _noop_index(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(superseded=False)

    monkeypatch.setattr(sync_source_module, "sync_document_index_async", _noop_index)
    monkeypatch.setattr(ingest_module, "sync_document_index_async", _noop_index)
    monkeypatch.setattr(index_sync_module, "sync_document_index_async", _noop_index)

    tenant_id, queued_source_id = no_broker[0]
    result = await sync_source_module.sync_source_async(
        tenant_id,
        queued_source_id,
        settings=_settings(),
        object_store=_FakeObjectStore(),  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    assert result.status is SourceStatus.READY
    assert result.indexed_count == 1
    row = await _fetch_row(sessionmaker, source_id)
    assert row.status == SourceStatus.READY.value
    assert row.last_error is None
    assert row.sync_lease_id is None
    assert row.sync_cursor == "cur-recovered"


async def test_reap_stale_sync_loses_cas_when_worker_renewed_lease(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    """Racing heartbeat renewal wins over stale-sync reaper (no overwrite, no audit)."""
    now = datetime.now(UTC)
    live_lease = uuid.uuid4()
    source_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="gdrive",
        status=SourceStatus.SYNCING,
        auth_secret_ref=uuid.uuid4(),
        sync_lease_id=live_lease,
        sync_lease_expires_at=now + timedelta(minutes=5),
    )
    async with sessionmaker() as session:
        did_reap = await reap_stale_sync(
            session,
            tenant_id=seeded.tenant_a,
            source_id=source_id,
            now=now,
            stale_before=now - timedelta(seconds=900),
        )
        await session.commit()

    assert did_reap is False
    row = await _fetch_row(sessionmaker, source_id)
    assert row.status == SourceStatus.SYNCING.value
    assert row.sync_lease_id == live_lease
    assert row.last_error is None
    assert await _audit_events(sessionmaker, seeded.tenant_a, AuditAction.SOURCE_SYNCED.value) == []


async def test_manual_resync_yields_noop_if_cas_loses_to_concurrent_renewal(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    no_broker: list[tuple[uuid.UUID, uuid.UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a live worker renews between read and CAS, manual resync falls back to 200 no-op."""
    source_id = await _seed_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice,
        source_type="web",
        status=SourceStatus.SYNCING,
        sync_lease_id=uuid.uuid4(),
        sync_lease_expires_at=datetime.now(UTC) - timedelta(seconds=30),
    )

    async def _lost_cas(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(SourceRepository, "reclaim_stale_syncing", _lost_cas)
    async with sessionmaker() as session:
        result = await _service(session, tenant_id=seeded.tenant_a, owner_id=seeded.alice).resync(
            source_id
        )
        await session.commit()

    assert result is not None
    _current, enqueued = result
    assert enqueued is False
    assert no_broker == []
    assert await _audit_events(sessionmaker, seeded.tenant_a, AuditAction.SOURCE_SYNCED.value) == []

"""Index-sync write-path tests (ADR-0010 §5, epic #189 slice 2 / #191).

Offline throughout (in-memory SQLite + a fake store): the engine round-trip
itself is proven live in ``test_search_store.py``; these tests prove the
**wiring** — that every mutation path converges the index on Postgres:

* the sync core replaces (delete → upsert) a live document's chunk docs, and
  deletes when the document is gone or empty — idempotent by construction;
* ingestion dual-writes (a ``ready`` document is indexed) and an engine fault
  fails the run as a retryable :class:`IngestionError` (retry as a unit);
* the request-path deletion hooks (documents / collections services) enqueue
  the sync **after commit** through the single ``tasks.enqueue_index_sync``
  seam;
* the backfill (``reindex_tenant``) sweeps exactly one tenant's documents
  through the same core (idempotent, keyset-resumable).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import ClassVar

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.db.session as db_session
from app.core.config import Settings
from app.core.errors import DependencyError, NotFoundError
from app.db.repositories import (
    AuditEventRepository,
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import DocumentStatus, Role
from app.domain.llm import Embedding
from app.search import IndexedChunk
from app.search.reindex import reindex_tenant
from app.services.audit import AuditSink
from app.services.collections_service import CollectionsService
from app.services.document_service import DocumentService
from app.tasks.index_sync import sync_document_index_async
from app.tasks.ingest import IngestionError, ingest_document_async
from tests._audit_helpers import (
    RecordingDurableAuditTransactions,
    denial_context,
)
from tests._db_helpers import copy_sqlite_schema

# Importing models registers them on Base.metadata for create_all.
import app.db.models  # noqa: F401  isort: skip

_DIM = 8


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "DATABASE_URL": "sqlite+aiosqlite://",
        "REDIS_URL": "redis://localhost:6379/0",
        "CELERY_BROKER_URL": "redis://localhost:6379/1",
        "CELERY_RESULT_BACKEND": "redis://localhost:6379/2",
        "S3_ENDPOINT_URL": "http://localhost:9000",
        "S3_ACCESS_KEY": "k",
        "S3_SECRET_KEY": "s",
        "S3_BUCKET": "b",
        "OPENROUTER_API_KEY": "",
        "LLM_EMBEDDING_DIMENSIONS": str(_DIM),
        **overrides,
    }
    return Settings(**base)  # type: ignore[arg-type]


# --- Fakes -------------------------------------------------------------------


class _FakeIndexStore:
    """Records the store calls the write path makes; injectable failure."""

    instances: ClassVar[list[_FakeIndexStore]] = []

    def __init__(self) -> None:
        self.ensured = 0
        self.refreshes = 0
        self.upserts: list[list[IndexedChunk]] = []
        self.deletes: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.deleted_generations: list[tuple[uuid.UUID, uuid.UUID, int]] = []
        self.deleted_older_generations: list[tuple[uuid.UUID, uuid.UUID, int]] = []
        self.closed = False
        self.fail_upsert: Exception | None = None
        type(self).instances.append(self)

    @classmethod
    def from_settings(cls, settings: Settings) -> _FakeIndexStore:
        return cls()

    async def ensure_index(self) -> None:
        self.ensured += 1

    async def upsert_chunks(self, chunks: Sequence[IndexedChunk], *, refresh: bool = False) -> None:
        if self.fail_upsert is not None:
            raise self.fail_upsert
        self.upserts.append(list(chunks))

    async def delete_document(
        self, *, tenant_id: uuid.UUID, document_id: uuid.UUID, refresh: bool = False
    ) -> None:
        self.deletes.append((tenant_id, document_id))

    async def delete_document_generation(
        self,
        *,
        tenant_id: uuid.UUID,
        document_id: uuid.UUID,
        ingestion_attempt: int,
        refresh: bool = False,
    ) -> None:
        self.deleted_generations.append((tenant_id, document_id, ingestion_attempt))

    async def delete_older_document_generations(
        self,
        *,
        tenant_id: uuid.UUID,
        document_id: uuid.UUID,
        ingestion_attempt: int,
        refresh: bool = False,
    ) -> None:
        self.deleted_older_generations.append((tenant_id, document_id, ingestion_attempt))

    async def refresh_index(self) -> None:
        self.refreshes += 1

    async def aclose(self) -> None:
        self.closed = True


class _FakeObjectStore:
    """Minimal object store: get() returns seeded bytes, delete() records."""

    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], bytes] = {}
        self.deleted: list[tuple[str, str]] = []

    def put(self, tenant_id: str, key: str, data: bytes) -> None:
        self._objects[(tenant_id, key)] = data

    async def get(self, tenant_id: str, key: str) -> bytes:
        try:
            return self._objects[(tenant_id, key)]
        except KeyError as exc:
            raise NotFoundError("object not found", code="object_not_found") from exc

    async def delete(self, tenant_id: str, key: str) -> None:
        self.deleted.append((tenant_id, key))


class _FakeGateway:
    """Deterministic embeddings, no network."""

    async def embed(
        self,
        inputs: Sequence[str],
        *,
        model: str | None = None,
        cache_namespace: str | None = None,
    ) -> list[Embedding]:
        return [Embedding(vector=[1.0] * _DIM, model="fake") for _ in inputs]


# --- SQLite-backed session_scope override (the ingestion-task test pattern) --


@pytest_asyncio.fixture
async def sqlite_engine() -> AsyncIterator[None]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(copy_sqlite_schema)
    prev_engine = db_session._engine
    prev_maker = db_session._sessionmaker
    db_session._engine = engine
    db_session._sessionmaker = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield
    finally:
        db_session._engine = prev_engine
        db_session._sessionmaker = prev_maker
        await engine.dispose()


async def _seed(
    *,
    chunk_texts: list[str],
    with_embedding: bool = True,
    status: DocumentStatus = DocumentStatus.READY,
    embedding_fingerprint: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Tenant + user + collection + doc (+chunks); returns their ids."""
    async with db_session.session_scope() as session:
        tenant = await TenantRepository(session).create(name="Acme")
        user = await UserRepository(session, tenant.id).create(
            email=f"{uuid.uuid4().hex[:8]}@acme.test", password_hash="h", roles=[Role.MEMBER]
        )
        coll = await CollectionRepository(session, tenant.id).create(owner_id=user.id, name="c")
        doc = await DocumentRepository(session, tenant.id).create(
            owner_id=user.id,
            collection_id=coll.id,
            filename="f.txt",
            mime_type="text/plain",
            size_bytes=1,
            storage_key="k",
            acl_enforced=False,
            status=status,
        )
        offset = 0
        inputs: list[ChunkInput] = []
        for text in chunk_texts:
            inputs.append(
                ChunkInput(
                    text=text,
                    char_start=offset,
                    char_end=offset + len(text),
                    embedding=[0.5] * _DIM if with_embedding else None,
                    embedding_fingerprint=(
                        embedding_fingerprint or _settings().embedding_space_fingerprint
                    ),
                )
            )
            offset += len(text)
        await ChunkRepository(session, tenant.id).replace_for_document(doc.id, inputs)
    return tenant.id, user.id, coll.id, doc.id


# --- The sync core: converge the index on Postgres ----------------------------


async def test_sync_replaces_live_document_chunks(sqlite_engine: None) -> None:
    """Live doc: delete-then-upsert with owner/collection/vector/span intact."""
    tenant_id, user_id, coll_id, doc_id = await _seed(chunk_texts=["alpha", "beta"])
    store = _FakeIndexStore()

    result = await sync_document_index_async(tenant_id, doc_id, settings=_settings(), store=store)

    assert result.indexed_count == 2 and result.deleted is False
    assert store.ensured == 1
    assert store.deletes == []
    assert store.deleted_generations == [(tenant_id, doc_id, 0)]
    [batch] = store.upserts
    assert [c.text for c in batch] == ["alpha", "beta"]
    first = batch[0]
    assert first.tenant_id == tenant_id
    assert first.owner_id == user_id
    assert first.collection_id == coll_id
    assert first.document_id == doc_id
    assert first.embedding == tuple([0.5] * _DIM)
    assert (first.char_start, first.char_end) == (0, 5)
    assert store.closed is False  # injected store is caller-owned


async def test_sync_missing_document_deletes_only(sqlite_engine: None) -> None:
    tenant_id, _, _, _ = await _seed(chunk_texts=["x"])
    ghost = uuid.uuid4()
    store = _FakeIndexStore()

    result = await sync_document_index_async(tenant_id, ghost, settings=_settings(), store=store)

    assert result.deleted is True and result.indexed_count == 0
    assert store.deletes == [(tenant_id, ghost)]
    assert store.upserts == []


async def test_sync_chunkless_document_deletes_only(sqlite_engine: None) -> None:
    tenant_id, _, _, doc_id = await _seed(chunk_texts=[])
    store = _FakeIndexStore()

    result = await sync_document_index_async(tenant_id, doc_id, settings=_settings(), store=store)

    assert result.deleted is True
    assert store.deletes == []
    assert store.deleted_generations == [(tenant_id, doc_id, 0)]
    assert store.upserts == []


@pytest.mark.parametrize("status", [DocumentStatus.PROCESSING, DocumentStatus.FAILED])
async def test_generic_reindex_does_not_publish_non_ready_document_generations(
    sqlite_engine: None, status: DocumentStatus
) -> None:
    """R1-002: repair cannot make a Processing/Failed document retrievable."""

    tenant_id, _, _, document_id = await _seed(chunk_texts=["hidden"], status=status)
    store = _FakeIndexStore()

    result = await sync_document_index_async(
        tenant_id, document_id, settings=_settings(), store=store
    )

    assert result.deleted is True
    assert store.deletes == []
    # Processing can become Ready in this same attempt during engine I/O.
    # Its publisher owns current-generation cleanup; Failed remains removable.
    assert store.deleted_generations == (
        [] if status is DocumentStatus.PROCESSING else [(tenant_id, document_id, 0)]
    )
    assert store.deleted_older_generations == [(tenant_id, document_id, 0)]
    assert store.upserts == []


async def test_generic_reindex_removes_foreign_embedding_space(
    sqlite_engine: None,
) -> None:
    """R1-006: equal-width chunks from another model remain absent until re-embedded."""

    tenant_id, _, _, document_id = await _seed(
        chunk_texts=["foreign coordinate space"], embedding_fingerprint="f" * 64
    )
    store = _FakeIndexStore()

    result = await sync_document_index_async(
        tenant_id, document_id, settings=_settings(), store=store
    )

    assert result.deleted is True
    assert store.deletes == []
    assert store.deleted_generations == [(tenant_id, document_id, 0)]
    assert store.upserts == []


async def test_generic_reindex_cannot_delete_a_concurrent_ready_generation(
    sqlite_engine: None,
) -> None:
    """R1-002: a stale repair snapshot never deletes replacement attempt N+1."""

    settings = _settings()
    tenant_id, _, _, document_id = await _seed(chunk_texts=["old generation"])

    class _ReplacementRaceStore(_FakeIndexStore):
        def __init__(self) -> None:
            super().__init__()
            self.generations = {0}

        async def ensure_index(self) -> None:
            await super().ensure_index()
            # The generic repair already read Ready attempt 0. Publish attempt 1
            # before it performs any cleanup, exactly modelling the destructive
            # delete-all replacement race from R1-002.
            async with db_session.tenant_session_scope(tenant_id) as session:
                newer = await DocumentRepository(session, tenant_id).begin_ingestion(document_id)
                assert newer is not None
                replacement = await ChunkRepository(session, tenant_id).replace_for_ingestion(
                    document_id,
                    [
                        ChunkInput(
                            text="new generation",
                            char_start=0,
                            char_end=14,
                            embedding=[0.75] * _DIM,
                            embedding_fingerprint=settings.embedding_space_fingerprint,
                        )
                    ],
                    expected_attempt=newer.ingestion_attempts,
                    embedding_fingerprint=settings.embedding_space_fingerprint,
                )
                assert replacement is not None
                newer_attempt = newer.ingestion_attempts
            self.generations.add(newer_attempt)
            async with db_session.tenant_session_scope(tenant_id) as session:
                ready = await DocumentRepository(session, tenant_id).mark_ingestion_ready(
                    document_id, expected_attempt=newer_attempt
                )
                assert ready is not None

        async def delete_document(
            self,
            *,
            tenant_id: uuid.UUID,
            document_id: uuid.UUID,
            refresh: bool = False,
        ) -> None:
            await super().delete_document(
                tenant_id=tenant_id, document_id=document_id, refresh=refresh
            )
            self.generations.clear()

        async def delete_document_generation(
            self,
            *,
            tenant_id: uuid.UUID,
            document_id: uuid.UUID,
            ingestion_attempt: int,
            refresh: bool = False,
        ) -> None:
            await super().delete_document_generation(
                tenant_id=tenant_id,
                document_id=document_id,
                ingestion_attempt=ingestion_attempt,
                refresh=refresh,
            )
            self.generations.discard(ingestion_attempt)

        async def delete_older_document_generations(
            self,
            *,
            tenant_id: uuid.UUID,
            document_id: uuid.UUID,
            ingestion_attempt: int,
            refresh: bool = False,
        ) -> None:
            await super().delete_older_document_generations(
                tenant_id=tenant_id,
                document_id=document_id,
                ingestion_attempt=ingestion_attempt,
                refresh=refresh,
            )
            self.generations = {
                attempt for attempt in self.generations if attempt >= ingestion_attempt
            }

        async def upsert_chunks(
            self, chunks: Sequence[IndexedChunk], *, refresh: bool = False
        ) -> None:
            await super().upsert_chunks(chunks, refresh=refresh)
            self.generations.update(chunk.ingestion_attempt for chunk in chunks)

    store = _ReplacementRaceStore()
    await sync_document_index_async(tenant_id, document_id, settings=settings, store=store)

    async with db_session.tenant_session_scope(tenant_id) as session:
        document = await DocumentRepository(session, tenant_id).get(document_id)
    assert document is not None
    assert document.status is DocumentStatus.READY
    assert document.ingestion_attempts == 1
    assert store.generations == {1}
    assert store.deletes == []


# --- Ingestion dual-write (ADR-0010 §5) ---------------------------------------


async def test_ingest_dual_writes_to_the_index(sqlite_engine: None) -> None:
    """A document that reports `ready` is indexed — dual-write on the ingest path."""
    tenant_id, _, _, doc_id = await _seed(chunk_texts=[])
    objects = _FakeObjectStore()
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(doc_id)
        assert doc is not None
        objects.put(str(tenant_id), doc.storage_key, b"hello indexed world " * 20)
    store = _FakeIndexStore()

    result = await ingest_document_async(
        tenant_id,
        doc_id,
        settings=_settings(INGESTION_CHUNK_SIZE="120", INGESTION_CHUNK_OVERLAP="20"),
        object_store=objects,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
        search_store=store,  # type: ignore[arg-type]
    )

    assert result.status is DocumentStatus.READY and result.chunk_count > 0
    [batch] = store.upserts
    assert len(batch) == result.chunk_count
    assert all(c.embedding == tuple([1.0] * _DIM) for c in batch)


async def test_ingest_ready_waits_for_search_visible_current_generation(
    sqlite_engine: None,
) -> None:
    """R2-001: observing Ready permits one immediate, non-polling search.

    The fake models OpenSearch's refresh boundary explicitly: a bulk write is
    acknowledged immediately unless the caller requests ``refresh=wait_for``.
    The DB row must remain Processing while that visibility barrier is held,
    then one search immediately after Ready must find the current generation.
    """

    tenant_id, _, _, document_id = await _seed(chunk_texts=[])
    objects = _FakeObjectStore()
    async with db_session.session_scope() as session:
        document = await DocumentRepository(session, tenant_id).get(document_id)
        assert document is not None
        objects.put(str(tenant_id), document.storage_key, b"search-visible publication " * 20)

    class _VisibilityStore(_FakeIndexStore):
        def __init__(self) -> None:
            super().__init__()
            self.publication_started = asyncio.Event()
            self.allow_visibility = asyncio.Event()
            self.pending: set[tuple[uuid.UUID, int]] = set()
            self.searchable: set[tuple[uuid.UUID, int]] = set()
            self.search_calls = 0

        async def upsert_chunks(
            self,
            chunks: Sequence[IndexedChunk],
            *,
            refresh: bool | str = False,
        ) -> None:
            await super().upsert_chunks(chunks, refresh=bool(refresh))
            self.pending.update((chunk.document_id, chunk.ingestion_attempt) for chunk in chunks)

        async def delete_older_document_generations(
            self,
            *,
            tenant_id: uuid.UUID,
            document_id: uuid.UUID,
            ingestion_attempt: int,
            refresh: bool = False,
        ) -> None:
            await super().delete_older_document_generations(
                tenant_id=tenant_id,
                document_id=document_id,
                ingestion_attempt=ingestion_attempt,
                refresh=refresh,
            )
            self.pending = {
                item
                for item in self.pending
                if item[0] != document_id or item[1] >= ingestion_attempt
            }

        async def refresh_index(self) -> None:
            await super().refresh_index()
            self.publication_started.set()
            await self.allow_visibility.wait()
            self.searchable = set(self.pending)

        def search_once(self, target_document_id: uuid.UUID, attempt: int) -> bool:
            self.search_calls += 1
            return (target_document_id, attempt) in self.searchable

    store = _VisibilityStore()
    task = asyncio.create_task(
        ingest_document_async(
            tenant_id,
            document_id,
            settings=_settings(INGESTION_CHUNK_SIZE="120", INGESTION_CHUNK_OVERLAP="20"),
            object_store=objects,  # type: ignore[arg-type]
            gateway=_FakeGateway(),  # type: ignore[arg-type]
            search_store=store,  # type: ignore[arg-type]
        )
    )
    await store.publication_started.wait()
    try:
        # Let every non-refresh continuation run. Without a visibility barrier
        # the task reaches Ready; with ``wait_for`` it must still be suspended.
        await asyncio.sleep(0.01)
        assert task.done() is False
    finally:
        store.allow_visibility.set()
        result = await task

    assert result.status is DocumentStatus.READY
    async with db_session.session_scope() as session:
        ready = await DocumentRepository(session, tenant_id).get(document_id)
    assert ready is not None and ready.status is DocumentStatus.READY
    assert store.search_once(document_id, ready.ingestion_attempts) is True
    assert store.search_calls == 1


async def test_ingest_index_failure_is_retryable(sqlite_engine: None) -> None:
    """Engine down during ingest → IngestionError (Celery retries the unit)."""
    tenant_id, _, _, doc_id = await _seed(chunk_texts=[])
    objects = _FakeObjectStore()
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(doc_id)
        assert doc is not None
        objects.put(str(tenant_id), doc.storage_key, b"some text to chunk " * 20)
    store = _FakeIndexStore()
    store.fail_upsert = DependencyError("engine down", code="search_unavailable")

    with pytest.raises(IngestionError):
        await ingest_document_async(
            tenant_id,
            doc_id,
            settings=_settings(INGESTION_CHUNK_SIZE="120", INGESTION_CHUNK_OVERLAP="20"),
            object_store=objects,  # type: ignore[arg-type]
            gateway=_FakeGateway(),  # type: ignore[arg-type]
            search_store=store,  # type: ignore[arg-type]
        )

    async with db_session.session_scope() as session:
        document = await DocumentRepository(session, tenant_id).get(doc_id)
    assert document is not None
    assert document.status is DocumentStatus.FAILED
    assert store.deleted_generations == [(tenant_id, doc_id, 1)]
    assert store.upserts == []


async def test_superseded_attempt_never_publishes_or_deletes_newer_generation(
    sqlite_engine: None,
) -> None:
    """R1-001: a redelivered worker loses ownership before engine mutation."""

    settings = _settings()
    tenant_id, _, _, document_id = await _seed(chunk_texts=[])
    async with db_session.tenant_session_scope(tenant_id) as session:
        first = await DocumentRepository(session, tenant_id).begin_ingestion(document_id)
        assert first is not None
        persisted = await ChunkRepository(session, tenant_id).replace_for_ingestion(
            document_id,
            [
                ChunkInput(
                    text="first generation",
                    char_start=0,
                    char_end=16,
                    embedding=[0.1] * _DIM,
                    embedding_fingerprint=settings.embedding_space_fingerprint,
                )
            ],
            expected_attempt=first.ingestion_attempts,
            embedding_fingerprint=settings.embedding_space_fingerprint,
        )
        assert persisted is not None
    async with db_session.tenant_session_scope(tenant_id) as session:
        second = await DocumentRepository(session, tenant_id).begin_ingestion(document_id)
        assert second is not None

    store = _FakeIndexStore()
    result = await sync_document_index_async(
        tenant_id,
        document_id,
        settings=settings,
        store=store,
        expected_attempt=first.ingestion_attempts,
    )

    assert result.superseded is True
    assert store.ensured == 0
    assert store.deletes == []
    assert store.deleted_generations == []
    assert store.deleted_older_generations == []
    assert store.upserts == []


async def test_partial_publication_cleanup_is_exact_when_newer_attempt_races(
    sqlite_engine: None,
) -> None:
    """R1-001/R1-002: an old bulk failure cannot delete attempt N+1."""

    settings = _settings()
    tenant_id, _, _, document_id = await _seed(chunk_texts=[])
    async with db_session.tenant_session_scope(tenant_id) as session:
        first = await DocumentRepository(session, tenant_id).begin_ingestion(document_id)
        assert first is not None
        persisted = await ChunkRepository(session, tenant_id).replace_for_ingestion(
            document_id,
            [
                ChunkInput(
                    text="old publication",
                    char_start=0,
                    char_end=15,
                    embedding=[0.1] * _DIM,
                    embedding_fingerprint=settings.embedding_space_fingerprint,
                )
            ],
            expected_attempt=first.ingestion_attempts,
            embedding_fingerprint=settings.embedding_space_fingerprint,
        )
        assert persisted is not None

    class _RacingStore(_FakeIndexStore):
        async def upsert_chunks(
            self, chunks: Sequence[IndexedChunk], *, refresh: bool = False
        ) -> None:
            async with db_session.tenant_session_scope(tenant_id) as session:
                newer = await DocumentRepository(session, tenant_id).begin_ingestion(document_id)
                assert newer is not None
                replacement = await ChunkRepository(session, tenant_id).replace_for_ingestion(
                    document_id,
                    [
                        ChunkInput(
                            text="newer generation",
                            char_start=0,
                            char_end=16,
                            embedding=[0.2] * _DIM,
                            embedding_fingerprint=settings.embedding_space_fingerprint,
                        )
                    ],
                    expected_attempt=newer.ingestion_attempts,
                    embedding_fingerprint=settings.embedding_space_fingerprint,
                )
                assert replacement is not None
            raise DependencyError("partial bulk", code="search_index_error")

    store = _RacingStore()
    with pytest.raises(DependencyError):
        await sync_document_index_async(
            tenant_id,
            document_id,
            settings=settings,
            store=store,
            expected_attempt=first.ingestion_attempts,
            require_search_visibility=True,
        )

    assert store.deleted_generations == [(tenant_id, document_id, first.ingestion_attempts)]
    assert store.deleted_older_generations == []
    async with db_session.tenant_session_scope(tenant_id) as session:
        document = await DocumentRepository(session, tenant_id).get(document_id)
        chunks = await ChunkRepository(session, tenant_id).list_for_document(document_id)
        assert document is not None
        assert document.ingestion_attempts == first.ingestion_attempts + 1
        assert document.status is DocumentStatus.PROCESSING
        assert [chunk.text for chunk in chunks] == ["newer generation"]


# --- Request-path deletion hooks (after-commit, via the single enqueue seam) --


async def test_document_delete_enqueues_index_sync_after_commit(
    sqlite_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, user_id, _, doc_id = await _seed(chunk_texts=["x"])
    calls: list[tuple[uuid.UUID, uuid.UUID]] = []
    monkeypatch.setattr("app.tasks.enqueue_index_sync", lambda t, d: calls.append((t, d)))

    async with db_session.session_scope() as session:
        svc = DocumentService(
            session,
            tenant_id=tenant_id,
            owner_id=user_id,
            object_store=_FakeObjectStore(),  # type: ignore[arg-type]
            audit=AuditSink(AuditEventRepository(session, tenant_id)),
            denials=denial_context(
                RecordingDurableAuditTransactions(), session, tenant_id, user_id
            ),
            request_id="r",
            source_ip="i",
        )
        assert await svc.delete(doc_id) is True
        assert calls == []  # not before commit
    # session_scope commits on exit → the one-shot after_commit listener fired.
    assert calls == [(tenant_id, doc_id)]


async def test_collection_delete_enqueues_index_sync_per_document(
    sqlite_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, user_id, coll_id, doc_id = await _seed(chunk_texts=["x"])
    calls: list[tuple[uuid.UUID, uuid.UUID]] = []
    monkeypatch.setattr("app.tasks.enqueue_index_sync", lambda t, d: calls.append((t, d)))

    async with db_session.session_scope() as session:
        svc = CollectionsService(
            session,
            tenant_id=tenant_id,
            owner_id=user_id,
            object_store=_FakeObjectStore(),  # type: ignore[arg-type]
            audit=AuditSink(AuditEventRepository(session, tenant_id)),
            denials=denial_context(
                RecordingDurableAuditTransactions(),
                session,
                tenant_id,
                user_id,
                request_id="r",
                source_ip="i",
            ),
        )
        assert await svc.delete(coll_id) is True
        assert calls == []
    assert calls == [(tenant_id, doc_id)]  # one sync per cascaded document


# --- Backfill ------------------------------------------------------------------


async def test_reindex_tenant_sweeps_only_that_tenant(sqlite_engine: None) -> None:
    """The backfill syncs every document of the tenant — and no one else's."""
    tenant_a, _, _, doc_a1 = await _seed(chunk_texts=["a one"])
    async with db_session.session_scope() as session:
        # A second document in tenant A, plus a whole other tenant B.
        docs_a = DocumentRepository(session, tenant_a)
        first = await docs_a.get(doc_a1)
        assert first is not None
        doc_a2 = await docs_a.create(
            owner_id=first.owner_id,
            collection_id=first.collection_id,
            filename="g.txt",
            mime_type="text/plain",
            size_bytes=1,
            storage_key="k2",
            acl_enforced=False,
            status=DocumentStatus.READY,
        )
    tenant_b, _, _, doc_b = await _seed(chunk_texts=["b one"])
    store = _FakeIndexStore()

    synced = await reindex_tenant(
        tenant_a, store=store, page_size=1, settings=_settings()
    )  # exercise keyset

    assert synced == 2
    synced_ids = {document_id for _, document_id, _attempt in store.deleted_generations}
    assert synced_ids == {doc_a1, doc_a2.id}
    assert doc_b not in synced_ids  # tenant B untouched (INV-1 enumeration)


async def test_list_ids_page_is_keyset_resumable(sqlite_engine: None) -> None:
    tenant_id, _, _, _ = await _seed(chunk_texts=["x"])
    async with db_session.session_scope() as session:
        docs = DocumentRepository(session, tenant_id)
        existing = await docs.list_ids_page(after_id=None, limit=10)
        page1 = await docs.list_ids_page(after_id=None, limit=1)
        page2 = await docs.list_ids_page(after_id=page1[-1], limit=10)
    assert page1[0] == existing[0]
    assert page1[0] not in page2
    assert set(page1) | set(page2) == set(existing)


# --- #850: ingestion publishes the generation it persisted, no re-read --------


async def test_ingest_indexes_the_persisted_generation_without_re_reading_chunks(
    sqlite_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#850: no chunk re-select (vectors and all) between persist and publish.

    The fenced write already returned the rows it inserted; re-reading every
    vector from Postgres cost ~1.7 s of decode per 640 chunks. The document row
    — attempt CAS and the mirrored ACL (INV-2) — is still read fresh, so the
    engine copy carries the document's current ACL fields.
    """
    from datetime import UTC, datetime

    synced_at = datetime(2026, 12, 1, tzinfo=UTC)
    async with db_session.session_scope() as session:
        tenant = await TenantRepository(session).create(name="Acme")
        user = await UserRepository(session, tenant.id).create(
            email="acl@acme.test", password_hash="h", roles=[Role.MEMBER]
        )
        coll = await CollectionRepository(session, tenant.id).create(owner_id=user.id, name="c")
        doc = await DocumentRepository(session, tenant.id).create(
            owner_id=user.id,
            collection_id=coll.id,
            filename="f.txt",
            mime_type="text/plain",
            size_bytes=1,
            storage_key="k",
            acl_enforced=True,
            acl_principals=["user:b@acme.test", "group:eng"],
            acl_synced_at=synced_at,
            acl_scope_ids=["drive:1"],
            status=DocumentStatus.PENDING,
        )
    tenant_id, doc_id = tenant.id, doc.id
    objects = _FakeObjectStore()
    objects.put(str(tenant_id), "k", b"hello indexed world " * 30)
    store = _FakeIndexStore()

    original_list = ChunkRepository.list_for_document
    reads: list[uuid.UUID] = []

    async def _counting_list(self: ChunkRepository, document_id: uuid.UUID) -> object:
        reads.append(document_id)
        return await original_list(self, document_id)

    monkeypatch.setattr(ChunkRepository, "list_for_document", _counting_list)

    result = await ingest_document_async(
        tenant_id,
        doc_id,
        settings=_settings(INGESTION_CHUNK_SIZE="120", INGESTION_CHUNK_OVERLAP="20"),
        object_store=objects,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
        search_store=store,  # type: ignore[arg-type]
    )

    assert result.status is DocumentStatus.READY and result.chunk_count > 1
    assert reads == []
    [batch] = store.upserts
    async with db_session.session_scope() as session:
        stored = await original_list(ChunkRepository(session, tenant_id), doc_id)
    # Exactly the committed generation: ids, order, text, spans, vectors.
    assert [(c.chunk_id, c.ord, c.text, c.char_start, c.char_end) for c in batch] == [
        (c.id, c.ord, c.text, c.char_start, c.char_end) for c in stored
    ]
    assert [c.embedding for c in batch] == [c.embedding for c in stored]
    assert all(c.ingestion_attempt == 1 for c in batch)
    # INV-2: the ACL mirror rides from the freshly read document row.
    assert all(c.acl_enforced is True for c in batch)
    assert all(set(c.acl_principals) == {"user:b@acme.test", "group:eng"} for c in batch)
    assert all(c.acl_scope_ids == ("drive:1",) for c in batch)
    assert all(c.acl_synced_at is not None for c in batch)
    assert all(c.owner_id == user.id and c.collection_id == coll.id for c in batch)


async def test_supplied_chunks_require_the_fenced_ingestion_path(sqlite_engine: None) -> None:
    """Generic repair/backfill must read Postgres; a foreign generation is refused."""
    tenant_id, _, _, doc_id = await _seed(chunk_texts=["alpha"])
    _, _, _, other_doc_id = await _seed(chunk_texts=["beta"])
    async with db_session.session_scope() as session:
        own = await ChunkRepository(session, tenant_id).list_for_document(doc_id)
    store = _FakeIndexStore()

    with pytest.raises(ValueError, match="expected_attempt"):
        await sync_document_index_async(
            tenant_id, doc_id, settings=_settings(), store=store, chunks=own
        )
    with pytest.raises(ValueError, match="another document"):
        await sync_document_index_async(
            tenant_id,
            other_doc_id,
            settings=_settings(),
            store=store,
            expected_attempt=0,
            chunks=own,
        )
    assert store.upserts == []

"""Ingestion task tests — the async pipeline core (CC-5 #21, AC-1..AC-6).

Exercises :func:`app.tasks.ingest.ingest_document_async` end-to-end against an
in-memory SQLite database (the portable column types make ``chunks`` work without
Postgres), a **fake object store**, and a **fake LLM gateway** so the suite is
offline (no MinIO, no model key — AC: embedding-dependent tests fake ``embed()``).

Coverage:

* AC-1..AC-3: a stored text document is fetched, parsed, chunked, embedded
  (batched), and chunks persist with vector + offsets + tenant + document + ord;
* AC-5: status advances ``pending → processing → ready`` with ``chunk_count``;
  a **re-run replaces** the chunks (idempotent, no duplicates);
* AC-6 (negative): a corrupt/unsupported document ends ``status=failed`` with a
  recorded reason (not a crash, not a silent drop);
* embeddings are **batched** (the fake counts its calls);
* INV-1: chunks persist under the document's tenant only;
* transient faults (storage/model unavailable) raise the retryable error.

The Celery **sync wrapper** (``ingest_document``) and the **enqueue seam**
(``enqueue_ingestion``) are covered separately at the bottom of the file with a
fake Celery ``self`` and a faked broker connection, so the retry/backoff,
dead-letter, and broker-outage-swallow branches are exercised fully offline (no
real broker, no datastore).
"""

from __future__ import annotations

import io
import uuid
from collections.abc import AsyncIterator, Sequence

import docx
import pytest
import pytest_asyncio
from celery.exceptions import Retry
from kombu.exceptions import OperationalError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.db.session as db_session
import app.ingestion.parsers as parser_module
import app.tasks.ingest as ingest_module
from app.core.config import Settings
from app.core.errors import DependencyError, NotFoundError
from app.db import models
from app.db.repositories import (
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import DocumentStatus, Role
from app.domain.llm import Embedding
from app.tasks.celery_app import celery_app
from app.tasks.ingest import (
    IngestionError,
    IngestionResult,
    enqueue_ingestion,
    ingest_document,
    ingest_document_async,
)
from tests._db_helpers import copy_sqlite_schema

# Importing models registers them on Base.metadata for create_all.
import app.db.models  # noqa: F401  isort: skip

_DIM = 8  # tiny embedding width for the tests (gateway is faked)


# --- Test settings ----------------------------------------------------------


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
        "INGESTION_CHUNK_SIZE": "120",
        "INGESTION_CHUNK_OVERLAP": "20",
        "INGESTION_EMBED_BATCH_SIZE": "3",
        "LLM_EMBEDDING_DIMENSIONS": str(_DIM),
        **overrides,
    }
    return Settings(**base)  # type: ignore[arg-type]


# --- Fakes ------------------------------------------------------------------


class _FakeObjectStore:
    """In-memory object store keyed like the real adapter (tenant-prefixed)."""

    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], bytes] = {}
        self.fail_with: Exception | None = None

    def put(self, tenant_id: str, key: str, data: bytes) -> None:
        self._objects[(tenant_id, key)] = data

    async def get(self, tenant_id: str, key: str) -> bytes:
        if self.fail_with is not None:
            raise self.fail_with
        try:
            return self._objects[(tenant_id, key)]
        except KeyError as exc:
            raise NotFoundError("object not found", code="object_not_found") from exc


class _FakeGateway:
    """Fake LLM gateway: returns a deterministic vector per input, counts batches."""

    def __init__(self, *, fail: bool = False, failure_code: str = "llm_unconfigured") -> None:
        self.fail = fail
        self.failure_code = failure_code
        self.calls: list[int] = []  # batch sizes, in order

    async def embed(
        self,
        inputs: Sequence[str],
        *,
        model: str | None = None,
        cache_namespace: str | None = None,
    ) -> list[Embedding]:
        if self.fail:
            raise DependencyError("provider detail", code=self.failure_code)
        self.calls.append(len(inputs))
        return [Embedding(vector=[float(len(t) % 7)] * _DIM, model="fake") for t in inputs]


class _FakeIndexStore:
    """Offline stand-in for ``app.search.OpenSearchStore`` in the index-sync core.

    Ingestion dual-writes to the search index after persisting chunks
    (ADR-0010 §5); patching the store class keeps that write offline. The
    write-path behaviour itself is asserted in ``test_index_sync.py``.
    """

    @classmethod
    def from_settings(cls, settings: object) -> _FakeIndexStore:
        return cls()

    async def ensure_index(self) -> None:
        return None

    async def upsert_chunks(self, chunks: Sequence[object], *, refresh: bool = False) -> None:
        return None

    async def delete_document(
        self, *, tenant_id: uuid.UUID, document_id: uuid.UUID, refresh: bool = False
    ) -> None:
        return None

    async def delete_document_generation(
        self,
        *,
        tenant_id: uuid.UUID,
        document_id: uuid.UUID,
        ingestion_attempt: int,
        refresh: bool = False,
    ) -> None:
        return None

    async def delete_older_document_generations(
        self,
        *,
        tenant_id: uuid.UUID,
        document_id: uuid.UUID,
        ingestion_attempt: int,
        refresh: bool = False,
    ) -> None:
        return None

    async def refresh_index(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _offline_index_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the index-sync core at the fake store — no engine, tests stay offline."""
    monkeypatch.setattr("app.tasks.index_sync.OpenSearchStore", _FakeIndexStore)


# --- SQLite-backed session_scope override -----------------------------------


@pytest_asyncio.fixture
async def sqlite_engine() -> AsyncIterator[None]:
    """Point ``db.session`` globals at a fresh in-memory SQLite for the task.

    The task calls ``session_scope()`` (which uses the module-global sessionmaker),
    so we install a SQLite-backed engine/sessionmaker on the module for the test
    and restore the originals afterwards. ``StaticPool`` keeps the single
    in-memory connection alive across ``session_scope`` checkouts.
    """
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


async def _seed_document(*, mime_type: str, key: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Create tenant/user/collection/document (status=pending); return ids."""
    async with db_session.session_scope() as session:
        tenant = await TenantRepository(session).create(name="Acme")
        user = await UserRepository(session, tenant.id).create(
            email="o@acme.test", password_hash="h", roles=[Role.MEMBER]
        )
        coll = await CollectionRepository(session, tenant.id).create(owner_id=user.id, name="c")
        doc = await DocumentRepository(session, tenant.id).create(
            owner_id=user.id,
            collection_id=coll.id,
            filename="f",
            mime_type=mime_type,
            size_bytes=1,
            storage_key=key,
            acl_enforced=False,
        )
    return tenant.id, doc.id


# --- Happy path (AC-1..AC-3, AC-5) ------------------------------------------


async def test_ingest_text_document_persists_chunks_and_marks_ready(
    sqlite_engine: None,
) -> None:
    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway()

    body = (
        "The quick brown fox jumps over the lazy dog. " * 10
        + "Pack my box with five dozen liquor jugs. " * 10
    ).encode("utf-8")
    key = "k-text"
    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="placeholder")
    # Store under the real storage_key the seeded document carries.
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        key = doc.storage_key
    store.put(str(tenant_id), key, body)

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,  # type: ignore[arg-type]
        gateway=gateway,  # type: ignore[arg-type]
    )

    assert result.status is DocumentStatus.READY
    assert result.chunk_count > 1

    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        assert doc.status is DocumentStatus.READY
        assert doc.error is None

        chunks = await ChunkRepository(session, tenant_id).list_for_document(document_id)
        assert len(chunks) == result.chunk_count
        # AC-2/AC-3: each chunk has offsets, an embedding of the right width, the
        # tenant + document scope, and contiguous ordinals.
        text = body.decode()
        for i, c in enumerate(chunks):
            assert c.ord == i
            assert c.tenant_id == tenant_id
            assert c.document_id == document_id
            assert c.embedding is not None and len(c.embedding) == _DIM
            assert text[c.char_start : c.char_end] == c.text


@pytest.mark.parametrize(
    ("mime_type", "payload"),
    [
        ("text/plain", b"plain dimension contract"),
        ("text/markdown", b"# Markdown dimension contract"),
        ("application/pdf", None),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", None),
        ("application/vnd.openxmlformats-officedocument.presentationml.presentation", None),
        ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", None),
    ],
)
async def test_each_supported_format_reaches_ready_with_configured_vectors(
    sqlite_engine: None,
    mime_type: str,
    payload: bytes | None,
) -> None:
    """#346: all six parser paths reach the same dimension-aware terminal state."""

    from tests.test_ingestion_parsers import _make_docx, _make_pdf, _make_pptx, _make_xlsx

    if payload is None:
        builder = {
            "application/pdf": _make_pdf,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": _make_docx,
            "application/vnd.openxmlformats-officedocument.presentationml.presentation": _make_pptx,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": _make_xlsx,
        }[mime_type]
        payload = builder("supported format dimension contract")

    settings = _settings()
    store = _FakeObjectStore()
    tenant_id, document_id = await _seed_document(mime_type=mime_type, key="format")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        store.put(str(tenant_id), doc.storage_key, payload)

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    assert result.status is DocumentStatus.READY
    assert result.chunk_count > 0
    async with db_session.session_scope() as session:
        chunks = await ChunkRepository(session, tenant_id).list_for_document(document_id)
        assert chunks
        assert all(
            chunk.embedding is not None
            and len(chunk.embedding) == settings.llm_embedding_dimensions
            and chunk.embedding_fingerprint == settings.embedding_space_fingerprint
            for chunk in chunks
        )


async def test_embeddings_are_batched(sqlite_engine: None) -> None:
    """The gateway is called once per batch, not once per chunk (batched)."""
    settings = _settings(INGESTION_EMBED_BATCH_SIZE="3")
    store = _FakeObjectStore()
    gateway = _FakeGateway()

    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="x")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        key = doc.storage_key
    store.put(str(tenant_id), key, ("sentence number x. " * 60).encode())

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,  # type: ignore[arg-type]
        gateway=gateway,  # type: ignore[arg-type]
    )
    n = result.chunk_count
    assert n > 3  # enough chunks that batching is observable
    # Number of embed() calls == ceil(n / batch_size), each <= batch_size.
    assert len(gateway.calls) == (n + 2) // 3
    assert all(size <= 3 for size in gateway.calls)
    assert sum(gateway.calls) == n


async def test_reingest_replaces_chunks_idempotent(sqlite_engine: None) -> None:
    """AC-5: re-running ingestion replaces, never duplicates, a document's chunks."""
    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway()

    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="y")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        key = doc.storage_key
    store.put(str(tenant_id), key, ("alpha beta gamma delta. " * 40).encode())

    first = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,
        gateway=gateway,  # type: ignore[arg-type]
    )
    second = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,
        gateway=gateway,  # type: ignore[arg-type]
    )

    assert first.chunk_count == second.chunk_count
    async with db_session.session_scope() as session:
        chunks = await ChunkRepository(session, tenant_id).list_for_document(document_id)
        # Replaced, not duplicated.
        assert len(chunks) == second.chunk_count
        # Ordinals still contiguous after the replace.
        assert [c.ord for c in chunks] == list(range(len(chunks)))


async def test_controlled_reembedding_preserves_legacy_vectors_and_chunk_ids(
    sqlite_engine: None,
) -> None:
    """#346: native re-embedding fills beside legacy data without replacing it."""

    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway()
    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="legacy")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        store.put(str(tenant_id), doc.storage_key, ("stable migration text. " * 40).encode())

    await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,  # type: ignore[arg-type]
        gateway=gateway,  # type: ignore[arg-type]
    )

    legacy = [0.25] * 1024
    async with db_session.session_scope() as session:
        rows = list(
            (
                await session.execute(
                    select(models.Chunk)
                    .where(models.Chunk.document_id == document_id)
                    .order_by(models.Chunk.ord)
                )
            )
            .scalars()
            .all()
        )
        original_ids = [row.id for row in rows]
        for row in rows:
            row.legacy_embedding = legacy
            row.embedding = None

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,  # type: ignore[arg-type]
        gateway=gateway,  # type: ignore[arg-type]
    )
    assert result.status is DocumentStatus.READY

    async with db_session.session_scope() as session:
        rows = list(
            (
                await session.execute(
                    select(models.Chunk)
                    .where(models.Chunk.document_id == document_id)
                    .order_by(models.Chunk.ord)
                )
            )
            .scalars()
            .all()
        )
        assert [row.id for row in rows] == original_ids
        assert all(row.legacy_embedding == legacy for row in rows)
        assert all(row.embedding is not None and len(row.embedding) == _DIM for row in rows)
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        assert doc.ingestion_attempts == 2
        assert doc.ingestion_failure is None


async def test_connector_content_revision_archives_legacy_and_stale_worker_cannot_clobber(
    sqlite_engine: None,
) -> None:
    """R1-009: changed content progresses without sacrificing rollback bytes."""

    settings = _settings()
    object_store = _FakeObjectStore()
    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="revision")
    old_body = ("old connector revision. " * 35).encode()
    new_body = ("new connector content with reshaped boundaries. " * 14).encode()
    object_store.put(str(tenant_id), "revision", old_body)

    await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=object_store,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    legacy = [0.125] * 1024
    async with db_session.session_scope() as session:
        old_rows = list(
            (
                await session.execute(
                    select(models.Chunk)
                    .where(models.Chunk.document_id == document_id)
                    .order_by(models.Chunk.ord)
                )
            )
            .scalars()
            .all()
        )
        for row in old_rows:
            row.legacy_embedding = legacy
            row.embedding = None
            row.embedding_fingerprint = None

    object_store.put(str(tenant_id), "revision", new_body)
    revised = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=object_store,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    assert revised.status is DocumentStatus.READY

    async with db_session.session_scope() as session:
        archived = list(
            (
                await session.execute(
                    select(models.LegacyEmbeddingArchive)
                    .where(models.LegacyEmbeddingArchive.document_id == document_id)
                    .order_by(models.LegacyEmbeddingArchive.ord)
                )
            )
            .scalars()
            .all()
        )
        current = await ChunkRepository(session, tenant_id).list_for_document(document_id)
        assert len(archived) == len(old_rows)
        assert all(row.embedding == legacy for row in archived)
        revised_text = new_body.decode()
        assert all(
            revised_text[chunk.char_start : chunk.char_end] == chunk.text for chunk in current
        )
        current_ids = [chunk.id for chunk in current]

    # Attempt 3 is redelivered after attempt 4 has claimed the row. Its stale
    # content cannot replace the newer chunks or add a second archive.
    async with db_session.tenant_session_scope(tenant_id) as session:
        third = await DocumentRepository(session, tenant_id).begin_ingestion(document_id)
        assert third is not None
    async with db_session.tenant_session_scope(tenant_id) as session:
        fourth = await DocumentRepository(session, tenant_id).begin_ingestion(document_id)
        assert fourth is not None
    async with db_session.tenant_session_scope(tenant_id) as session:
        stale = await ChunkRepository(session, tenant_id).replace_for_ingestion(
            document_id,
            [
                ChunkInput(
                    text="stale old worker",
                    char_start=0,
                    char_end=16,
                    embedding=[0.0] * _DIM,
                    embedding_fingerprint=settings.embedding_space_fingerprint,
                )
            ],
            expected_attempt=third.ingestion_attempts,
            embedding_fingerprint=settings.embedding_space_fingerprint,
        )
        assert stale is None
    async with db_session.tenant_session_scope(tenant_id) as session:
        ready = await DocumentRepository(session, tenant_id).mark_ingestion_ready(
            document_id, expected_attempt=fourth.ingestion_attempts
        )
        assert ready is not None
    async with db_session.session_scope() as session:
        current = await ChunkRepository(session, tenant_id).list_for_document(document_id)
        archive_count = len(
            list(
                (
                    await session.execute(
                        select(models.LegacyEmbeddingArchive).where(
                            models.LegacyEmbeddingArchive.document_id == document_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        )
        assert [chunk.id for chunk in current] == current_ids
        assert archive_count == len(old_rows)


async def test_stale_attempt_cannot_overwrite_newer_terminal_state(
    sqlite_engine: None,
) -> None:
    """R1-001: an attempt number is a compare-and-set generation, not telemetry."""

    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="cas")
    async with db_session.tenant_session_scope(tenant_id) as session:
        repo = DocumentRepository(session, tenant_id)
        first = await repo.begin_ingestion(document_id)
        assert first is not None
    async with db_session.tenant_session_scope(tenant_id) as session:
        repo = DocumentRepository(session, tenant_id)
        second = await repo.begin_ingestion(document_id)
        assert second is not None

    async with db_session.tenant_session_scope(tenant_id) as session:
        stale_failure = await DocumentRepository(session, tenant_id).mark_ingestion_failed(
            document_id,
            expected_attempt=first.ingestion_attempts,
            code="old_worker",
            message="old worker failed",
        )
        assert stale_failure is None
    async with db_session.tenant_session_scope(tenant_id) as session:
        completed = await DocumentRepository(session, tenant_id).mark_ingestion_ready(
            document_id,
            expected_attempt=second.ingestion_attempts,
        )
        assert completed is not None

    async with db_session.tenant_session_scope(tenant_id) as session:
        document = await DocumentRepository(session, tenant_id).get(document_id)
        assert document is not None
        assert document.status is DocumentStatus.READY
        assert document.ingestion_attempts == second.ingestion_attempts
        assert document.ingestion_failure is None


async def test_document_remains_processing_until_index_publication_succeeds(
    sqlite_engine: None,
) -> None:
    """R1-002: Ready is the final CAS after the current index generation publishes."""

    class _InspectingIndexStore(_FakeIndexStore):
        saw_processing = False

        async def upsert_chunks(self, chunks: Sequence[object], *, refresh: bool = False) -> None:
            chunk = chunks[0]
            async with db_session.tenant_session_scope(chunk.tenant_id) as session:
                document = await DocumentRepository(session, chunk.tenant_id).get(chunk.document_id)
                assert document is not None
                self.saw_processing = document.status is DocumentStatus.PROCESSING

    settings = _settings()
    object_store = _FakeObjectStore()
    index_store = _InspectingIndexStore()
    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="publish-first")
    object_store.put(str(tenant_id), "publish-first", b"publish before ready")

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=object_store,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
        search_store=index_store,  # type: ignore[arg-type]
    )

    assert result.status is DocumentStatus.READY
    assert index_store.saw_processing is True


async def test_claim_database_fault_is_normalized_for_celery_retry(
    sqlite_engine: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1-003: a transient claim fault cannot escape the task's retry taxonomy."""

    async def _claim_fails(*_args: object, **_kwargs: object) -> object:
        raise SQLAlchemyError("database unavailable")

    monkeypatch.setattr(DocumentRepository, "begin_ingestion", _claim_fails)
    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="claim-db")

    with pytest.raises(IngestionError) as excinfo:
        await ingest_document_async(
            tenant_id,
            document_id,
            settings=_settings(),
            object_store=_FakeObjectStore(),  # type: ignore[arg-type]
            gateway=_FakeGateway(),  # type: ignore[arg-type]
        )

    assert excinfo.value.code == "ingestion_claim_database_error"


async def test_failure_finalizer_retries_after_transient_database_fault(
    sqlite_engine: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1-003: finalizer recovery preserves the original safe failure code."""

    original = DocumentRepository.mark_ingestion_failed
    attempts = 0

    async def _flaky_finalizer(self: DocumentRepository, *args: object, **kwargs: object) -> object:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SQLAlchemyError("temporary commit failure")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(DocumentRepository, "mark_ingestion_failed", _flaky_finalizer)
    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="finalize-db")
    object_store = _FakeObjectStore()
    object_store.put(str(tenant_id), "finalize-db", b"provider fails")

    with pytest.raises(IngestionError) as excinfo:
        await ingest_document_async(
            tenant_id,
            document_id,
            settings=_settings(),
            object_store=object_store,  # type: ignore[arg-type]
            gateway=_FakeGateway(fail=True),  # type: ignore[arg-type]
        )

    assert attempts == 2
    assert excinfo.value.code == "ingestion_embedding_error"
    async with db_session.tenant_session_scope(tenant_id) as session:
        document = await DocumentRepository(session, tenant_id).get(document_id)
        assert document is not None
        assert document.status is DocumentStatus.FAILED
        assert document.ingestion_failure is not None
        assert document.ingestion_failure["code"] == "ingestion_embedding_error"


# --- Negatives (AC-6) -------------------------------------------------------


async def test_unsupported_type_marks_failed(sqlite_engine: None) -> None:
    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway()

    tenant_id, document_id = await _seed_document(mime_type="image/png", key="z")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        key = doc.storage_key
    store.put(str(tenant_id), key, b"\x89PNG not an ingestible type")

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,
        gateway=gateway,  # type: ignore[arg-type]
    )
    assert result.status is DocumentStatus.FAILED
    assert result.error  # a recorded reason, not None

    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        assert doc.status is DocumentStatus.FAILED
        assert doc.error


async def test_corrupt_pdf_marks_failed_not_crash(sqlite_engine: None) -> None:
    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway()

    tenant_id, document_id = await _seed_document(mime_type="application/pdf", key="p")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        key = doc.storage_key
    store.put(str(tenant_id), key, b"%PDF-1.4 broken")

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,
        gateway=gateway,  # type: ignore[arg-type]
    )
    assert result.status is DocumentStatus.FAILED
    assert "PDF" in (result.error or "")


async def test_docx_extraction_limit_fails_before_chunking_or_embedding(
    sqlite_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-002: a limit is a permanent failure, with no downstream work."""
    monkeypatch.setattr(parser_module, "_DOCX_MAX_OUTPUT_CHARS", 80, raising=False)
    chunk_inputs: list[str] = []
    original_chunk_text = ingest_module.chunk_text

    def record_chunk_text(text: str, **kwargs: int) -> object:
        chunk_inputs.append(text)
        return original_chunk_text(text, **kwargs)

    monkeypatch.setattr(ingest_module, "chunk_text", record_chunk_text)
    document = docx.Document()
    document.add_paragraph("x" * 81)
    data = io.BytesIO()
    document.save(data)
    mime_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    tenant_id, document_id = await _seed_document(mime_type=mime_type, key="limit")
    store = _FakeObjectStore()
    gateway = _FakeGateway()
    store.put(str(tenant_id), "limit", data.getvalue())

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=_settings(),
        object_store=store,
        gateway=gateway,  # type: ignore[arg-type]
    )

    assert result.status is DocumentStatus.FAILED
    assert "DOCX extraction output limit" in (result.error or "")
    assert chunk_inputs == []
    assert gateway.calls == []
    async with db_session.session_scope() as session:
        persisted = await DocumentRepository(session, tenant_id).get(document_id)
        assert persisted is not None
        assert persisted.status is DocumentStatus.FAILED
        assert persisted.error == result.error
        assert await ChunkRepository(session, tenant_id).list_for_document(document_id) == []


async def test_empty_document_is_failed_empty_with_zero_chunks(sqlite_engine: None) -> None:
    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway()

    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="e")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        key = doc.storage_key
    store.put(str(tenant_id), key, b"   \n  ")  # whitespace only

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,
        gateway=gateway,  # type: ignore[arg-type]
    )
    assert result.status is DocumentStatus.FAILED
    assert result.chunk_count == 0
    assert "No native text" in (result.error or "")
    # And no chunks were left behind / created.
    async with db_session.session_scope() as session:
        chunks = await ChunkRepository(session, tenant_id).list_for_document(document_id)
        assert chunks == []
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        assert doc.status is DocumentStatus.FAILED
        assert doc.error
        assert doc.ingestion_outcome == "empty"
        assert gateway.calls == []


async def test_missing_document_is_noop(sqlite_engine: None) -> None:
    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway()
    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()
    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,
        gateway=gateway,  # type: ignore[arg-type]
    )
    assert result.status is DocumentStatus.FAILED
    assert "not found" in (result.error or "")


# --- Transient faults are retryable (raised, not swallowed) -----------------


async def test_storage_unavailable_raises_retryable(sqlite_engine: None) -> None:
    settings = _settings()
    store = _FakeObjectStore()
    store.fail_with = DependencyError("minio down", code="dependency_unavailable")
    gateway = _FakeGateway()

    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="s")
    with pytest.raises(IngestionError):
        await ingest_document_async(
            tenant_id,
            document_id,
            settings=settings,
            object_store=store,
            gateway=gateway,  # type: ignore[arg-type]
        )

    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        assert doc.status is DocumentStatus.FAILED
        assert doc.error == "Document ingestion could not fetch the stored object."


async def test_embed_unavailable_raises_retryable(sqlite_engine: None) -> None:
    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway(fail=True)

    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="m")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        key = doc.storage_key
    store.put(str(tenant_id), key, ("text to embed. " * 30).encode())

    with pytest.raises(IngestionError):
        await ingest_document_async(
            tenant_id,
            document_id,
            settings=settings,
            object_store=store,
            gateway=gateway,  # type: ignore[arg-type]
        )

    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        assert doc.status is DocumentStatus.FAILED
        assert doc.ingestion_failure is not None
        assert doc.ingestion_failure["code"] == "ingestion_embedding_error"


async def test_bad_provider_vector_is_terminal_with_normalized_code(
    sqlite_engine: None,
) -> None:
    """#346: native-width drift keeps its actionable code but no provider detail."""

    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway(fail=True, failure_code="embedding_dimension_mismatch")
    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="bad-vector")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        store.put(str(tenant_id), doc.storage_key, b"provider dimension drift")

    with pytest.raises(IngestionError) as excinfo:
        await ingest_document_async(
            tenant_id,
            document_id,
            settings=settings,
            object_store=store,  # type: ignore[arg-type]
            gateway=gateway,  # type: ignore[arg-type]
        )
    assert excinfo.value.code == "embedding_dimension_mismatch"

    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        assert doc.status is DocumentStatus.FAILED
        assert doc.ingestion_failure is not None
        assert doc.ingestion_failure["code"] == "embedding_dimension_mismatch"
        assert "provider detail" not in (doc.error or "")


async def test_unexpected_chunk_insert_failure_is_terminal(
    sqlite_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression #346: an asyncpg-style insert fault never strands processing.

    The old orchestration caught only provider ``DependencyError`` values.  A
    fixed-width pgvector ``DataError`` therefore escaped after the claim commit,
    leaving the row permanently ``processing``.  A generic repository fault is
    enough to pin the transaction/finalization boundary without requiring live
    Postgres in this unit test.
    """
    settings = _settings()
    store = _FakeObjectStore()
    gateway = _FakeGateway()

    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="db-fault")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        store.put(str(tenant_id), doc.storage_key, b"content that must be embedded")

    async def _insert_fails(*_args: object, **_kwargs: object) -> object:
        raise SQLAlchemyError("expected 1024 dimensions, not 2048")

    monkeypatch.setattr(ChunkRepository, "replace_for_ingestion", _insert_fails)

    with pytest.raises(IngestionError) as excinfo:
        await ingest_document_async(
            tenant_id,
            document_id,
            settings=settings,
            object_store=store,  # type: ignore[arg-type]
            gateway=gateway,  # type: ignore[arg-type]
            correlation_id="task-safe-correlation",
        )
    assert excinfo.value.code == "ingestion_database_error"

    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        assert doc.status is DocumentStatus.FAILED
        assert doc.error == "Document ingestion failed while saving chunks."
        assert doc.ingestion_attempts == 1
        assert doc.ingestion_failure == {
            "code": "ingestion_database_error",
            "message": "Document ingestion failed while saving chunks.",
            "attempt": 1,
            "correlation_id": "task-safe-correlation",
        }


async def test_opensearch_failure_is_terminal_and_retryable(sqlite_engine: None) -> None:
    """#346: derived-index faults also finalize the durable document state."""

    class _FailingIndexStore(_FakeIndexStore):
        async def upsert_chunks(self, chunks: Sequence[object], *, refresh: bool = False) -> None:
            raise DependencyError("engine detail", code="search_error")

    settings = _settings()
    object_store = _FakeObjectStore()
    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="search-fault")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        object_store.put(str(tenant_id), doc.storage_key, b"search indexing must be terminal")

    with pytest.raises(IngestionError) as excinfo:
        await ingest_document_async(
            tenant_id,
            document_id,
            settings=settings,
            object_store=object_store,  # type: ignore[arg-type]
            gateway=_FakeGateway(),  # type: ignore[arg-type]
            search_store=_FailingIndexStore(),  # type: ignore[arg-type]
        )
    assert excinfo.value.code == "ingestion_index_error"

    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        assert doc.status is DocumentStatus.FAILED
        assert doc.error == "Document ingestion failed while updating the search index."


# --- The Celery sync wrapper: retry / backoff / dead-letter -----------------
#
# ``ingest_document`` (the ``@celery_app.task`` entrypoint) is the seam that maps
# the async core's outcomes onto Celery's retry/terminal semantics. We drive its
# *unwrapped* function with a fake ``self`` (a stand-in task object exposing
# ``request.retries`` and a ``retry(...)`` that raises Celery's ``Retry`` exactly
# as the real one does), and stub the heavy collaborators it builds
# (``get_settings`` / ``ObjectStore`` / ``LLMGateway``) plus the async core so the
# branch under test runs fully offline — no broker, no datastore, no event loop
# into the real pipeline.

# The raw (unbound) function under the Celery task wrapper. ``bind=True`` makes
# Celery bind ``self`` to the task singleton on ``__wrapped__``; ``.__func__``
# peels that off so we can drive it with our own fake ``self`` (``_FakeTask``).
_ingest_wrapper = ingest_document.__wrapped__.__func__


class _FakeRequest:
    """Stand-in for ``self.request`` — only ``retries`` is read by the wrapper."""

    def __init__(self, retries: int) -> None:
        self.retries = retries


class _FakeTask:
    """A fake Celery task ``self``: exposes ``request`` and a ``retry`` that raises.

    Mirrors ``celery.app.task.Task.retry`` closely enough for the wrapper: it
    records the ``exc``/``countdown`` it was called with, then raises Celery's
    real :class:`~celery.exceptions.Retry` (which is what the production code
    re-raises). The test asserts on both the raised type and the recorded
    ``countdown`` so the exponential-backoff math is pinned.
    """

    def __init__(self, retries: int) -> None:
        self.request = _FakeRequest(retries)
        self.retry_calls: list[dict[str, object]] = []

    def retry(self, *, exc: BaseException, countdown: float) -> Retry:
        self.retry_calls.append({"exc": exc, "countdown": countdown})
        raise Retry("retrying", exc=exc, when=countdown)


def _patch_wrapper_collaborators(monkeypatch: pytest.MonkeyPatch, *, settings: Settings) -> None:
    """Stub the heavy collaborators the wrapper constructs from settings.

    The wrapper resolves config via ``get_settings`` and builds an
    ``ObjectStore`` / ``LLMGateway`` before delegating to the async core; for the
    retry/dead-letter branches none of those need to be real, so we hand back the
    test ``settings`` and inert adapters. The async core itself is patched
    per-test to inject the fault (or success) under exercise.
    """
    monkeypatch.setattr(ingest_module, "get_settings", lambda: settings)
    monkeypatch.setattr(ingest_module, "ObjectStore", lambda _s: object())
    monkeypatch.setattr(ingest_module, "LLMGateway", lambda _s: object())

    async def _contract_ready(_settings: Settings) -> str:
        return _settings.embedding_space_fingerprint

    monkeypatch.setattr(ingest_module, "ensure_embedding_contract", _contract_ready)


def test_wrapper_transient_fault_retries_with_exponential_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient fault on a non-final attempt → Celery ``Retry`` with backoff.

    The countdown is ``ingestion_retry_backoff_seconds * 2**retries``; we assert
    it for two distinct (non-final) attempt counts so the *exponential* shape —
    not just "some delay" — is pinned. Also exercises the UUID-string parsing in
    the wrapper (real UUID strings are passed in).
    """
    settings = _settings(INGESTION_MAX_RETRIES="3", INGESTION_RETRY_BACKOFF_SECONDS="5")
    _patch_wrapper_collaborators(monkeypatch, settings=settings)

    # Async core raises a retryable fault; the wrapper must translate to Retry.
    def _boom(*_a: object, **_k: object) -> object:
        raise IngestionError("storage flaked")

    monkeypatch.setattr(ingest_module, "ingest_document_async", _boom)

    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()

    # Attempt 0 → countdown 5 * 2**0 == 5.
    task0 = _FakeTask(retries=0)
    with pytest.raises(Retry):
        _ingest_wrapper(task0, str(tenant_id), str(document_id))
    assert len(task0.retry_calls) == 1
    assert task0.retry_calls[0]["countdown"] == 5
    assert isinstance(task0.retry_calls[0]["exc"], IngestionError)

    # Attempt 2 → countdown 5 * 2**2 == 20 (exponential, not linear).
    task2 = _FakeTask(retries=2)
    with pytest.raises(Retry):
        _ingest_wrapper(task2, str(tenant_id), str(document_id))
    assert task2.retry_calls[0]["countdown"] == 20


def test_wrapper_dependency_error_also_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``DependencyError`` from the core is retried just like ``IngestionError``."""
    settings = _settings(INGESTION_MAX_RETRIES="3", INGESTION_RETRY_BACKOFF_SECONDS="2")
    _patch_wrapper_collaborators(monkeypatch, settings=settings)

    def _boom(*_a: object, **_k: object) -> object:
        raise DependencyError("model down", code="llm_unconfigured")

    monkeypatch.setattr(ingest_module, "ingest_document_async", _boom)

    task = _FakeTask(retries=1)
    with pytest.raises(Retry):
        _ingest_wrapper(task, str(uuid.uuid4()), str(uuid.uuid4()))
    # base 2 * 2**1 == 4.
    assert task.retry_calls[0]["countdown"] == 4
    assert isinstance(task.retry_calls[0]["exc"], DependencyError)


def test_wrapper_final_attempt_dead_letters_and_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the final attempt the doc is marked ``failed`` and the task RETURNS.

    ``request.retries >= ingestion_max_retries`` is the dead-letter boundary: the
    wrapper must NOT raise ``Retry`` (that would redeliver forever) — it records a
    permanent ``failed`` status via ``_fail`` and returns the result dict so the
    message is acknowledged. We fake ``_fail`` (no datastore) and assert it was
    called with the parsed UUIDs and a reason mentioning the retry count, and that
    the returned dict reports ``status=failed`` and ``chunk_count=0``.
    """
    settings = _settings(INGESTION_MAX_RETRIES="3", INGESTION_RETRY_BACKOFF_SECONDS="5")
    _patch_wrapper_collaborators(monkeypatch, settings=settings)

    def _boom(*_a: object, **_k: object) -> object:
        raise IngestionError("storage still down")

    monkeypatch.setattr(ingest_module, "ingest_document_async", _boom)

    fail_calls: list[tuple[uuid.UUID, uuid.UUID, str]] = []

    async def _fake_fail(
        tid: uuid.UUID,
        did: uuid.UUID,
        reason: str,
        *,
        ingestion_run_id: uuid.UUID,
    ) -> IngestionResult:
        assert isinstance(ingestion_run_id, uuid.UUID)
        fail_calls.append((tid, did, reason))
        return IngestionResult(did, DocumentStatus.FAILED, 0, reason)

    monkeypatch.setattr(ingest_module, "_fail", _fake_fail)

    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()
    task = _FakeTask(retries=3)  # retries >= max_retries → dead-letter

    # Returns (does not raise): no infinite redelivery.
    result = _ingest_wrapper(task, str(tenant_id), str(document_id))

    assert task.retry_calls == []  # never asked Celery to retry
    assert result["status"] == DocumentStatus.FAILED.value
    assert result["chunk_count"] == 0
    # ``_fail`` got the parsed UUIDs (not the raw strings) and a reason that
    # records the exhausted-retry count.
    assert len(fail_calls) == 1
    tid, did, reason = fail_calls[0]
    assert (tid, did) == (tenant_id, document_id)
    assert "after 3 retries" in reason


def test_wrapper_finalizer_database_fault_has_bounded_recovery_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1-003: exhausted work retries cannot leak a raw finalizer DB error."""

    settings = _settings(INGESTION_MAX_RETRIES="3", INGESTION_RETRY_BACKOFF_SECONDS="1")
    _patch_wrapper_collaborators(monkeypatch, settings=settings)

    def _work_failed(*_args: object, **_kwargs: object) -> object:
        raise IngestionError("work failed", attempt=7)

    async def _database_down(*_args: object, **_kwargs: object) -> IngestionResult:
        raise SQLAlchemyError("terminal commit unavailable")

    monkeypatch.setattr(ingest_module, "ingest_document_async", _work_failed)
    monkeypatch.setattr(ingest_module, "_fail", _database_down)

    tid, did = uuid.uuid4(), uuid.uuid4()
    retrying = _FakeTask(retries=3)
    with pytest.raises(Retry):
        _ingest_wrapper(retrying, str(tid), str(did))
    assert len(retrying.retry_calls) == 1
    retry_error = retrying.retry_calls[0]["exc"]
    assert isinstance(retry_error, IngestionError)
    assert retry_error.code == "ingestion_finalize_database_error"

    exhausted = _FakeTask(retries=5)
    result = _ingest_wrapper(exhausted, str(tid), str(did))
    assert exhausted.retry_calls == []
    assert result["status"] == DocumentStatus.PROCESSING.value
    assert result["error"] == "Terminal state deferred to stranded-work recovery."


def test_wrapper_success_returns_result_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    """Success path: the wrapper renders the core's result as the JSON-able dict.

    Also pins the UUID-string → ``UUID`` parsing: the async core is handed parsed
    ``UUID`` objects, never the raw strings Celery serialized.
    """
    settings = _settings()
    _patch_wrapper_collaborators(monkeypatch, settings=settings)

    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()
    seen_args: dict[str, object] = {}

    async def _ok(tid: uuid.UUID, did: uuid.UUID, **_k: object) -> IngestionResult:
        seen_args["tid"] = tid
        seen_args["did"] = did
        return IngestionResult(did, DocumentStatus.READY, 7)

    monkeypatch.setattr(ingest_module, "ingest_document_async", _ok)

    task = _FakeTask(retries=0)
    result = _ingest_wrapper(task, str(tenant_id), str(document_id))

    assert task.retry_calls == []
    assert result == {
        "document_id": str(document_id),
        "status": DocumentStatus.READY.value,
        "chunk_count": 7,
        "error": None,
    }
    # UUID-string parsing: the core received parsed UUIDs of the right value/type.
    assert seen_args["tid"] == tenant_id and isinstance(seen_args["tid"], uuid.UUID)
    assert seen_args["did"] == document_id and isinstance(seen_args["did"], uuid.UUID)


# --- The enqueue seam: bounded reconnect + best-effort swallow --------------
#
# ``enqueue_ingestion`` runs after-commit on the request path; a broker outage
# must never 500 a successful upload, so an ``OperationalError`` from the bounded
# reconnect is logged and swallowed (the doc stays ``pending``). We fake the
# broker connection so nothing real is published.


class _FakeConnection:
    """A fake broker connection usable as a context manager.

    ``ensure_connection`` is where a real bounded reconnect would raise on an
    unreachable broker; the test sets ``raise_on_ensure`` to simulate the outage.
    """

    def __init__(self, *, raise_on_ensure: Exception | None = None) -> None:
        self.raise_on_ensure = raise_on_ensure
        self.ensure_kwargs: dict[str, object] = {}

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def ensure_connection(self, **kwargs: object) -> None:
        self.ensure_kwargs = kwargs
        if self.raise_on_ensure is not None:
            raise self.raise_on_ensure


def test_enqueue_swallows_broker_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broker ``OperationalError`` is logged and swallowed — no raise.

    A transient broker outage after a committed upload must not turn the request
    into a 500; the document is simply left ``pending``. We make the bounded
    reconnect raise ``kombu.exceptions.OperationalError`` and assert
    ``enqueue_ingestion`` returns normally and never publishes.
    """
    conn = _FakeConnection(raise_on_ensure=OperationalError("broker unreachable"))
    monkeypatch.setattr(celery_app, "connection_for_write", lambda: conn)

    published: list[object] = []
    monkeypatch.setattr(
        ingest_module.ingest_document,
        "apply_async",
        lambda *a, **k: published.append((a, k)),
    )

    # Must not raise.
    enqueue_ingestion(uuid.uuid4(), uuid.uuid4())

    # The bounded-reconnect cap was actually requested, and nothing was published.
    assert conn.ensure_kwargs == {"max_retries": 1, "timeout": 2}
    assert published == []


def test_enqueue_publishes_once_with_string_args(monkeypatch: pytest.MonkeyPatch) -> None:
    """Positive path: ``apply_async`` is called exactly once with string id args.

    Celery's JSON serializer can't carry ``UUID``, so the ids must be passed as
    strings; the publish goes on the bounded connection with ``retry=False``.
    """
    conn = _FakeConnection()
    monkeypatch.setattr(celery_app, "connection_for_write", lambda: conn)

    calls: list[dict[str, object]] = []

    def _apply_async(*_args: object, **kwargs: object) -> None:
        calls.append(dict(kwargs))

    monkeypatch.setattr(ingest_module.ingest_document, "apply_async", _apply_async)

    tenant_id = uuid.uuid4()
    document_id = uuid.uuid4()
    enqueue_ingestion(tenant_id, document_id)

    assert len(calls) == 1
    kwargs = calls[0]
    assert kwargs["args"] == (str(tenant_id), str(document_id))
    assert kwargs["connection"] is conn
    assert kwargs["queue"] == "celery"
    assert kwargs["retry"] is False


def test_enqueue_media_uses_the_bounded_media_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Media work never shares the general worker's concurrency pool (ADR-0023)."""
    conn = _FakeConnection()
    monkeypatch.setattr(celery_app, "connection_for_write", lambda: conn)
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        ingest_module.ingest_document,
        "apply_async",
        lambda *_args, **kwargs: calls.append(dict(kwargs)),
    )

    enqueue_ingestion(uuid.uuid4(), uuid.uuid4(), media=True)

    assert len(calls) == 1
    assert calls[0]["queue"] == "media-ingestion"

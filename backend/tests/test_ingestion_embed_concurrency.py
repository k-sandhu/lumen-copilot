"""Bounded concurrent embedding batches on the ingestion write path (#848).

Ingestion used to await each ``gateway.embed()`` batch strictly one after
another, so embed wall-clock grew as ``batches x provider latency``. These tests
pin the replacement contract:

* at most ``INGESTION_EMBED_CONCURRENCY`` batches are in flight at once, and
  ``1`` restores strictly sequential, in-order calls;
* batch sizes stay ``INGESTION_EMBED_BATCH_SIZE`` (provider batch limits are a
  separate knob and do not change);
* results are reassembled in input order however batches complete;
* the first failing batch fails the run with its original typed error, and the
  remaining batches are cancelled — never left running unobserved.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import pytest
from pydantic import ValidationError

import app.db.session as db_session
from app.core.errors import DependencyError
from app.db.repositories import DocumentRepository
from app.domain.llm import Embedding
from app.tasks.ingest import _embed_in_batches, ingest_document_async
from tests import test_ingestion_task as task_fixtures
from tests.test_ingestion_task import _FakeObjectStore, _seed_document, _settings

sqlite_engine = task_fixtures.sqlite_engine
_offline_index_store = task_fixtures._offline_index_store

_DIM = 8


class _ConcurrencyGateway:
    """Fake gateway that records in-flight calls; later batches finish first."""

    def __init__(
        self, *, fail_batch: int | None = None, delay: float = 0.01, signal_at: int = 0
    ) -> None:
        self.fail_batch = fail_batch
        self.signal_at = signal_at
        self.reached = asyncio.Event()  # set once ``signal_at`` calls are in flight
        self.delay = delay
        self.in_flight = 0
        self.max_in_flight = 0
        self.started: list[str] = []  # first input of each batch, in call order
        self.sizes: list[int] = []
        self.cancelled = 0
        self.completed = 0

    async def embed(
        self,
        inputs: Sequence[str],
        *,
        model: str | None = None,
        cache_namespace: str | None = None,
    ) -> list[Embedding]:
        self.started.append(inputs[0])
        self.sizes.append(len(inputs))
        batch = len(self.started) - 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        if self.in_flight == self.signal_at:
            self.reached.set()
        try:
            if batch == self.fail_batch:
                raise DependencyError("provider detail", code="llm_unavailable")
            # Reverse completion order: an early batch sleeps longest, so a
            # naive "append as completed" would scramble the result order.
            await asyncio.sleep(self.delay * (1 + 1 / (batch + 1)))
            self.completed += 1
            return [Embedding(vector=[float(int(text))] * _DIM, model="fake") for text in inputs]
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.in_flight -= 1


def _texts(count: int) -> list[str]:
    return [str(index) for index in range(count)]


async def test_batches_run_concurrently_up_to_the_bound_in_input_order() -> None:
    gateway = _ConcurrencyGateway()
    texts = _texts(31)

    embeddings = await _embed_in_batches(
        gateway,  # type: ignore[arg-type]
        texts,
        batch_size=3,
        concurrency=4,
    )

    assert gateway.max_in_flight == 4
    assert gateway.sizes == [3] * 10 + [1]
    assert [embedding.vector[0] for embedding in embeddings] == [float(i) for i in range(31)]


async def test_concurrency_one_is_strictly_sequential() -> None:
    gateway = _ConcurrencyGateway()

    embeddings = await _embed_in_batches(
        gateway,  # type: ignore[arg-type]
        _texts(10),
        batch_size=3,
        concurrency=1,
    )

    assert gateway.max_in_flight == 1
    assert gateway.started == ["0", "3", "6", "9"]
    assert [embedding.vector[0] for embedding in embeddings] == [float(i) for i in range(10)]


async def test_bound_never_exceeds_the_batch_count() -> None:
    gateway = _ConcurrencyGateway()

    await _embed_in_batches(
        gateway,  # type: ignore[arg-type]
        _texts(4),
        batch_size=3,
        concurrency=8,
    )

    assert gateway.max_in_flight == 2


async def test_empty_input_makes_no_provider_call() -> None:
    gateway = _ConcurrencyGateway()

    assert await _embed_in_batches(gateway, [], batch_size=3, concurrency=4) == []  # type: ignore[arg-type]
    assert gateway.started == []


async def test_first_failure_propagates_typed_and_cancels_remaining_batches() -> None:
    gateway = _ConcurrencyGateway(fail_batch=1, delay=0.05)

    with pytest.raises(DependencyError) as raised:
        await _embed_in_batches(
            gateway,  # type: ignore[arg-type]
            _texts(30),
            batch_size=3,
            concurrency=2,
        )

    assert raised.value.code == "llm_unavailable"
    # Batch 0 was in flight beside the failing batch 1 and is cancelled, not
    # left running; no batch beyond the bound was ever started.
    assert gateway.started == ["0", "3"]
    assert gateway.cancelled == 1
    assert gateway.completed == 0
    assert gateway.in_flight == 0


async def test_cancelling_the_caller_cancels_in_flight_batches() -> None:
    gateway = _ConcurrencyGateway(delay=10, signal_at=3)
    run = asyncio.create_task(
        _embed_in_batches(
            gateway,  # type: ignore[arg-type]
            _texts(9),
            batch_size=3,
            concurrency=3,
        )
    )
    await gateway.reached.wait()

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    assert gateway.cancelled == 3
    assert gateway.in_flight == 0


def test_concurrency_setting_defaults_to_four_and_rejects_non_positive() -> None:
    assert _settings().ingestion_embed_concurrency == 4
    assert _settings(INGESTION_EMBED_CONCURRENCY="1").ingestion_embed_concurrency == 1
    with pytest.raises(ValidationError):
        _settings(INGESTION_EMBED_CONCURRENCY="0")


async def test_ingestion_uses_the_configured_embed_concurrency(sqlite_engine: None) -> None:
    settings = _settings(INGESTION_EMBED_BATCH_SIZE="2", INGESTION_EMBED_CONCURRENCY="3")
    store = _FakeObjectStore()
    gateway = _ConcurrencyGateway()
    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="x")
    async with db_session.session_scope() as session:
        doc = await DocumentRepository(session, tenant_id).get(document_id)
        assert doc is not None
        key = doc.storage_key
    # Chunk texts become the fake's float payload; give every chunk a numeric body.
    store.put(str(tenant_id), key, " ".join("7" for _ in range(600)).encode())

    result = await ingest_document_async(
        tenant_id,
        document_id,
        settings=settings,
        object_store=store,  # type: ignore[arg-type]
        gateway=_NumericGateway(gateway),  # type: ignore[arg-type]
    )

    assert result.chunk_count > 6  # several batches, so the bound is observable
    assert gateway.max_in_flight == 3
    assert all(size <= 2 for size in gateway.sizes)
    assert sum(gateway.sizes) == result.chunk_count


class _NumericGateway:
    """Adapt free-text chunks to the numeric fake (index -> text) for the e2e test."""

    def __init__(self, inner: _ConcurrencyGateway) -> None:
        self.inner = inner
        self._counter = 0

    async def embed(
        self,
        inputs: Sequence[str],
        *,
        model: str | None = None,
        cache_namespace: str | None = None,
    ) -> list[Embedding]:
        numbered = [str(self._counter + offset) for offset in range(len(inputs))]
        self._counter += len(inputs)
        return await self.inner.embed(numbered)

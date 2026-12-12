"""Regression tests for #871: single refresh + no per-document schema round-trip.

Pins exact HTTP request counts and ordering on the real :class:`OpenSearchStore`
transport during document ingestion, empty-extraction cleanup, generic repair,
and multi-document connector syncs:

* Fenced ingestion publication runs ``_bulk`` (no refresh) →
  ``_delete_by_query`` for older generations (no refresh) → **one** explicit
  ``POST /{index}/_refresh`` (atomic visibility; Ready still waits for the
  acknowledged refresh).
* Empty-extraction cleanup runs ``_delete_by_query`` (current + older, no
  refresh) → **one** ``POST /{index}/_refresh``.
* Generic repair with ``refresh=True`` runs at most **one** forced refresh.
* Repeated document ingestions and multi-document connector syncs share one
  ``OpenSearchStore`` per sync run, never repeat ``ensure_index`` schema
  round-trips in steady state, and recover automatically on index-not-found
  (404) even on a reused store instance.
"""

from __future__ import annotations

import importlib
import json
import uuid
from collections.abc import Iterator, Sequence
from typing import Any

import httpx
import pytest

import app.search.store as store_module
import app.tasks.index_sync as index_sync_module
from app.connectors.base import FetchedDoc
from app.db import session as db_session
from app.db.repositories import DocumentRepository, SourceRepository
from app.domain.entities import DocumentStatus, SourceStatus
from app.search import OpenSearchStore
from app.tasks.index_sync import sync_document_index_async
from app.tasks.ingest import IngestionError, ingest_document_async
from app.tasks.sync_source import sync_source_async
from tests.test_index_sync import _FakeGateway, _FakeObjectStore, _seed, _settings
from tests.test_index_sync import sqlite_engine as sqlite_engine  # noqa: F401

pytestmark = pytest.mark.usefixtures("sqlite_engine")

_DIMS = 8
_SHARDS = {"total": 1, "successful": 1, "failed": 0}


class _RecordingEngine:
    """Real-protocol OpenSearch double recording every HTTP request and param."""

    def __init__(self, *, index: str, fingerprint: str) -> None:
        self.index = index
        self.pipeline = f"{index}-hybrid"
        self.fingerprint = fingerprint
        self.exists = True
        self.mapping: dict[str, Any] = store_module._index_body(_DIMS, fingerprint)["mappings"]
        self.pipeline_body: dict[str, Any] | None = store_module._pipeline_body()
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.pending: dict[str, dict[str, Any]] = {}
        self.visible: dict[str, dict[str, Any]] = {}
        self.fail_next_delete_timeout = False
        self.fail_next_refresh_shards = False
        self.drop_index_on_next_write = False

    def refresh_requests(self) -> list[tuple[str, str, dict[str, str]]]:
        """Every HTTP request that triggers an index refresh on OpenSearch."""
        return [
            req
            for req in self.requests
            if req[1].endswith("/_refresh") or req[2].get("refresh") in {"true", "wait_for"}
        ]

    def schema_requests(self) -> list[tuple[str, str, dict[str, str]]]:
        """Every HTTP request issued by ``ensure_index``."""
        return [
            req
            for req in self.requests
            if req[0] in {"HEAD", "GET", "PUT"}
            and (
                req[1] == f"/{self.index}"
                or req[1] == f"/{self.index}/_mapping"
                or req[1] == f"/_search/pipeline/{self.pipeline}"
            )
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path
        params = dict(request.url.params)
        self.requests.append((method, path, params))

        if method == "HEAD" and path == f"/{self.index}":
            return httpx.Response(200 if self.exists else 404)
        if method == "PUT" and path == f"/{self.index}":
            self.mapping = json.loads(request.content)["mappings"]
            self.exists = True
            return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": True})
        if method == "GET" and path == f"/{self.index}/_mapping":
            if not self.exists:
                return httpx.Response(404, json={"error": {"type": "index_not_found_exception"}})
            return httpx.Response(200, json={self.index: {"mappings": self.mapping}})
        if method == "PUT" and path == f"/{self.index}/_mapping":
            body = json.loads(request.content)
            self.mapping["properties"].update(body["properties"])
            return httpx.Response(200, json={"acknowledged": True})
        if method == "GET" and path == f"/_search/pipeline/{self.pipeline}":
            if self.pipeline_body is None:
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json={self.pipeline: self.pipeline_body})
        if method == "PUT" and path == f"/_search/pipeline/{self.pipeline}":
            self.pipeline_body = json.loads(request.content)
            return httpx.Response(200, json={"acknowledged": True})

        if self.drop_index_on_next_write:
            self.drop_index_on_next_write = False
            self.exists = False
            self.pending.clear()
            self.visible.clear()
            return httpx.Response(404, json={"error": {"type": "index_not_found_exception"}})

        if not self.exists:
            return httpx.Response(404, json={"error": {"type": "index_not_found_exception"}})

        if method == "POST" and path == "/_bulk":
            lines = [json.loads(line) for line in request.content.splitlines()]
            items: list[dict[str, Any]] = []
            for action, body in zip(lines[::2], lines[1::2], strict=True):
                doc_id = action["index"]["_id"]
                assert action["index"]["routing"] == body["tenant_id"]
                self.pending[doc_id] = body
                if params.get("refresh") == "true":
                    self.visible[doc_id] = body
                items.append({"index": {"_id": doc_id, "status": 201, "_shards": dict(_SHARDS)}})
            return httpx.Response(200, json={"errors": False, "items": items})

        if method == "POST" and path == f"/{self.index}/_delete_by_query":
            if self.fail_next_delete_timeout:
                self.fail_next_delete_timeout = False
                return httpx.Response(
                    200, json={"timed_out": True, "failures": [], "version_conflicts": 0}
                )
            filters = json.loads(request.content)["query"]["bool"]["filter"]
            tenant_val = filters[0]["term"]["tenant_id"]
            doc_val = filters[1]["term"]["document_id"]
            assert params.get("routing") == tenant_val
            attempt_clause = filters[2] if len(filters) > 2 else None
            for key, body in list(self.pending.items()):
                if body["tenant_id"] != tenant_val or body["document_id"] != doc_val:
                    continue
                if attempt_clause is None:
                    matched = True
                elif "term" in attempt_clause:
                    matched = (
                        body["ingestion_attempt"] == attempt_clause["term"]["ingestion_attempt"]
                    )
                else:
                    matched = (
                        body["ingestion_attempt"]
                        < attempt_clause["range"]["ingestion_attempt"]["lt"]
                    )
                if matched:
                    del self.pending[key]
                    if params.get("refresh") == "true":
                        self.visible.pop(key, None)
            if params.get("refresh") == "true":
                self.visible = dict(self.pending)
            return httpx.Response(
                200, json={"timed_out": False, "failures": [], "version_conflicts": 0}
            )

        if method == "POST" and path == f"/{self.index}/_refresh":
            if self.fail_next_refresh_shards:
                self.fail_next_refresh_shards = False
                return httpx.Response(
                    200, json={"_shards": {"total": 2, "successful": 1, "failed": 0}}
                )
            self.visible = dict(self.pending)
            return httpx.Response(200, json={"_shards": dict(_SHARDS)})

        raise AssertionError(f"unexpected request: {method} {path}")  # pragma: no cover


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[_RecordingEngine]:
    """Route every store-owned ``httpx.AsyncClient`` to a fresh recording engine."""
    settings = _settings()
    double = _RecordingEngine(
        index=settings.opensearch_index,
        fingerprint=settings.embedding_space_fingerprint,
    )
    real_client = httpx.AsyncClient

    def owned_client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(double), **kwargs)

    monkeypatch.setattr(store_module.httpx, "AsyncClient", owned_client)
    store_module.forget_verified_schemas()
    yield double
    store_module.forget_verified_schemas()


async def test_ingested_document_publication_performs_exactly_one_refresh(
    engine: _RecordingEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#871: bulk (no refresh) -> delete older (no refresh) -> one _refresh."""
    monkeypatch.setattr(store_module, "_BULK_BATCH_SIZE", 2)
    settings = _settings(INGESTION_CHUNK_SIZE="60", INGESTION_CHUNK_OVERLAP="10")
    tenant_id, _, _, doc_id = await _seed(chunk_texts=[])
    objects = _FakeObjectStore()
    objects.put(str(tenant_id), "k", b"alpha beta gamma delta epsilon " * 12)

    # First ingestion warms the schema cache and publishes attempt 1.
    first = await ingest_document_async(
        tenant_id,
        doc_id,
        settings=settings,
        object_store=objects,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    assert first.status is DocumentStatus.READY and first.chunk_count >= 3
    first_visible_attempts = {doc["ingestion_attempt"] for doc in engine.visible.values()}
    assert first_visible_attempts == {1}

    # Re-ingest the document (steady state): 0 schema requests, 1 forced refresh.
    engine.requests.clear()
    objects.put(str(tenant_id), "k", b"replacement content zeta eta theta " * 12)
    second = await ingest_document_async(
        tenant_id,
        doc_id,
        settings=settings,
        object_store=objects,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    assert second.status is DocumentStatus.READY and second.chunk_count >= 3

    assert engine.schema_requests() == []
    # Exact ordering: all _bulk (no refresh) -> _delete_by_query (no refresh) -> one _refresh.
    paths = [path for _method, path, _params in engine.requests]
    assert paths[-2:] == [
        f"/{engine.index}/_delete_by_query",
        f"/{engine.index}/_refresh",
    ]
    assert all(path == "/_bulk" for path in paths[:-2])
    assert len(engine.refresh_requests()) == 1
    assert engine.refresh_requests() == [("POST", f"/{engine.index}/_refresh", {})]
    # Atomic swap visible: attempt 2 is live and attempt 1 is gone.
    assert {doc["ingestion_attempt"] for doc in engine.visible.values()} == {2}
    assert len(engine.visible) == second.chunk_count


async def test_empty_extraction_cleanup_performs_exactly_one_refresh(
    engine: _RecordingEngine,
) -> None:
    """#871: empty re-ingestion deletes current + older without refresh, then refreshes once."""
    settings = _settings()
    tenant_id, _, _, doc_id = await _seed(chunk_texts=[])
    objects = _FakeObjectStore()
    objects.put(str(tenant_id), "k", b"initial searchable document text")

    initial = await ingest_document_async(
        tenant_id,
        doc_id,
        settings=settings,
        object_store=objects,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    assert initial.status is DocumentStatus.READY and len(engine.visible) == 1

    engine.requests.clear()
    objects.put(str(tenant_id), "k", b"   \n\t  ")
    empty = await ingest_document_async(
        tenant_id,
        doc_id,
        settings=settings,
        object_store=objects,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    assert empty.status is DocumentStatus.FAILED and empty.chunk_count == 0
    assert engine.schema_requests() == []
    assert engine.pending == engine.visible == {}
    assert [path for _m, path, _p in engine.requests] == [
        f"/{engine.index}/_delete_by_query",
        f"/{engine.index}/_delete_by_query",
        f"/{engine.index}/_refresh",
    ]
    assert len(engine.refresh_requests()) == 1


async def test_generic_repair_with_refresh_performs_at_most_one_refresh(
    engine: _RecordingEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#871: repair with refresh=True must not refresh per-delete and per-batch."""
    monkeypatch.setattr(store_module, "_BULK_BATCH_SIZE", 2)
    settings = _settings()
    tenant_id, _, _, doc_id = await _seed(
        chunk_texts=["chunk one", "chunk two", "chunk three", "chunk four", "chunk five"]
    )
    # Warm schema cache.
    store = OpenSearchStore.from_settings(settings)
    await store.ensure_index()
    await store.aclose()
    engine.requests.clear()

    result = await sync_document_index_async(tenant_id, doc_id, settings=settings, refresh=True)
    assert result.indexed_count == 5 and result.deleted is False
    assert engine.schema_requests() == []
    assert len(engine.refresh_requests()) == 1
    assert engine.refresh_requests() == [("POST", f"/{engine.index}/_refresh", {})]
    assert len(engine.visible) == 5


async def test_delete_older_failure_skips_refresh_and_cleans_up_unpublished_attempt(
    engine: _RecordingEngine,
) -> None:
    """Negative: failed delete-older does not refresh, cleans up attempt N, never marks Ready."""
    settings = _settings()
    tenant_id, _, _, doc_id = await _seed(chunk_texts=[])
    objects = _FakeObjectStore()
    objects.put(str(tenant_id), "k", b"first version of document")

    first = await ingest_document_async(
        tenant_id,
        doc_id,
        settings=settings,
        object_store=objects,  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    assert first.status is DocumentStatus.READY

    engine.requests.clear()
    engine.fail_next_delete_timeout = True
    objects.put(str(tenant_id), "k", b"second version of document")
    with pytest.raises(IngestionError) as excinfo:
        await ingest_document_async(
            tenant_id,
            doc_id,
            settings=settings,
            object_store=objects,  # type: ignore[arg-type]
            gateway=_FakeGateway(),  # type: ignore[arg-type]
        )
    assert excinfo.value.code == "ingestion_index_error"
    # Never called _refresh on the failed publication.
    assert not any(path.endswith("/_refresh") for _m, path, _p in engine.requests)
    # Prior generation remains intact and attempt 2 was cleaned up.
    assert {doc["ingestion_attempt"] for doc in engine.visible.values()} == {1}
    assert {doc["ingestion_attempt"] for doc in engine.pending.values()} == {1}


async def test_refresh_failure_cleans_up_current_attempt_and_never_marks_ready(
    engine: _RecordingEngine,
) -> None:
    """Negative: incomplete _refresh shard ack fails closed and cleans up attempt N."""
    settings = _settings()
    tenant_id, _, _, doc_id = await _seed(chunk_texts=[])
    objects = _FakeObjectStore()
    objects.put(str(tenant_id), "k", b"document needing refresh ack")

    engine.fail_next_refresh_shards = True
    with pytest.raises(IngestionError) as excinfo:
        await ingest_document_async(
            tenant_id,
            doc_id,
            settings=settings,
            object_store=objects,  # type: ignore[arg-type]
            gateway=_FakeGateway(),  # type: ignore[arg-type]
        )
    assert excinfo.value.code == "ingestion_index_error"
    assert engine.visible == {}
    assert engine.pending == {}
    async with db_session.tenant_session_scope(tenant_id) as session:
        doc = await DocumentRepository(session, tenant_id).get(doc_id)
    assert doc is not None and doc.status is DocumentStatus.FAILED


async def test_reused_store_recovers_automatically_after_index_deleted_404(
    engine: _RecordingEngine,
) -> None:
    """#871: a reused store resets its own _ensured latch on 404 and recreates the index."""
    settings = _settings()
    tenant_id, _, _, doc_id = await _seed(chunk_texts=[])
    objects = _FakeObjectStore()
    objects.put(str(tenant_id), "k", b"document one")
    store = OpenSearchStore.from_settings(settings)
    try:
        first = await ingest_document_async(
            tenant_id,
            doc_id,
            settings=settings,
            object_store=objects,  # type: ignore[arg-type]
            gateway=_FakeGateway(),  # type: ignore[arg-type]
            search_store=store,
        )
        assert first.status is DocumentStatus.READY

        # Simulate out-of-band index deletion hitting the SAME reused store instance.
        engine.drop_index_on_next_write = True
        with pytest.raises(IngestionError):
            await ingest_document_async(
                tenant_id,
                doc_id,
                settings=settings,
                object_store=objects,  # type: ignore[arg-type]
                gateway=_FakeGateway(),  # type: ignore[arg-type]
                search_store=store,
            )

        # Next attempt on the SAME store must re-run ensure_index(), recreate the
        # index (PUT /{index}), and succeed without manual intervention.
        engine.requests.clear()
        recovered = await ingest_document_async(
            tenant_id,
            doc_id,
            settings=settings,
            object_store=objects,  # type: ignore[arg-type]
            gateway=_FakeGateway(),  # type: ignore[arg-type]
            search_store=store,
        )
        assert recovered.status is DocumentStatus.READY
        assert ("PUT", f"/{engine.index}", {}) in engine.requests
        assert len(engine.visible) == recovered.chunk_count
    finally:
        await store.aclose()


async def test_connector_sync_shares_one_store_and_refreshes_once_per_document(
    engine: _RecordingEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#871: a multi-doc connector sync builds one OpenSearchStore, verifies schema once,
    and performs one refresh per ingested document (not two)."""
    settings = _settings()
    tenant_id, user_id, coll_id, _ = await _seed(chunk_texts=[])
    async with db_session.tenant_session_scope(tenant_id) as session:
        source = await SourceRepository(session, tenant_id).create(
            owner_id=user_id,
            type="stub_bulk_perf",
            config={"collection_id": str(coll_id)},
        )

    class _StubConnector:
        name = "stub_bulk_perf"

        def validate_config(self, config: dict[str, object]) -> None:
            return None

        async def sync(self, src: object, run: object) -> Sequence[FetchedDoc]:
            return [
                FetchedDoc(
                    url=f"https://example.test/doc-{i}",
                    title=f"Doc {i}",
                    text=f"Body text for synced document number {i}.",
                    external_id=f"ext-{i}",
                )
                for i in range(4)
            ]

    sync_source_mod = importlib.import_module("app.tasks.sync_source")
    monkeypatch.setattr(sync_source_mod, "get_connector", lambda _name: _StubConnector())

    stores_built = 0
    original_from_settings = OpenSearchStore.from_settings

    def _counting_from_settings(cls: type[OpenSearchStore], s: Any) -> OpenSearchStore:
        nonlocal stores_built
        stores_built += 1
        return original_from_settings(s)

    monkeypatch.setattr(
        index_sync_module.OpenSearchStore,
        "from_settings",
        classmethod(_counting_from_settings),
    )

    class _SyncObjectStore(_FakeObjectStore):
        async def put(  # type: ignore[override]
            self, *, tenant_id: str, data: bytes, content_type: str, filename: str
        ) -> Any:
            key = f"obj/{uuid.uuid4().hex}-{filename}"
            self._objects[(tenant_id, key)] = data
            return type("_Stored", (), {"key": key, "size_bytes": len(data)})()

    result = await sync_source_async(
        tenant_id,
        source.id,
        settings=settings,
        object_store=_SyncObjectStore(),  # type: ignore[arg-type]
        gateway=_FakeGateway(),  # type: ignore[arg-type]
    )
    assert result.status is SourceStatus.READY
    assert result.indexed_count == 4
    # Exactly ONE OpenSearchStore constructed for the entire sync run.
    assert stores_built == 1
    # Schema verified ONCE (read-only: HEAD + GET _mapping + GET pipeline; 0 PUTs).
    assert [(m, p) for m, p, _ in engine.schema_requests()] == [
        ("HEAD", f"/{engine.index}"),
        ("GET", f"/{engine.index}/_mapping"),
        ("GET", f"/_search/pipeline/{engine.pipeline}"),
    ]
    # Exactly ONE forced refresh per ingested document (4 total, not 8).
    assert len(engine.refresh_requests()) == 4
    assert all(path == f"/{engine.index}/_refresh" for _m, path, _p in engine.refresh_requests())

"""The OpenSearch adapter — the single retrieval store's only client (ADR-0010).

This module owns every byte exchanged with OpenSearch (ADR-0004 boundary rule:
one named module per external system; prefer an **HTTP boundary** to a vendor
SDK — so this is plain :mod:`httpx` against the REST API, no ``opensearch-py``).
It exposes **domain types only** (:class:`IndexedChunk` in,
:class:`SearchHit` out); engine response shapes never leak upward.

Three responsibilities, all index-scoped:

* **Schema** — :meth:`OpenSearchStore.ensure_index` creates the chunk index
  (one document per chunk, the citation unit — ADR-0010 §5: ids + ``text`` for
  BM25 + ``embedding`` as a ``knn_vector`` + the char offsets citations need)
  and the hybrid **normalization search pipeline** (min-max normalized BM25 ⊕
  kNN, arithmetic-mean combined). Idempotent — safe on every boot.
* **Writes** — :meth:`upsert_chunks` / :meth:`delete_document` bulk-index and
  delete chunk docs, routed by tenant (ADR-0010 §5). Called from the ingestion
  write path (Celery), never the request path.
* **The hybrid query** — :meth:`hybrid_search` is the ONLY read, and its
  signature **requires** a :class:`~app.search.filters.SearchAllowFilter`; the
  filter is folded into BOTH legs (BM25 ``bool.filter`` and kNN ``filter``), so
  an unfiltered engine query is unrepresentable here — the same structural
  guarantee as ``retrieval/queries`` (INV-1/INV-2, spec 0004 §2.2). Only the
  ``retrieval/`` chokepoint may call it (ADR-0010 §3).

**Fail closed.** The engine is a hard dependency of retrieval (single-store,
ADR-0010): an unreachable/failed engine raises
:class:`~app.core.errors.DependencyError` (→ 503) — never an unfiltered or
partial fallback.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, NoReturn
from uuid import UUID

import httpx

from app.core.config import Settings
from app.core.errors import DependencyError
from app.core.logging import get_logger
from app.domain.ingestion import SourceLocation
from app.search.filters import SearchAllowFilter

log = get_logger(__name__)

# Bulk NDJSON content type (the _bulk endpoint rejects application/json).
_NDJSON = "application/x-ndjson"
_PublicationRefresh = bool | Literal["wait_for"]

# Chunks per _bulk request (#258). Bounds the request body no matter how large a
# document is — fixed-width vectors make each chunk sizable NDJSON, so an
# unbatched 40+-chunk document blew past the request timeout deterministically.
_BULK_BATCH_SIZE = 32

# Process-wide record of schemas this process verified (#871), keyed by the
# engine endpoint, credentials user, index and embedding contract. Celery builds
# a fresh store per ingestion — and per connector-sync document — so the
# instance latch alone never carried over and every document re-ran the schema
# round-trip (two of its requests are master cluster-state tasks). Bounded so
# an index dropped or recreated out of band is re-verified within a minute;
# any failed engine request forgets the record at once.
_SCHEMA_VERIFIED_TTL_SECONDS = 60.0
_verified_schemas: dict[tuple[str, ...], float] = {}
_clock = time.monotonic


def forget_verified_schemas() -> None:
    """Drop every verified-schema record (tests and operator tooling)."""
    _verified_schemas.clear()


@dataclass(frozen=True, slots=True)
class IndexedChunk:
    """One chunk document to (re)index — the citation unit (ADR-0010 §5).

    ``embedding`` is optional: a chunk whose vector is still pending (or was
    ingested before embeddings existed) indexes WITHOUT the ``knn_vector`` field
    — it stays lexically searchable via BM25 and simply never matches the kNN
    leg, rather than being invisible or blocking the write.

    The four ACL-mirror fields (ADR-0019 §2) are projected from the owning
    document row so the engine-side mode-split filter
    (:class:`~app.search.filters.SearchAllowFilter`) can evaluate them per
    chunk; defaults are the non-enforced upload/``web`` shape.
    """

    chunk_id: UUID
    tenant_id: UUID
    document_id: UUID
    owner_id: UUID
    collection_id: UUID
    ord: int
    text: str
    embedding: tuple[float, ...] | None
    char_start: int
    char_end: int
    ingestion_attempt: int
    embedding_fingerprint: str
    acl_enforced: bool = False
    acl_principals: tuple[str, ...] = ()
    acl_synced_at: datetime | None = None
    acl_scope_ids: tuple[str, ...] = ()
    source_locations: tuple[SourceLocation, ...] = ()
    time_start_ms: int | None = None
    time_end_ms: int | None = None
    transcript_segment_id: UUID | None = None
    speaker_id: str | None = None
    speaker_name: str | None = None


@dataclass(frozen=True, slots=True)
class SearchHit:
    """One ranked hit from the hybrid query (already permission-filtered)."""

    chunk_id: UUID
    document_id: UUID
    score: float
    ingestion_attempt: int
    embedding_fingerprint: str


def _acl_mapping_properties() -> dict[str, Any]:
    """The ADR-0019 §2 mirrored-ACL properties — declared in ONE place.

    Used both by :func:`_index_body` (a fresh index) and by
    :meth:`OpenSearchStore.ensure_index`'s **additive mapping update** for an
    index that already exists. Adding properties to a ``dynamic: strict``
    mapping is a legal, compatible operation (existing documents are untouched;
    they simply lack the fields until the reindex backfill re-writes them), and
    it is what lets a deployment that predates this change accept the new bulk
    writes at all — a strict index rejects an unmapped field outright.

    ``acl_enforced`` is an explicit boolean because an empty keyword array is
    indexed like a missing field and cannot discriminate "not a connector
    document" from "connector document nobody may see".
    """
    return {
        "acl_enforced": {"type": "boolean"},
        "acl_principals": {"type": "keyword"},
        "acl_synced_at": {"type": "date"},
        "acl_scope_ids": {"type": "keyword"},
    }


def _provenance_mapping_properties() -> dict[str, Any]:
    """Additive source metadata, carried without changing retrieval scoring."""
    return {"source_locations": {"type": "object", "enabled": False}}


def _media_mapping_properties() -> dict[str, Any]:
    """Nullable media citation provenance added by spec 0008 / #571."""
    return {
        "time_start_ms": {"type": "long"},
        "time_end_ms": {"type": "long"},
        "transcript_segment_id": {"type": "keyword"},
        "speaker_id": {"type": "keyword"},
        "speaker_name": {"type": "keyword"},
    }


def _index_body(dimensions: int, embedding_fingerprint: str) -> dict[str, Any]:
    """The chunk-index settings + strict mapping (ADR-0010 §5).

    ``dynamic: strict`` makes an unmapped field an indexing error — the index is
    derived from Postgres, so drift should fail loudly, not accumulate silently.
    ``number_of_replicas: 0`` keeps a single-node local cluster green. The kNN
    field uses Lucene HNSW with cosine similarity — the same metric as the
    pgvector leg it replaces — and Lucene's engine supports **filtered** kNN,
    which the permission filter relies on.
    """
    return {
        "settings": {"index": {"knn": True, "number_of_replicas": 0}},
        "mappings": {
            "dynamic": "strict",
            "_meta": {"lumen_embedding_space": embedding_fingerprint},
            "properties": {
                "chunk_id": {"type": "keyword"},
                "tenant_id": {"type": "keyword"},
                "document_id": {"type": "keyword"},
                "owner_id": {"type": "keyword"},
                "collection_id": {"type": "keyword"},
                "ord": {"type": "integer"},
                "text": {"type": "text", "analyzer": "english"},
                "embedding": {
                    "type": "knn_vector",
                    "dimension": dimensions,
                    "method": {
                        "name": "hnsw",
                        "space_type": "cosinesimil",
                        "engine": "lucene",
                    },
                },
                "char_start": {"type": "integer"},
                "char_end": {"type": "integer"},
                **_media_mapping_properties(),
                "ingestion_attempt": {"type": "long"},
                "embedding_fingerprint": {"type": "keyword"},
                # Mirrored source ACL (ADR-0019 §2) — the engine half of the
                # mode-split predicate, shared verbatim with the additive
                # mapping update an already-deployed index receives.
                **_acl_mapping_properties(),
                **_provenance_mapping_properties(),
            },
        },
    }


def _pipeline_body() -> dict[str, Any]:
    """The hybrid normalization pipeline: min-max per leg, arithmetic mean across."""
    return {
        "description": (
            "Lumen hybrid retrieval (ADR-0010): min-max normalized BM25 + kNN, "
            "arithmetic-mean combined."
        ),
        "phase_results_processors": [
            {
                "normalization-processor": {
                    "normalization": {"technique": "min_max"},
                    "combination": {"technique": "arithmetic_mean"},
                }
            }
        ],
    }


def _hybrid_body(
    *,
    query_text: str,
    embedding: Sequence[float],
    embedding_fingerprint: str,
    allow: SearchAllowFilter,
    k: int,
    collection_ids: Sequence[UUID] | None = None,
    document_ids: Sequence[UUID] | None = None,
    chunk_ids: Sequence[UUID] | None = None,
) -> dict[str, Any]:
    """The hybrid query body with the permission filter in BOTH legs.

    The filter appears twice by design: hybrid sub-queries score independently,
    so each leg must be individually incapable of surfacing an out-of-allow-set
    candidate (INV-1/INV-2 hold per leg, not just post-merge). The optional
    ``collection_ids`` narrowing is ANDed alongside the permission clauses in
    both legs — narrowing can only ever shrink the permitted set, never widen
    it. ``document_ids`` (pinned documents, spec 0007 #429) is the same
    narrow-only semantics one level finer: ANDed with everything else, so an id
    outside the allow-set contributes nothing.
    """
    filters: list[dict[str, Any]] = list(allow.to_engine_filter())
    filters.append({"term": {"embedding_fingerprint": embedding_fingerprint}})
    if collection_ids:
        filters.append({"terms": {"collection_id": sorted(str(c) for c in collection_ids)}})
    if document_ids:
        filters.append({"terms": {"document_id": sorted(str(d) for d in document_ids)}})
    if chunk_ids is not None:
        filters.append({"terms": {"chunk_id": sorted(str(chunk_id) for chunk_id in chunk_ids)}})
    return {
        "size": k,
        "_source": [
            "chunk_id",
            "document_id",
            "ingestion_attempt",
            "embedding_fingerprint",
        ],
        "query": {
            "hybrid": {
                "queries": [
                    {
                        "bool": {
                            "must": [{"match": {"text": {"query": query_text}}}],
                            "filter": filters,
                        }
                    },
                    {
                        "knn": {
                            "embedding": {
                                "vector": list(embedding),
                                "k": k,
                                "filter": {"bool": {"filter": filters}},
                            }
                        }
                    },
                ]
            }
        },
    }


def _validate_response(
    payload: Any, *, method: str, path: str, bulk_items: int | None = None
) -> dict[str, Any]:
    """Require operation completion, not just HTTP success (#346, R6-001).

    OpenSearch can return 200 for failed items, timed-out queries, or a broadcast
    with unavailable shards counted in total but not failed. Validate all shared
    failure signals and each endpoint's required acknowledgement before any
    caller can publish Ready, latch provisioning, or declare cleanup complete.
    Never include engine error bodies (which can contain document text).
    """
    endpoint = path.rstrip("/").rsplit("/", 1)[-1]
    code = "search_index_error" if endpoint == "_bulk" else "search_error"

    def reject() -> NoReturn:
        raise DependencyError(
            "The search engine did not acknowledge complete request execution.", code=code
        )

    def check_shards(shards: Any) -> None:
        if not isinstance(shards, dict):
            reject()
        total, successful, failed = (shards.get(key) for key in ("total", "successful", "failed"))
        if type(total) is not int or type(successful) is not int or type(failed) is not int:
            reject()
        if total <= 0 or successful != total or failed != 0 or shards.get("failures"):
            reject()

    def check_signals(body: dict[str, Any]) -> None:
        if "error" in body:
            reject()
        for key in ("errors", "timed_out", "terminated_early"):
            if key in body and body[key] is not False:
                reject()
        for key in ("acknowledged", "shards_acknowledged"):
            if key in body and body[key] is not True:
                reject()
        if "failures" in body and body["failures"] != []:
            reject()
        if "_shards" in body:
            check_shards(body["_shards"])

    if not isinstance(payload, dict):
        reject()
    check_signals(payload)
    if endpoint in {"_refresh", "_search", "_count"}:
        check_shards(payload.get("_shards"))
    if endpoint in {"_search", "_delete_by_query", "_update_by_query"}:
        if payload.get("timed_out") is not False:
            reject()
    if endpoint in {"_delete_by_query", "_update_by_query"}:
        conflicts = payload.get("version_conflicts")
        if payload.get("failures") != [] or type(conflicts) is not int or conflicts != 0:
            reject()
    if endpoint == "_search":
        hits = payload.get("hits")
        if not isinstance(hits, dict) or not isinstance(hits.get("hits"), list):
            reject()
    if endpoint == "_count":
        count = payload.get("count")
        if type(count) is not int or count < 0:
            reject()
    if endpoint == "_bulk":
        items = payload.get("items")
        if payload.get("errors") is not False or not isinstance(items, list) or not items:
            reject()
        if bulk_items is not None and len(items) != bulk_items:
            reject()
        for item in items:
            if not isinstance(item, dict) or len(item) != 1:
                reject()
            operation, result = next(iter(item.items()))
            if operation not in {"index", "create", "update", "delete"} or not isinstance(
                result, dict
            ):
                reject()
            check_signals(result)
            status = result.get("status")
            if type(status) is not int or not 200 <= status < 300:
                reject()
            check_shards(result.get("_shards"))
    # All schema/pipeline/alias writes acknowledge cluster-state publication.
    if method in {"PUT", "DELETE"} or endpoint == "_aliases":
        if payload.get("acknowledged") is not True:
            reject()
    # Creating this adapter's zero-replica index also acknowledges allocation.
    if method == "PUT" and path.count("/") == 1 and not endpoint.startswith("_"):
        if payload.get("shards_acknowledged") is not True:
            reject()
    return dict(payload)


class OpenSearchStore:
    """The one OpenSearch client (ADR-0010 §3): schema, writes, the hybrid query.

    Constructed from :class:`Settings` (endpoint, index, timeout, optional basic
    auth, embedding dimensions). A caller-supplied ``client`` is honored so the
    offline tests can inject an ``httpx.MockTransport``; otherwise the store
    owns its client — call :meth:`aclose` when done.
    """

    def __init__(
        self,
        *,
        base_url: str,
        index: str,
        dimensions: int,
        embedding_fingerprint: str,
        timeout_seconds: float = 10.0,
        username: str = "",
        password: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._index = index
        self._pipeline = f"{index}-hybrid"
        self._dimensions = dimensions
        if not embedding_fingerprint:
            raise ValueError("embedding_fingerprint must be non-empty")
        self._embedding_fingerprint = embedding_fingerprint
        # Instance-level "schema is in place" latch so hot paths can call
        # ensure_index() unconditionally without paying HEAD+PUT per call.
        self._ensured = False
        # Only a store that builds its own client shares the process-wide
        # record: an injected client may route anywhere (e.g. a test transport),
        # so its base URL does not identify the engine it talks to.
        self._schema_key: tuple[str, ...] | None = (
            (base_url, username, index, str(dimensions), embedding_fingerprint)
            if client is None
            else None
        )
        auth = (username, password) if username else None
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout_seconds,
            auth=auth,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> OpenSearchStore:
        """Build the store from the one config source (``core/config.py``)."""
        return cls(
            base_url=settings.opensearch_url,
            index=settings.opensearch_index,
            dimensions=settings.llm_embedding_dimensions,
            embedding_fingerprint=settings.embedding_space_fingerprint,
            timeout_seconds=settings.opensearch_timeout_seconds,
            username=settings.opensearch_username,
            password=settings.opensearch_password,
        )

    async def aclose(self) -> None:
        """Release the owned HTTP client."""
        await self._client.aclose()

    # --- transport (every engine byte flows through here) --------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        ok_statuses: frozenset[int] = frozenset({200, 201}),
        bulk_items: int | None = None,
    ) -> dict[str, Any]:
        """Issue one engine request; require status and complete acknowledgement.

        Transport failures and non-OK statuses raise
        :class:`DependencyError` (503) — retrieval is single-store (ADR-0010),
        so there is no fallback path. The engine's error body is logged (type
        only), never surfaced to callers (one typed error model).
        """
        try:
            response = await self._client.request(
                method,
                path,
                json=json_body,
                content=content,
                params=params,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            self._forget_schema()
            log.warning(
                "opensearch.unreachable",
                method=method,
                path=path,
                error=type(exc).__name__,
            )
            raise DependencyError(
                "The search engine is unreachable.", code="search_unavailable"
            ) from exc
        if response.status_code not in ok_statuses:
            self._forget_schema()
            log.warning(
                "opensearch.error",
                method=method,
                path=path,
                status=response.status_code,
            )
            raise DependencyError("The search engine rejected the request.", code="search_error")
        try:
            payload = response.json()
        except ValueError:
            self._forget_schema()
            raise DependencyError(
                "The search engine returned an invalid response.",
                code="search_index_error" if path.endswith("/_bulk") else "search_error",
            ) from None
        if response.status_code == 400:
            # Only an actual concurrent-create race is admissible. ensure_index
            # immediately verifies the winner's dimension/fingerprint by GET.
            if (
                method == "PUT"
                and path == f"/{self._index}"
                and isinstance(payload, dict)
                and isinstance(payload.get("error"), dict)
                and payload["error"].get("type") == "resource_already_exists_exception"
            ):
                return {}
            self._forget_schema()
            raise DependencyError("The search engine rejected the request.", code="search_error")
        try:
            return _validate_response(payload, method=method, path=path, bulk_items=bulk_items)
        except DependencyError:
            self._forget_schema()
            raise

    def _forget_schema(self) -> None:
        """A failed request may mean the index changed: this and later stores re-verify."""
        self._ensured = False
        if self._schema_key is not None:
            _verified_schemas.pop(self._schema_key, None)

    # --- schema ---------------------------------------------------------------

    async def ensure_index(self) -> None:
        """Create the chunk index + hybrid pipeline if absent (idempotent).

        A concurrent-create race (two workers booting) surfaces as the engine's
        ``resource_already_exists`` 400 — treated as success, matching the
        "safe on every boot" contract. Latched per instance after the first
        success so callers on a hot path may invoke it unconditionally.

        **Mapping migration (ADR-0019 §2).** Creating the index only ever
        covers a *fresh* deployment; an index that already exists keeps the
        mapping it was created with. Because the mapping is ``dynamic:
        strict``, a deployed index that predates the mirrored-ACL
        fields would reject every new bulk write outright. So the ACL
        properties are **always** applied as an additive ``PUT
        /{index}/_mapping`` — legal and idempotent for a strict mapping (new
        fields only; no existing field is redefined), and a no-op on the index
        this call just created. Existing chunk documents simply lack the fields
        until ``python -m app.search.reindex`` backfills them; until then the
        mode-split filter's ``acl_enforced`` term excludes them from the
        enforced branch and the Postgres hydration re-check is the backstop.

        **Steady state is read-only (#871).** The mapping and the pipeline are
        written only when the engine's copy differs from the declared one, and
        a store that owns its client skips the whole round-trip while this
        process verified the same schema within
        ``_SCHEMA_VERIFIED_TTL_SECONDS`` and no engine request failed since.
        """
        if self._ensured:
            return
        key = self._schema_key
        if key is not None:
            verified_at = _verified_schemas.get(key)
            if verified_at is not None and _clock() - verified_at < _SCHEMA_VERIFIED_TTL_SECONDS:
                self._ensured = True
                return
        try:
            head = await self._client.request("HEAD", f"/{self._index}")
        except httpx.HTTPError as exc:
            log.warning("opensearch.unreachable", method="HEAD", error=type(exc).__name__)
            raise DependencyError(
                "The search engine is unreachable.", code="search_unavailable"
            ) from exc
        if head.status_code == 404:
            await self._request(
                "PUT",
                f"/{self._index}",
                json_body=_index_body(self._dimensions, self._embedding_fingerprint),
                # Only resource_already_exists_exception may pass a 400;
                # the winner's mapping is verified immediately below.
                ok_statuses=frozenset({200, 400}),
            )
        elif head.status_code != 200:
            raise DependencyError("The search engine is unreachable.", code="search_unavailable")
        # Validate before mutating an existing index. In particular, never
        # stamp the configured fingerprint onto an index whose vectors may
        # have been produced by another model: equal width does not imply an
        # equal coordinate space (R1-005/R1-006).
        properties = await self._embedding_contract_properties()
        additive = {
            **_acl_mapping_properties(),
            **_media_mapping_properties(),
            **_provenance_mapping_properties(),
        }
        # Additive, compatible mapping update — also repairs the lost-create
        # race above (that index was created by the winner, possibly older).
        if any(properties.get(name) != definition for name, definition in additive.items()):
            await self._request(
                "PUT", f"/{self._index}/_mapping", json_body={"properties": additive}
            )
        # PUT of a search pipeline is a full upsert — idempotent by nature.
        if not await self._pipeline_is_current():
            await self._request(
                "PUT", f"/_search/pipeline/{self._pipeline}", json_body=_pipeline_body()
            )
        self._ensured = True
        if key is not None:
            _verified_schemas[key] = _clock()

    async def _pipeline_is_current(self) -> bool:
        """Read-only check that the hybrid pipeline exists with the declared body.

        Any doubt — absent, unreadable, different — answers ``False`` so the
        caller re-PUTs the full (idempotent) pipeline, exactly as before.
        """
        try:
            response = await self._client.request("GET", f"/_search/pipeline/{self._pipeline}")
        except httpx.HTTPError:
            return False
        if response.status_code != 200:
            return False
        try:
            payload = response.json()
        except ValueError:
            return False
        return isinstance(payload, dict) and payload.get(self._pipeline) == _pipeline_body()

    async def check_embedding_contract(self) -> tuple[int, str]:
        """Reject an index whose width or vector-space fingerprint drifts."""

        await self._embedding_contract_properties()
        return self._dimensions, self._embedding_fingerprint

    async def _embedding_contract_properties(self) -> dict[str, Any]:
        """Validate the embedding contract; return the mapped properties read."""

        payload = await self._request("GET", f"/{self._index}/_mapping")
        properties: dict[str, Any] = {}
        try:
            properties = payload[self._index]["mappings"]["properties"]
            actual = properties["embedding"]["dimension"]
            actual_fingerprint = payload[self._index]["mappings"]["_meta"]["lumen_embedding_space"]
        except (KeyError, TypeError):
            actual = None
            actual_fingerprint = None

        if not isinstance(actual, int) or actual != self._dimensions:
            log.error(
                "embedding.opensearch_dimension_mismatch",
                index=self._index,
                configured_dimensions=self._dimensions,
                opensearch_dimensions=actual,
            )
            raise DependencyError(
                "The search index does not share the configured embedding dimension.",
                code="embedding_dimension_mismatch",
            )
        if actual_fingerprint != self._embedding_fingerprint:
            log.error(
                "embedding.opensearch_space_mismatch",
                index=self._index,
                configured_fingerprint=self._embedding_fingerprint,
                opensearch_fingerprint=actual_fingerprint,
            )
            raise DependencyError(
                "The search index belongs to another embedding coordinate space.",
                code="embedding_space_mismatch",
            )
        log.info(
            "embedding.opensearch_dimension_ready",
            index=self._index,
            configured_dimensions=self._dimensions,
            opensearch_dimensions=actual,
        )
        return properties if isinstance(properties, dict) else {}

    async def check_embedding_dimensions(self) -> int:
        """Backward-compatible width view over the full embedding contract."""

        dimensions, _fingerprint = await self.check_embedding_contract()
        return dimensions

    async def health(self) -> bool:
        """True iff the cluster answers its health endpoint (readiness probe)."""
        try:
            await self._request("GET", "/_cluster/health")
        except DependencyError:
            return False
        return True

    # --- writes (ingestion path; never the request path) ----------------------

    async def refresh_index(self) -> None:
        """Force one acknowledged index-wide refresh across every shard (#871, R2-001).

        Used as the single visibility barrier after un-refreshed bulk writes and
        superseded-generation deletions so the new generation appears and older
        generations disappear atomically in the same refresh. Fails closed on
        any incomplete shard acknowledgement.
        """
        await self._request("POST", f"/{self._index}/_refresh")

    async def upsert_chunks(
        self,
        chunks: Sequence[IndexedChunk],
        *,
        refresh: _PublicationRefresh = False,
    ) -> None:
        """Bulk-index chunk docs (id = chunk_id, routed by tenant — ADR-0010 §5).

        ``refresh=True`` forces each bulk request visible (tests/operators).
        ``refresh="wait_for"`` runs all bounded bulks first, then issues one
        explicit :meth:`refresh_index` call. The ingestion sync path issues
        un-refreshed bulks + older-generation deletion and then calls
        :meth:`refresh_index` once so both changes become visible in the same
        refresh (#871). A partial bulk or refresh failure fails the call (the
        ingestion task retries as a unit; the index must never silently hold a
        subset).

        The write is issued in bounded sub-batches of ``_BULK_BATCH_SIZE``
        chunks (#258): each chunk carries a ~20KB embedding, so one request per
        *document* grows unboundedly with document size and a chunk-heavy
        document deterministically outlives the request timeout. Batches run
        sequentially in order; the first failing batch fails the whole call
        (the caller's retry re-runs the idempotent sync, converging).
        """
        for chunk in chunks:
            if chunk.ingestion_attempt < 0:
                raise ValueError("ingestion_attempt must be non-negative")
            if chunk.embedding_fingerprint != self._embedding_fingerprint:
                raise DependencyError(
                    "The chunk belongs to another embedding coordinate space.",
                    code="embedding_space_mismatch",
                )
            if chunk.embedding is not None and len(chunk.embedding) != self._dimensions:
                raise DependencyError(
                    "The chunk does not share the configured embedding dimension.",
                    code="embedding_dimension_mismatch",
                )
        force_each_batch = refresh is True
        for start in range(0, len(chunks), _BULK_BATCH_SIZE):
            await self._bulk_batch(
                chunks[start : start + _BULK_BATCH_SIZE],
                refresh=force_each_batch,
            )
        if chunks and refresh == "wait_for":
            # One explicit refresh covers every batch and every routing shard,
            # unlike putting wait_for only on the final bulk.
            await self.refresh_index()

    async def _bulk_batch(self, chunks: Sequence[IndexedChunk], *, refresh: bool) -> None:
        """Issue one bounded ``_bulk`` request for ``chunks`` (fail closed)."""
        if not chunks:
            return
        lines: list[str] = []
        for chunk in chunks:
            lines.append(
                json.dumps(
                    {
                        "index": {
                            "_index": self._index,
                            "_id": f"{chunk.chunk_id}:{chunk.ingestion_attempt}",
                            "routing": str(chunk.tenant_id),
                        }
                    }
                )
            )
            doc: dict[str, Any] = {
                "chunk_id": str(chunk.chunk_id),
                "tenant_id": str(chunk.tenant_id),
                "document_id": str(chunk.document_id),
                "owner_id": str(chunk.owner_id),
                "collection_id": str(chunk.collection_id),
                "ord": chunk.ord,
                "text": chunk.text,
                "char_start": chunk.char_start,
                "char_end": chunk.char_end,
                "source_locations": [location.to_dict() for location in chunk.source_locations],
                "ingestion_attempt": chunk.ingestion_attempt,
                "embedding_fingerprint": chunk.embedding_fingerprint,
                # Mirrored source ACL (ADR-0019 §2): always written explicitly
                # so an enforced document's chunks can never fall back to the
                # non-enforced branch by omission. ``acl_synced_at`` is null
                # for never-synced/stale-stamped state — the freshness range
                # then never admits it (fail closed).
                "acl_enforced": chunk.acl_enforced,
                "acl_principals": sorted(chunk.acl_principals),
                "acl_synced_at": (
                    chunk.acl_synced_at.isoformat() if chunk.acl_synced_at is not None else None
                ),
                "acl_scope_ids": sorted(chunk.acl_scope_ids),
            }
            # Keep absent values absent: ordinary document chunks predate this
            # additive mapping and should not acquire misleading null media
            # provenance in the strict index.
            if chunk.time_start_ms is not None:
                doc["time_start_ms"] = chunk.time_start_ms
            if chunk.time_end_ms is not None:
                doc["time_end_ms"] = chunk.time_end_ms
            if chunk.transcript_segment_id is not None:
                doc["transcript_segment_id"] = str(chunk.transcript_segment_id)
            if chunk.speaker_id is not None:
                doc["speaker_id"] = chunk.speaker_id
            if chunk.speaker_name is not None:
                doc["speaker_name"] = chunk.speaker_name
            # A pending-embedding chunk indexes without the knn_vector field —
            # BM25-searchable now, kNN-matchable once re-synced with a vector.
            if chunk.embedding is not None:
                doc["embedding"] = list(chunk.embedding)
            lines.append(json.dumps(doc))
        body = ("\n".join(lines) + "\n").encode("utf-8")
        await self._request(
            "POST",
            "/_bulk",
            content=body,
            headers={"content-type": _NDJSON},
            params={"refresh": "true"} if refresh else None,
            bulk_items=len(chunks),
        )

    async def delete_document(
        self, *, tenant_id: UUID, document_id: UUID, refresh: bool = False
    ) -> None:
        """Delete every chunk doc of one document (tenant-scoped, routed)."""
        params: dict[str, str] = {"routing": str(tenant_id)}
        if refresh:
            params["refresh"] = "true"
        await self._request(
            "POST",
            f"/{self._index}/_delete_by_query",
            json_body={
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"tenant_id": str(tenant_id)}},
                            {"term": {"document_id": str(document_id)}},
                        ]
                    }
                }
            },
            params=params,
        )

    async def delete_document_generation(
        self,
        *,
        tenant_id: UUID,
        document_id: UUID,
        ingestion_attempt: int,
        refresh: bool = False,
    ) -> None:
        """Delete exactly one failed/stale publication generation."""

        await self._delete_document_by_attempt(
            tenant_id=tenant_id,
            document_id=document_id,
            attempt_clause={"term": {"ingestion_attempt": ingestion_attempt}},
            refresh=refresh,
        )

    async def delete_older_document_generations(
        self,
        *,
        tenant_id: UUID,
        document_id: UUID,
        ingestion_attempt: int,
        refresh: bool = False,
    ) -> None:
        """Retire only generations older than a successfully published one."""

        await self._delete_document_by_attempt(
            tenant_id=tenant_id,
            document_id=document_id,
            attempt_clause={"range": {"ingestion_attempt": {"lt": ingestion_attempt}}},
            refresh=refresh,
        )

    async def _delete_document_by_attempt(
        self,
        *,
        tenant_id: UUID,
        document_id: UUID,
        attempt_clause: dict[str, Any],
        refresh: bool,
    ) -> None:
        params: dict[str, str] = {"routing": str(tenant_id)}
        if refresh:
            params["refresh"] = "true"
        await self._request(
            "POST",
            f"/{self._index}/_delete_by_query",
            json_body={
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"tenant_id": str(tenant_id)}},
                            {"term": {"document_id": str(document_id)}},
                            attempt_clause,
                        ]
                    }
                }
            },
            params=params,
        )

    async def stamp_acl_stale(
        self,
        *,
        tenant_id: UUID,
        scope_ids: Sequence[str] | None = None,
        document_ids: Sequence[UUID] | None = None,
        refresh: bool = False,
    ) -> None:
        """Null ``acl_synced_at`` on matching chunk docs (ADR-0019 §3 cascade).

        The engine-side propagation of the framework's Postgres stale-stamp:
        an update-by-query (tenant-scoped, routed) sets ``acl_synced_at`` to
        null via script, so the mode-split filter's freshness range denies the
        stamped documents at the engine too — not just via the hydration
        re-check backstop. Selectors: ``scope_ids`` (terms on the persisted
        ``acl_scope_ids`` chains) and/or ``document_ids`` (the ids the
        framework's transaction already stamped). At least one selector is
        required — a bare tenant-wide stamp is unrepresentable (fail closed).
        Mirrors :meth:`delete_document`'s tenant-term + routing shape.
        """
        selectors: list[dict[str, Any]] = []
        if scope_ids:
            selectors.append({"terms": {"acl_scope_ids": sorted(scope_ids)}})
        if document_ids:
            selectors.append({"terms": {"document_id": sorted(str(d) for d in document_ids)}})
        if not selectors:
            raise ValueError("stamp_acl_stale requires scope_ids and/or document_ids")
        params: dict[str, str] = {"routing": str(tenant_id)}
        if refresh:
            params["refresh"] = "true"
        await self._request(
            "POST",
            f"/{self._index}/_update_by_query",
            json_body={
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"tenant_id": str(tenant_id)}},
                            {"bool": {"should": selectors, "minimum_should_match": 1}},
                        ]
                    }
                },
                "script": {
                    "source": "ctx._source.acl_synced_at = null",
                    "lang": "painless",
                },
            },
            params=params,
        )

    async def attest_acl_fresh(
        self,
        *,
        tenant_id: UUID,
        document_ids: Sequence[UUID],
        synced_at: datetime,
        refresh: bool = False,
    ) -> None:
        """Advance ``acl_synced_at`` on matching chunk docs (ADR-0019 §2/§3).

        The engine-side twin of :meth:`stamp_acl_stale`: when a complete,
        gap-free change-log replay attests documents unchanged, the engine's
        freshness range must learn the new stamp too, or the mode-split filter
        would keep excluding perfectly fresh mirrors until the next reindex
        (Postgres would still admit them via the hydration re-check, so this is
        a recall fix, not a permission one — it can never widen access).

        Tenant-scoped + routed like every other write here; ``document_ids`` is
        required, so a tenant-wide attestation is unrepresentable.
        """
        if not document_ids:
            return
        params: dict[str, str] = {"routing": str(tenant_id)}
        if refresh:
            params["refresh"] = "true"
        await self._request(
            "POST",
            f"/{self._index}/_update_by_query",
            json_body={
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"tenant_id": str(tenant_id)}},
                            {"terms": {"document_id": sorted(str(d) for d in document_ids)}},
                        ]
                    }
                },
                "script": {
                    "source": "ctx._source.acl_synced_at = params.stamp",
                    "lang": "painless",
                    "params": {"stamp": synced_at.isoformat()},
                },
            },
            params=params,
        )

    # --- the one read ----------------------------------------------------------

    async def hybrid_search(
        self,
        *,
        query_text: str,
        embedding: Sequence[float],
        allow: SearchAllowFilter,
        k: int,
        collection_ids: Sequence[UUID] | None = None,
        document_ids: Sequence[UUID] | None = None,
    ) -> list[SearchHit]:
        """Run the permission-filtered hybrid query (BM25 ⊕ kNN), best first.

        ``allow`` is required — there is no engine read without the INV-1/INV-2
        filter, and the filter is applied inside **both** legs (see
        :func:`_hybrid_body`). ``collection_ids`` optionally narrows within the
        allow-set (never widens); ``document_ids`` (pinned documents, spec 0007
        #429) narrows one level finer with the same semantics. Only the
        ``retrieval/`` chokepoint calls this (ADR-0010 §3); results are hydrated
        + re-checked against Postgres there (defense in depth).
        """
        result = await self._request(
            "POST",
            f"/{self._index}/_search",
            json_body=_hybrid_body(
                query_text=query_text,
                embedding=embedding,
                embedding_fingerprint=self._embedding_fingerprint,
                allow=allow,
                k=k,
                collection_ids=collection_ids,
                document_ids=document_ids,
            ),
            params={
                "search_pipeline": self._pipeline,
                "routing": str(allow.tenant_id),
            },
        )
        hits: list[SearchHit] = []
        for raw in result.get("hits", {}).get("hits", []):
            source = raw.get("_source", {})
            hits.append(
                SearchHit(
                    chunk_id=UUID(source["chunk_id"]),
                    document_id=UUID(source["document_id"]),
                    score=float(raw.get("_score") or 0.0),
                    ingestion_attempt=int(source["ingestion_attempt"]),
                    embedding_fingerprint=str(source["embedding_fingerprint"]),
                )
            )
        return hits

    async def passage_leg_ranks(
        self,
        *,
        query_text: str,
        embedding: Sequence[float],
        allow: SearchAllowFilter,
        chunk_ids: Sequence[UUID],
    ) -> tuple[list[UUID], list[UUID], float, float]:
        """Compare lexical and vector order on the already hydrated window only."""
        if not chunk_ids:
            return [], [], 0.0, 0.0
        # Reuse the filtered clauses from the ranking query. These probes do
        # not select new candidates or change the shared fused ranking.
        lexical, vector = _hybrid_body(
            query_text=query_text,
            embedding=embedding,
            embedding_fingerprint=self._embedding_fingerprint,
            allow=allow,
            k=len(chunk_ids),
            chunk_ids=chunk_ids,
        )["query"]["hybrid"]["queries"]
        candidates = set(chunk_ids)

        async def probe(query: dict[str, Any]) -> tuple[list[UUID], float]:
            start = time.perf_counter()
            result = await self._request(
                "POST",
                f"/{self._index}/_search",
                params={"routing": str(allow.tenant_id)},
                json_body={
                    "size": len(chunk_ids),
                    "track_total_hits": False,
                    "_source": ["chunk_id"],
                    "sort": [{"_score": "desc"}, {"chunk_id": "asc"}],
                    "query": query,
                },
            )
            elapsed = time.perf_counter() - start
            ranked = [UUID(hit["_source"]["chunk_id"]) for hit in result["hits"]["hits"]]
            return [chunk_id for chunk_id in ranked if chunk_id in candidates], elapsed

        lexical_ranks, lexical_seconds = await probe(lexical)
        vector_ranks, vector_seconds = await probe(vector)
        return lexical_ranks, vector_ranks, lexical_seconds, vector_seconds


# --- app-process store (the API server's one client) -------------------------

_app_store: OpenSearchStore | None = None


def get_search_store() -> OpenSearchStore:
    """The API process's shared store (one HTTP client, created lazily).

    For the request path only (``retrieval/`` — one event loop for the process,
    so the pooled client is loop-safe). Celery tasks build a per-run store via
    :meth:`OpenSearchStore.from_settings` instead — ``run_task`` gives every task
    a fresh loop (#140) and a cached client must never straddle loops. Closed on
    app shutdown via :func:`aclose_search_store`.
    """
    global _app_store
    if _app_store is None:
        from app.core.config import get_settings

        _app_store = OpenSearchStore.from_settings(get_settings())
    return _app_store


async def aclose_search_store() -> None:
    """Release the shared store's HTTP client (app lifespan shutdown)."""
    global _app_store
    if _app_store is not None:
        await _app_store.aclose()
        _app_store = None


__all__ = [
    "IndexedChunk",
    "OpenSearchStore",
    "SearchHit",
    "aclose_search_store",
    "get_search_store",
]

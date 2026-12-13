"""The retrieval adapter — permission-filtered hybrid search + the agent tools.

This is the public surface of ``retrieval/`` (CC-1 #45). It is the permissioned-
by-default chokepoint (spec 0004 INV-2): **there is no method here that returns a
passage or document without first deriving the allow-set from the principal and
folding it into every query**. The permission filter is applied inside this
module (via :mod:`app.retrieval.queries`), keyed off the identity resolved in
``auth/`` — there is no unfiltered path (ADR-0004, mission filter #1).

Composition (the adapter wires four collaborators, none of which it *is*):

* the ``app/search/`` OpenSearch store — **the single retrieval store**
  (ADR-0010): ranked hybrid candidates (BM25 ⊕ kNN, engine-normalized) come
  from ONE engine query whose
  :class:`~app.search.filters.SearchAllowFilter` this service builds — tenant
  + owner-or-grant, the grant id-sets resolved from the ``grants`` table per
  request — so an unfiltered engine query is unrepresentable;
* the SQLAlchemy async session + :mod:`app.retrieval.queries` for **hydration**
  (every ranked hit is re-read and permission-re-checked against Postgres, the
  source of truth, before becoming a citable passage — defense in depth) and
  for the relational agent tools (``search_documents`` / ``list_documents`` /
  ``get_document``);
* the #36 ``llm/`` gateway ``embed()`` to embed the query — the only
  model caller (ADR-0004); the gateway is injected so the service is testable
  with a fake and never imports LiteLLM.

**Fail closed (single-store, ADR-0010).** An unreachable engine raises
:class:`~app.core.errors.DependencyError` (→ 503); there is no Postgres
fallback for ranked search — never an unfiltered or silently-degraded result.

It returns the domain types in :mod:`app.domain.retrieval`
(:class:`RetrievedPassage`, :class:`DocumentMatch`, :class:`DocumentText`),
never a SQL row or a pgvector value (adapter rule 1). Each carries source
provenance + char offsets so the chat runtime (#24) can cite (CC-11 / INV-3).

The **agent tools** (:meth:`search_text`, :meth:`search_documents`,
:meth:`list_documents`, :meth:`get_document`) are the callable functions the chat
runtime gives the LLM, named per the WS ``ChatToolCall`` vocabulary
(``contracts/websocket-envelopes.schema.json`` — an open-ended set). Each enforces
the **same** permission filter — a tool call as user A can never reach user B's or
another tenant's data (INV-2, asserted by the negative tests). :meth:`list_documents`
is the query-less enumeration ("what can I access"); the others are discovery by a
known handle (text/name/id).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from math import ceil
from time import perf_counter
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.repositories import GrantRepository, GroupRepository, MessageRepository
from app.domain.discovery import DocumentPage, DocumentRead
from app.domain.entities import Message
from app.domain.retrieval import (
    DocumentMatch,
    DocumentResolution,
    DocumentText,
    PassageScope,
    PassageTimingMs,
    RankedPassage,
    RetrievedPassage,
    ScopedPassageResult,
)
from app.llm import LLMGateway
from app.llm.ranking import RankingGateway
from app.observability import observe_retrieval
from app.retrieval import discovery, queries
from app.retrieval.fusion import rrf_score
from app.retrieval.permissions import AllowSet
from app.retrieval.ranking import (
    MAX_RERANK_CANDIDATES,
    MAX_RERANK_PASSAGE_CHARS,
    MAX_RERANK_QUERY_CHARS,
    MAX_RERANK_SECONDS,
    InvalidRankingScores,
    order_by_relevance,
    unique_passages,
)
from app.retrieval.reranker import HttpCrossEncoderReranker, NoopReranker, Reranker, build_reranker
from app.search import OpenSearchStore, SearchAllowFilter, get_search_store

log = get_logger(__name__)

# Hard ceilings so a hostile/large ``k`` cannot turn into an unbounded scan.
# ``MAX_K`` is public so callers that paginate over ``search`` (e.g. the search
# service) know the maximum reachable rank and never advertise a page beyond it
# (#270). ``_MAX_K`` stays as the in-module alias the clamps use.
MAX_K = 100
_MAX_K = MAX_K
_MAX_DOCUMENT_HITS = 50
# Cap on the permitted candidates an ambiguous exact-name handle lists (#758):
# enough for the model to pick one id, never an unbounded enumeration.
_MAX_NAME_CANDIDATES = 10

_UUID_PATTERN = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"


@dataclass(slots=True)
class _PassageDiagnostics:
    connector_types: list[str] | None
    embedding_model: str | None = None
    lexical_order: list[UUID] = field(default_factory=list)
    vector_order: list[UUID] = field(default_factory=list)
    embed_seconds: float = 0.0
    lexical_seconds: float = 0.0
    vector_seconds: float = 0.0
    fusion_seconds: float = 0.0
    rerank_seconds: float = 0.0
    acl_seconds: float = 0.0

    def timings(self, total_seconds: float) -> PassageTimingMs:
        def bucket(seconds: float) -> int:
            return min(60_000, ceil(100 * seconds) * 10)

        return PassageTimingMs(
            embed_ms=bucket(self.embed_seconds),
            lexical_ms=bucket(self.lexical_seconds),
            vector_ms=bucket(self.vector_seconds),
            fusion_ms=bucket(self.fusion_seconds),
            rerank_ms=bucket(self.rerank_seconds),
            acl_filter_ms=bucket(self.acl_seconds),
            total_ms=bucket(total_seconds),
        )


def _strip_surrounding_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'`":
        return text[1:-1].strip()
    return text


def _normalize_document_handle(raw: str, *, literal_name: bool = False) -> str:
    """Tolerantly normalize a model-supplied ``get_document`` handle (#758).

    Small and explicit by design — it accepts only the shapes the tools
    themselves display: a bare id or name, a quoted value, a ``chunk `` /
    ``document `` prefix, and a copied ``search_text`` / ``search_documents``
    header fragment carrying ``document id: <uuid>``, ``(id: <uuid>)`` or
    ``chunk <uuid>`` (the document id wins when both are present). Anything
    else passes through trimmed and simply fails to resolve. ``literal_name``
    preserves filename prefixes and parentheticals for the first lookup;
    unambiguous UUID extraction applies in either mode.
    """
    text = _strip_surrounding_quotes(raw)
    if match := re.search(rf"document\s+id\s*:\s*({_UUID_PATTERN})", text, re.IGNORECASE):
        return match.group(1)
    if match := re.search(rf"\(\s*id\s*:\s*({_UUID_PATTERN})\s*\)", text, re.IGNORECASE):
        return match.group(1)
    if match := re.search(rf"\bchunk[\s:]+({_UUID_PATTERN})", text, re.IGNORECASE):
        return match.group(1)
    if literal_name:
        return text
    lowered = text.lower()
    for prefix in ("document ", "document:", "chunk ", "chunk:"):
        if lowered.startswith(prefix):
            text = _strip_surrounding_quotes(text[len(prefix) :])
            break
    if text.endswith(")") and " (" in text:
        text = text.split(" (", 1)[0].strip()
    return _strip_surrounding_quotes(text)


class RetrievalService:
    """Permission-filtered hybrid retrieval + the agent search tools.

    Constructed per-request with the async session and the #36 LLM gateway; the
    OpenSearch store defaults to the app-process client
    (:func:`app.search.get_search_store`) and is injectable so tests target a
    per-test index. Every public method takes the resolved :class:`Principal`;
    the allow-set is derived from it on each call (never cached across
    principals) and folded into every query — engine and SQL alike — so the
    permission filter is structural and unskippable (INV-2).
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        gateway: LLMGateway,
        store: OpenSearchStore | None = None,
        reranker: Reranker | None = None,
        rerank_gateway: RankingGateway | None = None,
        rerank_timeout: float = MAX_RERANK_SECONDS,
        rerank_candidates: int = MAX_RERANK_CANDIDATES,
    ) -> None:
        self._session = session
        self._gateway = gateway
        self._store = store
        if reranker is not None:
            self._reranker: Reranker = reranker
        else:
            gateway_settings = getattr(gateway, "_settings", None)
            self._reranker = (
                build_reranker(gateway_settings)
                if isinstance(gateway_settings, Settings)
                else NoopReranker()
            )
        self._rerank_gateway = rerank_gateway
        if not 0 < rerank_timeout <= MAX_RERANK_SECONDS:
            raise ValueError("Rerank timeout must be positive and at most one second.")
        self._rerank_timeout = rerank_timeout
        if not 2 <= rerank_candidates <= MAX_RERANK_CANDIDATES:
            raise ValueError("Rerank candidate count must be between two and twenty.")
        self._rerank_candidates = rerank_candidates
        # Retain the snapshot field for additive compatibility with evidence
        # read-back; it never authorizes a later read in an agent answer.
        self._allow_set_cache: dict[UUID, AllowSet] = {}

    def _search_store(self) -> OpenSearchStore:
        """The engine client — injected (tests) or the app-process default.

        Resolved lazily at call time so constructing the service for the
        relational tools never touches engine plumbing.
        """
        return self._store if self._store is not None else get_search_store()

    async def _resolve_allow_set(self, principal: Principal) -> AllowSet:
        """The requester's allow-set, with their group principals resolved (ADR-0022 §5).

        Group membership needs a read, so it cannot come from the pure
        :meth:`AllowSet.for_principal`; it is resolved here — the one place the
        retrieval chokepoint builds an allow-set. Each read refreshes membership:
        an agent answer can span a revocation even within one request. A user
        in no groups gets an empty set, which narrows the allow-set
        to ownership plus their own user grants (fail closed).
        """
        group_ids, external_group_ids = await GroupRepository(
            self._session, principal.tenant_id
        ).user_group_principals(principal.user_id)
        allow_set = AllowSet.for_principal(
            principal, group_ids=group_ids, external_group_ids=external_group_ids
        )
        self._allow_set_cache[principal.user_id] = allow_set
        return allow_set

    async def _allow_filter(self, allow_set: AllowSet) -> SearchAllowFilter:
        """Build the engine-side INV-1/INV-2 filter for this request.

        The SQL grant ``EXISTS`` becomes resolved id-sets (ADR-0010 §4): the
        requester's ``user``- **and** ``group``-principal grants (ADR-0022 §5)
        are read from the tenant-scoped ``grants`` table **per request**, so a
        revoked grant — or a removal from the group that carried it — vanishes
        from the very next query; deny-by-default is preserved on the engine
        path exactly as it is in SQL.
        """
        granted_docs, granted_colls = await GrantRepository(
            self._session, allow_set.tenant_id
        ).granted_resource_ids(allow_set.grant_principal_id, group_ids=allow_set.group_ids)
        return SearchAllowFilter(
            tenant_id=allow_set.tenant_id,
            owner_ids=allow_set.owner_ids,
            granted_document_ids=granted_docs,
            granted_collection_ids=granted_colls,
            # The mirrored-principal identity (ADR-0019 §2) rides the same
            # allow-set, so the engine's acl_enforced branch and the SQL
            # predicate can never disagree about who the requester is.
            acl_principals=allow_set.acl_principals,
        )

    async def _embed_query(
        self, principal: Principal, query: str, diagnostics: _PassageDiagnostics | None = None
    ) -> list[float]:
        """Embed the search query (the only model call on the search path).

        The gateway returns a domain ``Embedding``, so no LiteLLM type crosses
        the boundary.
        """
        start = perf_counter()
        embeddings = await self._gateway.embed(
            [query],
            # #395: opt into the query-embedding cache, namespaced by tenant so
            # entries are never observable across principals.
            cache_namespace=str(principal.tenant_id),
        )
        embedding = embeddings[0]
        if diagnostics is not None:
            diagnostics.embedding_model = embedding.model
            diagnostics.embed_seconds = perf_counter() - start
        return embedding.vector

    # --- core hybrid search -------------------------------------------------

    async def search(
        self,
        *,
        principal: Principal,
        query: str,
        k: int,
        collection_ids: list[UUID] | None = None,
        document_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
    ) -> list[RetrievedPassage]:
        """Permission-filtered hybrid passage search (the chokepoint API, AC-1/AC-2).

        Embeds ``query`` via the #36 gateway, then runs **one**
        OpenSearch hybrid query (BM25 ⊕ kNN, score-normalized by the engine's
        search pipeline — ADR-0010) carrying the INV-1/INV-2
        :class:`SearchAllowFilter` in both legs, and hydrates the ranked hits
        into :class:`RetrievedPassage` objects from Postgres — where the
        permission predicate is applied **again** (defense in depth) — carrying
        source + char offsets for citations.

        Args:
            principal: the asking identity (from ``auth/``). The tenant +
                ownership allow-set is derived from it — never from request input.
            query: the natural-language query to ground against.
            k: the number of passages to return (clamped to a safe ceiling).
            collection_ids: optional narrowing to specific collections (ANDed
                inside the permission filter — narrowing never widens; a foreign
                collection contributes nothing).
            document_ids: optional narrowing to specific pinned documents (spec
                0007 #429) — same narrow-only semantics, ANDed with the
                allow-set and any collection filter; an id the caller cannot
                access contributes nothing and discloses nothing (INV-2).
            source_ids: optional assistant-scope narrowing to documents from
                specific connected sources (#581) — same narrow-only semantics.
                The engine has no source field, so the scope is resolved to
                permitted document ids in SQL first and handed to the engine
                as its document narrowing (intersected with ``document_ids``).

        Returns:
            Up to ``k`` ranked passages the principal is permitted to see, best
            first. An empty query, or a principal with no matching permitted
            chunks, yields ``[]`` — never another user's passages (INV-2).

        Raises:
            DependencyError: the engine is unreachable (single-store; fails
                closed → 503, never an unfiltered fallback).
        """
        k = _clamp_k(k)
        if not query.strip():
            return []
        # The RETRIEVER span (ADR-0027) records what was searched and which
        # permitted passages came back — the embed call nests inside it.
        with observe_retrieval(
            query=query, k=k, collection_ids=collection_ids, document_ids=document_ids
        ) as span:
            passages, engine_hits = await self._search_permitted(
                principal=principal,
                query=query,
                k=k,
                collection_ids=collection_ids,
                document_ids=document_ids,
                source_ids=source_ids,
            )
            span.retrieved(passages, engine_hits=engine_hits)
            return passages

    async def _search_permitted(
        self,
        *,
        principal: Principal,
        query: str,
        k: int,
        collection_ids: list[UUID] | None,
        document_ids: list[UUID] | None,
        source_ids: list[UUID] | None,
        diagnostics: _PassageDiagnostics | None = None,
    ) -> tuple[list[RetrievedPassage], int]:
        """:meth:`search`'s body: the permitted passages plus the engine's raw hit count."""
        # #861: the query embedding depends only on the query text, so it starts
        # NOW and overlaps the permission reads below (group membership + grants)
        # instead of waiting behind them. It authorizes nothing. The allow-set
        # and engine filter are built exactly as before and gate every result.
        # A source-scoped search (#581) keeps the sequential order, because an
        # empty scope must return before ANY model call.
        embed_task = (
            asyncio.create_task(self._embed_query(principal, query))
            if source_ids is None and diagnostics is None
            else None
        )
        acl_start = perf_counter()
        connector_types = diagnostics.connector_types if diagnostics is not None else None
        try:
            allow_set = await self._resolve_allow_set(principal)
            # Source scope (#581): resolve to permitted document ids in SQL before
            # any model/engine call; an empty resolution (or empty intersection
            # with pinned documents) is the strictest narrowing — no results,
            # never a fall back to the unfiltered set.
            effective_document_ids = document_ids
            if diagnostics is not None and any(
                axis is not None
                for axis in (collection_ids, document_ids, source_ids, connector_types)
            ):
                effective_document_ids = await queries.document_ids_in_scope(
                    self._session,
                    allow_set=allow_set,
                    collection_ids=collection_ids,
                    document_ids=document_ids,
                    source_ids=source_ids,
                    connector_types=connector_types,
                )
                if not effective_document_ids:
                    return [], 0
            elif source_ids is not None:
                scoped = await queries.document_ids_for_sources(
                    self._session, allow_set=allow_set, source_ids=source_ids
                )
                if effective_document_ids is None:
                    effective_document_ids = scoped
                else:
                    allowed_ids = set(scoped)
                    effective_document_ids = [d for d in effective_document_ids if d in allowed_ids]
                if not effective_document_ids:
                    return [], 0
            allow = await self._allow_filter(allow_set)
            if diagnostics is not None:
                diagnostics.acl_seconds += perf_counter() - acl_start
            query_vector = (
                await embed_task
                if embed_task is not None
                else await self._embed_query(principal, query, diagnostics)
            )
        except BaseException:
            # A failed or cancelled permission read must not strand the
            # in-flight embedding. Cancel it and reap its outcome, then re-raise
            # the original error.
            if embed_task is not None:
                embed_task.cancel()
                await asyncio.gather(embed_task, return_exceptions=True)
            raise

        store = self._search_store()
        # Latched per store instance (one HEAD on the first search per process):
        # a fresh deployment self-heals the index/pipeline instead of 404ing
        # until the first ingest creates them.
        await store.ensure_index()
        fusion_start = perf_counter()
        hits = await store.hybrid_search(
            query_text=query,
            embedding=query_vector,
            allow=allow,
            k=k,
            collection_ids=collection_ids,
            document_ids=effective_document_ids,
        )
        if diagnostics is not None:
            diagnostics.fusion_seconds = perf_counter() - fusion_start
        if not hits:
            return [], 0

        # Hydrate from Postgres — the source of truth — re-applying the SQL
        # permission predicate (defense in depth — INV-2): a hit the re-check
        # excludes (deleted/revoked between index and read) is dropped, and the
        # citation offsets come from the relational row, never the index.
        acl_start = perf_counter()
        if diagnostics is not None:
            allow_set = await self._resolve_allow_set(principal)
        rows = await queries.load_passages(
            self._session,
            allow_set=allow_set,
            chunk_ids=[h.chunk_id for h in hits],
            collection_ids=collection_ids,
            document_ids=effective_document_ids,
            source_ids=source_ids,
            connector_types=connector_types,
        )
        passages: list[RetrievedPassage] = []
        for hit in hits:  # engine ranking order preserved
            row = rows.get(hit.chunk_id)
            if row is None:
                continue
            # OpenSearch is derived and can lag a retry/re-delivery. Hydration
            # admits only the exact Ready Postgres generation and coordinate
            # space that produced the hit; stale/failed publications are never
            # citable even if their engine rows still exist (R1-002/R1-006).
            if (
                hit.ingestion_attempt != row.ingestion_attempt
                or hit.embedding_fingerprint != row.embedding_fingerprint
            ):
                continue
            passages.append(
                RetrievedPassage(
                    chunk_id=row.chunk_id,
                    document_id=row.document_id,
                    document_name=row.document_name,
                    ord=row.ord,
                    text=row.text,
                    char_start=row.char_start,
                    char_end=row.char_end,
                    score=hit.score,
                    source_locations=row.source_locations,
                    time_start_ms=row.time_start_ms,
                    time_end_ms=row.time_end_ms,
                    transcript_segment_id=row.transcript_segment_id,
                    speaker_id=row.speaker_id,
                    speaker_name=row.speaker_name,
                )
            )
        if diagnostics is not None:
            passages = unique_passages(passages)
            if not passages:
                return [], 0
            # Use current group/grant state for the bounded leg probes too.
            allow = await self._allow_filter(allow_set)
            diagnostics.acl_seconds += perf_counter() - acl_start
            (
                diagnostics.lexical_order,
                diagnostics.vector_order,
                diagnostics.lexical_seconds,
                diagnostics.vector_seconds,
            ) = await store.passage_leg_ranks(
                query_text=query,
                embedding=query_vector,
                allow=allow,
                chunk_ids=[p.chunk_id for p in passages],
            )
            return passages, len(hits)
        passages = await self._apply_post_filter_reranker(query=query, passages=passages, k=k)
        return passages, len(hits)

    async def scoped_passages(
        self, *, principal: Principal, query: str, k: int, scope: PassageScope, rerank: bool
    ) -> ScopedPassageResult:
        """Return current evidence with bounded, permission-trimmed ranking signals."""
        start = perf_counter()
        diagnostics = _PassageDiagnostics(scope.connector_types)
        k = _clamp_k(k)
        with observe_retrieval(query=query, k=k, collection_ids=None, document_ids=None) as span:
            hybrid, _ = await self._search_permitted(
                principal=principal,
                query=query,
                k=k,
                collection_ids=scope.collection_ids,
                document_ids=scope.document_ids,
                source_ids=scope.source_ids,
                diagnostics=diagnostics,
            )
            acl_start = perf_counter()
            current = await self._current_passages(principal, hybrid, scope) if hybrid else []
            diagnostics.acl_seconds += perf_counter() - acl_start
            ordered = current
            scored: list[UUID] = []
            scorer = self._rerank_gateway.rerank if self._rerank_gateway is not None else None
            candidate_limit = self._rerank_candidates
            if scorer is None and isinstance(self._reranker, HttpCrossEncoderReranker):
                scorer = self._reranker.score
                candidate_limit = min(candidate_limit, self._reranker.max_candidates)
            if (
                rerank
                and scorer is not None
                and min(len(current), candidate_limit) >= 2
                and len(query) <= MAX_RERANK_QUERY_CHARS
            ):
                rerank_start = perf_counter()
                ordered, scored = await self._score_passages(
                    scorer, query, current, candidate_limit=candidate_limit
                )
                diagnostics.rerank_seconds = perf_counter() - rerank_start
                acl_start = perf_counter()
                checked = await self._current_passages(principal, ordered, scope)
                diagnostics.acl_seconds += perf_counter() - acl_start
                if len(checked) != len(ordered):
                    # A revision or revocation during ranking invalidates the
                    # scorer's order and diagnostics for that candidate batch.
                    surviving = {p.chunk_id for p in checked}
                    ordered = [p for p in current if p.chunk_id in surviving]
                    scored = []
            span.retrieved(ordered, engine_hits=len(ordered))

        visible = {p.chunk_id for p in ordered}

        def ranks(order: Sequence[UUID]) -> dict[UUID, int]:
            return {
                chunk_id: rank
                for rank, chunk_id in enumerate(dict.fromkeys(c for c in order if c in visible), 1)
            }

        lexical, vector, reranked = (
            ranks(diagnostics.lexical_order),
            ranks(diagnostics.vector_order),
            ranks(scored),
        )
        timings = (
            diagnostics.timings(perf_counter() - start)
            if ordered and len(ordered) == len(hybrid)
            else PassageTimingMs()
        )
        return ScopedPassageResult(
            passages=[
                RankedPassage(
                    p, lexical.get(p.chunk_id), vector.get(p.chunk_id), reranked.get(p.chunk_id)
                )
                for p in ordered
            ],
            timing_ms=timings,
            embedding_model=diagnostics.embedding_model,
        )

    async def _apply_post_filter_reranker(
        self,
        *,
        query: str,
        passages: list[RetrievedPassage],
        k: int,
    ) -> list[RetrievedPassage]:
        """Reorder already-permitted passages after INV-2 OpenSearch+Postgres filtering.

        Structurally enforces INV-2: only ``chunk_id`` values present in the
        already-permitted ``passages`` list may appear in the result, with all
        text and citation provenance preserved verbatim from Postgres. Any
        reranker error degrades cleanly to the original OpenSearch hybrid rank.
        """
        if isinstance(self._reranker, NoopReranker) or len(passages) < 2:
            return passages[:k]
        try:
            ranked = await self._reranker.rerank(query, passages, top_n=k)
        except Exception:  # noqa: BLE001 — reranker must never break retrieval
            log.warning("retrieval.reranker_fallback", reason="service_guard")
            return passages[:k]

        permitted_by_id: dict[UUID, RetrievedPassage] = {p.chunk_id: p for p in passages}
        seen: set[UUID] = set()
        safe_ranked: list[RetrievedPassage] = []
        for item in ranked:
            original = permitted_by_id.get(item.chunk_id)
            if original is None or item.chunk_id in seen:
                continue
            seen.add(item.chunk_id)
            score = (
                float(item.score)
                if not isinstance(item.score, bool) and isinstance(item.score, int | float)
                else original.score
            )
            safe_ranked.append(replace(original, score=score))
        if not safe_ranked:
            return passages[:k]
        return safe_ranked[:k]

    async def read_passages(
        self,
        *,
        principal: Principal,
        chunk_ids: list[UUID],
        collection_ids: list[UUID] | None = None,
        document_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
    ) -> list[RetrievedPassage]:
        """Rehydrate exact evidence under current permissions and effective scope."""
        return await self._read_scoped_passages(
            principal=principal,
            chunk_ids=chunk_ids,
            scope=PassageScope(collection_ids, document_ids, source_ids),
        )

    async def _read_scoped_passages(
        self, *, principal: Principal, chunk_ids: list[UUID], scope: PassageScope
    ) -> list[RetrievedPassage]:
        # A group can be revoked while the model composes this answer. Refresh
        # request-cached membership before every evidence read-back.
        self._allow_set_cache.pop(principal.user_id, None)
        allow_set = await self._resolve_allow_set(principal)
        rows = await queries.load_passages(
            self._session,
            allow_set=allow_set,
            chunk_ids=chunk_ids,
            collection_ids=scope.collection_ids,
            document_ids=scope.document_ids,
            source_ids=scope.source_ids,
            connector_types=scope.connector_types,
        )
        return [
            RetrievedPassage(
                chunk_id=row.chunk_id,
                document_id=row.document_id,
                document_name=row.document_name,
                ord=row.ord,
                text=row.text,
                char_start=row.char_start,
                char_end=row.char_end,
                score=0.0,
                source_locations=row.source_locations,
                time_start_ms=row.time_start_ms,
                time_end_ms=row.time_end_ms,
                transcript_segment_id=row.transcript_segment_id,
                speaker_id=row.speaker_id,
                speaker_name=row.speaker_name,
            )
            for row in rows.values()
        ]

    # --- agent tools (the WS ChatToolCall vocabulary, AC-3) -----------------

    async def find_documents(
        self,
        *,
        principal: Principal,
        query: str = "",
        limit: int = 10,
        cursor: str | None = None,
        sort: str = "title_asc",
        source: str | None = None,
        mime_type: str | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        modified_after: datetime | None = None,
        modified_before: datetime | None = None,
        collection_ids: list[UUID] | None = None,
        document_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
    ) -> DocumentPage:
        self._allow_set_cache.pop(principal.user_id, None)
        return await discovery.find_documents(
            self._session,
            allow=await self._resolve_allow_set(principal),
            query=query,
            limit=limit,
            cursor=cursor,
            sort=sort,
            source=source,
            mime_type=mime_type,
            created_after=created_after,
            created_before=created_before,
            modified_after=modified_after,
            modified_before=modified_before,
            collection_ids=collection_ids,
            document_ids=document_ids,
            source_ids=source_ids,
        )

    async def read_document(
        self,
        *,
        principal: Principal,
        document_id: UUID,
        start: int = 0,
        end: int | None = None,
        max_passages: int = 5,
        collection_ids: list[UUID] | None = None,
        document_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
    ) -> DocumentRead | None:
        self._allow_set_cache.pop(principal.user_id, None)
        return await discovery.read_document(
            self._session,
            allow=await self._resolve_allow_set(principal),
            document_id=document_id,
            start=start,
            end=end,
            max_passages=max_passages,
            collection_ids=collection_ids,
            document_ids=document_ids,
            source_ids=source_ids,
        )

    async def search_text(
        self,
        *,
        principal: Principal,
        query: str,
        k: int,
        collection_ids: list[UUID] | None = None,
        document_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
        rerank: bool = True,
    ) -> list[RetrievedPassage]:
        """Run the agent's query once and optionally reorder its permitted results."""
        if collection_ids == [] or document_ids == [] or source_ids == []:
            return []
        passages = await self.search(
            principal=principal,
            query=query,
            k=k,
            collection_ids=collection_ids,
            document_ids=document_ids,
            source_ids=source_ids,
        )
        gateway = self._rerank_gateway
        if not rerank or len(passages) < 2 or len(query) > MAX_RERANK_QUERY_CHARS:
            return passages
        if gateway is None:
            log.debug("retrieval.rerank_skipped", reason="unconfigured")
            return passages

        # A group revocation can race the engine request. Refresh membership
        # and exact evidence at the scoring boundary before handing off text.
        scope = PassageScope(collection_ids, document_ids, source_ids)
        ordered = unique_passages(await self._current_passages(principal, passages, scope))
        if len(ordered) < 2:
            return ordered
        ordered, _ = await self._score_passages(
            gateway.rerank, query, ordered, candidate_limit=self._rerank_candidates
        )
        # A grant or source revision can change while the scorer is in flight.
        # Use the same read-back for ranked results and the original-order fallback.
        return await self._current_passages(principal, ordered, scope)

    async def _current_passages(
        self, principal: Principal, items: list[RetrievedPassage], scope: PassageScope
    ) -> list[RetrievedPassage]:
        current = await self._read_scoped_passages(
            principal=principal,
            chunk_ids=[p.chunk_id for p in items],
            scope=scope,
        )
        by_chunk = {p.chunk_id: p for p in current}
        return [p for p in items if by_chunk.get(p.chunk_id) == replace(p, score=0.0)]

    async def _score_passages(
        self,
        scorer: Callable[[str, tuple[str, ...]], Awaitable[Sequence[float]]],
        query: str,
        ordered: list[RetrievedPassage],
        *,
        candidate_limit: int,
    ) -> tuple[list[RetrievedPassage], list[UUID]]:
        candidates = ordered[:candidate_limit]
        batch = tuple(p.text[:MAX_RERANK_PASSAGE_CHARS] for p in candidates)
        try:
            async with asyncio.timeout(self._rerank_timeout):
                scores = await scorer(query, batch)
            ranked = order_by_relevance(candidates, scores)
        except TimeoutError:
            log.info("retrieval.rerank_fallback", reason="timeout")
        except InvalidRankingScores:
            log.info("retrieval.rerank_fallback", reason="invalid_scores")
        except AppError:
            log.info("retrieval.rerank_fallback", reason="gateway_error")
        else:
            return ranked + ordered[candidate_limit:], [p.chunk_id for p in ranked]
        return ordered, []

    async def search_documents(
        self,
        *,
        principal: Principal,
        name_or_query: str,
        k: int = 10,
        collection_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
    ) -> list[DocumentMatch]:
        """Agent tool ``search_documents``: find permitted documents by filename/metadata.

        Returns documents in the principal's allow-set whose filename matches
        ``name_or_query`` (case-insensitive substring; the MVP metadata signal).
        Permission-filtered (INV-1/INV-2) by the **same** owner-or-grant predicate
        as :meth:`get_document` and the engine-backed :meth:`search_text`
        (``queries._document_permitted``): a document owned by the caller **or**
        explicitly granted to them (directly or via its collection) is returned; a
        document in another tenant, or one the caller neither owns nor was granted,
        never is. The returned :class:`DocumentMatch` ids feed :meth:`get_document`.
        A blank query yields ``[]``.
        """
        if not name_or_query.strip():
            return []
        allow_set = await self._resolve_allow_set(principal)
        hits = await queries.document_search(
            self._session,
            allow_set=allow_set,
            name_or_query=name_or_query,
            k=min(_MAX_DOCUMENT_HITS, max(1, k)),
            collection_ids=collection_ids,
            source_ids=source_ids,
        )
        # Lexical filename match has no intrinsic relevance score; expose a
        # descending positional score so callers see a stable, ordered ranking.
        return [
            DocumentMatch(
                document_id=hit.document_id,
                document_name=hit.document_name,
                score=rrf_score(position),
            )
            for position, hit in enumerate(hits)
        ]

    async def list_documents(
        self,
        *,
        principal: Principal,
        k: int = _MAX_DOCUMENT_HITS,
        collection_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
    ) -> list[DocumentMatch]:
        """Agent tool ``list_documents``: enumerate the documents the principal can access.

        The enumeration sibling of :meth:`search_documents` — it takes **no query**
        and returns the documents in the principal's allow-set: owned by the caller
        **or** explicitly granted to them (directly or via a grant on the document's
        collection — the cascade). It applies the **same** owner-or-grant predicate
        (``queries._document_permitted``) as :meth:`search_documents`,
        :meth:`get_document`, and the engine-backed :meth:`search_text`, so the four
        agent tools never disagree about what the caller may see (INV-1/INV-2).

        ``k`` caps the count (clamped to ``[1, _MAX_DOCUMENT_HITS]``); the returned
        :class:`DocumentMatch` ids feed :meth:`get_document`. A principal with no
        owned/granted documents yields ``[]`` (never another user's or tenant's).
        """
        allow_set = await self._resolve_allow_set(principal)
        rows = await queries.list_documents(
            self._session,
            allow_set=allow_set,
            k=min(_MAX_DOCUMENT_HITS, max(1, k)),
            collection_ids=collection_ids,
            source_ids=source_ids,
        )
        # A plain listing has no intrinsic relevance score; expose a descending
        # positional score so callers see a stable, ordered ranking (as
        # ``search_documents`` does for its lexical hits).
        return [
            DocumentMatch(
                document_id=row.document_id,
                document_name=row.document_name,
                score=rrf_score(position),
            )
            for position, row in enumerate(rows)
        ]

    async def search_conversation(
        self,
        *,
        principal: Principal,
        messages: MessageRepository,
        session_id: UUID,
        before_created_at: datetime,
        before_message_id: UUID,
        terms: Sequence[str],
        limit: int,
        mentioned_documents: tuple[tuple[UUID, str], ...],
    ) -> tuple[list[Message], dict[UUID, str]]:
        """Authorize transcript sources and stored mentions BEFORE matching (#569).

        The bound reader owns session ownership and the fixed compaction cursor.
        This chokepoint snapshots source permissions ONCE; SQL filters candidates before
        its hard scan cap. The repository simply clips permitted prose and matches
        literal terms in Python over that bounded set. No unknown or forbidden
        assistant body can produce even a match/no-match signal. The returned
        names are that same snapshot, for the handler's final withholding check.
        """
        allow_set = await self._resolve_allow_set(principal)
        stmt = queries.permitted_conversation_documents(
            allow_set=allow_set,
            session_id=session_id,
            mentioned_documents=mentioned_documents,
            dialect=self._session.get_bind().dialect.name,
        )
        permitted = {row[0]: row[1] for row in (await self._session.execute(stmt)).all()}
        rows = await messages.search_for_session_before(
            session_id,
            before_created_at=before_created_at,
            before_message_id=before_message_id,
            terms=terms,
            limit=limit,
            permitted_document_ids=tuple(permitted),
            mentioned_documents=mentioned_documents,
        )
        return rows, permitted

    async def permitted_document_names(
        self,
        *,
        principal: Principal,
        document_ids: list[UUID],
        collection_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
    ) -> dict[UUID, str]:
        """The subset of ``document_ids`` the principal may read, with names.

        ONE bounded metadata query (#446 finding 4) under the identical
        owner-or-grant predicate as every other retrieval chokepoint — the
        evidence-rehydration path needs names only, never document text. Ids
        that are missing, foreign, unpermitted, or outside the supplied
        collection/source scope are simply absent (INV-2 existence non-disclosure).
        """
        if not document_ids:
            return {}
        allow_set = await self._resolve_allow_set(principal)
        stmt = queries.permitted_document_names(
            allow_set=allow_set,
            document_ids=list(document_ids),
            collection_ids=collection_ids,
            source_ids=source_ids,
        )
        rows = (await self._session.execute(stmt)).all()
        return {row[0]: row[1] for row in rows}

    async def valid_chunk_pairs(
        self, *, principal: Principal, chunk_ids: list[UUID]
    ) -> dict[UUID, UUID]:
        """{chunk_id: document_id} for chunks that exist in the caller's tenant.

        Pairs evidence-digest validation with :meth:`permitted_document_names`
        (#446 round-2, finding 4): the caller keeps only (doc, chunk) pairs
        whose chunk genuinely belongs to the permitted document — a corrupt row
        cannot inject arbitrary chunk ids into a prompt.
        """
        if not chunk_ids:
            return {}
        allow_set = await self._resolve_allow_set(principal)
        stmt = queries.valid_chunk_pairs(tenant_id=allow_set.tenant_id, chunk_ids=list(chunk_ids))
        rows = (await self._session.execute(stmt)).all()
        return {row[0]: row[1] for row in rows}

    async def get_document(
        self,
        *,
        principal: Principal,
        document_id: UUID,
        collection_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
    ) -> DocumentText | None:
        """Agent tool ``get_document``: fetch a permitted document's text, or ``None``.

        Returns the reassembled text (chunks in order) of ``document_id`` **iff**
        it is in the principal's allow-set: same tenant **and** owned by them
        **or** explicitly granted to them (directly, or via a grant on its
        collection — the cascade). This is the identical owner-or-grant predicate
        the engine-backed :meth:`search`/:meth:`search_text` and the relational
        :meth:`search_documents`/:meth:`list_documents` use
        (``queries._document_permitted``), so the agent tools never disagree about
        what the caller may read (the consistency #181 established, proven across
        all four in the live parity test). A document that is missing, in another
        tenant, or neither owned nor
        granted yields ``None`` — the runtime treats that as "not found"
        (existence non-disclosure, INV-2; never reveals a foreign document
        exists).
        """
        allow_set = await self._resolve_allow_set(principal)
        row = await queries.load_document_text(
            self._session,
            allow_set=allow_set,
            document_id=document_id,
            collection_ids=collection_ids,
            source_ids=source_ids,
        )
        if row is None:
            return None
        return DocumentText(
            document_id=row.document_id,
            document_name=row.document_name,
            text=row.text,
        )

    async def resolve_document_text(
        self,
        *,
        principal: Principal,
        handle: str,
        collection_ids: list[UUID] | None = None,
        source_ids: list[UUID] | None = None,
    ) -> DocumentResolution:
        """Resolve a ``get_document`` handle to a permitted document (#758).

        ``search_text`` shows a document name and a chunk id, so models pass
        what they saw. This accepts — deterministically, in this order — a
        document UUID (unchanged :meth:`get_document` behaviour), then a chunk
        UUID resolved to its containing document, then (for a non-UUID) an
        exact document name as displayed, case-insensitive and trimmed. The
        literal name wins, including ambiguity; only when it has no permitted
        matches do we try stripping a prefix or parenthetical. The
        tolerant string normalization lives in
        :func:`_normalize_document_handle`; every query leg folds in the
        identical tenant + owner-or-grant predicate as :meth:`get_document`
        (``queries._document_permitted``), so a chunk or name of a document
        the caller may not see resolves exactly like an unknown handle
        (INV-2 existence non-disclosure). Several permitted exact-name
        matches return those candidates only — never a foreign document.
        """
        literal = _normalize_document_handle(handle, literal_name=True)
        if not literal:
            return DocumentResolution()
        allow_set = await self._resolve_allow_set(principal)
        for normalized in dict.fromkeys((literal, _normalize_document_handle(handle))):
            try:
                as_uuid: UUID | None = UUID(normalized)
            except ValueError:
                as_uuid = None
            if as_uuid is not None:
                row = await queries.load_document_text(
                    self._session,
                    allow_set=allow_set,
                    document_id=as_uuid,
                    collection_ids=collection_ids,
                    source_ids=source_ids,
                )
                if row is not None:
                    return DocumentResolution(
                        document=DocumentText(
                            document_id=row.document_id,
                            document_name=row.document_name,
                            text=row.text,
                        )
                    )
                containing = await queries.document_id_for_permitted_chunk(
                    self._session,
                    allow_set=allow_set,
                    chunk_id=as_uuid,
                    collection_ids=collection_ids,
                    source_ids=source_ids,
                )
                if containing is not None:
                    row = await queries.load_document_text(
                        self._session,
                        allow_set=allow_set,
                        document_id=containing,
                        collection_ids=collection_ids,
                        source_ids=source_ids,
                    )
                    if row is not None:
                        return DocumentResolution(
                            document=DocumentText(
                                document_id=row.document_id,
                                document_name=row.document_name,
                                text=row.text,
                            )
                        )
                return DocumentResolution()
            rows = await queries.documents_by_exact_name(
                self._session,
                allow_set=allow_set,
                name=normalized,
                k=_MAX_NAME_CANDIDATES,
                collection_ids=collection_ids,
                source_ids=source_ids,
            )
            if len(rows) == 1:
                row = await queries.load_document_text(
                    self._session,
                    allow_set=allow_set,
                    document_id=rows[0].document_id,
                    collection_ids=collection_ids,
                    source_ids=source_ids,
                )
                if row is not None:
                    return DocumentResolution(
                        document=DocumentText(
                            document_id=row.document_id,
                            document_name=row.document_name,
                            text=row.text,
                        )
                    )
                return DocumentResolution()
            if len(rows) > 1:
                return DocumentResolution(
                    candidates=tuple(
                        DocumentMatch(
                            document_id=row.document_id,
                            document_name=row.document_name,
                            score=rrf_score(position),
                        )
                        for position, row in enumerate(rows)
                    )
                )
        return DocumentResolution()


def _clamp_k(k: int) -> int:
    """Clamp a requested result count into ``[1, _MAX_K]`` (fail-safe, never huge)."""
    return max(1, min(_MAX_K, k))

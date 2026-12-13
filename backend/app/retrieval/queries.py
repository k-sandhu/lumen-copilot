"""The vector + full-text search queries — the only issuer of either (ADR-0004).

This module is the single place in the whole backend that emits a ``pgvector``
ANN query or a Postgres full-text (``to_tsvector``/``plainto_tsquery``) query
(ADR-0004 boundary table: "Vector + lexical retrieval → ``retrieval/``"). It uses
the SQLAlchemy async session and the ``db/`` ORM models for those reads — the
documented ADR-0004 nuance that ``retrieval/`` owns the *search* queries while
general relational CRUD stays in ``db/`` repositories.

**Every** function here takes an :class:`~app.retrieval.permissions.AllowSet` and
folds it into the ``WHERE`` clause: ``tenant_id = :tenant`` (INV-1) **AND**
(``documents.owner_id IN :owners`` **OR** an explicit grant to the requester
covers the document — INV-2, deny-by-default ownership *or* grant). The grant leg
(spec 0004 §2.2, issue #18) is an ``EXISTS`` over the ``grants`` table correlated
to the document: a row whose ``resource`` is **this document** *or* **this
document's collection** (a collection grant **cascades** to its documents),
granted to the requester's ``user`` principal within the same tenant. There is no
function that omits the predicate — the permission filter is structural, not a
caller's responsibility, which is what makes the single chokepoint provable. A
revoked grant (its row deleted) makes the ``EXISTS`` false again, so the document
is excluded once more; deny-by-default is preserved (absence of ownership AND
grant = excluded). Citations inherit the guarantee because they are drawn only
from these retrieved passages.

The functions return **chunk-id rankings** (and small metadata rows), not domain
objects: ranking/fusion is pure and happens in :mod:`app.retrieval.fusion`; the
service hydrates the fused ids into :class:`~app.domain.retrieval.RetrievedPassage`
objects. Keeping the SQL output minimal keeps this module's surface auditable.

These queries require Postgres (pgvector + full-text): they are exercised against
the live compose database (the same offline-skip pattern as the #44 migration
test), not the in-memory SQLite used for the pure unit tests.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar
from uuid import UUID

from sqlalchemy import ColumnElement, Select, String, and_, case, cast, false, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import models
from app.db.repositories import to_document
from app.domain.entities import Document, DocumentStatus
from app.domain.ingestion import SourceLocation, reassemble_chunk_texts
from app.domain.ingestion_diagnostics import IngestionSample
from app.retrieval.permissions import AllowSet
from app.search.filters import acl_freshness_floor

# Preserve the row type of the SELECT through the permission-filter helper so the
# typed columns survive (mypy --strict): a chunk-id select stays a chunk-id select.
_RowT = TypeVar("_RowT", bound=tuple[Any, ...])

# ---------------------------------------------------------------------------
# Plain row carriers — the minimal SQL output the service hydrates into domain
# types. Kept here (not in domain/) because they are this module's wire shape,
# not a domain concept; the service maps them to app.domain.retrieval types.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PassageRow:
    """A hydrated chunk row (the columns a :class:`RetrievedPassage` needs)."""

    chunk_id: UUID
    document_id: UUID
    document_name: str
    document_kind: str
    duration_ms: int | None
    ord: int
    text: str
    char_start: int
    char_end: int
    time_start_ms: int | None
    time_end_ms: int | None
    transcript_segment_id: UUID | None
    transcript_segment_document_id: UUID | None
    speaker_id: str | None
    speaker_name: str | None
    ingestion_attempt: int
    embedding_fingerprint: str | None
    source_locations: tuple[SourceLocation, ...] = ()


def _valid_passage_provenance(row: PassageRow) -> bool:
    """Fail closed before malformed source timing can become a citation.

    Database checks protect the local pair ordering. This hydration guard also
    applies the cross-row duration invariant and prevents ordinary documents
    from accidentally acquiring media-only provenance (spec 0008 §5 / INV-3).
    """
    media_values = (
        row.time_start_ms,
        row.time_end_ms,
        row.transcript_segment_id,
        row.transcript_segment_document_id,
        row.speaker_id,
        row.speaker_name,
    )
    if row.document_kind == "document":
        return all(value is None for value in media_values)
    if row.document_kind not in {"audio", "video"}:
        return False
    start, end = row.time_start_ms, row.time_end_ms
    return (
        row.duration_ms is not None
        and start is not None
        and end is not None
        and 0 <= start < end <= row.duration_ms
        and (
            row.transcript_segment_id is None
            or row.transcript_segment_document_id == row.document_id
        )
        # A chunk spanning several turns has no truthful single segment id.
        # Speaker display metadata, when present, must still be internally
        # coherent even though both segment and speaker are optional.
        and (row.speaker_name is None or row.speaker_id is not None)
    )


@dataclass(frozen=True, slots=True)
class DocumentRow:
    """A document-level match row (the columns a :class:`DocumentMatch` needs)."""

    document_id: UUID
    document_name: str


@dataclass(frozen=True, slots=True)
class DocumentTextRow:
    """A document's reassembled text (the columns a :class:`DocumentText` needs)."""

    document_id: UUID
    document_name: str
    text: str


# ---------------------------------------------------------------------------
# Permission-filtered query builders.
# ---------------------------------------------------------------------------


def _grant_exists(allow_set: AllowSet) -> ColumnElement[bool]:
    """An ``EXISTS`` over ``grants`` admitting a document the requester was granted.

    The grant half of the permission predicate (spec 0004 §2.2, issue #18),
    correlated to ``documents`` (the outer query must have ``documents`` in scope).
    True when, **within the requester's tenant**, there is a grant to the
    requester's ``user`` principal on either:

    * **this document** (``resource_type='document'`` AND ``resource_id =
      documents.id``), or
    * **this document's collection** (``resource_type='collection'`` AND
      ``resource_id = documents.collection_id``) — a collection grant **cascades**
      to its documents.

    The grant may be to either of the requester's principal kinds (ADR-0022 §5):

    * their ``user`` principal (``principal_id = grant_principal_id``), or
    * any ``group`` principal they carry (``principal_id IN allow_set.group_ids``)
      — the group's members all see what the group was granted. An empty
      ``group_ids`` renders no group leg at all, so the predicate degrades to the
      pre-ADR-0022 user-only rule rather than matching every group.

    Tenant-scoped on the grant row too, so a grant minted in another tenant can
    never widen this filter (a cross-tenant grant is invisible). Deletion of the
    grant row (revoke), or removal from the group, makes this ``EXISTS`` false
    again — the document is excluded once more, deny-by-default. Membership is
    re-read per request (ADR-0022 §7), so a removal takes effect immediately
    rather than when a token expires.
    """
    principal_match = [
        and_(
            models.Grant.principal_type == "user",
            models.Grant.principal_id == allow_set.grant_principal_id,
        )
    ]
    if allow_set.group_ids:
        principal_match.append(
            and_(
                models.Grant.principal_type == "group",
                models.Grant.principal_id.in_(allow_set.group_ids),
            )
        )
    return (
        select(models.Grant.id)
        .where(
            models.Grant.tenant_id == allow_set.tenant_id,
            or_(*principal_match),
            or_(
                and_(
                    models.Grant.resource_type == "document",
                    models.Grant.resource_id == models.Document.id,
                ),
                and_(
                    models.Grant.resource_type == "collection",
                    models.Grant.resource_id == models.Document.collection_id,
                ),
            ),
        )
        .exists()
    )


def _acl_principal_overlap(allow_set: AllowSet) -> ColumnElement[bool]:
    """``acl_principals ∩ requester-principals ≠ ∅`` — portably (ADR-0019 §2).

    ``acl_principals`` is a JSON array of principal strings (``user:<uuid>`` /
    ``tenant``) written exclusively by the fail-closed ``map_acl`` normalizer.
    The overlap is expressed as an OR of quoted-substring matches against the
    column's JSON text — portable across Postgres (JSONB) and the offline
    SQLite (TEXT-backed JSON): a JSON string element always renders as
    ``"<value>"`` in both dialects' text form, the vocabulary contains no
    quote/escape characters, and the requester set is tiny (their own ``user:``
    principal + ``tenant``). ``autoescape`` guards the LIKE metacharacters.
    An empty requester set — or a NULL column — matches nothing (fail closed).
    """
    principals = sorted(allow_set.acl_principals)
    if not principals:
        return false()
    rendered = cast(models.Document.acl_principals, String)
    return or_(*[rendered.contains(f'"{p}"', autoescape=True) for p in principals])


def _document_permitted(allow_set: AllowSet) -> ColumnElement[bool]:
    """The document-level **mode-split** permission predicate (INV-2, deny-by-default).

    The reusable boolean every chokepoint ANDs after the ``tenant_id``
    predicate — since ADR-0019 §2 it is split on the exclusive enforcement
    mode (spec 0004 §2.2), and this function plus the engine mirror
    (``search/filters.SearchAllowFilter.to_engine_filter``) are the ONLY two
    places the rule lives:

    * ``acl_enforced = false`` (uploads, ``web``): today's predicate unchanged
      — owned by someone in the allow-set OR an explicit grant covers it
      (directly or via its collection);
    * ``acl_enforced = true`` (managed-connector documents): a **fresh
      mirrored-principal intersection, and nothing else** — the owner and
      grant legs do NOT apply; an empty or stale mirror (``acl_synced_at``
      NULL, or older than ``CONNECTOR_ACL_MAX_AGE_HOURS``) admits no one,
      including the owner.

    Absence of both = excluded. Assumes ``documents`` is in the query's scope.
    """
    return or_(
        and_(
            models.Document.acl_enforced.is_(False),
            or_(
                models.Document.owner_id.in_(allow_set.owner_ids),
                _grant_exists(allow_set),
            ),
        ),
        and_(
            models.Document.acl_enforced.is_(True),
            _acl_principal_overlap(allow_set),
            # NULL acl_synced_at never satisfies >= (stale-stamp ⇒ deny now).
            models.Document.acl_synced_at >= acl_freshness_floor(),
        ),
    )


@dataclass(frozen=True, slots=True)
class HomeDocumentRow:
    """The three projected fields that may appear in a Home document feed."""

    id: UUID
    filename: str
    created_at: datetime


async def ingestion_samples(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    collection_id: UUID,
    since: datetime | None,
    until: datetime | None,
    mime_type: str | None,
) -> AsyncIterator[IngestionSample]:
    """Stream only permitted diagnostic fields, without source text or raw errors."""
    doc = models.Document
    stmt = select(
        doc.id,
        doc.filename,
        doc.mime_type,
        doc.status,
        doc.ingestion_attempts,
        doc.created_at,
        doc.updated_at,
        doc.ingestion_failure["code"].as_string(),
        doc.ingestion_metadata["ingestion_timing"],
    ).where(
        doc.tenant_id == allow_set.tenant_id,
        doc.collection_id == collection_id,
        _document_permitted(allow_set),
    )
    if since is not None:
        stmt = stmt.where(doc.created_at >= since.astimezone(UTC))
    if until is not None:
        stmt = stmt.where(doc.created_at < until.astimezone(UTC))
    if mime_type is not None:
        stmt = stmt.where(doc.mime_type == mime_type)
    rows = await session.stream(stmt.execution_options(yield_per=256))
    async for row in rows:
        yield IngestionSample(*row)


async def list_home_documents(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    uploads: bool,
    before: tuple[datetime, UUID] | None,
    limit: int,
) -> list[HomeDocumentRow]:
    """Project one keyset page of permitted READY documents without joining parents."""
    document = models.Document
    is_upload = and_(
        document.owner_id == allow_set.grant_principal_id,
        document.source_id.is_(None),
    )
    stmt = select(document.id, document.filename, document.created_at).where(
        document.tenant_id == allow_set.tenant_id,
        document.status == DocumentStatus.READY.value,
        _document_permitted(allow_set),
        is_upload if uploads else ~is_upload,
    )
    if before is not None:
        created_at, document_id = before
        stmt = stmt.where(
            or_(
                document.created_at < created_at,
                and_(document.created_at == created_at, document.id < document_id),
            )
        )
    rows = await session.execute(
        stmt.order_by(document.created_at.desc(), document.id.desc()).limit(limit)
    )
    return [
        HomeDocumentRow(
            document_id,
            filename,
            created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=UTC),
        )
        for document_id, filename, created_at in rows
    ]


async def get_permitted_document(
    session: AsyncSession, *, allow_set: AllowSet, document_id: UUID
) -> Document | None:
    """The permitted-document **point read** — one row, one predicate (INV-2).

    Every non-retrieval read path that resolves a single document by id routes
    through here (``/documents/{id}``, ``/text``, and the v2 signed-access /
    transcript endpoints), so a document point read is governed by **exactly**
    the mode-split predicate retrieval uses — :func:`_document_permitted` — and
    not by a second, weaker rule.

    That matters because connector documents are *owned* by the connecting
    admin: an ownership-only check would let that admin read any mirrored file
    through the ``/documents`` surface even when ``acl_enforced=true`` and the
    mirror is empty, stale, or does not list them — the exact escalation the
    exclusive-mode split exists to prevent. Here, an ``acl_enforced`` document
    requires the fresh mirrored-principal intersection and nothing else.

    ``None`` for a missing id, a foreign-tenant id, or a document the requester
    is not permitted — the caller maps all three to **404** (existence
    non-disclosure, never 403). Document *management* (delete) is deliberately
    NOT routed through this predicate: it stays an ownership decision.
    """
    stmt = select(models.Document).where(
        models.Document.tenant_id == allow_set.tenant_id,
        models.Document.id == document_id,
        _document_permitted(allow_set),
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    return to_document(row) if row is not None else None


async def permitted_document_ids(
    session: AsyncSession, *, allow_set: AllowSet, document_ids: Sequence[UUID]
) -> set[UUID]:
    """Which of ``document_ids`` the requester may see (the same predicate).

    The bounded set-membership form of :func:`get_permitted_document`, for
    listing paths that have already fetched a page of rows: one extra query
    over at most a page of ids, so an owner-scoped listing cannot surface a
    connector document whose mirror does not admit the caller. Ids outside the
    allow-set are simply absent.
    """
    ids = list(document_ids)
    if not ids:
        return set()
    stmt = select(models.Document.id).where(
        models.Document.tenant_id == allow_set.tenant_id,
        models.Document.id.in_(ids),
        _document_permitted(allow_set),
    )
    return set((await session.execute(stmt)).scalars().all())


def _document_scope(
    stmt: Select[_RowT],
    *,
    collection_ids: Sequence[UUID] | None = None,
    source_ids: Sequence[UUID] | None = None,
    document_ids: Sequence[UUID] | None = None,
    connector_types: Sequence[str] | None = None,
) -> Select[_RowT]:
    """Fold the assistant knowledge-scope narrowing into a document ``SELECT`` (#581).

    Each non-``None`` axis is an ADDITIONAL ``IN`` filter on ``documents`` layered
    over the INV-2 permission predicate — scope may only narrow, never widen. An
    empty list matches nothing (the strictest narrowing), never "no filter".
    Assumes ``documents`` is in the query's scope.
    """
    if collection_ids is not None:
        stmt = stmt.where(models.Document.collection_id.in_(collection_ids))
    if source_ids is not None:
        stmt = stmt.where(models.Document.source_id.in_(source_ids))
    if document_ids is not None:
        stmt = stmt.where(models.Document.id.in_(document_ids))
    if connector_types is not None:
        stmt = stmt.where(
            select(models.Source.id)
            .where(
                models.Source.id == models.Document.source_id,
                models.Source.tenant_id == models.Document.tenant_id,
                models.Source.type.in_(connector_types),
            )
            .exists()
        )
    return stmt


async def document_ids_for_sources(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    source_ids: Sequence[UUID],
) -> list[UUID]:
    """Permitted READY document ids whose ``source_id`` is in ``source_ids`` (#581).

    The search index carries no ``source_id`` field, so the engine-backed
    passage search resolves a source scope to document ids here — in SQL, under
    the identical tenant + owner-or-grant predicate — and hands them to the
    engine as its ``document_ids`` narrowing. Order is by document id for
    determinism; ranking still comes from the engine.
    """
    return await document_ids_in_scope(session, allow_set=allow_set, source_ids=source_ids)


async def document_ids_in_scope(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    collection_ids: Sequence[UUID] | None = None,
    source_ids: Sequence[UUID] | None = None,
    document_ids: Sequence[UUID] | None = None,
    connector_types: Sequence[str] | None = None,
) -> list[UUID]:
    """Resolve the authoritative intersection of supplied scopes before engine ranking."""
    stmt = select(models.Document.id).where(
        models.Document.tenant_id == allow_set.tenant_id,
        _document_permitted(allow_set),
        models.Document.status == DocumentStatus.READY.value,
    )
    stmt = _document_scope(
        stmt,
        collection_ids=collection_ids,
        source_ids=source_ids,
        document_ids=document_ids,
        connector_types=connector_types,
    )
    return list((await session.execute(stmt.order_by(models.Document.id))).scalars().all())


def permitted_document_names(
    *,
    allow_set: AllowSet,
    document_ids: list[UUID],
    collection_ids: Sequence[UUID] | None = None,
    source_ids: Sequence[UUID] | None = None,
) -> Select[tuple[UUID, str]]:
    """A bounded batch of permitted ``(document_id, filename)`` pairs (#446 f.4).

    ONE metadata query for the evidence-rehydration path — the exact
    tenant + owner-or-grant predicate every retrieval chokepoint uses,
    without reassembling any document text (this path needs names only).
    Ids outside the allow-set are simply absent (existence non-disclosure).
    """
    stmt = select(models.Document.id, models.Document.filename).where(
        models.Document.tenant_id == allow_set.tenant_id,
        models.Document.id.in_(document_ids),
        _document_permitted(allow_set),
    )
    return _document_scope(stmt, collection_ids=collection_ids, source_ids=source_ids)


def permitted_conversation_documents(
    *,
    allow_set: AllowSet,
    session_id: UUID,
    mentioned_documents: Sequence[tuple[UUID, str]],
    dialect: str,
) -> Select[tuple[UUID, str]]:
    """One permission snapshot for session dependencies, without transcript text.

    Restrict metadata to immutable assistant sources and the stored mention map,
    rather than enumerating the caller's entire accessible corpus. The SAME
    retrieval predicate admits IDs and current names together in one SELECT.
    Later recall selection and rendering use these materialized values only.
    """
    ids = models.Message.source_document_ids
    mention_ids = [doc.hex for doc, name in mentioned_documents if name]
    if dialect == "postgresql":
        known = func.jsonb_typeof(ids) == "array"
        sources = func.jsonb_array_elements_text(
            case((known, ids), else_=cast([], JSONB))
        ).table_valued("value", joins_implicitly=True)
        mentions = func.jsonb_array_elements_text(cast(mention_ids, JSONB)).table_valued("value")
    else:
        known = func.json_type(ids) == "array"
        sources = func.json_each(case((known, ids), else_="[]")).table_valued(
            "value", joins_implicitly=True
        )
        mentions = func.json_each(json.dumps(mention_ids)).table_valued("value")
    source_ids = (
        select(func.replace(sources.c.value, "-", ""))
        .select_from(models.Message, sources)
        .where(
            models.Message.tenant_id == allow_set.tenant_id,
            models.Message.session_id == session_id,
            models.Message.role == "assistant",
        )
    )
    document_id = func.replace(cast(models.Document.id, String), "-", "")
    return select(models.Document.id, models.Document.filename).where(
        models.Document.tenant_id == allow_set.tenant_id,
        or_(document_id.in_(source_ids), document_id.in_(select(mentions.c.value))),
        _document_permitted(allow_set),
    )


def valid_chunk_pairs(*, tenant_id: object, chunk_ids: list[UUID]) -> Select[tuple[UUID, UUID]]:
    """(chunk_id, document_id) for chunks that really exist in this tenant.

    The defense-in-depth half of evidence rehydration (#446 round-2, finding
    4): a corrupt digest pairing a permitted document with a foreign/fabricated
    chunk id must not smuggle that id into a prompt — only chunks that belong
    to the claimed document survive the join at the caller.
    """
    return (
        select(models.Chunk.id, models.Chunk.document_id)
        .join(models.Document, models.Chunk.document_id == models.Document.id)
        .where(
            models.Chunk.tenant_id == tenant_id,
            models.Chunk.id.in_(chunk_ids),
            models.Document.status == DocumentStatus.READY.value,
        )
    )


def _permission_filter(stmt: Select[_RowT], allow_set: AllowSet) -> Select[_RowT]:
    """Fold the tenant + ownership/grant predicate into a chunk/document ``SELECT``.

    The single helper every chunk query in this module routes through, so the
    permission predicate is applied in exactly one place and cannot be forgotten:
    the chunk's ``tenant_id`` (INV-1) **and** the owning document being permitted —
    owned by someone in the allow-set **or** explicitly granted to the requester
    (INV-2, deny-by-default ownership-or-grant; a collection grant cascades to its
    documents). Assumes the statement already joins ``chunks`` to ``documents``
    (the caller does the join so the document name is available for citations and
    the grant ``EXISTS`` can correlate to ``documents.id`` / ``collection_id``).
    """
    return stmt.where(
        models.Chunk.tenant_id == allow_set.tenant_id,
        models.Document.status == DocumentStatus.READY.value,
        _document_permitted(allow_set),
    )


def _base_chunk_select() -> (
    Select[
        tuple[
            UUID,
            UUID,
            str,
            str,
            int | None,
            int,
            str,
            int,
            int,
            int | None,
            int | None,
            UUID | None,
            UUID | None,
            str | None,
            str | None,
            int,
            str | None,
            list[dict[str, object]] | None,
        ]
    ]
):
    """A chunk-joined-document select carrying the columns passages need.

    Joins ``chunks`` to their ``documents`` so a hit carries the document name +
    owner (the latter for the permission predicate, the former for citations).
    """
    return (
        select(
            models.Chunk.id,
            models.Chunk.document_id,
            models.Document.filename,
            models.Document.kind,
            models.Document.duration_ms,
            models.Chunk.ord,
            models.Chunk.text,
            models.Chunk.char_start,
            models.Chunk.char_end,
            models.Chunk.time_start_ms,
            models.Chunk.time_end_ms,
            models.Chunk.transcript_segment_id,
            models.TranscriptSegment.document_id.label("transcript_segment_document_id"),
            models.Chunk.speaker_id,
            models.Chunk.speaker_name,
            models.Document.ingestion_attempts,
            models.Chunk.embedding_fingerprint,
            models.Chunk.source_locations,
        )
        .join(models.Document, models.Chunk.document_id == models.Document.id)
        .outerjoin(
            models.TranscriptSegment,
            and_(
                models.TranscriptSegment.id == models.Chunk.transcript_segment_id,
                models.TranscriptSegment.tenant_id == models.Chunk.tenant_id,
            ),
        )
    )


async def semantic_search(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    query_embedding: Sequence[float],
    k: int,
    collection_ids: Sequence[UUID] | None = None,
) -> list[UUID]:
    """Return the top-``k`` chunk ids by pgvector cosine distance (permission-filtered).

    Orders the permitted, embedded chunks by ``embedding <=> :query`` (pgvector
    cosine distance, ascending = most similar first) and returns their ids,
    best→worst. ``NULL`` embeddings (a chunk pending embedding) are excluded.
    Optionally narrows to ``collection_ids``. The ANN index added by the #45
    migration accelerates this; correctness does not depend on it.
    """
    distance = models.Chunk.embedding.cosine_distance(list(query_embedding))
    stmt = (
        select(models.Chunk.id)
        .join(models.Document, models.Chunk.document_id == models.Document.id)
        .where(models.Chunk.embedding.is_not(None))
    )
    stmt = _permission_filter(stmt, allow_set)
    if collection_ids:
        stmt = stmt.where(models.Document.collection_id.in_(collection_ids))
    stmt = stmt.order_by(distance.asc()).limit(k)
    rows = (await session.execute(stmt)).scalars().all()
    return list(rows)


async def lexical_search(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    query: str,
    k: int,
    collection_ids: Sequence[UUID] | None = None,
) -> list[UUID]:
    """Return the top-``k`` chunk ids by Postgres full-text rank (permission-filtered).

    Matches ``to_tsvector('english', text)`` against ``plainto_tsquery('english',
    :query)`` and orders by ``ts_rank`` descending (best first). The GIN index
    added by the #45 migration accelerates the match. Permission-filtered exactly
    like the semantic side (INV-1/INV-2) and optionally narrowed to
    ``collection_ids``. A query that matches nothing returns an empty list.
    """
    tsvector = func.to_tsvector("english", models.Chunk.text)
    tsquery = func.plainto_tsquery("english", query)
    rank = func.ts_rank(tsvector, tsquery)
    stmt = (
        select(models.Chunk.id)
        .join(models.Document, models.Chunk.document_id == models.Document.id)
        .where(tsvector.op("@@")(tsquery))
    )
    stmt = _permission_filter(stmt, allow_set)
    if collection_ids:
        stmt = stmt.where(models.Document.collection_id.in_(collection_ids))
    stmt = stmt.order_by(rank.desc()).limit(k)
    rows = (await session.execute(stmt)).scalars().all()
    return list(rows)


async def load_passages(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    chunk_ids: Sequence[UUID],
    collection_ids: Sequence[UUID] | None = None,
    document_ids: Sequence[UUID] | None = None,
    source_ids: Sequence[UUID] | None = None,
    connector_types: Sequence[str] | None = None,
) -> dict[UUID, PassageRow]:
    """Hydrate fused chunk ids into citation-bearing rows (permission re-checked).

    Given the fused id ranking, fetch each chunk's text + source span + document
    name in one query. The permission predicate is applied **again** here (defense
    in depth: even the hydration step cannot read a row outside the allow-set), so
    a fused id that somehow referenced a foreign-owner chunk would be dropped
    rather than leaked. Returns a mapping ``chunk_id → row`` (the service restores
    the fused order); ids not present in the result were filtered out.
    """
    if not chunk_ids:
        return {}
    stmt = _base_chunk_select().where(models.Chunk.id.in_(chunk_ids))
    stmt = _document_scope(
        stmt,
        collection_ids=collection_ids,
        source_ids=source_ids,
        document_ids=document_ids,
        connector_types=connector_types,
    )
    stmt = _permission_filter(stmt, allow_set)
    result = await session.execute(stmt)
    rows: dict[UUID, PassageRow] = {}
    for (
        cid,
        document_id,
        filename,
        document_kind,
        duration_ms,
        ordinal,
        text,
        char_start,
        char_end,
        time_start_ms,
        time_end_ms,
        transcript_segment_id,
        transcript_segment_document_id,
        speaker_id,
        speaker_name,
        ingestion_attempt,
        embedding_fingerprint,
        locations,
    ) in result.all():
        row = PassageRow(
            chunk_id=cid,
            document_id=document_id,
            document_name=filename,
            document_kind=document_kind,
            duration_ms=duration_ms,
            ord=ordinal,
            text=text,
            char_start=char_start,
            char_end=char_end,
            time_start_ms=time_start_ms,
            time_end_ms=time_end_ms,
            transcript_segment_id=transcript_segment_id,
            transcript_segment_document_id=transcript_segment_document_id,
            speaker_id=speaker_id,
            speaker_name=speaker_name,
            ingestion_attempt=ingestion_attempt,
            embedding_fingerprint=embedding_fingerprint,
            source_locations=tuple(SourceLocation.from_dict(value) for value in locations or []),
        )
        if _valid_passage_provenance(row):
            rows[cid] = row
    return rows


async def document_search(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    name_or_query: str,
    k: int,
    collection_ids: Sequence[UUID] | None = None,
    source_ids: Sequence[UUID] | None = None,
) -> list[DocumentRow]:
    """Return permitted documents matching ``name_or_query`` by filename (lexical).

    The ``search_documents`` tool's query: a case-insensitive substring match on
    the filename within the principal's allow-set (INV-1/INV-2). Permitted =
    owned by the requester **or** explicitly granted to them (directly or via the
    document's collection — the grant cascade). Ordered by filename for a stable
    result; ``k`` caps the count. (Richer metadata search is a fast-follow;
    filename is the MVP signal — matching the #44 repository's own
    ``filename_query`` lexical match.)
    """
    stmt = (
        select(models.Document.id, models.Document.filename)
        .where(
            models.Document.tenant_id == allow_set.tenant_id,
            _document_permitted(allow_set),
            models.Document.status == DocumentStatus.READY.value,
            models.Document.filename.ilike(f"%{name_or_query}%"),
        )
        .order_by(models.Document.filename.asc(), models.Document.id.asc())
        .limit(k)
    )
    stmt = _document_scope(stmt, collection_ids=collection_ids, source_ids=source_ids)
    result = await session.execute(stmt)
    return [DocumentRow(document_id=did, document_name=name) for did, name in result.all()]


async def list_documents(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    k: int,
    collection_ids: Sequence[UUID] | None = None,
    source_ids: Sequence[UUID] | None = None,
) -> list[DocumentRow]:
    """Return the permitted documents for a principal, no query (the ``list_documents`` tool).

    The enumeration counterpart of :func:`document_search`: the identical
    permission predicate (tenant + ownership-or-grant, with the collection-grant
    cascade — INV-1/INV-2) but **without** a filename filter, so it answers "what
    documents can I access" rather than "which match this name". Permitted = owned
    by the requester **or** explicitly granted to them (directly or via the
    document's collection). Ordered by filename for a stable list; ``k`` caps the
    count (the service clamps it to a safe ceiling) so a large corpus can never
    turn into an unbounded scan. A principal with no owned/granted documents yields
    an empty list.
    """
    stmt = (
        select(models.Document.id, models.Document.filename)
        .where(
            models.Document.tenant_id == allow_set.tenant_id,
            _document_permitted(allow_set),
            models.Document.status == DocumentStatus.READY.value,
        )
        .order_by(models.Document.filename.asc(), models.Document.id.asc())
        .limit(k)
    )
    stmt = _document_scope(stmt, collection_ids=collection_ids, source_ids=source_ids)
    result = await session.execute(stmt)
    return [DocumentRow(document_id=did, document_name=name) for did, name in result.all()]


@dataclass(frozen=True, slots=True)
class _ChunkSpanRow:
    """One chunk's text + source span, as read for whole-document reassembly."""

    text: str
    char_start: int
    char_end: int


async def load_document_text(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    document_id: UUID,
    collection_ids: Sequence[UUID] | None = None,
    source_ids: Sequence[UUID] | None = None,
) -> DocumentTextRow | None:
    """Return a permitted document's reassembled text, or ``None`` (INV-2 → not found).

    Checks the allow-set and assistant scope in the same query that reads text.
    The text is the retained parser output (``Document.source_text``) when the
    document has one — the canonical source, byte-exact. Otherwise (documents
    ingested before it was retained) the overlapping chunks are reassembled by
    their stored ``char_start``/``char_end`` offsets so no overlap is repeated
    (#719, spec 0009). The chunk join is conditional on ``source_text IS NULL``,
    so a retained-text document reads ONE row and never touches its chunks.
    Returns
    ``None`` when the document is missing, in another tenant, or owned by another
    user **without** an explicit grant to the requester (directly or via its
    collection) — the ``get_document`` tool maps that to "not found" (existence
    non-disclosure, never a 403). An explicitly-granted document is returned
    (citable), so a granted document is retrievable by the grantee (INV-2).
    """
    stmt = (
        select(
            models.Document.id,
            models.Document.filename,
            models.Document.source_text,
            models.Chunk.text,
            models.Chunk.char_start,
            models.Chunk.char_end,
        )
        .outerjoin(
            models.Chunk,
            and_(
                models.Chunk.document_id == models.Document.id,
                models.Chunk.tenant_id == allow_set.tenant_id,
                # Retained text is canonical; only a legacy document reads chunks.
                models.Document.source_text.is_(None),
            ),
        )
        .where(
            models.Document.id == document_id,
            models.Document.tenant_id == allow_set.tenant_id,
            _document_permitted(allow_set),
            models.Document.status == DocumentStatus.READY.value,
        )
        .order_by(models.Chunk.ord.asc())
    )
    # Out-of-scope ⇒ the same None as missing/foreign (INV-2 non-disclosure, #581).
    stmt = _document_scope(stmt, collection_ids=collection_ids, source_ids=source_ids)
    rows = (await session.execute(stmt)).all()
    if not rows:
        return None
    source_text = rows[0][2]
    if source_text is not None:
        text = source_text
    else:
        # The outer join preserves a permitted empty document as one NULL row.
        text = reassemble_chunk_texts(
            _ChunkSpanRow(text=row[3], char_start=row[4], char_end=row[5])
            for row in rows
            if row[3] is not None
        )
    return DocumentTextRow(document_id=document_id, document_name=rows[0][1], text=text)


async def document_id_for_permitted_chunk(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    chunk_id: UUID,
    collection_ids: Sequence[UUID] | None = None,
    source_ids: Sequence[UUID] | None = None,
) -> UUID | None:
    """The containing document of a chunk the caller may see, or ``None`` (#758).

    Resolves a chunk id shown by ``search_text`` to its document under the
    identical tenant + owner-or-grant predicate as :func:`load_document_text`
    (``_permission_filter`` over the chunk↔document join). A chunk of a
    document the caller may not see — another owner's, another tenant's, or a
    missing chunk — yields ``None``, exactly like an unknown id (INV-2).
    """
    stmt = (
        select(models.Chunk.document_id)
        .join(models.Document, models.Chunk.document_id == models.Document.id)
        .where(models.Chunk.id == chunk_id)
    )
    stmt = _document_scope(stmt, collection_ids=collection_ids, source_ids=source_ids)
    stmt = _permission_filter(stmt, allow_set)
    row = (await session.execute(stmt)).scalar_one_or_none()
    return row


async def documents_by_exact_name(
    session: AsyncSession,
    *,
    allow_set: AllowSet,
    name: str,
    k: int,
    collection_ids: Sequence[UUID] | None = None,
    source_ids: Sequence[UUID] | None = None,
) -> list[DocumentRow]:
    """Permitted documents whose filename equals ``name`` exactly (#758).

    Case-insensitive exact match (the caller trims whitespace) under the
    identical tenant + owner-or-grant predicate as :func:`load_document_text`.
    Only permitted documents can appear, so an ambiguous-name reply listing
    these candidates never discloses a foreign document (INV-2). Ordered by
    filename then id for a deterministic candidate list; ``k`` caps the count.
    """
    stmt = (
        select(models.Document.id, models.Document.filename)
        .where(
            models.Document.tenant_id == allow_set.tenant_id,
            _document_permitted(allow_set),
            models.Document.status == DocumentStatus.READY.value,
            func.lower(models.Document.filename) == func.lower(name.strip()),
        )
        .order_by(models.Document.filename.asc(), models.Document.id.asc())
        .limit(k)
    )
    stmt = _document_scope(stmt, collection_ids=collection_ids, source_ids=source_ids)
    result = await session.execute(stmt)
    return [DocumentRow(document_id=did, document_name=fname) for did, fname in result.all()]

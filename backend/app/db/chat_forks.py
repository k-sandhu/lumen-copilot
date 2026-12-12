"""Bounded, independent snapshots of authorized conversation prefixes."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import Uuid, case, func, insert, literal, select, tuple_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import ScalarSelect

from app.core.errors import ConflictError, DependencyError
from app.db import models
from app.db.repositories import _to_chat_session
from app.domain.chat import AskUserQuestion
from app.domain.entities import ChatSession, MessageRole

_PAGE_SIZE = 128
_MAX_MESSAGES = 8192
_MAX_SOURCES = 4096
_MAX_CITATIONS = 32768
_MAX_CITATIONS_PER_PAGE = 2048
_MAX_HANDLE_NUMBER = (1 << 31) - 1001
_HANDLE = re.compile(r"[SW]([1-9][0-9]{0,9})")
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class ChatForkResult:
    session: ChatSession
    message_count: int
    citation_count: int


@dataclass(frozen=True, slots=True)
class _Evidence:
    sources: frozenset[UUID]
    handles: frozenset[str]
    count: int


def _unsafe() -> ConflictError:
    return ConflictError("This conversation prefix cannot be forked.", code="fork_prefix_unsafe")


def _too_large() -> ConflictError:
    return ConflictError(
        "This conversation prefix exceeds the fork limit. Choose an earlier answer.",
        code="fork_prefix_limit",
    )


def _complete(finish: str | None, content_length: int, question: dict[str, object] | None) -> bool:
    if finish not in (None, "stop", "ask_user"):
        return False
    if question is not None or finish == "ask_user":
        return AskUserQuestion.from_payload(question) is not None
    return content_length > 0


def _document_ids(raw: list[str] | None) -> set[UUID]:
    if not isinstance(raw, list):
        raise _unsafe()
    if len(raw) > _MAX_SOURCES:
        raise _too_large()
    try:
        return {UUID(value) for value in raw}
    except (ValueError, AttributeError, TypeError) as exc:
        raise _unsafe() from exc


def _compatible(actual: object, required: dict[str, object]) -> bool:
    return isinstance(actual, dict) and all(
        actual.get(key) == value for key, value in required.items()
    )


class ChatForkRepository:
    def __init__(self, session: AsyncSession, tenant_id: UUID) -> None:
        self._session = session
        self._tenant_id = tenant_id

    async def fork(
        self,
        *,
        owner_id: UUID,
        session_id: UUID,
        message_id: UUID,
        authorize: Callable[[ChatSession, tuple[UUID, ...]], Awaitable[None]],
    ) -> ChatForkResult | None:
        try:
            return await self._snapshot(owner_id, session_id, message_id, authorize)
        except SQLAlchemyError:
            raise DependencyError("Could not copy the selected history. Try again.") from None

    async def _snapshot(
        self,
        owner_id: UUID,
        session_id: UUID,
        message_id: UUID,
        authorize: Callable[[ChatSession, tuple[UUID, ...]], Awaitable[None]],
    ) -> ChatForkResult | None:
        parent = await self._session.scalar(
            select(models.ChatSession)
            .where(
                models.ChatSession.tenant_id == self._tenant_id,
                models.ChatSession.owner_id == owner_id,
                models.ChatSession.id == session_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if parent is None:
            return None
        boundary = await self._session.scalar(
            select(models.Message.role).where(
                models.Message.tenant_id == self._tenant_id,
                models.Message.session_id == session_id,
                models.Message.id == message_id,
            )
        )
        if boundary is None:
            return None
        if boundary != MessageRole.ASSISTANT.value:
            raise _unsafe()

        message_ids: list[UUID] = []
        source_ids: set[UUID] = set()
        handle_ids: set[str] = set()
        last: UUID | None = None
        examined = 0
        citation_count = 0
        while True:
            page = await self._prefix_page(session_id, message_id, last)
            examined += len(page)
            if examined > _MAX_MESSAGES:
                raise _too_large()
            assistants: list[UUID] = []
            for row_id, role, finish, content_length, question, provenance in page:
                if role == MessageRole.ASSISTANT.value and _complete(
                    finish, content_length, question
                ):
                    assistants.append(row_id)
                    source_ids.update(_document_ids(provenance))
                elif role != MessageRole.USER.value:
                    if row_id == message_id:
                        raise _unsafe()
                    continue
                message_ids.append(row_id)
            evidence = await self._evidence(session_id, assistants)
            citation_count += evidence.count
            source_ids.update(evidence.sources)
            handle_ids.update(evidence.handles)
            if len(source_ids) > _MAX_SOURCES or citation_count > _MAX_CITATIONS:
                raise _too_large()
            if len(page) < _PAGE_SIZE:
                break
            last = page[-1][0]

        if not message_ids or message_ids[-1] != message_id:
            raise _unsafe()
        required_sources = tuple(sorted(source_ids))
        await authorize(_to_chat_session(parent), required_sources)

        # A branch keeps the original timestamps. Sort fresh UUIDs in the same
        # order across all pages to preserve tied timestamps without changing them.
        id_prefix = uuid4().int & ~0xFFFF
        new_ids = {
            source: UUID(int=id_prefix | ordinal) for ordinal, source in enumerate(message_ids)
        }
        # Start beyond known/reserved parent numbers so old markers never
        # accidentally resolve to a newly issued handle after the fork.
        next_handle = max((int(handle[1:]) + 1 for handle in handle_ids), default=1)
        next_handle = max(next_handle, parent.handle_next)
        if next_handle > _MAX_HANDLE_NUMBER:
            raise _too_large()

        # The outer transaction owns audit and commit. A savepoint prevents a
        # refused write from leaving a partial child even if the caller audits it.
        if self._session.get_bind().dialect.name == "sqlite":
            # SQLite legacy transaction control starts no transaction on SELECT.
            # Releasing an outermost savepoint would commit before the audit.
            connection = await self._session.connection()
            raw = await connection.get_raw_connection()
            driver = raw.driver_connection
            if driver is None:
                raise DependencyError("Conversation storage unavailable.")
            if not driver.in_transaction:
                await connection.exec_driver_sql("BEGIN")
        async with self._session.begin_nested():
            child = models.ChatSession(
                tenant_id=self._tenant_id,
                owner_id=owner_id,
                title="Forked conversation",
                model=parent.model,
                assistant_id=parent.assistant_id,
                assistant_version_id=parent.assistant_version_id,
                assistant_bound=parent.assistant_bound,
                handle_next=next_handle,
                fork_origin_session_id=session_id,
                fork_origin_message_id=message_id,
                fork_source_document_ids=[str(value) for value in required_sources],
            )
            self._session.add(child)
            await self._session.flush()
            copied_citations = 0
            for offset in range(0, len(message_ids), _PAGE_SIZE):
                mapping = {
                    source: new_ids[source] for source in message_ids[offset : offset + _PAGE_SIZE]
                }
                await self._copy_messages(session_id, child.id, mapping)
                if citation_count:
                    copied_citations += await self._copy_citations(mapping)
            if copied_citations != citation_count:
                raise _unsafe()
            await self._copy_handles(session_id, child.id, sorted(handle_ids))

        return ChatForkResult(_to_chat_session(child), len(message_ids), citation_count)

    async def _prefix_page(
        self, session_id: UUID, boundary_id: UUID, after_id: UUID | None
    ) -> list[tuple[UUID, str, str | None, int, dict[str, object] | None, list[str] | None]]:
        message = models.Message
        anchor = aliased(message)

        def position(row_id: UUID) -> ScalarSelect[object]:
            # Compare native DB values so timestamp precision/normalization by
            # a driver cannot split equal timestamps between pages.
            return (
                select(anchor.created_at, anchor.id)
                .where(
                    anchor.tenant_id == self._tenant_id,
                    anchor.session_id == session_id,
                    anchor.id == row_id,
                )
                .scalar_subquery()
            )

        key = tuple_(message.created_at, message.id)
        stmt = (
            select(
                message.id,
                message.role,
                message.finish_reason,
                func.length(func.trim(message.content)),
                message.question,
                message.source_document_ids,
            )
            .where(
                message.tenant_id == self._tenant_id,
                message.session_id == session_id,
                key <= position(boundary_id),
            )
            .order_by(message.created_at, message.id)
            .limit(_PAGE_SIZE)
            .with_for_update(read=True)
        )
        if after_id is not None:
            stmt = stmt.where(key > position(after_id))
        return list((await self._session.execute(stmt)).tuples().all())

    async def _evidence(self, session_id: UUID, ids: Sequence[UUID]) -> _Evidence:
        if not ids:
            return _Evidence(frozenset(), frozenset(), 0)
        citation, chunk, document = models.Citation, models.Chunk, models.Document
        corpus = (
            await self._session.execute(
                select(
                    citation.handle,
                    citation.chunk_id,
                    citation.char_start,
                    citation.char_end,
                    document.id,
                )
                .select_from(citation)
                .outerjoin(
                    chunk, (chunk.id == citation.chunk_id) & (chunk.tenant_id == self._tenant_id)
                )
                .outerjoin(
                    document,
                    (document.id == chunk.document_id) & (document.tenant_id == self._tenant_id),
                )
                .where(citation.tenant_id == self._tenant_id, citation.message_id.in_(ids))
                .limit(_MAX_CITATIONS_PER_PAGE + 1)
                .with_for_update(read=True, of=citation)
            )
        ).all()
        web = models.WebCitation
        web_rows = (
            await self._session.execute(
                select(web.handle, web.url, web.title, web.snippet)
                .where(web.tenant_id == self._tenant_id, web.message_id.in_(ids))
                .limit(_MAX_CITATIONS_PER_PAGE + 1)
                .with_for_update(read=True)
            )
        ).all()
        count = len(corpus) + len(web_rows)
        if count > _MAX_CITATIONS_PER_PAGE:
            raise _too_large()

        documents: set[UUID] = set()
        needed: dict[str, dict[str, object]] = {}

        def require(handle: str, prefix: str, entry: dict[str, object]) -> None:
            if _HANDLE.fullmatch(handle) is None or not handle.startswith(prefix):
                raise _unsafe()
            if needed.setdefault(handle, entry) != entry:
                raise _unsafe()

        for handle, chunk_id, start, end, document_id in corpus:
            if document_id is None:
                raise _unsafe()
            documents.add(document_id)
            if handle is not None:
                require(
                    handle,
                    "S",
                    {
                        "kind": "passage",
                        "document_id": str(document_id),
                        "chunk_id": str(chunk_id),
                        "char_start": start,
                        "char_end": end,
                    },
                )
        for handle, url, title, snippet in web_rows:
            require(handle, "W", {"kind": "web", "url": url, "title": title, "text": snippet})

        handles = frozenset(needed)
        for handle, entry in await self._handle_rows(session_id, sorted(handles)):
            required = needed.pop(handle)
            if not _compatible(entry, required):
                raise _unsafe()
            if handle.startswith("S") and _SHA256.fullmatch(str(entry.get("fingerprint"))) is None:
                raise _unsafe()
        if needed:
            raise _unsafe()
        return _Evidence(frozenset(documents), handles, count)

    async def _handle_rows(
        self, session_id: UUID, handles: list[str]
    ) -> list[tuple[str, dict[str, object]]]:
        source = models.SourceHandle
        rows: list[tuple[str, dict[str, object]]] = []
        for offset in range(0, len(handles), _PAGE_SIZE):
            page = handles[offset : offset + _PAGE_SIZE]
            stmt = (
                select(source.handle, source.evidence)
                .where(
                    source.tenant_id == self._tenant_id,
                    source.session_id == session_id,
                    source.handle.in_(page),
                )
                .with_for_update(read=True)
            )
            rows.extend((await self._session.execute(stmt)).tuples().all())
        return rows

    async def _copy_messages(self, session_id: UUID, child_id: UUID, ids: dict[UUID, UUID]) -> None:
        message = models.Message
        new_id = case(ids, value=message.id)
        stmt = select(
            new_id,
            message.tenant_id,
            literal(child_id, type_=Uuid()),
            message.role,
            message.content,
            message.model,
            message.question,
            message.finish_reason,
            message.limit_kind,
            message.source_document_ids,
            message.created_at,
            message.created_at,
        ).where(
            message.tenant_id == self._tenant_id,
            message.session_id == session_id,
            message.id.in_(ids),
        )
        copied = await self._session.execute(
            insert(message)
            .from_select(
                [
                    "id",
                    "tenant_id",
                    "session_id",
                    "role",
                    "content",
                    "model",
                    "question",
                    "finish_reason",
                    "limit_kind",
                    "source_document_ids",
                    "created_at",
                    "updated_at",
                ],
                stmt,
            )
            .returning(message.id)
        )
        if len(copied.scalars().all()) != len(ids):
            raise _unsafe()

    async def _copy_citations(self, ids: dict[UUID, UUID]) -> int:
        document = models.Citation
        web = models.WebCitation
        corpus_rows = (
            await self._session.scalars(
                select(document)
                .where(
                    document.tenant_id == self._tenant_id,
                    document.message_id.in_(ids),
                )
                .limit(_MAX_CITATIONS_PER_PAGE + 1)
            )
        ).all()
        web_rows = (
            await self._session.scalars(
                select(web)
                .where(
                    web.tenant_id == self._tenant_id,
                    web.message_id.in_(ids),
                )
                .limit(_MAX_CITATIONS_PER_PAGE + 1)
            )
        ).all()
        count = len(corpus_rows) + len(web_rows)
        if count > _MAX_CITATIONS_PER_PAGE:
            raise _too_large()
        if corpus_rows:
            await self._session.execute(
                insert(document),
                [
                    {
                        "tenant_id": self._tenant_id,
                        "message_id": ids[row.message_id],
                        "chunk_id": row.chunk_id,
                        "char_start": row.char_start,
                        "char_end": row.char_end,
                        "score": row.score,
                        "time_start_ms": row.time_start_ms,
                        "time_end_ms": row.time_end_ms,
                        "transcript_segment_id": row.transcript_segment_id,
                        "speaker_id": row.speaker_id,
                        "speaker_name": row.speaker_name,
                        "handle": row.handle,
                        "created_at": row.created_at,
                        "updated_at": row.created_at,
                    }
                    for row in corpus_rows
                ],
            )
        if web_rows:
            await self._session.execute(
                insert(web),
                [
                    {
                        "tenant_id": self._tenant_id,
                        "message_id": ids[row.message_id],
                        "handle": row.handle,
                        "url": row.url,
                        "title": row.title,
                        "snippet": row.snippet,
                    }
                    for row in web_rows
                ],
            )
        return count

    async def _copy_handles(self, session_id: UUID, child_id: UUID, handles: list[str]) -> None:
        for offset in range(0, len(handles), _PAGE_SIZE):
            page = handles[offset : offset + _PAGE_SIZE]
            rows = await self._handle_rows(session_id, page)
            if len(rows) != len(page):
                raise _unsafe()
            await self._session.execute(
                insert(models.SourceHandle),
                [
                    {
                        "tenant_id": self._tenant_id,
                        "session_id": child_id,
                        "handle": name,
                        "evidence": evidence,
                    }
                    for name, evidence in rows
                ],
            )

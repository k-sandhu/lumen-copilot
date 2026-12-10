"""Answer finalisation persists N citations in constant round-trips (issue #529).

Before #529 ``ChatRuntime._persist`` called ``CitationRepository.add`` once per
citation, and each call issued its own source-chunk SELECT plus its own flush
(one INSERT) — 2N database round-trips sitting between the last streamed token
and the ``done`` envelope. These tests pin the batched contract:

* the citation phase is one flush with one ``INSERT INTO citations`` and one
  source-chunk SELECT, regardless of N;
* the stored citations come back in input order, each with its own row id;
* INV-3 validation still runs for every citation, fails closed on the first
  invalid one (cross-tenant chunk, bad media span) and writes nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db import models
from app.db.repositories import (
    ChatSessionRepository,
    ChunkRepository,
    CitationInput,
    CitationRepository,
    CollectionRepository,
    DocumentRepository,
    MessageRepository,
    TenantRepository,
    TranscriptRepository,
    TranscriptSegmentInput,
    TranscriptSpeakerInput,
    UserRepository,
)
from app.domain.chat import GroundedCitation
from app.domain.entities import DocumentKind, DocumentStatus, MessageRole, Role
from app.services.chat_runtime import ChatRuntime
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with eng.begin() as connection:
        await connection.run_sync(copy_sqlite_schema)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest_asyncio.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        yield db


class _Seed:
    tenant_id: uuid.UUID
    other_tenant_id: uuid.UUID
    session_id: uuid.UUID
    document_id: uuid.UUID
    chunk_ids: list[uuid.UUID]
    media_document_id: uuid.UUID
    media_chunk_id: uuid.UUID
    segment_id: uuid.UUID
    foreign_chunk_id: uuid.UUID


async def _document(
    session: AsyncSession, tenant_id: uuid.UUID, owner_id: uuid.UUID, collection_id: uuid.UUID
) -> uuid.UUID:
    doc = await DocumentRepository(session, tenant_id).create(
        owner_id=owner_id,
        collection_id=collection_id,
        filename=f"{uuid.uuid4().hex}.txt",
        mime_type="text/plain",
        size_bytes=1,
        storage_key=f"{tenant_id}/{uuid.uuid4().hex}.txt",
        acl_enforced=False,
    )
    return doc.id


@pytest_asyncio.fixture
async def seed(session: AsyncSession) -> _Seed:
    s = _Seed()
    s.tenant_id = (await TenantRepository(session).create(name="Acme")).id
    s.other_tenant_id = (await TenantRepository(session).create(name="Globex")).id
    owner = await UserRepository(session, s.tenant_id).create(
        email="owner@a.test", password_hash="h", roles=[Role.MEMBER]
    )
    collection = await CollectionRepository(session, s.tenant_id).create(
        owner_id=owner.id, name="Docs"
    )
    s.document_id = await _document(session, s.tenant_id, owner.id, collection.id)
    chunks = ChunkRepository(session, s.tenant_id)
    s.chunk_ids = [
        (
            await chunks.add(
                document_id=s.document_id,
                ord=i,
                text=f"passage {i}",
                char_start=i * 10,
                char_end=i * 10 + 9,
            )
        ).id
        for i in range(4)
    ]

    media = await DocumentRepository(session, s.tenant_id).create(
        owner_id=owner.id,
        collection_id=collection.id,
        filename="meeting.mp3",
        mime_type="audio/mpeg",
        size_bytes=1,
        storage_key=f"{s.tenant_id}/meeting.mp3",
        acl_enforced=False,
        kind=DocumentKind.AUDIO,
        status=DocumentStatus.READY,
    )
    await DocumentRepository(session, s.tenant_id).update_media_metadata(
        media.id,
        kind=DocumentKind.AUDIO,
        duration_ms=5_000,
        transcript_language="en",
        transcription_model="test",
    )
    s.media_document_id = media.id
    s.segment_id = uuid.uuid4()
    await TranscriptRepository(session, s.tenant_id).replace_for_document(
        media.id,
        speakers=[TranscriptSpeakerInput(speaker_id="speaker-1")],
        segments=[
            TranscriptSegmentInput(
                id=s.segment_id,
                ordinal=0,
                speaker_id="speaker-1",
                start_ms=1_000,
                end_ms=3_000,
                char_start=0,
                char_end=5,
                text="hello",
            )
        ],
    )
    s.media_chunk_id = (
        await chunks.add(
            document_id=media.id,
            ord=0,
            text="hello",
            char_start=0,
            char_end=5,
            time_start_ms=1_000,
            time_end_ms=3_000,
            transcript_segment_id=s.segment_id,
            speaker_id="speaker-1",
            speaker_name=None,
        )
    ).id

    other_owner = await UserRepository(session, s.other_tenant_id).create(
        email="owner@b.test", password_hash="h", roles=[Role.MEMBER]
    )
    other_collection = await CollectionRepository(session, s.other_tenant_id).create(
        owner_id=other_owner.id, name="Theirs"
    )
    other_doc = await _document(session, s.other_tenant_id, other_owner.id, other_collection.id)
    s.foreign_chunk_id = (
        await ChunkRepository(session, s.other_tenant_id).add(
            document_id=other_doc, ord=0, text="secret", char_start=0, char_end=6
        )
    ).id

    chat = await ChatSessionRepository(session, s.tenant_id).create(
        owner_id=owner.id, model="test/model"
    )
    s.session_id = chat.id
    await session.commit()
    return s


def _grounded(seed: _Seed, chunk_id: uuid.UUID, start: int, *, media: bool = False) -> Any:
    return GroundedCitation(
        id=None,
        document_id=seed.media_document_id if media else seed.document_id,
        document_name="meeting.mp3" if media else "doc.txt",
        chunk_id=chunk_id,
        snippet="snippet",
        char_start=start,
        char_end=start + 3,
        score=0.5,
        time_start_ms=1_000 if media else None,
        time_end_ms=3_000 if media else None,
        transcript_segment_id=seed.segment_id if media else None,
        speaker_id="speaker-1" if media else None,
        handle=f"h{start}",
    )


class _Counter:
    def __init__(self, engine: AsyncEngine, session: AsyncSession) -> None:
        self.statements: list[str] = []
        self.flushes = 0
        self._engine = engine
        self._session = session

    def _on_execute(self, conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        self.statements.append(" ".join(statement.split()).lower())

    def _on_flush(self, *args: Any) -> None:
        self.flushes += 1

    def __enter__(self) -> _Counter:
        event.listen(self._engine.sync_engine, "before_cursor_execute", self._on_execute)
        event.listen(self._session.sync_session, "after_flush", self._on_flush)
        return self

    def __exit__(self, *exc: object) -> None:
        event.remove(self._engine.sync_engine, "before_cursor_execute", self._on_execute)
        event.remove(self._session.sync_session, "after_flush", self._on_flush)

    def count(self, prefix: str) -> int:
        return sum(1 for s in self.statements if s.startswith(prefix))


async def _persist(session: AsyncSession, seed: _Seed, citations: list[Any]) -> list[Any]:
    return await ChatRuntime.__new__(ChatRuntime)._persist(  # noqa: SLF001
        session=session,
        tenant_id=seed.tenant_id,
        session_id=seed.session_id,
        assistant_message_id=uuid.uuid4(),
        model="test/model",
        content="answer",
        citations=citations,
        prompt_context=[],
    )


@pytest.mark.parametrize("n", [1, 6])
async def test_persist_citations_cost_constant_round_trips(
    engine: AsyncEngine, session: AsyncSession, seed: _Seed, n: int
) -> None:
    chunk_cycle = [*seed.chunk_ids, seed.chunk_ids[0]]  # includes a repeated chunk
    citations = [_grounded(seed, chunk_cycle[i % len(chunk_cycle)], 40 - i) for i in range(n)]

    with _Counter(engine, session) as counter:
        stored = await _persist(session, seed, citations)

    # One flush for the assistant message row, exactly one for all citations.
    assert counter.flushes == 2
    assert counter.count("insert into citations") == 1
    # One INV-3 source lookup for the whole batch, not one per citation.
    assert counter.count("select") == 1
    assert len(stored) == n


async def test_persist_returns_citations_in_input_order_with_row_ids(
    session: AsyncSession, seed: _Seed
) -> None:
    citations = [
        _grounded(seed, seed.chunk_ids[2], 30),
        _grounded(seed, seed.media_chunk_id, 2, media=True),
        _grounded(seed, seed.chunk_ids[0], 10),
        _grounded(seed, seed.chunk_ids[2], 1),
    ]
    stored = await _persist(session, seed, citations)
    await session.commit()

    assert [(c.chunk_id, c.char_start, c.handle) for c in stored] == [
        (c.chunk_id, c.char_start, c.handle) for c in citations
    ]
    ids = [c.id for c in stored]
    assert all(isinstance(i, uuid.UUID) for i in ids)
    assert len(set(ids)) == len(ids)
    rows = {
        row.id: row
        for row in (
            await session.execute(select(models.Citation).where(models.Citation.id.in_(ids)))
        ).scalars()
    }
    for citation in stored:
        row = rows[citation.id]
        assert (row.chunk_id, row.char_start, row.char_end, row.handle) == (
            citation.chunk_id,
            citation.char_start,
            citation.char_end,
            citation.handle,
        )
    media_row = rows[stored[1].id]
    assert (media_row.time_start_ms, media_row.time_end_ms) == (1_000, 3_000)
    assert media_row.transcript_segment_id == seed.segment_id
    assert media_row.speaker_id == "speaker-1"


async def _citation_count(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count(models.Citation.id)))).scalar_one())


async def test_add_many_refuses_cross_tenant_chunk_and_writes_nothing(
    session: AsyncSession, seed: _Seed
) -> None:
    """INV-3: a citation to another tenant's chunk fails closed — whole batch."""
    message = await MessageRepository(session, seed.tenant_id).add(
        session_id=seed.session_id, role=MessageRole.ASSISTANT, content="answer"
    )
    repo = CitationRepository(session, seed.tenant_id)
    with pytest.raises(ValueError, match="not in the repository tenant"):
        await repo.add_many(
            message_id=message.id,
            citations=[
                CitationInput(chunk_id=seed.chunk_ids[0], char_start=0, char_end=3),
                CitationInput(chunk_id=seed.foreign_chunk_id, char_start=0, char_end=3),
                CitationInput(chunk_id=seed.chunk_ids[1], char_start=0, char_end=3),
            ],
        )
    assert await _citation_count(session) == 0


async def test_add_many_reports_the_first_invalid_citation_in_order(
    session: AsyncSession, seed: _Seed
) -> None:
    message = await MessageRepository(session, seed.tenant_id).add(
        session_id=seed.session_id, role=MessageRole.ASSISTANT, content="answer"
    )
    repo = CitationRepository(session, seed.tenant_id)
    with pytest.raises(ValueError, match="outside its source chunk"):
        await repo.add_many(
            message_id=message.id,
            citations=[
                CitationInput(chunk_id=seed.chunk_ids[0], char_start=0, char_end=3),
                # Media span wider than its chunk — the first failure in order.
                CitationInput(
                    chunk_id=seed.media_chunk_id,
                    char_start=0,
                    char_end=3,
                    time_start_ms=0,
                    time_end_ms=4_000,
                ),
                CitationInput(chunk_id=seed.foreign_chunk_id, char_start=0, char_end=3),
            ],
        )
    assert await _citation_count(session) == 0


async def test_add_many_validates_media_citations_with_one_segment_lookup(
    engine: AsyncEngine, session: AsyncSession, seed: _Seed
) -> None:
    message = await MessageRepository(session, seed.tenant_id).add(
        session_id=seed.session_id, role=MessageRole.ASSISTANT, content="answer"
    )
    media = CitationInput(
        chunk_id=seed.media_chunk_id,
        char_start=0,
        char_end=3,
        time_start_ms=1_000,
        time_end_ms=3_000,
        transcript_segment_id=seed.segment_id,
        speaker_id="speaker-1",
    )
    with _Counter(engine, session) as counter:
        stored = await CitationRepository(session, seed.tenant_id).add_many(
            message_id=message.id, citations=[media, media, media]
        )
    assert len(stored) == 3
    assert counter.count("select") == 2  # sources + transcript segments
    assert counter.count("insert into citations") == 1
    assert counter.flushes == 1


async def test_add_many_with_no_citations_touches_no_rows(
    engine: AsyncEngine, session: AsyncSession, seed: _Seed
) -> None:
    message = await MessageRepository(session, seed.tenant_id).add(
        session_id=seed.session_id, role=MessageRole.ASSISTANT, content="answer"
    )
    with _Counter(engine, session) as counter:
        assert (
            await CitationRepository(session, seed.tenant_id).add_many(
                message_id=message.id, citations=[]
            )
            == []
        )
    assert counter.statements == []
    assert counter.flushes == 0

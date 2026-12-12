"""Persistence invariants for independent, bounded conversation forks (spec 0052)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.errors import ConflictError, DependencyError
from app.db import models
from app.db.chat_forks import ChatForkRepository
from app.domain.entities import ChatSession
from tests._db_helpers import copy_sqlite_schema

_BASE = datetime(2026, 12, 11, tzinfo=UTC)


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_foreign_keys(connection, _record) -> None:
        connection.execute("PRAGMA foreign_keys = ON")

    try:
        async with engine.begin() as connection:
            await connection.run_sync(copy_sqlite_schema)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


async def _chat(
    db: AsyncSession, tenant: models.Tenant | None = None, title: str = "private title"
) -> models.ChatSession:
    tenant = tenant or models.Tenant(name="synthetic tenant")
    db.add(tenant)
    await db.flush()
    owner = models.User(
        tenant_id=tenant.id,
        email=f"{uuid4()}@example.test",
        password_hash="unused",
        roles=["member"],
    )
    db.add(owner)
    await db.flush()
    chat = models.ChatSession(
        tenant_id=tenant.id, owner_id=owner.id, title=title, model="test/model"
    )
    db.add(chat)
    await db.flush()
    return chat


async def _message(
    db: AsyncSession,
    chat: models.ChatSession,
    key: int,
    role: str,
    content: str,
    *,
    at: datetime = _BASE,
    source_ids: list[str] | None = None,
    finish: str | None = None,
) -> models.Message:
    row = models.Message(
        id=UUID(int=key),
        tenant_id=chat.tenant_id,
        session_id=chat.id,
        role=role,
        content=content,
        model=None if role == "user" else "test/model",
        created_at=at,
        source_document_ids=source_ids,
        finish_reason=finish,
    )
    db.add(row)
    await db.flush()
    return row


async def test_fork_copies_only_prefix_preserves_order_and_survives_origin_removal(
    db: AsyncSession,
) -> None:
    original = await _chat(db)
    question = await _message(db, original, 1, "user", "First question")
    await _message(db, original, 2, "assistant", "Stopped", finish="cancelled")
    boundary = await _message(db, original, 3, "assistant", "Visible answer", source_ids=[])
    await _message(db, original, 4, "user", "Later question")
    calls: list[tuple[UUID, tuple[UUID, ...]]] = []

    async def authorize(parent: ChatSession, source_ids: tuple[UUID, ...]) -> None:
        calls.append((parent.id, source_ids))

    repo = ChatForkRepository(db, original.tenant_id)
    result = await repo.fork(
        owner_id=original.owner_id,
        session_id=original.id,
        message_id=boundary.id,
        authorize=authorize,
    )
    assert result is not None and result.message_count == 2 and result.citation_count == 0
    assert calls == [(original.id, ())]
    child = result.session
    assert child.id != original.id and child.title != original.title
    assert child.model == original.model and child.fork_source_document_ids == ()
    assert (child.fork_origin_session_id, child.fork_origin_message_id) == (
        original.id,
        boundary.id,
    )
    stmt = (
        select(models.Message)
        .where(models.Message.session_id == child.id)
        .order_by(models.Message.created_at, models.Message.id)
    )
    rows = (await db.scalars(stmt)).all()
    assert [row.content for row in rows] == ["First question", "Visible answer"]
    assert not {question.id, boundary.id}.intersection(row.id for row in rows)
    await _message(db, original, 5, "assistant", "Later answer", at=_BASE + timedelta(seconds=1))
    assert len((await db.scalars(stmt)).all()) == 2
    await db.execute(delete(models.ChatSession).where(models.ChatSession.id == original.id))
    retained = await db.get(models.ChatSession, child.id, populate_existing=True)
    assert retained is not None and retained.fork_source_document_ids == []
    assert retained.fork_origin_session_id is None and retained.fork_origin_message_id is None
    assert [row.content for row in (await db.scalars(stmt)).all()] == [
        "First question",
        "Visible answer",
    ]


async def test_fork_rejects_foreign_pair_cancelled_boundary_and_unknown_provenance(
    db: AsyncSession,
) -> None:
    original = await _chat(db)
    other = await _chat(db)
    unknown = await _message(db, original, 1, "assistant", "Legacy answer")
    cancelled = await _message(db, original, 2, "assistant", "Partial", finish="cancelled")
    valid = await _message(db, original, 3, "assistant", "Known", source_ids=[])
    foreign = await _message(db, other, 4, "assistant", "Other", source_ids=[])

    async def unexpected_authorize(parent: ChatSession, source_ids: tuple[UUID, ...]) -> None:
        pytest.fail("invalid prefixes must fail before authorization")

    repo = ChatForkRepository(db, original.tenant_id)
    assert (
        await repo.fork(
            owner_id=original.owner_id,
            session_id=original.id,
            message_id=foreign.id,
            authorize=unexpected_authorize,
        )
        is None
    )
    assert (
        await repo.fork(
            owner_id=other.owner_id,
            session_id=original.id,
            message_id=valid.id,
            authorize=unexpected_authorize,
        )
        is None
    )
    for boundary in (unknown, cancelled, valid):
        with pytest.raises(ConflictError):
            await repo.fork(
                owner_id=original.owner_id,
                session_id=original.id,
                message_id=boundary.id,
                authorize=unexpected_authorize,
            )
    assert len((await db.scalars(select(models.ChatSession))).all()) == 2


async def _document(db: AsyncSession, chat: models.ChatSession) -> models.Document:
    folder = models.Collection(tenant_id=chat.tenant_id, owner_id=chat.owner_id, name="Fixture")
    db.add(folder)
    await db.flush()
    doc = models.Document(
        tenant_id=chat.tenant_id,
        owner_id=chat.owner_id,
        collection_id=folder.id,
        filename="fixture.txt",
        mime_type="text/plain",
        storage_key="synthetic",
        acl_enforced=False,
    )
    db.add(doc)
    await db.flush()
    return doc


async def test_fork_preserves_exact_citations_and_authorizes_full_source_union(
    db: AsyncSession,
) -> None:
    original = await _chat(db)
    cited = await _document(db, original)
    inherited = await _document(db, original)
    chunk = models.Chunk(
        tenant_id=original.tenant_id,
        document_id=cited.id,
        ord=0,
        text="synthetic passage",
        char_start=4,
        char_end=21,
    )
    db.add(chunk)
    await db.flush()
    turn = await _message(
        db, original, 1, "assistant", "Evidence [S4] [W8]", source_ids=[str(inherited.id)]
    )
    corpus = models.Citation(
        tenant_id=original.tenant_id,
        message_id=turn.id,
        chunk_id=chunk.id,
        char_start=4,
        char_end=21,
        score=0.75,
        handle="S4",
    )
    web = models.WebCitation(
        tenant_id=original.tenant_id,
        message_id=turn.id,
        handle="W8",
        url="https://example.test/evidence",
        title="Fixture",
        snippet="Public fixture",
    )
    handles: dict[str, dict[str, object]] = {
        "S4": {
            "kind": "passage",
            "document_id": str(cited.id),
            "chunk_id": str(chunk.id),
            "char_start": 4,
            "char_end": 21,
            "fingerprint": "b" * 64,
        },
        "W8": {"kind": "web", "url": web.url, "title": web.title, "text": web.snippet},
        "D9": {"kind": "document", "document_id": str(cited.id)},
    }
    db.add_all(
        [
            corpus,
            web,
            *[
                models.SourceHandle(
                    tenant_id=original.tenant_id,
                    session_id=original.id,
                    handle=name,
                    evidence=evidence,
                )
                for name, evidence in handles.items()
            ],
        ]
    )
    original.handle_next = 1001
    await db.flush()
    repo = ChatForkRepository(db, original.tenant_id)
    union = tuple(sorted((cited.id, inherited.id)))

    async def reject(parent: ChatSession, source_ids: tuple[UUID, ...]) -> None:
        assert parent.id == original.id and source_ids == union
        raise ConflictError("Fixture grant revoked")

    with pytest.raises(ConflictError, match="revoked"):
        await repo.fork(
            owner_id=original.owner_id,
            session_id=original.id,
            message_id=turn.id,
            authorize=reject,
        )
    assert len((await db.scalars(select(models.ChatSession))).all()) == 1

    async def authorize(parent: ChatSession, source_ids: tuple[UUID, ...]) -> None:
        assert parent.id == original.id and source_ids == union

    result = await repo.fork(
        owner_id=original.owner_id,
        session_id=original.id,
        message_id=turn.id,
        authorize=authorize,
    )
    assert result is not None and result.citation_count == 2
    assert result.session.fork_source_document_ids == union
    child = await db.get(models.ChatSession, result.session.id)
    assert child is not None and child.handle_next == 1001
    answer = await db.scalar(select(models.Message).where(models.Message.session_id == child.id))
    assert answer is not None
    [fresh] = (
        await db.scalars(select(models.Citation).where(models.Citation.message_id == answer.id))
    ).all()
    assert fresh.id != corpus.id
    assert (fresh.chunk_id, fresh.char_start, fresh.char_end, fresh.score, fresh.handle) == (
        chunk.id,
        4,
        21,
        0.75,
        "S4",
    )
    [fresh_web] = (
        await db.scalars(
            select(models.WebCitation).where(models.WebCitation.message_id == answer.id)
        )
    ).all()
    assert (fresh_web.url, fresh_web.title, fresh_web.snippet, fresh_web.handle) == (
        web.url,
        web.title,
        web.snippet,
        web.handle,
    )
    assert fresh_web.id != web.id
    child_handles = (
        await db.scalars(
            select(models.SourceHandle).where(models.SourceHandle.session_id == child.id)
        )
    ).all()
    assert {row.handle: row.evidence for row in child_handles} == {
        "S4": handles["S4"],
        "W8": handles["W8"],
    }
    await db.execute(
        delete(models.SourceHandle).where(
            models.SourceHandle.session_id == original.id,
            models.SourceHandle.handle == "W8",
        )
    )

    async def invalid_handle(parent: ChatSession, source_ids: tuple[UUID, ...]) -> None:
        pytest.fail("A missing handle must refuse before authorization")

    with pytest.raises(ConflictError):
        await repo.fork(
            owner_id=original.owner_id,
            session_id=original.id,
            message_id=turn.id,
            authorize=invalid_handle,
        )
    await db.execute(delete(models.Document).where(models.Document.id == inherited.id))
    assert result.session.fork_source_document_ids == union
    assert (await db.get(models.ChatSession, child.id)).fork_source_document_ids == [
        str(value) for value in union
    ]


async def test_fork_keeps_tied_order_across_multiple_pages(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.db import chat_forks

    monkeypatch.setattr(chat_forks, "_PAGE_SIZE", 2)
    original = await _chat(db)
    for key in range(1, 6):
        await _message(db, original, key, "user", f"Question {key}")
    answer = await _message(db, original, 6, "assistant", "Boundary", source_ids=[])
    await _message(db, original, 7, "user", "Later")

    async def authorize(parent: ChatSession, source_ids: tuple[UUID, ...]) -> None:
        assert not source_ids

    result = await ChatForkRepository(db, original.tenant_id).fork(
        owner_id=original.owner_id,
        session_id=original.id,
        message_id=answer.id,
        authorize=authorize,
    )
    assert result is not None and result.message_count == 6
    rows = (
        await db.scalars(
            select(models.Message)
            .where(models.Message.session_id == result.session.id)
            .order_by(models.Message.created_at, models.Message.id)
        )
    ).all()
    assert [row.content for row in rows] == [
        *[f"Question {number}" for number in range(1, 6)],
        "Boundary",
    ]
    assert len({row.created_at for row in rows}) == 1

    monkeypatch.setattr(chat_forks, "_MAX_MESSAGES", 5)
    with pytest.raises(ConflictError, match="fork limit"):
        await ChatForkRepository(db, original.tenant_id).fork(
            owner_id=original.owner_id,
            session_id=original.id,
            message_id=answer.id,
            authorize=authorize,
        )


async def test_failed_fork_write_rolls_back_without_returning_sql_details(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = await _chat(db)
    turn = await _message(db, original, 1, "assistant", "Known", source_ids=[])

    async def authorize(parent: ChatSession, source_ids: tuple[UUID, ...]) -> None:
        assert not source_ids

    async def fail(
        self: ChatForkRepository,
        session_id: UUID,
        child_id: UUID,
        handles: list[str],
    ) -> None:
        raise SQLAlchemyError("synthetic private SQL parameters")

    monkeypatch.setattr(ChatForkRepository, "_copy_handles", fail)
    with pytest.raises(DependencyError) as denied:
        await ChatForkRepository(db, original.tenant_id).fork(
            owner_id=original.owner_id,
            session_id=original.id,
            message_id=turn.id,
            authorize=authorize,
        )
    assert "private SQL" not in str(denied.value)
    assert denied.value.__suppress_context__
    assert len((await db.scalars(select(models.ChatSession))).all()) == 1
    assert len((await db.scalars(select(models.Message))).all()) == 1


def test_fork_downgrade_serializes_creation_before_retention_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import runpy
    from pathlib import Path
    from unittest.mock import Mock

    from alembic import op

    migration = (
        Path(__file__).resolve().parents[1] / "alembic/versions/20261211_0007-0065_chat_forks.py"
    )
    steps = Mock()
    for name in ("execute", "drop_index", "drop_constraint", "drop_column"):
        monkeypatch.setattr(op, name, getattr(steps, name))
    runpy.run_path(str(migration))["downgrade"]()
    actions = [(name, str(args[0])) for name, args, _ in steps.mock_calls]
    guard = next(i for i, (_, sql) in enumerate(actions) if "IF EXISTS" in sql)
    ddl = next(i for i, (name, _) in enumerate(actions) if name.startswith("drop_"))
    assert ("execute", "LOCK TABLE chat_sessions IN ACCESS EXCLUSIVE MODE") in actions[:guard]
    assert guard < ddl

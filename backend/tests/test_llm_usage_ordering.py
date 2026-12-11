"""``llm_usage`` "last"/"oldest first" are deterministic on ``created_at`` ties (#439).

``last_for_session`` / ``list_for_session`` order by ``created_at`` then ``id``.
``created_at`` is a server default — second-resolution on SQLite, and on
Postgres ``now()`` is the TRANSACTION start, so rows can tie. The ``id``
tie-break used to be a random uuid4, making "the most recent usage record" a
coin flip on a tie. Ids are now time-ordered (UUIDv7, process-monotonic), so the
tie-break follows insertion order.

The tie is constructed EXPLICITLY (every row is stamped with the same
``created_at`` after insert) — relying on two inserts landing in the same
second would leave the tie branch dead code on a fast or slow machine alike.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime

import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db import models
from app.db.repositories import (
    ChatSessionRepository,
    LlmUsageRepository,
    MessageRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import MessageRole, Role
from tests._db_helpers import copy_sqlite_schema

_ROWS = 16


@pytest_asyncio.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as s:
            yield s
    finally:
        await engine.dispose()


async def _seed(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = await TenantRepository(session).create(name="Acme")
    user = await UserRepository(session, tenant.id).create(
        email="alice@acme.test", password_hash="x", roles=[Role.MEMBER]
    )
    chat = await ChatSessionRepository(session, tenant.id).create(
        owner_id=user.id, model="m", title="t"
    )
    return tenant.id, chat.id


async def _stamp_all(session: AsyncSession, chat_id: uuid.UUID) -> None:
    """Force a full ``created_at`` tie across the session's usage rows."""
    await session.execute(
        update(models.LlmUsage)
        .where(models.LlmUsage.session_id == chat_id)
        .values(created_at=datetime(2026, 1, 1, 12, 0, 0))
    )
    await session.commit()


async def test_last_for_session_breaks_created_at_ties_by_insertion_order(
    session: AsyncSession,
) -> None:
    tenant_id, chat_id = await _seed(session)
    messages = MessageRepository(session, tenant_id)
    repo = LlmUsageRepository(session, tenant_id)
    recorded = []
    for i in range(_ROWS):
        msg = await messages.add(session_id=chat_id, role=MessageRole.ASSISTANT, content=f"a{i}")
        recorded.append(
            await repo.record(
                model="m",
                prompt_tokens=i,
                completion_tokens=0,
                total_tokens=i,
                session_id=chat_id,
                answer_id=msg.id,
                message_id=msg.id,
            )
        )
        # A message-less scope recorded AFTER the answer row must still never
        # win "last" (unchanged #413 semantics), tie or no tie.
        await repo.record(
            model="dead-route",
            prompt_tokens=1000 + i,
            completion_tokens=0,
            total_tokens=1000 + i,
            session_id=chat_id,
            answer_id=msg.id,
            message_id=None,
        )
    await session.commit()
    await _stamp_all(session, chat_id)

    last = await repo.last_for_session(chat_id)

    assert last is not None
    assert last.id == recorded[-1].id
    assert last.prompt_tokens == _ROWS - 1


async def test_list_for_session_is_insertion_ordered_on_created_at_ties(
    session: AsyncSession,
) -> None:
    tenant_id, chat_id = await _seed(session)
    repo = LlmUsageRepository(session, tenant_id)
    recorded = [
        await repo.record(
            model="m",
            prompt_tokens=i,
            completion_tokens=0,
            total_tokens=i,
            session_id=chat_id,
        )
        for i in range(_ROWS)
    ]
    await session.commit()
    await _stamp_all(session, chat_id)

    listed = await repo.list_for_session(chat_id)

    # A uuid4 tie-break passes this with probability 1/16! — effectively never.
    assert [r.id for r in listed] == [r.id for r in recorded]


def test_uuid7_is_strictly_increasing_and_well_formed() -> None:
    from app.db.ids import uuid7

    ids = [uuid7() for _ in range(20_000)]
    assert all(a < b for a, b in zip(ids, ids[1:], strict=False))
    # Postgres compares uuid bytewise; SQLite stores the 32-char hex string —
    # both orders must agree with the generation order.
    assert all(a.bytes < b.bytes for a, b in zip(ids, ids[1:], strict=False))
    assert all(a.hex < b.hex for a, b in zip(ids, ids[1:], strict=False))
    for value in ids[:50]:
        assert value.version == 7
        assert value.variant == uuid.RFC_4122
    assert len(set(ids)) == len(ids)


def test_uuid7_embeds_the_current_unix_millisecond() -> None:
    import time

    from app.db.ids import uuid7

    before = time.time_ns() // 1_000_000
    value = uuid7()
    after = time.time_ns() // 1_000_000
    embedded = value.int >> 80
    # The counter may carry into the timestamp under a burst, so allow a small
    # forward drift — never a value from the past.
    assert before <= embedded <= after + 1000

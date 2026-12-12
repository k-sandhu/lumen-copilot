"""Measure independent fork writes and first synthetic replies on disposable PostgreSQL.

Run as `python -m tests.benchmark_chat_forks` with LC1012_BENCH_URL set to the
dedicated loopback database, migrated to the tested head. The pointer baseline
measures a lower bound for copy-on-write. It has no immutable-retention layer
and is only valid while the unchanged parent is present.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from statistics import median
from time import perf_counter
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Uuid, delete, insert, literal, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db import models
from app.db.chat_forks import ChatForkRepository
from app.db.repositories import MessageRepository, _to_message
from app.domain.entities import ChatSession, MessageRole

_DEPTHS = (32, 256, 1024, 4096)
_HISTORY_WINDOW = 64
_SAMPLES = 4


async def _fixture(session: AsyncSession) -> tuple[UUID, UUID, UUID, list[UUID], datetime]:
    tenant = models.Tenant(name="Synthetic fork benchmark")
    session.add(tenant)
    await session.flush()
    principal = models.User(
        tenant_id=tenant.id,
        email=f"{uuid4()}@example.test",
        password_hash="unused",
        roles=["member"],
    )
    session.add(principal)
    await session.flush()
    parent = models.ChatSession(
        tenant_id=tenant.id, owner_id=principal.id, title="Fixture", model="test/model"
    )
    session.add(parent)
    await session.flush()
    ids = [uuid4() for _ in range(_DEPTHS[-1])]
    base = datetime(2025, 1, 1, tzinfo=UTC)
    await session.execute(
        insert(models.Message),
        [
            {
                "id": message_id,
                "tenant_id": tenant.id,
                "session_id": parent.id,
                "role": "assistant" if i % 2 else "user",
                "content": f"Synthetic turn {i}." + " Known fixture." * 64,
                "model": "test/model" if i % 2 else None,
                "source_document_ids": [] if i % 2 else None,
                "created_at": base + timedelta(milliseconds=i),
            }
            for i, message_id in enumerate(ids)
        ],
    )
    return tenant.id, principal.id, parent.id, ids, base


async def _authorize(parent: ChatSession, sources: tuple[UUID, ...]) -> None:
    assert parent.title == "Fixture" and not sources


async def _benchmark(database_url: str) -> None:
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant: UUID | None = None
    pointer_created = False
    try:
        async with engine.begin() as connection:
            # The pointer row is only a reference lower bound. An acceptable
            # implementation would retain immutable rows after parent deletion.
            await connection.execute(
                text(
                    "CREATE TABLE lc1012_benchmark_pointer (id uuid primary key, "
                    "parent_id uuid not null, boundary_id uuid not null)"
                )
            )
        pointer_created = True
        async with factory.begin() as session:
            tenant, owner, parent, message_ids, base = await _fixture(session)
        for depth in _DEPTHS:
            samples: dict[str, list[tuple[float, float, float]]] = {"snapshot": [], "pointer": []}
            for attempt in range(_SAMPLES + 1):
                for strategy in ("snapshot", "pointer") if attempt % 2 else ("pointer", "snapshot"):
                    child_write_start = perf_counter()
                    boundary = message_ids[depth - 1]
                    async with factory.begin() as session:
                        if strategy == "snapshot":
                            result = await ChatForkRepository(session, tenant).fork(
                                owner_id=owner,
                                session_id=parent,
                                message_id=boundary,
                                authorize=_authorize,
                            )
                            assert result is not None and result.message_count == depth
                            child = result.session.id
                        else:
                            child = uuid4()
                            session.add(
                                models.ChatSession(
                                    id=child,
                                    tenant_id=tenant,
                                    owner_id=owner,
                                    title="Reference",
                                    model="test/model",
                                )
                            )
                            await session.flush()
                            await session.execute(
                                text(
                                    "INSERT INTO lc1012_benchmark_pointer "
                                    "(id, parent_id, boundary_id) "
                                    "VALUES (:child, :parent, :boundary)"
                                ),
                                {"child": child, "parent": parent, "boundary": boundary},
                            )
                    write_ms = 1000 * (perf_counter() - child_write_start)
                    read_start = perf_counter()
                    async with factory() as session:
                        if strategy == "snapshot":
                            history = await MessageRepository(
                                session, tenant
                            ).list_for_session_newest_first(
                                child,
                                limit=_HISTORY_WINDOW,
                            )
                            contents = [message.content for message in history]
                        else:
                            pointer = (
                                await session.execute(
                                    text(
                                        "SELECT parent_id, boundary_id "
                                        "FROM lc1012_benchmark_pointer WHERE id=:child"
                                    ),
                                    {"child": child},
                                )
                            ).one()
                            message = models.Message
                            rows = (
                                await session.scalars(
                                    select(message)
                                    .where(
                                        message.tenant_id == tenant,
                                        message.session_id == pointer.parent_id,
                                        tuple_(message.created_at, message.id)
                                        <= tuple_(
                                            literal(
                                                base + timedelta(milliseconds=depth - 1),
                                                type_=DateTime(timezone=True),
                                            ),
                                            literal(pointer.boundary_id, type_=Uuid()),
                                        ),
                                    )
                                    .order_by(message.created_at.desc(), message.id.desc())
                                    .limit(_HISTORY_WINDOW)
                                )
                            ).all()
                            contents = [_to_message(row).content for row in rows]
                        assert len(contents) == min(depth, _HISTORY_WINDOW)
                        assert contents[0].startswith(f"Synthetic turn {depth - 1}.")
                    history_ms = 1000 * (perf_counter() - read_start)
                    # Both strategies read their own prefix, persist one
                    # deterministic follow-up and read back the answer. No LLM
                    # or tool latency is included in this storage benchmark.
                    async with factory.begin() as session:
                        messages = MessageRepository(session, tenant)
                        await messages.add(
                            session_id=child, role=MessageRole.USER, content="Continue"
                        )
                        await messages.add_with_id(
                            session_id=child,
                            role=MessageRole.ASSISTANT,
                            message_id=uuid4(),
                            content=f"Continued from {contents[0][:48]}",
                            model="test/model",
                            source_document_ids=[],
                            finish_reason="stop",
                        )
                    async with factory() as session:
                        latest = await MessageRepository(
                            session, tenant
                        ).list_for_session_newest_first(child, limit=2)
                        assert {row.content for row in latest} == {
                            "Continue",
                            f"Continued from {contents[0][:48]}",
                        }
                    reply_ms = 1000 * (perf_counter() - read_start)
                    if attempt:
                        samples[strategy].append((write_ms, history_ms, reply_ms))

                    async with factory.begin() as session:
                        await session.execute(
                            delete(models.ChatSession).where(models.ChatSession.id == child)
                        )
                        if strategy == "pointer":
                            await session.execute(
                                text("DELETE FROM lc1012_benchmark_pointer WHERE id=:child"),
                                {"child": child},
                            )

            for strategy, durations in samples.items():
                write_samples, read_samples, reply_samples = zip(*durations, strict=True)
                print(
                    json.dumps(
                        {
                            "depth_messages": depth,
                            "strategy": strategy,
                            "samples": len(durations),
                            "errors": 0,
                            "write_p50_ms": round(median(write_samples), 2),
                            "write_max_ms": round(max(write_samples), 2),
                            "history_p50_ms": round(median(read_samples), 2),
                            "reply_p50_ms": round(median(reply_samples), 2),
                            "history_max_ms": round(max(read_samples), 2),
                        }
                    )
                )

        async def fork_and_continue(text_value: str) -> UUID:
            async with factory.begin() as session:
                result = await ChatForkRepository(session, tenant).fork(
                    owner_id=owner,
                    session_id=parent,
                    message_id=message_ids[31],
                    authorize=_authorize,
                )
                assert result is not None
                await MessageRepository(session, tenant).add(
                    session_id=result.session.id,
                    role=MessageRole.USER,
                    content=text_value,
                )
                return result.session.id

        left, right = await asyncio.gather(
            fork_and_continue("Left branch"), fork_and_continue("Right branch")
        )
        async with factory() as session:
            repo = MessageRepository(session, tenant)
            assert (await repo.list_for_session_newest_first(left, limit=1))[
                0
            ].content == "Left branch"
            assert (await repo.list_for_session_newest_first(right, limit=1))[
                0
            ].content == "Right branch"
        print("Concurrent forks and independent first continuations verified.")
    finally:
        async with engine.begin() as connection:
            if tenant is not None:
                await connection.execute(delete(models.Tenant).where(models.Tenant.id == tenant))
            if pointer_created:
                await connection.execute(text("DROP TABLE lc1012_benchmark_pointer"))
        await engine.dispose()


def main() -> None:
    database_url = os.environ["LC1012_BENCH_URL"]
    address = urlsplit(database_url)
    if (
        address.scheme != "postgresql+asyncpg"
        or address.hostname != "127.0.0.1"
        or address.port != 47159
        or address.path != "/lc1012_bench"
    ):
        raise ValueError("Use only the isolated local fork benchmark database.")
    asyncio.run(_benchmark(database_url))


if __name__ == "__main__":
    main()

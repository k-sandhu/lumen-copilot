"""Cancellation boundary round trips once the cancel watcher is armed (#859).

Every ``ChatRuntime._check_cancelled`` boundary used to poll the backplane's
durable cancel key (a Redis ``EXISTS``), ~11 serial round trips per grounded
answer, even while the ``_watch_cancel`` task was already subscribed and would
interrupt the producer the moment a Stop arrived.

Pinned here:

* with an armed, live watcher a grounded answer makes no boundary poll;
* the subscribe-handshake race stays closed: while the watcher has not armed,
  a durable-only Stop is still caught at the next boundary (spec 0028 / #574);
* a watcher that dies (e.g. a Redis outage) falls back to the durable poll;
* a Stop delivered through the armed watcher still cancels the answer.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth.principal import Principal
from app.db.repositories import (
    ChatSessionRepository,
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import Role
from app.domain.llm import StreamEvent, ToolCall
from app.domain.retrieval import RetrievedPassage
from app.realtime.backplane import InMemoryBackplane, is_terminal
from app.services.chat_runtime import ChatRuntime
from tests._db_helpers import copy_sqlite_schema
from tests.test_chat_runtime import (
    _Ctx,
    _drain,
    _FakeRetrieval,
    _passage,
    _runtime,
    _ScriptedGateway,
)


@pytest.fixture(autouse=True)
def deterministic_token_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ChatRuntime, "_token_counter_for", lambda self, model: len)


@pytest_asyncio.fixture
async def ctx(tmp_path: Path) -> AsyncIterator[_Ctx]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'cancel.sqlite3').as_posix()}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as seed:
            tenant = await TenantRepository(seed).create(name="Cancel round trips")
            user = await UserRepository(seed, tenant.id).create(
                email="roundtrips@example.test", password_hash="x", roles=[Role.MEMBER]
            )
            collection = await CollectionRepository(seed, tenant.id).create(
                owner_id=user.id, name="Evidence"
            )
            document = await DocumentRepository(seed, tenant.id).create(
                owner_id=user.id,
                collection_id=collection.id,
                filename="taxes.pdf",
                mime_type="text/plain",
                size_bytes=10,
                storage_key=f"{tenant.id}/taxes.pdf",
                acl_enforced=False,
            )
            chunks = await ChunkRepository(seed, tenant.id).replace_for_document(
                document.id, [ChunkInput(text="Source evidence.", char_start=0, char_end=16)]
            )
            chat = await ChatSessionRepository(seed, tenant.id).create(
                owner_id=user.id, model="test/model", title="Round trips"
            )
            await seed.commit()
            yield _Ctx(
                sessionmaker=factory,
                principal=Principal(user_id=user.id, tenant_id=tenant.id, roles=(Role.MEMBER,)),
                session_id=chat.id,
                document_id=document.id,
                chunk_id=chunks[0].id,
                tenant_id=tenant.id,
            )
    finally:
        await engine.dispose()


class _CountingBackplane(InMemoryBackplane):
    """Counts durable cancel polls; can hold the watcher in its handshake."""

    def __init__(self, *, watcher: str = "normal") -> None:
        super().__init__()
        self.polls = 0
        self._watcher = watcher

    async def is_cancelled(self, stream_id: str) -> bool:
        self.polls += 1
        return await super().is_cancelled(stream_id)

    def durable_only_cancel(self, stream_id: str) -> None:
        """Persist a Stop that this replica's pub/sub listener never receives."""
        self._cancelled.add(stream_id)

    async def wait_cancel(self, stream_id: str, *, armed: asyncio.Event | None = None) -> None:
        if self._watcher == "handshake":
            # Still subscribing: never confirmed, never armed.
            await asyncio.Event().wait()
        if self._watcher == "dies":
            if armed is not None:
                armed.set()
            await asyncio.sleep(0)
            raise ConnectionError("synthetic pub/sub connection loss")
        await super().wait_cancel(stream_id, armed=armed)


class _StoppingRetrieval(_FakeRetrieval):
    """Records a durable-only Stop while the first search runs."""

    def __init__(
        self, passages: list[RetrievedPassage], backplane: _CountingBackplane, stream_id: str
    ) -> None:
        super().__init__(passages)
        self._backplane = backplane
        self._stream_id = stream_id

    async def search_text(self, **kwargs: Any) -> list[RetrievedPassage]:
        self._backplane.durable_only_cancel(self._stream_id)
        return await super().search_text(**kwargs)


def _grounded_gateway() -> _ScriptedGateway:
    return _ScriptedGateway(
        [
            [
                StreamEvent(
                    tool_calls=(
                        ToolCall(id="c1", name="search_text", arguments={"query": "deduction"}),
                    ),
                    finish_reason="tool_calls",
                )
            ],
            [
                StreamEvent(text="The 2024 standard deduction "),
                StreamEvent(text="is $14,600 [S1]."),
                StreamEvent(finish_reason="stop"),
            ],
        ]
    )


async def _answer(runtime: ChatRuntime, ctx: _Ctx, stream_id: str) -> bool:
    return await runtime.run(
        stream_id=stream_id,
        session_id=ctx.session_id,
        question="What is the 2024 standard deduction?",
        model="test/model",
        history=[],
        collection_ids=None,
    )


async def test_armed_watcher_removes_boundary_polls_from_a_grounded_answer(ctx: _Ctx) -> None:
    backplane = _CountingBackplane()
    gateway = _grounded_gateway()
    stream_id = uuid.uuid4().hex
    runtime = _runtime(
        ctx,
        gateway=gateway,
        retrieval=_FakeRetrieval([_passage(ctx.document_id, ctx.chunk_id, "taxes.pdf")]),
        backplane=backplane,
    )
    assert await _answer(runtime, ctx, stream_id) is True
    envelopes = await _drain(backplane, stream_id)
    assert [env["type"] for env in envelopes if is_terminal(env)] == ["done"]
    assert gateway.calls == 2
    # At most the boundary right after ``start`` can precede the watcher arming.
    assert backplane.polls <= 1, backplane.polls


async def test_unarmed_watcher_keeps_durable_checks_and_catches_handshake_race(
    ctx: _Ctx,
) -> None:
    backplane = _CountingBackplane(watcher="handshake")
    stream_id = uuid.uuid4().hex
    gateway = _grounded_gateway()
    retrieval = _StoppingRetrieval(
        [_passage(ctx.document_id, ctx.chunk_id, "taxes.pdf")], backplane, stream_id
    )
    runtime = _runtime(ctx, gateway=gateway, retrieval=retrieval, backplane=backplane)
    assert await _answer(runtime, ctx, stream_id) is False
    # The Stop landed during the tool call; the next boundary honoured it.
    assert gateway.calls == 1
    envelopes = await _drain(backplane, stream_id)
    assert [env["type"] for env in envelopes if is_terminal(env)] == ["cancelled"]
    assert backplane.polls >= 2


async def test_dead_watcher_falls_back_to_durable_checks(ctx: _Ctx) -> None:
    backplane = _CountingBackplane(watcher="dies")
    stream_id = uuid.uuid4().hex
    gateway = _grounded_gateway()
    retrieval = _StoppingRetrieval(
        [_passage(ctx.document_id, ctx.chunk_id, "taxes.pdf")], backplane, stream_id
    )
    runtime = _runtime(ctx, gateway=gateway, retrieval=retrieval, backplane=backplane)
    assert await _answer(runtime, ctx, stream_id) is False
    assert gateway.calls == 1
    envelopes = await _drain(backplane, stream_id)
    assert [env["type"] for env in envelopes if is_terminal(env)] == ["cancelled"]


async def test_stop_through_armed_watcher_still_cancels_without_polls(ctx: _Ctx) -> None:
    backplane = _CountingBackplane()
    stream_id = uuid.uuid4().hex
    gateway = _grounded_gateway()

    class _SignallingRetrieval(_FakeRetrieval):
        async def search_text(self, **kwargs: Any) -> list[RetrievedPassage]:
            # A real Stop: durable key plus pub/sub notification.
            await backplane.signal_cancel(stream_id)
            return await super().search_text(**kwargs)

    retrieval = _SignallingRetrieval([_passage(ctx.document_id, ctx.chunk_id, "taxes.pdf")])
    runtime = _runtime(ctx, gateway=gateway, retrieval=retrieval, backplane=backplane)
    assert await _answer(runtime, ctx, stream_id) is False
    assert gateway.calls == 1
    envelopes = await _drain(backplane, stream_id)
    assert [env["type"] for env in envelopes if is_terminal(env)] == ["cancelled"]

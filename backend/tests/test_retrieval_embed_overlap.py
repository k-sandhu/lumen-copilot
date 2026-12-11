"""The query embedding overlaps the permission reads in retrieval search (#861).

Before #861, ``RetrievalService._search_permitted`` resolved group membership (2
queries) and grants (1 query), and only then started the query embedding. The
embedding depends only on the query text, so the permission round trips sat
serially in front of it on every search tool call (grounded-chat TTFT, #802).
These tests pin the new schedule and the unchanged guarantees:

* the embedding starts before the grants read finishes;
* the engine filter and results are exactly as before (INV-2);
* a source-scoped search keeps the old order, so an empty scope makes no model call;
* a failing permission read cancels the in-flight embedding and propagates.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories import GrantRepository, GroupRepository
from app.domain.llm import Embedding
from app.retrieval import RetrievalService
from app.search import SearchAllowFilter
from tests.test_retrieval_service import (
    _EMBED_DIM,
    _FakeSearchStore,
    _principal,
    _seed_user_with_document,
)
from tests.test_retrieval_service import session as _session_fixture
from tests.test_retrieval_service import two_tenants as _two_tenants_fixture

session = _session_fixture
two_tenants = _two_tenants_fixture


class _LoggingGateway:
    """Snapshots the permission-read log at the moment the embedding starts."""

    def __init__(self, log: list[str], *, block: asyncio.Event | None = None) -> None:
        self._log = log
        self._block = block
        self.calls = 0
        self.seen_at_start: list[str] | None = None
        self.cancelled = False

    async def embed(self, inputs: list[str], *, cache_namespace: str | None = None) -> list[Any]:
        self.calls += 1
        self.seen_at_start = list(self._log)
        if self._block is not None:
            try:
                await self._block.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return [Embedding(vector=[0.0] * _EMBED_DIM, model="fake") for _ in inputs]


@pytest.fixture
def read_log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    log: list[str] = []
    groups = GroupRepository.group_ids_for_user
    grants = GrantRepository.granted_resource_ids

    async def _groups(self: GroupRepository, *args: Any, **kwargs: Any) -> Any:
        result = await groups(self, *args, **kwargs)
        log.append("groups_done")
        return result

    async def _grants(self: GrantRepository, *args: Any, **kwargs: Any) -> Any:
        result = await grants(self, *args, **kwargs)
        log.append("grants_done")
        return result

    monkeypatch.setattr(GroupRepository, "group_ids_for_user", _groups)
    monkeypatch.setattr(GrantRepository, "granted_resource_ids", _grants)
    return log


async def test_embedding_starts_before_the_permission_reads_finish(
    session: AsyncSession, two_tenants: tuple[uuid.UUID, uuid.UUID], read_log: list[str]
) -> None:
    tenant_a, _ = two_tenants
    user_a, _ = await _seed_user_with_document(
        session, tenant_id=tenant_a, email="a@x.test", filename="a.txt", chunk_texts=["a"]
    )
    gateway = _LoggingGateway(read_log)
    store = _FakeSearchStore()
    svc = RetrievalService(session, gateway=gateway, store=store)  # type: ignore[arg-type]

    await svc.search(principal=_principal(user_a, tenant_a), query="budget", k=5)

    assert gateway.calls == 1
    assert gateway.seen_at_start is not None
    # Before #861 the embedding began only after BOTH permission reads had
    # completed (seen_at_start == ["groups_done", "grants_done"]).
    assert "grants_done" not in gateway.seen_at_start
    assert read_log == ["groups_done", "grants_done"]
    # The engine filter is still the full, freshly read allow-set (INV-2).
    [call] = store.calls
    allow = call["allow"]
    assert isinstance(allow, SearchAllowFilter)
    assert allow.tenant_id == tenant_a
    assert allow.owner_ids == frozenset({user_a})


async def test_source_scoped_search_keeps_sequential_order_and_empty_scope_skips_embedding(
    session: AsyncSession, two_tenants: tuple[uuid.UUID, uuid.UUID], read_log: list[str]
) -> None:
    tenant_a, _ = two_tenants
    user_a, _ = await _seed_user_with_document(
        session, tenant_id=tenant_a, email="a@x.test", filename="a.txt", chunk_texts=["a"]
    )
    gateway = _LoggingGateway(read_log)
    store = _FakeSearchStore()
    svc = RetrievalService(session, gateway=gateway, store=store)  # type: ignore[arg-type]

    # A source the caller has no documents in resolves to the empty scope: no
    # model call and no engine call (#581), exactly as before the overlap.
    passages = await svc.search(
        principal=_principal(user_a, tenant_a), query="budget", k=5, source_ids=[uuid.uuid4()]
    )

    assert passages == []
    assert gateway.calls == 0
    assert store.calls == []


async def test_failed_permission_read_cancels_the_inflight_embedding(
    session: AsyncSession,
    two_tenants: tuple[uuid.UUID, uuid.UUID],
    read_log: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_a, _ = two_tenants
    user_a, _ = await _seed_user_with_document(
        session, tenant_id=tenant_a, email="a@x.test", filename="a.txt", chunk_texts=["a"]
    )

    async def _boom(self: GrantRepository, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0)  # let the embedding task start first
        raise RuntimeError("grants read failed")

    monkeypatch.setattr(GrantRepository, "granted_resource_ids", _boom)
    never = asyncio.Event()
    gateway = _LoggingGateway(read_log, block=never)
    store = _FakeSearchStore()
    svc = RetrievalService(session, gateway=gateway, store=store)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="grants read failed"):
        await asyncio.wait_for(
            svc.search(principal=_principal(user_a, tenant_a), query="budget", k=5), timeout=5
        )

    # The embedding was in flight and was cancelled, not stranded; no engine call.
    assert gateway.calls == 1
    assert gateway.cancelled is True
    assert store.calls == []

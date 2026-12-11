"""#872: replacing or deleting a document's chunks never materialises vectors.

Re-ingestion used to ``SELECT`` every existing chunk row in full — both vector
columns, decoded client-side — only to ``session.delete`` the rows one ORM
object at a time. The common path (no legacy 1,024 vectors to preserve) now
probes for legacy rows with ``EXISTS`` and removes the old generation with one
set-based, tenant-scoped ``DELETE``. The legacy-preservation path still loads
full rows, because it updates them in place or archives their bytes.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import CANONICAL_EMBEDDING_DIMENSIONS
from app.db.repositories import ChunkInput, ChunkRepository
from tests import test_db_repositories as repository_fixtures
from tests.test_db_repositories import _seed_doc_for_chunks

import app.db.models as models  # isort: skip

session = repository_fixtures.session
two_tenants = repository_fixtures.two_tenants

_VECTOR_READ = re.compile(r"chunks\.embedding(?:_legacy_1024)?\b(?! IS NOT NULL)")


@contextmanager
def _statements(session: AsyncSession) -> Iterator[list[str]]:
    """Record every SQL statement the session's engine executes in the block."""
    bind = session.bind
    engine = bind.sync_engine  # type: ignore[union-attr]
    captured: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        captured.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield captured
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _vector_reads(statements: list[str]) -> list[str]:
    """SELECTs that project (rather than merely null-test) a vector column."""
    return [
        statement
        for statement in statements
        if statement.upper().startswith("SELECT") and _VECTOR_READ.search(statement)
    ]


def _deletes(statements: list[str]) -> list[str]:
    return [statement for statement in statements if statement.upper().startswith("DELETE")]


def _inputs(prefix: str, count: int) -> list[ChunkInput]:
    return [
        ChunkInput(
            text=f"{prefix}-{index}",
            char_start=index,
            char_end=index + 1,
            embedding=[0.1 + index / 100] * CANONICAL_EMBEDDING_DIMENSIONS,
        )
        for index in range(count)
    ]


async def test_replace_deletes_the_old_generation_in_one_statement_without_reading_vectors(
    session: AsyncSession, two_tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant_a, _ = two_tenants
    doc_id = await _seed_doc_for_chunks(session, tenant_a)
    chunks = ChunkRepository(session, tenant_a)
    await chunks.replace_for_document(doc_id, _inputs("v1", 6))
    session.expunge_all()  # a re-ingestion worker starts with a cold session

    with _statements(session) as statements:
        second = await chunks.replace_for_document(doc_id, _inputs("v2", 3))

    assert _vector_reads(statements) == []
    deletes = _deletes(statements)
    assert len(deletes) == 1
    assert deletes[0].startswith("DELETE FROM chunks WHERE chunks.tenant_id")
    assert "chunks.document_id" in deletes[0]
    listed = await chunks.list_for_document(doc_id)
    assert [chunk.text for chunk in listed] == ["v2-0", "v2-1", "v2-2"] == [c.text for c in second]
    assert [chunk.ord for chunk in listed] == [0, 1, 2]


async def test_delete_for_document_is_one_statement_without_reading_vectors(
    session: AsyncSession, two_tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant_a, tenant_b = two_tenants
    doc_id = await _seed_doc_for_chunks(session, tenant_a)
    chunks = ChunkRepository(session, tenant_a)
    await chunks.replace_for_document(doc_id, _inputs("v1", 4))
    session.expunge_all()

    with _statements(session) as foreign:
        assert await ChunkRepository(session, tenant_b).delete_for_document(doc_id) == 0
    with _statements(session) as statements:
        assert await chunks.delete_for_document(doc_id) == 4

    assert _vector_reads(foreign + statements) == []
    assert len(_deletes(foreign)) == len(_deletes(statements)) == 1
    assert await chunks.list_for_document(doc_id) == []
    assert await chunks.delete_for_document(doc_id) == 0


async def test_replace_leaves_no_stale_identity_for_rows_already_in_the_session(
    session: AsyncSession, two_tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    """A bulk DELETE must still retire ORM rows the session already holds."""
    tenant_a, _ = two_tenants
    doc_id = await _seed_doc_for_chunks(session, tenant_a)
    chunks = ChunkRepository(session, tenant_a)
    await chunks.replace_for_document(doc_id, _inputs("v1", 2))
    held = list(
        (await session.execute(select(models.Chunk).where(models.Chunk.document_id == doc_id)))
        .scalars()
        .all()
    )
    assert len(held) == 2

    await chunks.replace_for_document(doc_id, _inputs("v2", 2))
    await session.commit()

    for row in held:
        assert await session.get(models.Chunk, row.id) is None
    remaining = (
        (await session.execute(select(models.Chunk.text).where(models.Chunk.document_id == doc_id)))
        .scalars()
        .all()
    )
    assert sorted(remaining) == ["v2-0", "v2-1"]


async def test_legacy_rows_still_take_the_full_row_preservation_path(
    session: AsyncSession, two_tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    """The legacy cut-over path (#346) still reads full rows and keeps ids."""
    tenant_a, _ = two_tenants
    doc_id = await _seed_doc_for_chunks(session, tenant_a)
    chunks = ChunkRepository(session, tenant_a)
    await chunks.replace_for_document(doc_id, _inputs("same", 2))
    rows = list(
        (await session.execute(select(models.Chunk).where(models.Chunk.document_id == doc_id)))
        .scalars()
        .all()
    )
    for row in rows:
        row.legacy_embedding = [0.25] * 1024
    await session.flush()
    original_ids = sorted(row.id for row in rows)
    session.expunge_all()

    with _statements(session) as statements:
        replaced = await chunks.replace_for_document(doc_id, _inputs("same", 2))

    assert _deletes(statements) == []
    assert sorted(chunk.id for chunk in replaced) == original_ids

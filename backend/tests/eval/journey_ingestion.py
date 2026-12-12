"""On-demand ingestion load against an isolated, offline fixture."""

from __future__ import annotations

import argparse
import asyncio
import os
import tempfile
import time
import tracemalloc
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import session as db_session
from app.db.base import Base
from app.db.repositories import (
    CollectionRepository,
    DocumentRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import DocumentStatus, Role
from app.retrieval.permissions import AllowSet
from app.retrieval.queries import load_passages
from tests.eval.journey_metrics import Plan, Sample, Status, Trace

_SIZES = (2048, 32768)
_MARKER = "benchmark archival schedule"
_PASSAGE = (_MARKER + " applies to reports in this workspace. ").encode()
_CLI_ENVIRONMENT = {
    "ENVIRONMENT": "local",
    "DATABASE_URL": "sqlite+aiosqlite://",
    "REDIS_URL": "redis://127.0.0.1:1/0",
    "CELERY_BROKER_URL": "redis://127.0.0.1:1/1",
    "CELERY_RESULT_BACKEND": "redis://127.0.0.1:1/2",
    "S3_ENDPOINT_URL": "http://127.0.0.1:1",
    "S3_ACCESS_KEY": "synthetic",
    "S3_SECRET_KEY": "synthetic",
    "S3_BUCKET": "synthetic",
    "OPENROUTER_API_KEY": "",
    "TELEMETRY_ENABLED": "false",
    "TELEMETRY_CAPTURE_CONTENT": "false",
}


@asynccontextmanager
async def workspace(temporary_root: Path | None = None) -> AsyncIterator[Path]:
    """Allocate and dispose a database owned solely by this benchmark process."""
    with tempfile.TemporaryDirectory(prefix="lumen-journey-", dir=temporary_root) as scratch:
        database = Path(scratch) / "fixtures.sqlite"
        engine = create_async_engine(f"sqlite+aiosqlite:///{database.as_posix()}")
        previous = db_session._engine, db_session._sessionmaker
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
                await connection.exec_driver_sql("PRAGMA journal_mode = WAL")
            db_session._engine = engine
            db_session._sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
            yield database
        finally:
            db_session._engine, db_session._sessionmaker = previous
            await engine.dispose()
    if database.parent.exists():
        raise RuntimeError("ingestion benchmark workspace still exists after cleanup")


def _ms(since: float) -> float:
    return (time.perf_counter() - since) * 1000


async def _sample(plan: Plan, size: int, limiter: asyncio.Semaphore) -> Sample:
    # The app's Celery module reads settings at import time. The CLI installs
    # fixture settings first, and pytest supplies its normal offline settings.
    from app.tasks.ingest import IngestionError, ingest_document_async
    from tests.test_index_sync import _FakeGateway, _FakeObjectStore, _settings
    from tests.test_ingestion_readiness import ObservedIndex

    accepted_at = time.perf_counter()
    async with limiter:
        started_at = time.perf_counter()
        phases: dict[str, float | None] = {
            "application.queue": (started_at - accepted_at) * 1000,
            "provider.embedding": None,
        }
        checks: dict[str, bool] = {}
        documents = 0
        status: Status = "completed"
        try:
            async with asyncio.timeout(20):
                async with db_session.session_scope() as session:
                    tenant = await TenantRepository(session).create(name=plan.attempt_id)
                    directory = UserRepository(session, tenant.id)
                    author = await directory.create(
                        email="author@example.test", password_hash="fixture", roles=[Role.MEMBER]
                    )
                    guest = await directory.create(
                        email="guest@example.test", password_hash="fixture", roles=[Role.MEMBER]
                    )
                    collection = await CollectionRepository(session, tenant.id).create(
                        owner_id=author.id, name="Synthetic benchmark"
                    )
                    document = await DocumentRepository(session, tenant.id).create(
                        owner_id=author.id,
                        collection_id=collection.id,
                        filename="schedule.txt",
                        mime_type="text/plain",
                        size_bytes=size,
                        storage_key=plan.attempt_id,
                        acl_enforced=False,
                    )
                    await session.commit()
                payload = (_PASSAGE * (size // len(_PASSAGE) + 1))[:size]
                objects = _FakeObjectStore()
                objects.put(str(tenant.id), plan.attempt_id, payload)
                index = ObservedIndex()
                ingest_started = time.perf_counter()
                try:
                    outcome = await ingest_document_async(
                        tenant.id,
                        document.id,
                        settings=_settings(),
                        object_store=objects,
                        gateway=_FakeGateway(),
                        search_store=index,
                    )
                finally:
                    phases["application.ingest"] = _ms(ingest_started)
                readback_started = time.perf_counter()
                matching = [chunk.chunk_id for chunk in index.visible if _MARKER in chunk.text]
                async with db_session.tenant_session_scope(tenant.id) as session:
                    persisted = await DocumentRepository(session, tenant.id).get(document.id)
                    owner_hits = await load_passages(
                        session,
                        allow_set=AllowSet.for_user(tenant_id=tenant.id, user_id=author.id),
                        chunk_ids=matching,
                    )
                    guest_hits = await load_passages(
                        session,
                        allow_set=AllowSet.for_user(tenant_id=tenant.id, user_id=guest.id),
                        chunk_ids=matching,
                    )
                phases["application.readback"] = _ms(readback_started)
                checks["searchable"] = bool(
                    persisted is not None
                    and persisted.status is DocumentStatus.READY
                    and outcome.status is DocumentStatus.READY
                    and owner_hits
                )
                checks["permission"] = bool(owner_hits) and not guest_hits
                documents = int(checks["searchable"])
        except TimeoutError:
            status = "timed_out"
        except IngestionError:
            status = "failed"
    return Sample(
        attempt_id=plan.attempt_id,
        status=status,
        elapsed_ms=_ms(accepted_at),
        phases_ms=phases,
        checks=checks,
        documents=documents,
        source_bytes=size,
    )


async def run_load(*, concurrency: int, copies: int, temporary_root: Path | None = None) -> Trace:
    if concurrency not in {1, 2} or not 1 <= copies <= 8:
        raise ValueError("use concurrency 1 or 2 and 1–8 copies per size")
    tasks: list[asyncio.Task[Sample]] = []
    planned = [
        Plan(
            case_id=f"bytes-{size}",
            attempt_id=f"doc-{size}-{index}",
            required=["searchable", "permission"],
        )
        for size in _SIZES
        for index in range(copies)
    ]
    owns_tracer = not tracemalloc.is_tracing()
    if owns_tracer:
        tracemalloc.start()
    wall_started, cpu_started = time.perf_counter(), time.process_time()
    try:
        async with workspace(temporary_root):
            limiter = asyncio.Semaphore(concurrency)
            async with asyncio.TaskGroup() as group:
                for size, plan in zip(
                    (value for value in _SIZES for _ in range(copies)), planned, strict=True
                ):
                    tasks.append(group.create_task(_sample(plan, size, limiter)))
        peak = tracemalloc.get_traced_memory()[1] if owns_tracer else None
    finally:
        if owns_tracer:
            tracemalloc.stop()
    samples = [task.result() for task in tasks]
    return Trace(
        schema_version=1,
        workload=f"lumen-ingestion-v1-c{concurrency}-n{copies}",
        source="ingestion_fixture",
        run_id=str(uuid4()),
        wall_ms=_ms(wall_started),
        cpu_ms=(time.process_time() - cpu_started) * 1000,
        peak_python_heap_bytes=peak,
        cleanup_verified=True,
        integrity_verified=all(
            item.checks.get("permission") is True for item in samples if item.status == "completed"
        ),
        planned=planned,
        samples=samples,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--concurrency", type=int, choices=(1, 2), default=1)
    parser.add_argument("--copies", type=int, choices=range(1, 9), default=2)
    args = parser.parse_args()
    with patch.dict(os.environ, _CLI_ENVIRONMENT):
        trace = asyncio.run(run_load(concurrency=args.concurrency, copies=args.copies))
    with args.output.open("x", encoding="utf-8") as handle:
        handle.write(trace.model_dump_json(indent=2) + "\n")


if __name__ == "__main__":
    main()

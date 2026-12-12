"""Short, tenant-serialized admission transactions for spec 0049."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID
from weakref import WeakKeyDictionary

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import QueryControl, QueryLease
from app.db.tenant_context import bind_tenant

# StaticPool test sessions share a single SQLite connection. PostgreSQL
# replicas coordinate using a transaction-scoped tenant advisory lock.
_sqlite_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
RUNNING = ("active", "stopping", "pending")


@dataclass(frozen=True, slots=True)
class Control:
    source: str
    paused: bool = False
    revision: int = 0


@dataclass(frozen=True, slots=True)
class Lease:
    id: UUID
    owner_id: UUID
    operation: UUID
    source: str
    generation: int
    revision: int
    state: str
    deadline: datetime
    started_at: datetime | None
    request_id: str
    source_ip: str
    statement_digest: str
    parameters_digest: str


class LeaseStore:
    def __init__(self, db: AsyncSession, tenant: UUID) -> None:
        self.db = db
        self.tenant = tenant
        self.now = datetime.now(UTC)

    async def lock_tenant(self) -> None:
        if self.db.get_bind().dialect.name != "postgresql":
            return
        await self.db.execute(text("SET LOCAL lock_timeout = '1000ms'"))
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"query-lease:{self.tenant}"},
        )

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        sqlite = self.db.get_bind().dialect.name == "sqlite"
        lock = None
        if sqlite:
            loop = asyncio.get_running_loop()
            lock = _sqlite_locks.setdefault(loop, asyncio.Lock())
            await lock.acquire()
        try:
            await bind_tenant(self.db, self.tenant)
            if not sqlite:
                await self.lock_tenant()
                self.now = (
                    (await self.db.execute(select(func.clock_timestamp())))
                    .scalar_one()
                    .astimezone(UTC)
                )
            else:
                self.now = datetime.now(UTC)
            yield
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise
        finally:
            if lock is not None:
                lock.release()

    async def controls(self) -> dict[str, Control]:
        rows = await self.db.scalars(
            select(QueryControl)
            .where(QueryControl.tenant_id == self.tenant)
            .execution_options(populate_existing=True)
        )
        return {r.source: Control(r.source, r.paused, r.revision) for r in rows}

    async def change(self, value: Control) -> None:
        if value.revision == 1:
            self.db.add(QueryControl(tenant_id=self.tenant, **asdict(value)))
        else:
            await self.db.execute(
                update(QueryControl)
                .where(QueryControl.tenant_id == self.tenant, QueryControl.source == value.source)
                .values(paused=value.paused, revision=value.revision)
            )
        if value.paused:
            await self.pause(value.source)
        await self.db.flush()

    def insert(self, lease: Lease) -> None:
        self.db.add(QueryLease(tenant_id=self.tenant, **asdict(lease)))

    async def transition(self, lease: Lease, state: str) -> None:
        await self.db.execute(
            update(QueryLease)
            .where(
                QueryLease.tenant_id == self.tenant,
                QueryLease.id == lease.id,
                QueryLease.owner_id == lease.owner_id,
            )
            .values(state=state, started_at=self.now if state == "active" else lease.started_at)
        )

    async def counts(self) -> dict[str, tuple[int, int]]:
        rows = await self.db.execute(
            select(
                QueryLease.source,
                func.count().filter(QueryLease.state.in_(RUNNING)),
                func.count().filter(QueryLease.state == "waiting"),
            )
            .where(QueryLease.tenant_id == self.tenant, QueryLease.state.in_((*RUNNING, "waiting")))
            .group_by(QueryLease.source)
        )
        return {s: (a, w) for s, a, w in rows}

    async def pause(self, source: str, *, include_waiting: bool = False) -> None:
        states = ("active", "waiting") if include_waiting else ("active",)
        await self.db.execute(
            update(QueryLease)
            .where(
                QueryLease.tenant_id == self.tenant,
                QueryLease.source == source,
                QueryLease.state.in_(states),
            )
            .values(state="stopping")
        )

    async def purge(self) -> None:
        await self.db.execute(
            delete(QueryLease)
            .where(
                QueryLease.tenant_id == self.tenant,
                QueryLease.state == "early",
                QueryLease.deadline <= self.now,
            )
            .execution_options(synchronize_session=False)
        )
        await self.db.execute(
            delete(QueryLease)
            .where(
                QueryLease.tenant_id == self.tenant,
                QueryLease.state == "settled",
                QueryLease.deadline < self.now - timedelta(days=2),
            )
            .execution_options(synchronize_session=False)
        )

    async def early_capacity(self, owner: UUID) -> bool:
        counts = await self.db.execute(
            select(func.count(), func.count().filter(QueryLease.owner_id == owner)).where(
                QueryLease.tenant_id == self.tenant, QueryLease.state == "early"
            )
        )
        tenant, actor = counts.one()
        return int(actor) < 32 and int(tenant) < 512

    async def find(self, owner: UUID, operation: UUID) -> Lease | None:
        row = await self.db.scalar(
            select(QueryLease)
            .where(
                QueryLease.tenant_id == self.tenant,
                QueryLease.owner_id == owner,
                QueryLease.operation == operation,
            )
            .execution_options(populate_existing=True)
        )

        if row is None:
            return None
        return Lease(
            row.id,
            row.owner_id,
            row.operation,
            row.source,
            row.generation,
            row.revision,
            row.state,
            row.deadline.replace(tzinfo=UTC) if row.deadline.tzinfo is None else row.deadline,
            row.started_at,
            row.request_id,
            row.source_ip,
            row.statement_digest,
            row.parameters_digest,
        )

    async def expired(self, source: str, generation: int) -> list[tuple[UUID, UUID, UUID, bool]]:
        rows = await self.db.execute(
            select(QueryLease.id, QueryLease.owner_id, QueryLease.operation, QueryLease.started_at)
            .where(
                QueryLease.tenant_id == self.tenant,
                QueryLease.source == source,
                QueryLease.generation == generation,
                QueryLease.state.in_((*RUNNING, "waiting")),
                QueryLease.deadline < self.now - timedelta(seconds=3),
            )
            .order_by(QueryLease.deadline)
            .limit(4)
        )
        return [(i, o, p, start is not None) for i, o, p, start in rows]

    async def usage(self, owner: UUID, source: str) -> list[tuple[int, int, int]]:
        """Aggregate three dimensions with one indexed read, never hydrate history."""
        day = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        active = QueryLease.state.in_(RUNNING)
        waiting = QueryLease.state == "waiting"
        today = QueryLease.started_at >= day
        expr = [
            func.count().filter(kind, scope)
            for scope in (
                QueryLease.owner_id == owner,
                QueryLease.tenant_id == self.tenant,
                QueryLease.source == source,
            )
            for kind in (active, waiting, today)
        ]
        counts = (
            await self.db.execute(
                select(*expr).where(
                    QueryLease.tenant_id == self.tenant, or_(active, waiting, today)
                )
            )
        ).one()
        return [(counts[i], counts[i + 1], counts[i + 2]) for i in range(0, 9, 3)]

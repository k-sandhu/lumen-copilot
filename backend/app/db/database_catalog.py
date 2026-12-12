"""Tenant-scoped catalog persistence with revision compare-and-swap writes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import Select, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.postgresql.dml import Insert as PgInsert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.dialects.sqlite.dml import Insert as SQLiteInsert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DatabaseCatalogProbeGate, DatabaseCatalogSource


class DatabaseCatalogRepository:
    def __init__(self, db: AsyncSession, tenant: UUID) -> None:
        self.db = db
        self.tenant = tenant

    def _sources(self) -> Select[tuple[DatabaseCatalogSource]]:
        return select(DatabaseCatalogSource).where(DatabaseCatalogSource.tenant_id == self.tenant)

    async def get(self, source_id: UUID) -> DatabaseCatalogSource | None:
        result = await self.db.scalars(
            self._sources()
            .where(DatabaseCatalogSource.id == source_id)
            .execution_options(populate_existing=True)
        )
        return result.one_or_none()

    async def policy_source(self, policy_alias: str) -> DatabaseCatalogSource | None:
        result = await self.db.scalars(
            self._sources()
            .where(DatabaseCatalogSource.policy_alias == policy_alias)
            .execution_options(populate_existing=True)
        )
        return result.one_or_none()

    async def list_page(self, limit: int, after: UUID | None = None) -> list[DatabaseCatalogSource]:
        query = self._sources()
        if after is not None:
            query = query.where(DatabaseCatalogSource.id > after)
        result = await self.db.scalars(query.order_by(DatabaseCatalogSource.id).limit(limit))
        return list(result)

    async def active(self) -> list[DatabaseCatalogSource]:
        return list(
            await self.db.scalars(self._sources().where(DatabaseCatalogSource.state == "validated"))
        )

    async def create(
        self, name: str, policy_alias: str, generation: int, credential: UUID
    ) -> DatabaseCatalogSource:
        row = DatabaseCatalogSource(
            tenant_id=self.tenant,
            name=name,
            policy_alias=policy_alias,
            policy_generation=generation,
            secret_ref=credential,
            revision=1,
            state="ready",
            catalog={},
        )
        self.db.add(row)
        await self.db.flush()
        return row

    async def compare_and_swap(
        self, source_id: UUID, revision: int, **values: object
    ) -> DatabaseCatalogSource | None:
        row = await self.db.scalar(
            update(DatabaseCatalogSource)
            .where(
                DatabaseCatalogSource.id == source_id,
                DatabaseCatalogSource.tenant_id == self.tenant,
                DatabaseCatalogSource.revision == revision,
            )
            .values(revision=revision + 1, **values)
            .returning(DatabaseCatalogSource)
            .execution_options(populate_existing=True)
        )
        return row

    async def reserve_probe(self, source_id: UUID, revision: int) -> bool:
        """One concurrent attempt for this source and a separate tenant cooldown."""
        insert: PgInsert | SQLiteInsert
        if self.db.get_bind().dialect.name == "postgresql":
            now = await self.db.scalar(select(func.clock_timestamp()))
            assert isinstance(now, datetime)
            insert = postgres_insert(DatabaseCatalogProbeGate)
        else:
            now = datetime.now(UTC)
            insert = sqlite_insert(DatabaseCatalogProbeGate)
        next_tenant = now + timedelta(seconds=2)
        gate = insert.values(tenant_id=self.tenant, next_probe_at=next_tenant)
        acquired = await self.db.scalar(
            gate.on_conflict_do_update(
                index_elements=[DatabaseCatalogProbeGate.tenant_id],
                set_={"next_probe_at": next_tenant},
                where=DatabaseCatalogProbeGate.next_probe_at <= now,
            ).returning(DatabaseCatalogProbeGate.tenant_id)
        )
        if acquired is None:
            return False
        source = await self.db.scalar(
            update(DatabaseCatalogSource)
            .where(
                DatabaseCatalogSource.id == source_id,
                DatabaseCatalogSource.tenant_id == self.tenant,
                DatabaseCatalogSource.revision == revision,
                or_(
                    DatabaseCatalogSource.next_probe_at.is_(None),
                    DatabaseCatalogSource.next_probe_at <= now,
                ),
            )
            .values(next_probe_at=now + timedelta(seconds=20))
            .returning(DatabaseCatalogSource.id)
        )
        return source is not None

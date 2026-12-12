"""Distributed admission, terminal accounting and administration (spec 0049)."""

from __future__ import annotations

import asyncio
import hmac
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import overload
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import InvalidTokenError
from app.auth.principal import Principal
from app.core.config import Settings
from app.core.direct_postgres_settings import DirectPostgresTarget
from app.core.errors import AppError, ConflictError, DependencyError, ForbiddenError, NotFoundError
from app.core.warehouse_settings import DirectWarehouseTarget
from app.db.database_catalog import DatabaseCatalogRepository
from app.db.query_leases import Control, Lease, LeaseStore
from app.db.repositories import AuditEventRepository, UserRepository
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome, Role
from app.services.audit import AuditSink
from app.services.database_catalog_policy import catalog_policies


@dataclass(frozen=True, slots=True)
class SourceStatus:
    connection: str
    revision: int
    paused: bool
    active: int
    waiting: int


type GovernedTarget = DirectPostgresTarget | DirectWarehouseTarget


@overload
def bounded_target(target: DirectPostgresTarget, settings: Settings) -> DirectPostgresTarget: ...


@overload
def bounded_target(target: DirectWarehouseTarget, settings: Settings) -> DirectWarehouseTarget: ...


@overload
def bounded_target(target: GovernedTarget, settings: Settings) -> GovernedTarget: ...


def bounded_target(target: GovernedTarget, settings: Settings) -> GovernedTarget:
    actor, tenant = settings.direct_query_actor, settings.direct_query_tenant
    return target.model_copy(
        update={
            "max_rows": min(target.max_rows, actor.rows, tenant.rows),
            "max_bytes": min(target.max_bytes, actor.max_bytes, tenant.max_bytes),
            "timeout_seconds": min(
                target.timeout_seconds, actor.timeout_seconds, tenant.timeout_seconds
            ),
        }
    )


def stopped() -> ConflictError:
    return ConflictError("This read was stopped.", code="database_stopped")


def busy() -> DependencyError:
    return DependencyError("Read capacity is exhausted.", code="direct_query_busy")


class QueryGovernor:
    def __init__(
        self,
        db: AsyncSession,
        principal: Principal,
        settings: Settings,
        request_id: str,
        source_ip: str,
    ) -> None:
        self.principal = principal
        self.settings = settings
        self.owner = principal.user_id
        self.store = LeaseStore(db, principal.tenant_id)
        self.users = UserRepository(db, principal.tenant_id)
        self.audit = AuditSink(AuditEventRepository(db, principal.tenant_id))
        self.request_id = request_id[:128]
        self.source_ip = source_ip
        self.lease: Lease | None = None
        self.check_lock = asyncio.Lock()
        self._key = hmac.digest(
            settings.jwt_secret.encode(), b"query/v1/" + principal.tenant_id.bytes, "sha256"
        )

    def digest(self, value: object) -> str:
        return hmac.digest(
            self._key,
            json.dumps(value, default=str, sort_keys=True, separators=(",", ":")).encode(),
            "sha256",
        ).hex()

    async def paused(self) -> set[str]:
        return {s for s, c in (await self.store.controls()).items() if c.paused}

    async def _catalog_sources(self) -> set[str]:
        tenant = self.principal.tenant_id
        enabled = {
            alias: policy
            for alias, policy in catalog_policies(self.settings, tenant).items()
            if policy.activate_queries
        }
        if not enabled:
            return set()
        return {
            row.policy_alias
            for row in await DatabaseCatalogRepository(self.store.db, tenant).active()
            if (policy := enabled.get(row.policy_alias)) is not None
            and row.policy_generation == policy.generation
            and row.secret_ref == policy.secret_ref
            and row.fingerprint
        }

    async def controls(
        self, connection: str | None = None, paused: bool = False, revision: int = 0
    ) -> list[SourceStatus]:
        sources = {
            t.alias
            for t in self.settings.direct_postgres_targets
            if t.enabled and t.tenant_id == self.principal.tenant_id
        } | {
            t.alias
            for t in self.settings.direct_warehouse_targets
            if t.enabled and t.tenant_id == self.principal.tenant_id
        }
        error: ForbiddenError | NotFoundError | ConflictError | None = None
        async with self.store.transaction():
            actor = await self.users.get(self.owner, refresh=True)
            current = await self.store.controls()
            if (
                not self.principal.has_role(Role.ADMIN)
                or actor is None
                or Role.ADMIN not in actor.roles
            ):
                error = ForbiddenError()
            else:
                sources.update(await self._catalog_sources())
            if error is None and connection is not None:
                if connection not in sources:
                    error = NotFoundError()
                elif current.get(connection, Control(connection)).revision != revision:
                    error = ConflictError(
                        "Reload the source controls.", code="database_control_stale"
                    )
                else:
                    current[connection] = Control(connection, paused, revision + 1)
                    await self.store.change(current[connection])
                sources = {connection}
            counts = await self.store.counts()
            result = [
                SourceStatus(s, c.revision, c.paused, *counts.get(s, (0, 0)))
                for s in sorted(sources)
                for c in (current.get(s, Control(s)),)
            ]
            await self.audit.emit(
                action=AuditAction.RETRIEVAL_QUERY,
                actor=AuditActor.user(self.owner),
                resource_type="database_control",
                resource_id=self.digest(connection) if connection else "inventory",
                outcome=AuditOutcome.DENIED if error else AuditOutcome.ALLOWED,
                request_id=self.request_id,
                source_ip=self.source_ip,
                metadata={
                    "operation": "inspect"
                    if connection is None
                    else ("pause" if paused else "resume"),
                    "revision": revision,
                },
            )
        if error:
            raise error
        return result

    async def cancel(self, operation: UUID) -> str:
        async with self.store.transaction():
            if await self.users.get(self.owner, refresh=True) is None:
                raise InvalidTokenError()
            await self.store.purge()
            lease = await self.store.find(self.owner, operation)
            if lease is None:
                if not await self.store.early_capacity(self.owner):
                    raise busy()
                self.store.insert(
                    Lease(
                        uuid4(),
                        self.owner,
                        operation,
                        "",
                        0,
                        0,
                        "early",
                        self.store.now + timedelta(seconds=60),
                        None,
                        self.request_id,
                        self.source_ip,
                        "",
                        "",
                    )
                )
            elif lease.state == "settled":
                return "settled"
            elif lease.state in ("active", "waiting"):
                await self.store.transition(lease, "stopping")
            return "requested"

    async def _capacity(self, target: GovernedTarget, queued: bool) -> bool:
        actor, tenant = self.settings.direct_query_actor, self.settings.direct_query_tenant
        ceilings = [
            (actor.concurrency, actor.queue, self.settings.direct_query_actor_daily),
            (tenant.concurrency, tenant.queue, self.settings.direct_query_tenant_daily),
            (target.max_concurrency, target.max_queue, target.max_daily),
        ]
        usage = await self.store.usage(self.owner, target.alias)
        pairs = list(zip(usage, ceilings, strict=True))
        if any(u[2] >= c[2] for u, c in pairs):
            raise DependencyError("Daily query limit reached.", code="database_daily_limit")
        if all(u[0] < c[0] for u, c in pairs):
            return True
        if not queued and any(u[1] >= c[1] for u, c in pairs):
            raise busy()
        return False

    async def admit(
        self,
        target: GovernedTarget,
        operation: UUID,
        statement: str,
        values: tuple[object, ...],
        deadline: float,
    ) -> None:
        store = self.store
        async with store.transaction():
            await store.purge()
            control = (await store.controls()).get(target.alias, Control(target.alias))
            if control.paused or await self.users.get(self.owner, refresh=True) is None:
                raise NotFoundError()
            if await store.find(self.owner, operation):
                raise ConflictError("Use a fresh operation.", code="database_operation_conflict")
            active = await self._capacity(target, False)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise DependencyError("Database query timed out.", code="direct_query_timeout")
            lease = Lease(
                uuid4(),
                self.owner,
                operation,
                target.alias,
                target.generation,
                control.revision,
                "active" if active else "waiting",
                store.now + timedelta(seconds=remaining),
                store.now if active else None,
                self.request_id,
                self.source_ip,
                self.digest(statement),
                self.digest([(type(v).__name__, v) for v in values]),
            )
            self.lease = lease
            store.insert(lease)
        while not active:
            await asyncio.sleep(0.075)
            async with store.transaction():
                await self._check(lease, "waiting")
                active = await self._capacity(target, True)
                if active:
                    await store.transition(lease, "active")
                    self.lease = replace(lease, state="active", started_at=store.now)

    async def _check(self, lease: Lease, state: str) -> None:
        row = await self.store.find(lease.owner_id, lease.operation)
        if (
            row is None
            or row.id != lease.id
            or row.state != state
            or row.deadline <= self.store.now
        ):
            raise stopped()
        control = (await self.store.controls()).get(lease.source, Control(lease.source))
        if control.paused or control.revision != lease.revision:
            raise stopped()

    async def check_running(self, authorize: Callable[[], Awaitable[None]] | None = None) -> None:
        assert self.lease is not None
        async with self.check_lock, self.store.transaction():
            await self._check(self.lease, "active")
            if authorize is not None:
                if await self.users.get(self.owner, refresh=True) is None:
                    raise NotFoundError()
                await authorize()

    async def recover(
        self,
        target: DirectPostgresTarget,
        confirm: Callable[[DirectPostgresTarget, UUID], Awaitable[bool]],
    ) -> None:
        # Never infer disappearance from elapsed wall time. The connector
        # fences delayed starts before executing the source query.
        async with self.store.transaction():
            candidates = await self.store.expired(target.alias, target.generation)
        for run, owner, operation, started in candidates:
            if started and not await confirm(target, run):
                continue
            async with self.store.transaction():
                row = await self.store.find(owner, operation)
                if row is not None and row.id == run and row.state != "settled":
                    await self._finish(row, AuditOutcome.ERROR, {"reason": "database_stopped"})

    async def _finish(self, row: Lease, outcome: AuditOutcome, metadata: dict[str, object]) -> None:
        await self.store.transition(row, "settled")
        await self.audit.emit(
            action=AuditAction.RETRIEVAL_QUERY,
            actor=AuditActor.user(row.owner_id),
            resource_type="direct_postgres",
            resource_id=str(row.id),
            request_id=row.request_id,
            source_ip=row.source_ip,
            outcome=outcome,
            metadata={
                **metadata,
                "statement_digest": row.statement_digest,
                "parameters_digest": row.parameters_digest,
                "digest_version": 1,
                "source_digest": self.digest(row.source),
            },
        )

    async def settle(
        self,
        outcome: AuditOutcome,
        metadata: dict[str, object],
        authorize: Callable[[], Awaitable[None]] | None = None,
        *,
        deadline: float | None = None,
    ) -> None:
        try:
            await self._settle(outcome, metadata, authorize, deadline)
        except TimeoutError:
            if deadline is None:
                raise
            # The expired transaction must unwind before writing its terminal
            # audit. An interrupted SQL statement can invalidate that transaction.
            await self._settle(AuditOutcome.ERROR, {"reason": "direct_query_timeout"})
            raise DependencyError(
                "Database query timed out.", code="direct_query_timeout"
            ) from None

    async def _settle(
        self,
        outcome: AuditOutcome,
        metadata: dict[str, object],
        authorize: Callable[[], Awaitable[None]] | None = None,
        deadline: float | None = None,
    ) -> None:
        assert self.lease is not None
        reject: AppError | None = None
        async with self.store.transaction():
            loop = asyncio.get_running_loop()
            async with asyncio.timeout_at(deadline):
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError()
                row = await self.store.find(self.owner, self.lease.operation)
                if row is None or row.id != self.lease.id or row.state == "settled":
                    raise stopped()
                if metadata.get("reason") == "database_cleanup_pending":
                    await self.store.transition(row, "pending")
                    return
                if outcome == AuditOutcome.ALLOWED:
                    try:
                        await self._check(row, "active")
                        if await self.users.get(self.owner, refresh=True) is None:
                            raise NotFoundError()
                        if authorize is not None:
                            await authorize()
                    except AppError as exc:
                        reject = exc
                        outcome = AuditOutcome.DENIED if exc.status < 500 else AuditOutcome.ERROR
                        metadata = {"reason": exc.code}
                if metadata.get("reason") == "cancelled":
                    metadata["reason"] = "database_stopped"
                await self._finish(row, outcome, metadata)
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError()
        if reject is not None:
            raise reject

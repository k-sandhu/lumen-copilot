"""Discovery, single-view planning and bounded execution for spec 0044."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from time import monotonic
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import Principal
from app.connectors.postgres import PostgresConnector
from app.connectors.postgres_sql import compile_query
from app.connectors.sql_protocol import validate_readonly_sql
from app.core.config import Settings
from app.core.direct_postgres_settings import DirectViewSetting
from app.core.errors import AppError, DependencyError, NotFoundError, ValidationError
from app.core.warehouse_settings import DirectWarehouseTarget
from app.db.repositories import GroupRepository, UserRepository
from app.db.tenant_context import bind_tenant
from app.domain.audit import AuditAction, AuditActor
from app.domain.direct_query import Column, QueryRejected, parse_query
from app.domain.entities import AuditOutcome
from app.services.audit import AuditSink
from app.services.database_catalog_runtime import CatalogRuntime
from app.services.database_planner import plan_database_query
from app.services.direct_postgres_service import (
    DirectQueryPage,
    build_direct_postgres_service,
    granted_columns,
)
from app.services.query_governor import GovernedTarget, QueryGovernor, bounded_target
from app.services.warehouse_query_service import build_warehouse_query_service


@lru_cache(maxsize=1)
def _connector(application_url: str) -> PostgresConnector:
    """Share admission slots across requests in this API process."""
    return PostgresConnector(application_url)


@dataclass(frozen=True, slots=True)
class AvailableView:
    alias: str
    columns: tuple[Column, ...]


@dataclass(frozen=True, slots=True)
class AvailableSource:
    alias: str
    max_rows: int
    views: tuple[AvailableView, ...]


@dataclass(frozen=True, slots=True)
class _Selection:
    target: GovernedTarget
    setting: DirectViewSetting
    visible: AvailableView
    allowed: frozenset[str]


@dataclass(slots=True)
class DatabaseWorkspace:
    principal: Principal
    session: AsyncSession
    settings: Settings
    audit: AuditSink
    request_id: str
    source_ip: str

    @asynccontextmanager
    async def _record(self, operation: str) -> AsyncIterator[None]:
        started = monotonic()
        outcome = AuditOutcome.ERROR
        try:
            yield
            outcome = AuditOutcome.ALLOWED
        except AppError as exc:
            if exc.status < 500:
                outcome = AuditOutcome.DENIED
            raise
        finally:
            await self.audit.emit(
                action=AuditAction.RETRIEVAL_QUERY,
                actor=AuditActor.user(self.principal.user_id),
                resource_type="database_workspace",
                resource_id=operation,
                outcome=outcome,
                metadata={"duration_ms": round((monotonic() - started) * 1000)},
                request_id=self.request_id,
                source_ip=self.source_ip,
                durable=True,
            )

    def governor(self) -> QueryGovernor:
        return QueryGovernor(
            self.session, self.principal, self.settings, self.request_id, self.source_ip
        )

    async def _selections(self) -> list[_Selection]:
        principal = self.principal
        targets: list[GovernedTarget] = [
            t
            for t in self.settings.direct_postgres_targets
            if t.enabled
            and t.tenant_id == principal.tenant_id
            and principal.user_id in t.source_principals
        ]
        targets.extend(
            t
            for t in self.settings.direct_warehouse_targets
            if t.enabled
            and t.tenant_id == principal.tenant_id
            and principal.user_id in t.source_principals
        )
        managed = CatalogRuntime(
            principal=principal,
            settings=self.settings,
            session=self.session,
            audit=self.audit,
            request_id=self.request_id,
            source_ip=self.source_ip,
        )
        targets.extend(await managed.visible())
        if not targets:
            return []
        try:
            groups = await GroupRepository(self.session, principal.tenant_id).group_ids_for_user(
                principal.user_id
            )
        except Exception:  # noqa: BLE001 â€” never fall back to a stale grant
            raise DependencyError("Cannot check database access.") from None
        paused = await self.governor().paused()
        selections = []
        for source in targets:
            if source.alias in paused:
                continue
            target = bounded_target(source, self.settings)
            for view in target.views:
                allowed = granted_columns(view, principal, groups)
                columns = tuple(
                    replace(c.column(), physical=c.alias)
                    for c in view.columns
                    if c.alias in allowed and c.discoverable
                )
                if columns:
                    selections.append(
                        _Selection(target, view, AvailableView(view.alias, columns), allowed)
                    )
        return selections

    async def catalog(self) -> tuple[AvailableSource, ...]:
        async with self._record("catalog"):
            views: dict[str, list[AvailableView]] = {}
            limits: dict[str, int] = {}
            for item in await self._selections():
                alias = item.target.alias
                views.setdefault(alias, []).append(item.visible)
                limits[alias] = item.target.max_rows
            return tuple(
                AvailableSource(alias, limits[alias], tuple(entries))
                for alias, entries in views.items()
            )

    async def _resolve(self, connection: str, view: str) -> _Selection:
        for item in await self._selections():
            if item.target.alias == connection and item.setting.alias == view:
                return item
        raise NotFoundError("Direct data source is unavailable.")

    async def evidence_scope(self, connection: str, view: str) -> tuple[str, int]:
        """Fingerprint the exact effective partition, view and grants on every release."""
        actor = self.principal
        await bind_tenant(self.session, actor.tenant_id)
        state = await UserRepository(self.session, actor.tenant_id).get_auth_state(actor.user_id)
        if state is None or not state[0] or actor.token_version < state[1]:
            raise NotFoundError()
        selection = await self._resolve(connection, view)
        governor = self.governor()
        control = (await governor.store.controls()).get(connection)
        if control and control.paused:
            raise NotFoundError()
        target = selection.target
        # Never copy credentials, unrelated subjects or physical schema into evidence.
        identity = target.model_dump(
            mode="json",
            exclude={"password", "credential", "source_principals", "views", "managed_catalog"},
        )
        boundary = getattr(target, "managed_catalog", None)
        binding = governor.digest(
            [
                "chat-sql-v1",
                actor.user_id,
                identity,
                target.source_principals[actor.user_id],
                (boundary.source_id, boundary.revision, boundary.fingerprint) if boundary else None,
                control.revision if control else 0,
                selection.setting.model_dump(mode="json", exclude={"grants"}),
                sorted(selection.allowed),
                sorted(c.alias for c in selection.visible.columns),
            ]
        )
        return binding, min(target.max_rows, 10)

    async def plan(
        self, *, connection: str, view: str, question: str
    ) -> tuple[str, dict[str, str | int | bool]]:
        async with self._record("plan"):
            selection = await self._resolve(connection, view)
            try:
                async with asyncio.timeout(30):
                    statement, parameters = await plan_database_query(
                        principal=self.principal,
                        session=self.session,
                        settings=self.settings,
                        question=question,
                        connection=connection,
                        view=view,
                        columns=tuple(c for c in selection.visible.columns if c.selectable),
                    )
            except TimeoutError:
                raise DependencyError("The query draft timed out.") from None
            # Validate the tool arguments against a fresh grant before disclosure.
            current = await self._resolve(connection, view)
            if current.visible != selection.visible or current.target != selection.target:
                raise NotFoundError("Direct data source is unavailable.")
            try:
                parsed_query = (
                    validate_readonly_sql(statement, dialect=current.target.sql_dialect)
                    if isinstance(current.target, DirectWarehouseTarget)
                    else parse_query(statement)
                )
                compile_query(
                    parsed_query,
                    current.setting.view(),
                    allowed_columns=frozenset(c.alias for c in current.visible.columns),
                    parameters=parameters,
                    tenant_value=str(self.principal.tenant_id),
                    principal_value=current.target.source_principals[self.principal.user_id],
                    limit=2,
                    offset=0,
                )
            except QueryRejected:
                raise ValidationError("The question could not be mapped to a safe query.") from None
            return statement, parameters

    async def query(
        self,
        *,
        connection: str,
        view: str,
        statement: str,
        parameters: dict[str, str | int | bool],
        limit: int | None,
        cursor: str | None,
        operation_id: UUID | None = None,
    ) -> DirectQueryPage:
        warehouse_aliases = {target.alias for target in self.settings.direct_warehouse_targets}
        if connection in warehouse_aliases:
            warehouse_service = build_warehouse_query_service(
                principal=self.principal,
                settings=self.settings,
                session=self.session,
                audit=self.audit,
                request_id=self.request_id,
                source_ip=self.source_ip,
            )
            return await warehouse_service.query(
                principal=self.principal,
                connection=connection,
                selected_view=view,
                statement=statement,
                parameters=parameters,
                limit=limit,
                cursor=cursor,
                operation_id=operation_id,
            )
        service = build_direct_postgres_service(
            principal=self.principal,
            settings=self.settings,
            session=self.session,
            connector=_connector(self.settings.database_url),
            audit=self.audit,
            request_id=self.request_id,
            source_ip=self.source_ip,
        )
        return await service.query(
            principal=self.principal,
            connection=connection,
            selected_view=view,
            statement=statement,
            parameters=parameters,
            limit=limit,
            cursor=cursor,
            operation_id=operation_id,
        )

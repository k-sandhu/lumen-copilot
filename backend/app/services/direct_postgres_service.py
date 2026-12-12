"""Permissioned direct reads and continuation receipts for PostgreSQL."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.connectors.postgres import Cell, DirectReadFailure, PostgresConnector, RowPage
from app.connectors.postgres_sql import CompiledQuery, ResultColumn, compile_query
from app.core.config import Settings
from app.core.direct_postgres_settings import DirectPostgresTarget, DirectViewSetting
from app.core.errors import ConflictError, DependencyError, NotFoundError, ValidationError
from app.db.repositories import GroupRepository
from app.domain.audit import AuditAction, AuditActor
from app.domain.direct_query import MAX_OFFSET, QueryRejected, View, parse_query
from app.domain.entities import AuditOutcome
from app.services.audit import AuditSink
from app.services.database_catalog_runtime import CatalogRuntime
from app.services.query_governor import QueryGovernor, bounded_target

_CURSOR_MAX = 512


class DirectQueryConnector(Protocol):
    async def rows(
        self,
        *,
        target: DirectPostgresTarget,
        view: View,
        query: CompiledQuery,
        deadline: float,
        execution_id: UUID | None = None,
        check_running: Callable[[], Awaitable[None]] | None = None,
    ) -> RowPage: ...

    async def confirm_gone(self, target: DirectPostgresTarget, execution_id: UUID) -> bool: ...


@dataclass(frozen=True, slots=True)
class QueryEvidence:
    id: UUID
    connection: str
    view: str
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class DirectQueryPage:
    columns: tuple[ResultColumn, ...]
    rows: tuple[tuple[Cell, ...], ...]
    evidence: QueryEvidence
    display_timezone: str
    truncated: bool
    next_cursor: str | None


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode(value: str) -> bytes:
    decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if _b64(decoded) != value:
        raise ValueError("noncanonical encoding")
    return decoded


def granted_columns(
    config: DirectViewSetting, principal: Principal, groups: frozenset[UUID]
) -> frozenset[str]:
    """Resolve one set of columns for catalog, planning and execution."""
    return frozenset(
        name
        for grant in config.grants
        if principal.user_id in grant.users or groups & grant.groups
        for name in grant.columns
    )


class DirectPostgresService:
    """Authorize each page before opening the external database connection."""

    def __init__(
        self,
        *,
        target_lookup: Callable[[str], DirectPostgresTarget | None],
        connector: DirectQueryConnector,
        groups_for_user: Callable[[Principal], Awaitable[frozenset[UUID]]],
        audit: AuditSink,
        cursor_key: str,
        request_id: str,
        source_ip: str,
        governor: QueryGovernor | None = None,
        catalog: CatalogRuntime | None = None,
    ) -> None:
        self._governor = governor
        self._catalog = catalog
        self._target_lookup = target_lookup
        self._connector = connector
        self._groups = groups_for_user
        self._audit = audit
        self._cursor_key = hmac.digest(
            cursor_key.encode(), b"lumen/direct-postgres/cursor", "sha256"
        )
        self._request_id = request_id
        self._source_ip = source_ip

    async def _lookup(self, alias: str) -> DirectPostgresTarget | None:
        target = self._target_lookup(alias)
        if target is not None or self._catalog is None:
            return target
        return await self._catalog.find(alias)

    async def query(
        self,
        *,
        principal: Principal,
        connection: str,
        statement: str,
        parameters: Mapping[str, object],
        limit: int | None = None,
        cursor: str | None = None,
        selected_view: str | None = None,
        operation_id: UUID | None = None,
    ) -> DirectQueryPage:
        started = time.monotonic()
        try:
            if selected_view is not None and parse_query(statement).view != selected_view:
                raise NotFoundError("Direct data source is unavailable.")
            result, reauthorize, deadline = await self._query(
                principal, connection, statement, parameters, limit, cursor, operation_id
            )
        except (ConflictError, DependencyError) as control:
            await self._record(principal, AuditOutcome.DENIED, started, reason=control.code)
            raise
        except NotFoundError:
            await self._record(principal, AuditOutcome.DENIED, started, reason="scope")
            raise
        except QueryRejected as exc:
            await self._record(principal, AuditOutcome.DENIED, started, reason=exc.reason)
            code = {
                "invalid_cursor": "direct_query_invalid_cursor",
                "column_scope": "direct_query_column_denied",
            }.get(exc.reason, "direct_query_invalid")
            raise ValidationError("Direct query was rejected.", code=code) from None
        except (DirectReadFailure, TimeoutError) as exc:
            reason = exc.reason if isinstance(exc, DirectReadFailure) else "direct_query_timeout"
            outcome = (
                AuditOutcome.DENIED if reason == "direct_query_role_denied" else AuditOutcome.ERROR
            )
            await self._record(principal, outcome, started, reason=reason)
            raise DependencyError("Direct data source is unavailable.", code=reason) from None
        except asyncio.CancelledError:
            await self._record(principal, AuditOutcome.ERROR, started, reason="cancelled")
            raise
        await self._record(
            principal,
            AuditOutcome.ALLOWED,
            started,
            result=result,
            authorize=reauthorize,
            deadline=deadline,
        )
        if asyncio.get_running_loop().time() >= deadline:
            raise DependencyError("Database query timed out.", code="direct_query_timeout")
        return result

    async def _query(
        self,
        principal: Principal,
        connection: str,
        statement: str,
        parameters: Mapping[str, object],
        limit: int | None,
        cursor: str | None,
        operation_id: UUID | None,
    ) -> tuple[DirectQueryPage, Callable[[], Awaitable[None]], float]:
        loop = asyncio.get_running_loop()
        admission_time = loop.time()
        if (
            not isinstance(connection, str)
            or not isinstance(statement, str)
            or not isinstance(parameters, Mapping)
            or (cursor is not None and not isinstance(cursor, str))
        ):
            raise QueryRejected()
        target = await self._lookup(connection)
        if target is None or not target.enabled or target.tenant_id != principal.tenant_id:
            raise NotFoundError("Direct data source is unavailable.")
        subject = target.source_principals.get(principal.user_id)
        if subject is None:
            raise NotFoundError("Direct data source is unavailable.")
        deadline = admission_time + target.timeout_seconds
        async with asyncio.timeout_at(deadline):
            query = parse_query(statement)
            config = next((item for item in target.views if item.alias == query.view), None)
            if config is None:
                raise NotFoundError("Direct data source is unavailable.")
            try:
                groups = await self._groups(principal)
            except Exception:  # noqa: BLE001 — membership failure cannot authorize a page
                raise DirectReadFailure("direct_query_membership_unavailable") from None
            allowed = granted_columns(config, principal, groups)
            if not allowed:
                raise NotFoundError("Direct data source is unavailable.")

            page_size = target.max_rows if limit is None else limit
            if type(page_size) is not int or not 1 <= page_size <= target.max_rows:
                raise QueryRejected("invalid_limit")
            view = config.view()
            compiled = compile_query(
                query,
                view,
                allowed_columns=allowed,
                parameters=parameters,
                tenant_value=str(principal.tenant_id),
                principal_value=subject,
                limit=page_size + 1,
                offset=0,
            )
            binding = self._binding(principal, target, config, compiled, groups, allowed)
            offset, evidence_id, occurred_at = (
                self._read_cursor(cursor, binding) if cursor is not None else (0, uuid4(), None)
            )
            compiled = replace(compiled, values=(*compiled.values[:-1], offset))
            started = datetime.now(UTC)

            async def reauthorize() -> None:
                fresh = await self._lookup(connection)
                if (
                    fresh is None
                    or fresh != target
                    or fresh.source_principals.get(principal.user_id) != subject
                ):
                    raise NotFoundError("Direct data source is unavailable.")
                try:
                    current_groups = await self._groups(principal)
                except Exception:  # noqa: BLE001 — membership failure cannot authorize a page
                    raise DependencyError(
                        "Direct data source is unavailable.",
                        code="direct_query_membership_unavailable",
                    ) from None
                if (
                    current_groups != groups
                    or granted_columns(config, principal, current_groups) != allowed
                ):
                    raise NotFoundError("Direct data source is unavailable.")

            governor = self._governor
            execution_target = target
            catalog = self._catalog
            boundary = target.managed_catalog
            if boundary is not None:
                if governor is None or catalog is None:
                    raise NotFoundError("Direct data source is unavailable.")
                await reauthorize()
                execution_target = await catalog.read_target(target)
            if governor is not None:
                await governor.recover(execution_target, self._connector.confirm_gone)
                await governor.admit(
                    target, operation_id or uuid4(), compiled.sql, compiled.values, deadline
                )
                await governor.check_running(reauthorize)
                try:
                    rows = await self._read_governed(
                        governor, execution_target, view, compiled, deadline, reauthorize
                    )
                except DirectReadFailure as exc:
                    if (
                        exc.reason == "database_catalog_drifted"
                        and catalog is not None
                        and boundary is not None
                        and boundary.source_id is not None
                        and boundary.revision is not None
                    ):
                        await catalog.mark_drift(boundary.source_id, boundary.revision)
                    raise
            else:
                rows = await self._connector.rows(
                    target=target, view=view, query=compiled, deadline=deadline
                )
                await reauthorize()
            occurred_at = occurred_at or rows.occurred_at or started
            next_offset = offset + len(rows.rows)
            continuation = (
                self._make_cursor(next_offset, evidence_id, occurred_at, binding)
                if rows.has_more and next_offset > offset and next_offset <= MAX_OFFSET
                else None
            )
            page = DirectQueryPage(
                compiled.columns,
                rows.rows,
                QueryEvidence(evidence_id, target.alias, view.alias, occurred_at),
                config.display_timezone,
                rows.truncated or rows.has_more,
                continuation,
            )
            return page, reauthorize, deadline

    async def _read_governed(
        self,
        governor: QueryGovernor,
        target: DirectPostgresTarget,
        view: View,
        compiled: CompiledQuery,
        deadline: float,
        authorize: Callable[[], Awaitable[None]],
    ) -> RowPage:
        assert governor.lease is not None

        async def check_connection() -> None:
            await governor.check_running(authorize)

        operation = asyncio.create_task(
            self._connector.rows(
                target=target,
                view=view,
                query=compiled,
                deadline=deadline,
                execution_id=governor.lease.id,
                check_running=check_connection,
            )
        )
        try:
            while not operation.done():
                ready, _ = await asyncio.wait((operation,), timeout=0.1)
                if not ready:
                    await governor.check_running()
            return operation.result()
        finally:
            if not operation.done():
                operation.cancel()
            interrupted = False
            while not operation.done():
                try:
                    await asyncio.wait((operation,))
                except asyncio.CancelledError:
                    interrupted = True
            if not operation.cancelled():
                error = operation.exception()
                if (
                    isinstance(error, DirectReadFailure)
                    and error.reason == "database_cleanup_pending"
                ):
                    raise error
            if interrupted:
                raise asyncio.CancelledError()

    def _binding(
        self,
        principal: Principal,
        target: DirectPostgresTarget,
        policy: DirectViewSetting,
        query: CompiledQuery,
        groups: frozenset[UUID],
        allowed: frozenset[str],
    ) -> str:
        grants = sorted(
            (
                sorted(user.hex for user in grant.users),
                sorted(group.hex for group in grant.groups),
                sorted(grant.columns),
            )
            for grant in policy.grants
        )
        payload = json.dumps(
            [
                principal.tenant_id.hex,
                principal.user_id.hex,
                target.alias,
                target.generation,
                *(
                    [target.managed_catalog.source_id, target.managed_catalog.revision]
                    if target.managed_catalog is not None
                    else []
                ),
                target.host,
                target.port,
                target.database,
                target.role,
                str(target.ca_file) if target.ca_file is not None else None,
                policy.model_dump(mode="json", exclude={"grants"}),
                grants,
                sorted(group.hex for group in groups),
                sorted(allowed),
                query.sql,
                query.values[:-1],
            ],
            default=str,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hmac.digest(self._cursor_key, b"binding\0" + payload.encode(), "sha256").hex()

    def _make_cursor(
        self, offset: int, evidence_id: UUID, occurred_at: datetime, binding: str
    ) -> str:
        payload = json.dumps(
            [1, offset, evidence_id.hex, occurred_at.isoformat(), binding]
        ).encode()
        return _b64(payload) + "." + _b64(hmac.digest(self._cursor_key, payload, "sha256"))

    def _read_cursor(self, cursor: str, binding: str) -> tuple[int, UUID, datetime]:
        try:
            if len(cursor) > _CURSOR_MAX:
                raise ValueError("oversized")
            packed, signature = cursor.split(".")
            payload = _decode(packed)
            if not hmac.compare_digest(
                _decode(signature), hmac.digest(self._cursor_key, payload, "sha256")
            ):
                raise ValueError("bad integrity")
            version, offset, evidence, time_iso, recorded = json.loads(payload)
            if version != 1 or type(offset) is not int or not 1 <= offset <= MAX_OFFSET:
                raise ValueError("invalid fields")
            if not hmac.compare_digest(binding, recorded):
                raise ValueError("binding mismatch")
            occurred_at = datetime.fromisoformat(time_iso)
            if occurred_at.tzinfo is None:
                raise ValueError("missing timezone")
            return offset, UUID(hex=evidence), occurred_at
        except (TypeError, ValueError, OverflowError):
            raise QueryRejected("invalid_cursor") from None

    async def _record(
        self,
        principal: Principal,
        outcome: AuditOutcome,
        started: float,
        *,
        reason: str | None = None,
        result: DirectQueryPage | None = None,
        authorize: Callable[[], Awaitable[None]] | None = None,
        deadline: float | None = None,
    ) -> None:
        metadata: dict[str, object] = {"duration_ms": round(1000 * (time.monotonic() - started))}
        if reason is not None:
            metadata["reason"] = reason
        if result is not None:
            metadata.update(
                connection=result.evidence.connection,
                view=result.evidence.view,
                rows=len(result.rows),
                evidence_id=str(result.evidence.id),
                truncated=result.truncated,
            )
        if self._governor and self._governor.lease is not None:
            if result is not None:
                del metadata["connection"]
                del metadata["view"]
                metadata["view_digest"] = self._governor.digest(result.evidence.view)
            settlement = asyncio.create_task(
                self._governor.settle(outcome, metadata, authorize, deadline=deadline)
            )
            try:
                await asyncio.shield(settlement)
            except asyncio.CancelledError:
                while not settlement.done():
                    try:
                        await asyncio.wait((settlement,))
                    except asyncio.CancelledError:
                        continue
                settlement.result()
                raise
            return
        await self._audit.emit(
            action=AuditAction.RETRIEVAL_QUERY,
            actor=AuditActor.user(principal.user_id),
            outcome=outcome,
            resource_type="direct_postgres",
            resource_id=str(result.evidence.id) if result is not None else "direct_postgres",
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata=metadata,
            durable=True,
        )


def build_direct_postgres_service(
    *,
    principal: Principal,
    settings: Settings,
    session: AsyncSession,
    connector: PostgresConnector,
    audit: AuditSink,
    request_id: str,
    source_ip: str,
) -> DirectPostgresService:
    """Compose the service around one process-owned connector and request session."""
    targets = {
        target.alias: bounded_target(target, settings)
        for target in settings.direct_postgres_targets
    }
    governor = QueryGovernor(session, principal, settings, request_id, source_ip)

    async def groups(principal: Principal) -> frozenset[UUID]:
        from app.db.tenant_context import bind_tenant

        await bind_tenant(session, principal.tenant_id)
        return await GroupRepository(session, principal.tenant_id).group_ids_for_user(
            principal.user_id
        )

    return DirectPostgresService(
        target_lookup=targets.get,
        governor=governor,
        catalog=CatalogRuntime(
            principal=principal,
            settings=settings,
            session=session,
            audit=audit,
            request_id=request_id,
            source_ip=source_ip,
        ),
        connector=connector,
        groups_for_user=groups,
        audit=audit,
        cursor_key=settings.jwt_secret,
        request_id=request_id,
        source_ip=source_ip,
    )

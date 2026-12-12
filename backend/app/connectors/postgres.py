"""An isolated PostgreSQL client for authorized direct read queries."""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from urllib.parse import unquote, urlsplit
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]

from app.connectors.postgres_network import PostgresEgressDenied
from app.connectors.postgres_sql import WIDE_FLAG, CompiledQuery, ResultColumn, identifier
from app.core.direct_postgres_settings import DirectPostgresTarget
from app.domain.direct_query import ColumnType, View

type Cell = str | int | bool | None
type _SourceIdentity = tuple[str, int, datetime]

_CLEANUP_GRACE_SECONDS = 2.0
_CLOSE_STAGE_SECONDS = 0.35
_OBSERVATION_POLL_SECONDS = 0.025
_SOURCE_IDENTITY = """
SELECT pg_catalog.inet_server_addr()::text AS address,
    pg_catalog.inet_server_port() AS port,
    pg_catalog.pg_postmaster_start_time() AS started_at
"""
_OBSERVE_EXECUTION = (
    _SOURCE_IDENTITY
    + """
    , NOT EXISTS (
        SELECT FROM pg_catalog.pg_stat_activity
        WHERE datname = current_database() AND usename = current_user
            AND application_name = $1
    ) AS gone
"""
)


def _session_name(execution_id: UUID) -> str:
    # Fits PostgreSQL's application_name limit. No request text or principal is embedded.
    return f"lumen-direct-{execution_id.hex}"


def _source_identity(record: asyncpg.Record | None) -> _SourceIdentity | None:
    if record is None:
        return None
    host, port, started_at = record["address"], record["port"], record["started_at"]
    if not isinstance(host, str) or type(port) is not int or not isinstance(started_at, datetime):
        return None
    return host, port, started_at


_ROLE_ATTESTATION = """
SELECT
    role.rolcanlogin
    AND NOT role.rolsuper AND NOT role.rolbypassrls
    AND NOT role.rolcreaterole AND NOT role.rolcreatedb AND NOT role.rolreplication
    AND pg_catalog.current_setting('transaction_read_only') = 'on'
    AND current_user = session_user
    AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = role.oid)
    AND NOT pg_catalog.has_database_privilege(current_database(), 'CREATE,TEMP')
    AND NOT EXISTS (
        SELECT FROM pg_namespace n
        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
            AND pg_catalog.has_schema_privilege(n.oid, 'CREATE')
    )
    AND NOT EXISTS (
        SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
            AND n.nspname NOT IN ('pg_catalog', 'information_schema')
            AND (
                pg_catalog.has_table_privilege(c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')
                OR pg_catalog.has_any_column_privilege(c.oid, 'INSERT,UPDATE,REFERENCES')
            )
    )
FROM pg_roles role
WHERE role.rolname = current_user
"""

_VIEW_ATTESTATION = """
SELECT c.relkind = 'v'
    AND pg_catalog.has_schema_privilege(n.oid, 'USAGE')
    AND EXISTS (
        SELECT FROM pg_attribute a
        WHERE a.attrelid = c.oid AND a.attname = $5::name
            AND a.attnum > 0 AND NOT a.attisdropped
    )
    AND NOT EXISTS (
        SELECT FROM pg_catalog.generate_subscripts($3::name[], 1) AS field(i)
        WHERE NOT EXISTS (
            SELECT FROM pg_attribute a
            WHERE a.attrelid = c.oid AND a.attname = ($3::name[])[field.i]
                AND a.attnum > 0 AND NOT a.attisdropped
                AND CASE ($4::text[])[field.i]
                    WHEN 'text' THEN a.atttypid IN ('text'::regtype, 'varchar'::regtype)
                    WHEN 'integer' THEN a.atttypid IN (
                        'int2'::regtype, 'int4'::regtype, 'int8'::regtype
                    )
                    WHEN 'decimal' THEN a.atttypid = 'numeric'::regtype
                    WHEN 'boolean' THEN a.atttypid = 'bool'::regtype
                    WHEN 'date' THEN a.atttypid = 'date'::regtype
                    WHEN 'timestamp' THEN a.atttypid = 'timestamptz'::regtype
                    ELSE FALSE
                END
        )
    )
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = $1 AND c.relname = $2
"""


class DirectReadFailure(Exception):
    """A sanitized failure from the isolated database boundary."""

    def __init__(self, reason: str) -> None:
        super().__init__("Direct PostgreSQL read failed.")
        self.reason = reason


@dataclass(frozen=True, slots=True)
class RowPage:
    rows: tuple[tuple[Cell, ...], ...]
    has_more: bool
    truncated: bool = False
    occurred_at: datetime | None = None


class _Admission:
    def __init__(self, concurrency: int, queue: int) -> None:
        self.active = asyncio.Semaphore(concurrency)
        self.limit = concurrency + queue
        self.count = 0


def _encode_cell(value: object, column: ResultColumn) -> Cell:
    if value is None:
        return None
    kind = column.kind
    if kind is ColumnType.TEXT and isinstance(value, str):
        return value
    if kind is ColumnType.INTEGER and type(value) is int:
        return value
    if kind is ColumnType.BOOLEAN and isinstance(value, bool):
        return value
    if kind is ColumnType.DECIMAL and isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if kind is ColumnType.DATE and type(value) is date:
        return value.isoformat()
    if kind is ColumnType.TIMESTAMP and isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC).isoformat()
    raise DirectReadFailure("direct_query_result_shape")


class PostgresConnector:
    """Owns the remote connections and per-target admission controls."""

    def __init__(self, application_database_url: str) -> None:
        app = urlsplit(application_database_url)
        self._app_target = (app.hostname, app.port or 5432, unquote(app.path.lstrip("/")))
        self._slots: dict[str, _Admission] = {}

    async def _ssl(self, target: DirectPostgresTarget) -> ssl.SSLContext | bool:
        return await asyncio.to_thread(
            ssl.create_default_context,
            cafile=str(target.ca_file) if target.ca_file is not None else None,
        )

    async def rows(
        self,
        *,
        target: DirectPostgresTarget,
        view: View,
        query: CompiledQuery,
        deadline: float,
        execution_id: UUID | None = None,
        check_running: Callable[[], Awaitable[None]] | None = None,
    ) -> RowPage:
        if (target.host.lower(), target.port, target.database) == self._app_target:
            raise DirectReadFailure("direct_query_target_unavailable")
        if len(query.values) < 2 or type(query.values[-2]) is not int:
            raise DirectReadFailure("direct_query_result_shape")
        limit = query.values[-2]
        assert type(limit) is int
        row_limit = limit - 1
        admission = self._slots.get(target.alias)
        if admission is None:
            admission = _Admission(target.max_concurrency, target.max_queue)
            self._slots[target.alias] = admission
        if admission.count >= admission.limit:
            raise DirectReadFailure("direct_query_busy")
        admission.count += 1
        try:
            async with asyncio.timeout_at(deadline), admission.active:
                task = asyncio.create_task(
                    self._read(
                        target, view, query, row_limit, deadline, execution_id, check_running
                    )
                )
                return await self._join_task(task, cancel_on_stop=True)
        except (TimeoutError, asyncpg.QueryCanceledError):
            raise DirectReadFailure("direct_query_timeout") from None
        except (
            OSError,
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            ValueError,
            PostgresEgressDenied,
        ):
            raise DirectReadFailure("direct_query_target_unavailable") from None
        finally:
            admission.count -= 1

    @staticmethod
    async def _join_task[T](task: asyncio.Task[T], *, cancel_on_stop: bool) -> T:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if cancel_on_stop:
                # Cancelling the active driver operation starts asyncpg's
                # protocol CancelRequest for that connection.
                task.cancel()
            # Repeated Stop cannot interrupt the owning task or a source check.
            while not task.done():
                try:
                    await asyncio.wait((task,))
                except asyncio.CancelledError:
                    continue
            if not task.cancelled():
                error = task.exception()
                if (
                    isinstance(error, DirectReadFailure)
                    and error.reason == "database_cleanup_pending"
                ):
                    raise error from None
            raise

    async def _open(
        self, target: DirectPostgresTarget, name: str, deadline: float
    ) -> asyncpg.Connection:
        if target.managed_catalog is not None:
            from app.connectors.postgres_catalog import open_catalog_connection

            return await open_catalog_connection(target, name, deadline)
        ssl_context = await self._ssl(target)
        deadline_ms = max(1, int((deadline - asyncio.get_running_loop().time()) * 1000))
        return await asyncpg.connect(
            host=target.host,
            port=target.port,
            database=target.database,
            user=target.role,
            password=target.password.get_secret_value(),
            ssl=ssl_context,
            timeout=deadline_ms / 1000,
            server_settings={
                "application_name": name,
                "search_path": "pg_catalog",
                "default_transaction_read_only": "on",
                "statement_timeout": str(deadline_ms),
            },
        )

    async def _read(
        self,
        target: DirectPostgresTarget,
        view: View,
        query: CompiledQuery,
        row_limit: int,
        deadline: float,
        execution_id: UUID | None,
        check_running: Callable[[], Awaitable[None]] | None,
    ) -> RowPage:
        name = _session_name(execution_id) if execution_id is not None else "lumen-direct-read"
        connection = None
        transaction = None
        source = None
        try:
            connection = await self._open(target, name, deadline)
            if check_running is not None:
                await check_running()
            if execution_id is not None:
                source = _source_identity(await connection.fetchrow(_SOURCE_IDENTITY))
                if source is None:
                    raise DirectReadFailure("database_cleanup_pending")
            transaction = connection.transaction(readonly=True)
            await transaction.start()
            return await self._read_page(connection, target, view, query, row_limit)
        finally:
            # A timeout or transport fault can follow startup dispatch even if
            # asyncpg never returned a connection object.
            needs_proof = execution_id is not None
            if connection is not None or needs_proof:
                cleanup = asyncio.create_task(
                    self._cleanup(target, name, source, needs_proof, connection, transaction)
                )
                await self._join_task(cleanup, cancel_on_stop=False)

    async def _cleanup(
        self,
        target: DirectPostgresTarget,
        name: str,
        source: _SourceIdentity | None,
        needs_proof: bool,
        connection: asyncpg.Connection | None,
        transaction: asyncpg.Transaction | None,
    ) -> None:
        deadline = asyncio.get_running_loop().time() + _CLEANUP_GRACE_SECONDS
        try:
            if connection is not None:
                await self._retire(connection, transaction)
        finally:
            if needs_proof and not await self._observe_disappearance(
                target, name, deadline, expected=source, wait=True
            ):
                raise DirectReadFailure("database_cleanup_pending") from None

    @staticmethod
    async def _retire(
        connection: asyncpg.Connection, transaction: asyncpg.Transaction | None
    ) -> None:
        try:
            if transaction is not None and connection.is_in_transaction():
                with suppress(TimeoutError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
                    async with asyncio.timeout(_CLOSE_STAGE_SECONDS):
                        await transaction.rollback()
            with suppress(TimeoutError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
                await connection.close(timeout=_CLOSE_STAGE_SECONDS)
        finally:
            # A bounded graceful shutdown may fail on a broken transport.
            # A local close is never itself accepted as proof of source cleanup.
            connection.terminate()

    async def confirm_gone(self, target: DirectPostgresTarget, execution_id: UUID) -> bool:
        """Observe absence under the configured source account without signalling a PID."""
        if (target.host.lower(), target.port, target.database) == self._app_target:
            return False
        return await self._observe_disappearance(
            target,
            _session_name(execution_id),
            asyncio.get_running_loop().time() + _CLEANUP_GRACE_SECONDS,
            expected=None,
            wait=False,
        )

    async def _observe_disappearance(
        self,
        target: DirectPostgresTarget,
        name: str,
        deadline: float,
        *,
        expected: _SourceIdentity | None,
        wait: bool,
    ) -> bool:
        observer = None
        try:
            async with asyncio.timeout_at(deadline):
                observer = await self._open(target, "lumen-direct-observer", deadline)
                # Each check has its own autocommit snapshot of live backend state.
                while True:
                    row = await observer.fetchrow(_OBSERVE_EXECUTION, name)
                    identity = _source_identity(row)
                    if identity is None or (expected is not None and identity != expected):
                        return False
                    if row["gone"] is True:
                        return True
                    if not wait:
                        return False
                    await asyncio.sleep(_OBSERVATION_POLL_SECONDS)
        except Exception:  # noqa: BLE001 — any observer failure prevents proof of cleanup
            return False
        finally:
            if observer is not None:
                observer.terminate()

    @staticmethod
    async def _read_page(
        connection: asyncpg.Connection,
        target: DirectPostgresTarget,
        view: View,
        query: CompiledQuery,
        row_limit: int,
    ) -> RowPage:
        boundary = target.managed_catalog
        if boundary is not None:
            from app.connectors.postgres_catalog import attest_catalog

            try:
                fingerprint = await attest_catalog(connection, boundary.views)
            except (
                DirectReadFailure,
                asyncpg.UndefinedTableError,
                asyncpg.UndefinedColumnError,
                asyncpg.InsufficientPrivilegeError,
            ):
                raise DirectReadFailure("database_catalog_drifted") from None
            if fingerprint != boundary.fingerprint:
                raise DirectReadFailure("database_catalog_drifted")
        elif not await connection.fetchval(_ROLE_ATTESTATION):
            raise DirectReadFailure("direct_query_role_denied")
        relation = f"{identifier(view.schema)}.{identifier(view.relation)}"
        await connection.execute(f"LOCK TABLE {relation} IN ACCESS SHARE MODE")
        if not await connection.fetchval(
            _VIEW_ATTESTATION,
            view.schema,
            view.relation,
            [view.tenant_column, view.principal_column, *(c.physical for c in view.columns)],
            [ColumnType.TEXT, ColumnType.TEXT, *(c.kind for c in view.columns)],
            view.page_key,
        ):
            raise DirectReadFailure("direct_query_view_unavailable")
        rows: list[tuple[Cell, ...]] = []
        size = 2
        occurred_at = datetime.now(UTC)
        async for record in connection.cursor(query.sql, *query.values, prefetch=1):
            if len(rows) == row_limit:
                return RowPage(tuple(rows), has_more=True, occurred_at=occurred_at)
            if record.get(WIDE_FLAG):
                return RowPage(tuple(rows), has_more=False, truncated=True, occurred_at=occurred_at)
            row = tuple(_encode_cell(record[column.name], column) for column in query.columns)
            size += len(json.dumps(row, ensure_ascii=False).encode()) + bool(rows)
            if size > target.max_bytes:
                return RowPage(
                    tuple(rows), has_more=bool(rows), truncated=True, occurred_at=occurred_at
                )
            rows.append(row)
        return RowPage(tuple(rows), has_more=False, occurred_at=occurred_at)

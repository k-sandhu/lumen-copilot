"""An isolated PostgreSQL client for authorized direct read queries."""

from __future__ import annotations

import asyncio
import json
import ssl
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from urllib.parse import unquote, urlsplit

import asyncpg  # type: ignore[import-untyped]

from app.connectors.postgres_sql import WIDE_FLAG, CompiledQuery, ResultColumn, identifier
from app.core.direct_postgres_settings import DirectPostgresTarget
from app.domain.direct_query import ColumnType, View

type Cell = str | int | bool | None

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
                return await self._read(target, view, query, row_limit, deadline)
        except (TimeoutError, asyncpg.QueryCanceledError):
            raise DirectReadFailure("direct_query_timeout") from None
        except (OSError, asyncpg.PostgresError, ValueError):
            raise DirectReadFailure("direct_query_target_unavailable") from None
        finally:
            admission.count -= 1

    async def _read(
        self,
        target: DirectPostgresTarget,
        view: View,
        query: CompiledQuery,
        row_limit: int,
        deadline: float,
    ) -> RowPage:
        loop = asyncio.get_running_loop()
        transport = await self._ssl(target)
        deadline_ms = max(1, int((deadline - loop.time()) * 1000))
        connection = await asyncpg.connect(
            host=target.host,
            port=target.port,
            database=target.database,
            user=target.role,
            password=target.password.get_secret_value(),
            ssl=transport,
            timeout=deadline_ms / 1000,
            server_settings={
                "application_name": "lumen-direct-read",
                "search_path": "pg_catalog",
                "default_transaction_read_only": "on",
                "statement_timeout": str(deadline_ms),
            },
        )
        try:
            async with connection.transaction(readonly=True):
                if not await connection.fetchval(_ROLE_ATTESTATION):
                    raise DirectReadFailure("direct_query_role_denied")
                relation = f"{identifier(view.schema)}.{identifier(view.relation)}"
                await connection.execute(f"LOCK TABLE {relation} IN ACCESS SHARE MODE")
                if not await connection.fetchval(
                    _VIEW_ATTESTATION,
                    view.schema,
                    view.relation,
                    [
                        view.tenant_column,
                        view.principal_column,
                        *(c.physical for c in view.columns),
                    ],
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
                        return RowPage(
                            tuple(rows), has_more=False, truncated=True, occurred_at=occurred_at
                        )
                    row = tuple(
                        _encode_cell(record[column.name], column) for column in query.columns
                    )
                    size += len(json.dumps(row, ensure_ascii=False).encode()) + bool(rows)
                    if size > target.max_bytes:
                        return RowPage(
                            tuple(rows),
                            has_more=bool(rows),
                            truncated=True,
                            occurred_at=occurred_at,
                        )
                    rows.append(row)
                return RowPage(tuple(rows), has_more=False, occurred_at=occurred_at)
        finally:
            connection.terminate()

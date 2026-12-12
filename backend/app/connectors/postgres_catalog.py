"""Read-only PostgreSQL catalog attestation behind the pinned destination."""

from __future__ import annotations

import asyncio
import hashlib
import json
import ssl
from collections.abc import Sequence

import asyncpg  # type: ignore[import-untyped]

from app.connectors.postgres import _ROLE_ATTESTATION, _VIEW_ATTESTATION, DirectReadFailure
from app.connectors.postgres_network import PinnedPostgresLoop, PostgresNetwork, approved_hostname
from app.connectors.postgres_sql import identifier
from app.core.database_catalog_settings import DatabaseCatalogPolicy
from app.core.direct_postgres_settings import DirectPostgresTarget, DirectViewSetting
from app.domain.direct_query import ColumnType

_READABLE_RELATIONS = """
SELECT n.nspname, c.relname
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
  AND CASE WHEN c.relkind = 'S'
      THEN pg_catalog.has_sequence_privilege(c.oid, 'SELECT,USAGE,UPDATE')
      ELSE (pg_catalog.has_table_privilege(c.oid, 'SELECT')
            OR pg_catalog.has_any_column_privilege(c.oid, 'SELECT'))
      END
LIMIT 101
"""

_SAFE_VIEW = """
SELECT c.oid::text AS oid,
       encode(sha256(convert_to(pg_get_viewdef(c.oid), 'UTF8')), 'hex') AS definition,
       a.attname::text AS name, a.atttypid::text AS data_type, a.atttypmod AS modifier
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
WHERE n.nspname = $1 AND c.relname = $2 AND c.relkind = 'v'
  AND c.reloptions @> ARRAY['security_barrier=true']::text[]
  AND c.relowner <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = current_user)
  AND a.attnum > 0 AND NOT a.attisdropped
  AND pg_catalog.has_column_privilege(c.oid, a.attnum, 'SELECT')
ORDER BY a.attnum
LIMIT 36
"""


def _unavailable() -> DirectReadFailure:
    return DirectReadFailure("database_catalog_unavailable")


async def open_catalog_connection(
    target: DirectPostgresTarget, application_name: str, deadline: float
) -> asyncpg.Connection:
    boundary = target.managed_catalog
    if boundary is None:
        raise _unavailable()
    loop = asyncio.get_running_loop()
    async with asyncio.timeout_at(deadline):
        pinned = await PostgresNetwork(
            approved_hostname(target.host),
            target.port,
            boundary.pinned_ip,
            boundary.allow_networks,
            boundary.deny_networks,
            boundary.allow_private,
        ).pin()
        verify = await asyncio.to_thread(
            ssl.create_default_context,
            cafile=str(target.ca_file) if target.ca_file is not None else None,
        )
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError()
        connector = PinnedPostgresLoop(loop, pinned)
        return await asyncpg.connect(
            host=pinned.hostname,
            port=pinned.port,
            database=target.database,
            user=target.role,
            password=target.password.get_secret_value(),
            ssl=verify,
            loop=connector.as_event_loop(),
            target_session_attrs="any",
            timeout=remaining,
            server_settings={
                "application_name": application_name,
                "search_path": "pg_catalog",
                "default_transaction_read_only": "on",
                "statement_timeout": str(max(1, int(1000 * remaining))),
            },
        )


async def attest_catalog(connection: asyncpg.Connection, views: Sequence[DirectViewSetting]) -> str:
    """Inspect only allowlisted PostgreSQL metadata in the caller's read-only transaction."""
    if not await connection.fetchval(_ROLE_ATTESTATION):
        raise _unavailable()
    readable = {(row[0], row[1]) for row in await connection.fetch(_READABLE_RELATIONS)}
    if readable != {(view.schema_name, view.relation) for view in views}:
        raise _unavailable()
    protocol = []
    for setting in views:
        view = setting.view()
        relation = f"{identifier(view.schema)}.{identifier(view.relation)}"
        await connection.execute(f"LOCK TABLE {relation} IN ACCESS SHARE MODE")
        names = [view.tenant_column, view.principal_column, *(c.physical for c in view.columns)]
        kinds = [ColumnType.TEXT, ColumnType.TEXT, *(c.kind for c in view.columns)]
        if not await connection.fetchval(
            _VIEW_ATTESTATION, view.schema, view.relation, names, kinds, view.page_key
        ):
            raise _unavailable()
        metadata = await connection.fetch(_SAFE_VIEW, view.schema, view.relation)
        if {row["name"] for row in metadata} != {*names, view.page_key}:
            raise _unavailable()
        protocol.append((view.alias, [list(row.values()) for row in metadata]))
    return hashlib.sha256(json.dumps(protocol, separators=(",", ":")).encode()).hexdigest()


async def inspect_catalog(policy: DatabaseCatalogPolicy, password: str) -> str:
    connection = None
    try:
        deadline = asyncio.get_running_loop().time() + 5
        async with asyncio.timeout_at(deadline):
            connection = await open_catalog_connection(
                policy.target(password), "lumen-catalog", deadline
            )
            async with connection.transaction(readonly=True):
                return await attest_catalog(connection, policy.views)
    except (OSError, TimeoutError, ValueError, asyncpg.PostgresError, asyncpg.InterfaceError):
        raise _unavailable() from None
    finally:
        if connection is not None:
            connection.terminate()

"""Round-trip on a disposable loopback PostgreSQL container."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from time import monotonic
from uuid import UUID

import asyncpg
import pytest
import pytest_asyncio
from pydantic import SecretStr

from app.auth.principal import Principal
from app.connectors.postgres import PostgresConnector
from app.core.direct_postgres_settings import DirectColumnSetting, DirectPostgresTarget
from app.core.errors import AppError
from app.domain.direct_query import ColumnType
from app.domain.entities import Role
from app.services.direct_postgres_service import DirectPostgresService
from tests.test_direct_postgres_service import GROUP, READER, TENANT, VIEWER, Ledger, target

pytestmark = pytest.mark.live

_FIXTURE_DB = "lumentest_direct_postgres"
_FIXTURE_HOST = "127.0.0.1"
_FIXTURE_PORT = 47144
_FIXTURE_USER = "fixture_admin"
_FIXTURE_PASSWORD = "direct_fixture_only"
_READ_ROLE = "direct_reader"
_READ_PASSWORD = "readonly_fixture"
_ADMIN_ROLE = "unsafe_fixture_role"

_SQL = """
CREATE ROLE direct_reader LOGIN PASSWORD 'readonly_fixture';
CREATE ROLE unsafe_fixture_role LOGIN SUPERUSER PASSWORD 'readonly_fixture';
REVOKE TEMP ON DATABASE lumentest_direct_postgres FROM PUBLIC;
CREATE SCHEMA reporting;
CREATE TABLE reporting.raw_sales (
    row_id bigint PRIMARY KEY,
    tenant_key text NOT NULL,
    owner_key text NOT NULL,
    amount numeric(12,4),
    label text,
    occurred_at timestamptz,
    sale_date date
);
CREATE VIEW reporting.visible_sales WITH (security_barrier=true) AS
    SELECT row_id, tenant_key, owner_key, amount, label, occurred_at, sale_date
    FROM reporting.raw_sales;
CREATE VIEW reporting.slow_sales WITH (security_barrier=true) AS
    SELECT row_id, tenant_key, owner_key, amount, label, occurred_at, sale_date
    FROM reporting.raw_sales, (SELECT pg_sleep(2)) AS blocked;
GRANT USAGE ON SCHEMA reporting TO direct_reader;
GRANT SELECT ON reporting.visible_sales, reporting.slow_sales TO direct_reader;
"""


class LocalFixtureConnector(PostgresConnector):
    async def _ssl(self, target: DirectPostgresTarget) -> bool:
        assert (target.host, target.port, target.database) == (
            _FIXTURE_HOST,
            _FIXTURE_PORT,
            _FIXTURE_DB,
        )
        return False


@pytest_asyncio.fixture
async def direct_fixture() -> AsyncIterator[asyncpg.Connection]:
    if os.environ.get("DIRECT_POSTGRES_FIXTURE") != "1":
        pytest.skip("Requires the disposable direct PostgreSQL compose fixture.")
    admin = await asyncpg.connect(
        host=_FIXTURE_HOST,
        port=_FIXTURE_PORT,
        database=_FIXTURE_DB,
        user=_FIXTURE_USER,
        password=_FIXTURE_PASSWORD,
        ssl=False,
        timeout=2,
    )
    try:
        assert await admin.fetchval("SELECT current_database()") == _FIXTURE_DB
        await admin.execute(_SQL)
        tenant = str(TENANT)
        await admin.execute(
            """
            INSERT INTO reporting.raw_sales VALUES
            (1,$1,'source-reader',12.3400,'first','2025-01-03T08:30:00-05:00','2025-01-03'),
            (2,$1,'source-reader',NULL,NULL,NULL,NULL),
            (3,$1,'source-viewer',55.7500,'viewer-only row',NULL,NULL),
            (4,$2,'source-reader',99.0000,'foreign tenant row',NULL,NULL),
            (5,$1,'unmapped-employee',99.0000,'private employee row',NULL,NULL),
            (6,$1,'source-reader',1.0000,repeat('x',20000),NULL,NULL)
            """,
            tenant,
            str(UUID(int=88)),
        )
        yield admin
    finally:
        await admin.execute(
            "DROP SCHEMA IF EXISTS reporting CASCADE; "
            "DROP ROLE IF EXISTS direct_reader, unsafe_fixture_role"
        )
        await admin.close(timeout=2)


def _live_target() -> DirectPostgresTarget:
    original = target()
    view = original.views[0].model_copy(
        update={
            "columns": (
                *original.views[0].columns,
                DirectColumnSetting(
                    alias="occurred", physical="occurred_at", kind=ColumnType.TIMESTAMP
                ),
                DirectColumnSetting(alias="sale_date", physical="sale_date", kind=ColumnType.DATE),
            ),
            "grants": (
                original.views[0]
                .grants[0]
                .model_copy(
                    update={"columns": frozenset({"amount", "label", "occurred", "sale_date"})}
                ),
                original.views[0].grants[1],
            ),
        }
    )
    return original.model_copy(
        update={
            "host": _FIXTURE_HOST,
            "port": _FIXTURE_PORT,
            "database": _FIXTURE_DB,
            "role": _READ_ROLE,
            "password": SecretStr(_READ_PASSWORD),
            "views": (view,),
        }
    )


async def test_direct_postgres_round_trip_policy_and_teardown(
    direct_fixture: asyncpg.Connection,
) -> None:
    connector = LocalFixtureConnector("postgresql://app.invalid:5432/lumen")
    ledger = Ledger([])
    selected = _live_target()
    groups = frozenset({GROUP})

    async def memberships(_principal):
        return groups

    service = DirectPostgresService(
        target_lookup=lambda _: selected,
        connector=connector,
        groups_for_user=memberships,
        audit=ledger,
        cursor_key="fixture-only-signing-secret",
        request_id="fixture-direct-read",
        source_ip=_FIXTURE_HOST,
    )
    kwargs = {
        "principal": Principal(READER, TENANT, (Role.MEMBER,)),
        "connection": "warehouse",
        "statement": "SELECT amount, label, occurred, sale_date FROM sales",
        "parameters": {},
        "limit": 1,
    }
    page = await service.query(**kwargs)
    assert page.rows == (("12.3400", "first", "2025-01-03T13:30:00+00:00", "2025-01-03"),)
    assert page.columns[0].unit == "CAD" and page.columns[0].precision == 4
    assert page.display_timezone == "America/Toronto"
    assert page.evidence.occurred_at <= datetime.now(UTC)
    assert page.next_cursor is not None
    second = await service.query(**kwargs, cursor=page.next_cursor)
    assert second.rows == ((None, None, None, None),)
    assert second.evidence == page.evidence
    assert second.next_cursor is not None
    oversized = await service.query(**kwargs, cursor=second.next_cursor)
    assert oversized.rows == () and oversized.truncated and oversized.next_cursor is None

    groups = frozenset()
    with pytest.raises(AppError):
        await service.query(**kwargs, cursor=page.next_cursor)
    actor = Principal(VIEWER, TENANT, (Role.MEMBER,))
    viewer = await service.query(
        **{**kwargs, "principal": actor, "statement": "SELECT label FROM sales"}
    )
    assert viewer.rows == (("viewer-only row",),)
    with pytest.raises(AppError) as secret_column:
        await service.query(**{**kwargs, "principal": actor})
    assert secret_column.value.code == "direct_query_column_denied"

    groups = frozenset({GROUP})
    restricted = selected
    configured_view = restricted.views[0]
    drifted_columns = tuple(
        column.model_copy(update={"kind": ColumnType.INTEGER})
        if column.alias == "label"
        else column
        for column in configured_view.columns
    )
    selected = restricted.model_copy(
        update={"views": (configured_view.model_copy(update={"columns": drifted_columns}),)}
    )
    with pytest.raises(AppError) as drift:
        await service.query(**{**kwargs, "statement": "SELECT label FROM sales"})
    assert drift.value.code == "direct_query_view_unavailable"

    selected = restricted.model_copy(update={"role": _ADMIN_ROLE})
    with pytest.raises(AppError) as invalid_role:
        await service.query(**kwargs)
    assert invalid_role.value.code == "direct_query_role_denied"

    view = restricted.views[0].model_copy(update={"relation": "slow_sales"})
    selected = restricted.model_copy(update={"timeout_seconds": 0.25, "views": (view,)})
    started = monotonic()
    with pytest.raises(AppError) as deadline:
        await service.query(**kwargs)
    assert deadline.value.code == "direct_query_timeout"
    assert monotonic() - started < 1.0

    selected = selected.model_copy(update={"timeout_seconds": 5.0})
    waiting = asyncio.create_task(service.query(**kwargs))
    try:
        async with asyncio.timeout(1.5):
            while not await direct_fixture.fetchval(  # noqa: ASYNC110 — polls remote activity
                """SELECT EXISTS (
                    SELECT FROM pg_stat_activity WHERE application_name = 'lumen-direct-read'
                    AND query LIKE 'SELECT %FROM "reporting"."slow_sales"%'
                    AND state = 'active'
                )"""
            ):
                await asyncio.sleep(0.01)
    finally:
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    assert ledger.events[-1]["metadata"]["reason"] == "cancelled"

    assert any(item["outcome"].value == "denied" for item in ledger.events)
    assert any(item["outcome"].value == "error" for item in ledger.events)
    assert "fixture-only row" not in str(ledger.events)
    assert "\nSELECT amount" not in str(ledger.events)
    assert (
        await direct_fixture.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name = 'lumen-direct-read'"
        )
        == 0
    )

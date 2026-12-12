"""Round-trip on a disposable loopback PostgreSQL container."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from time import monotonic
from uuid import UUID, uuid4

import asyncpg
import pytest
import pytest_asyncio
from pydantic import SecretStr

from app.auth.principal import Principal
from app.connectors.postgres import DirectReadFailure, PostgresConnector
from app.connectors.postgres_sql import compile_query
from app.core.direct_postgres_settings import DirectColumnSetting, DirectPostgresTarget
from app.core.errors import AppError, ValidationError
from app.domain.direct_query import ColumnType, parse_query
from app.domain.entities import Role
from app.services.database_planner import _draft_statement
from app.services.direct_postgres_service import DirectPostgresService
from tests.test_direct_postgres_service import GROUP, READER, TENANT, VIEWER, Ledger, target

pytestmark = pytest.mark.live

_FIXTURE_DB = "lumentest_direct_postgres"
_FIXTURE_HOST = "127.0.0.1"
_FIXTURE_PORT = int(os.environ.get("DIRECT_POSTGRES_FIXTURE_PORT", "47144"))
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


def _label_read(target: DirectPostgresTarget, *, slow: bool = False):
    setting = target.views[0]
    if slow:
        setting = setting.model_copy(update={"relation": "slow_sales"})
    view = setting.view()
    query = compile_query(
        parse_query("SELECT label FROM sales"),
        view,
        allowed_columns=frozenset({"label"}),
        parameters={},
        tenant_value=str(TENANT),
        principal_value="source-reader",
        limit=2,
        offset=0,
    )
    return view, query


async def test_governed_stop_verifies_remote_cleanup_under_repeated_cancellation(
    direct_fixture: asyncpg.Connection,
) -> None:
    target = _live_target().model_copy(update={"timeout_seconds": 6.0, "max_concurrency": 1})
    connector = LocalFixtureConnector("postgresql://app.invalid:5432/lumen")
    execution_id = uuid4()
    application_name = f"lumen-direct-{execution_id.hex}"
    view, query = _label_read(target, slow=True)
    guarded = asyncio.Event()

    async def still_running() -> None:
        # The driver is connected, but the governance check runs before the
        # connector acquires any relation lock or starts the source read.
        assert (
            await direct_fixture.fetchval(
                "SELECT state = 'idle' FROM pg_stat_activity WHERE application_name = $1",
                application_name,
            )
            is True
        )
        guarded.set()

    loop = asyncio.get_running_loop()
    task = asyncio.create_task(
        connector.rows(
            target=target,
            view=view,
            query=query,
            deadline=loop.time() + 6,
            execution_id=execution_id,
            check_running=still_running,
        )
    )
    observing = asyncio.create_task(guarded.wait())
    try:
        async with asyncio.timeout(1.4):
            completed, _ = await asyncio.wait(
                (task, observing), return_when=asyncio.FIRST_COMPLETED
            )
            if task in completed:
                await task
                pytest.fail("The source finished before its governance check.")
            while not await direct_fixture.fetchval(  # noqa: ASYNC110 — real remote activity
                "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE application_name = $1 "
                "AND state = 'active' AND query LIKE 'SELECT %slow_sales%')",
                application_name,
            ):
                if task.done():
                    await task
                    pytest.fail("The source statement finished before the cancellation check.")
                await asyncio.sleep(0.01)
        assert guarded.is_set()
        assert not await connector.confirm_gone(target, execution_id)
        assert await connector.confirm_gone(target, uuid4())
        started = monotonic()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        elapsed = monotonic() - started
        assert elapsed < 1.5
        print(
            f"PostgreSQL Stop acknowledged after verified disappearance in {elapsed * 1000:.0f} ms"
        )
        assert await connector.confirm_gone(target, execution_id)
        assert await direct_fixture.fetchval(
            "SELECT NOT EXISTS(SELECT FROM pg_stat_activity WHERE application_name = $1)",
            application_name,
        )
    finally:
        observing.cancel()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, observing, return_exceptions=True)

    fast_view, fast_query = _label_read(target)
    next_page = await connector.rows(
        target=target,
        view=fast_view,
        query=fast_query,
        deadline=loop.time() + 3,
        execution_id=uuid4(),
    )
    assert next_page.rows == (("first",),)


@pytest.mark.parametrize("stop_early", [False, True])
async def test_governed_query_withholds_rows_without_verified_disappearance(
    direct_fixture: asyncpg.Connection,
    stop_early: bool,
) -> None:
    class UnobservableConnector(LocalFixtureConnector):
        async def _observe_disappearance(self, *args, **kwargs) -> bool:
            return False

    target = _live_target()
    connector = UnobservableConnector("postgresql://app.invalid:5432/lumen")
    view, query = _label_read(target)
    execution_id = uuid4()
    reached_fence = asyncio.Event()

    async def wait_for_stop() -> None:
        reached_fence.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        connector.rows(
            target=target,
            view=view,
            query=query,
            deadline=asyncio.get_running_loop().time() + 3,
            execution_id=execution_id,
            check_running=wait_for_stop if stop_early else None,
        )
    )
    try:
        if stop_early:
            await asyncio.wait_for(reached_fence.wait(), timeout=1.5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        with pytest.raises(DirectReadFailure) as unavailable:
            await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert unavailable.value.reason == "database_cleanup_pending"
    assert await direct_fixture.fetchval(
        "SELECT NOT EXISTS(SELECT FROM pg_stat_activity WHERE application_name = $1)",
        f"lumen-direct-{execution_id.hex}",
    )


async def test_stop_during_disappearance_check_preserves_cleanup_ownership(direct_fixture) -> None:
    verifying = asyncio.Event()
    release = asyncio.Event()

    class PausedObserver(LocalFixtureConnector):
        async def _observe_disappearance(self, *args, **kwargs) -> bool:
            verifying.set()
            await release.wait()
            return False

    target = _live_target()
    connector = PausedObserver("postgresql://app.invalid:5432/lumen")
    view, query = _label_read(target)
    task = asyncio.create_task(
        connector.rows(
            target=target,
            view=view,
            query=query,
            deadline=asyncio.get_running_loop().time() + 3,
            execution_id=uuid4(),
        )
    )
    try:
        await asyncio.wait_for(verifying.wait(), timeout=1.5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "A Stop acknowledged before source cleanup was known."
        release.set()
        with pytest.raises(DirectReadFailure) as pending:
            await task
        assert pending.value.reason == "database_cleanup_pending"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_local_planner_golden_workload_over_governed_postgres(
    direct_fixture: asyncpg.Connection,
) -> None:
    await direct_fixture.execute("UPDATE reporting.raw_sales SET amount = 2.6600 WHERE row_id = 6")
    await direct_fixture.execute(
        """
        INSERT INTO reporting.raw_sales VALUES
        (7,$1,'source-reader',0.0000,'zero','2025-04-01T23:45:00-04:00','2025-04-01')
        """,
        str(TENANT),
    )
    base = _live_target()
    view = base.views[0]
    selected = base.model_copy(
        update={
            "views": (
                view.model_copy(
                    update={
                        "columns": tuple(
                            column.model_copy(update={"aggregatable": True, "filterable": True})
                            if column.alias == "amount"
                            else column
                            for column in view.columns
                        ),
                    }
                ),
            )
        }
    )
    catalog = selected.views[0]
    current = selected
    ledger = Ledger([])

    async def groups(principal: Principal) -> frozenset[UUID]:
        return frozenset({GROUP}) if principal.user_id == READER else frozenset()

    service = DirectPostgresService(
        target_lookup=lambda _: current,
        connector=LocalFixtureConnector("postgresql://app.invalid:5432/lumen"),
        groups_for_user=groups,
        audit=ledger,
        cursor_key="fixture-only-golden-secret",
        request_id="golden-local-draft",
        source_ip=_FIXTURE_HOST,
    )
    reader = Principal(READER, TENANT, (Role.MEMBER,))
    viewer = Principal(VIEWER, TENANT, (Role.MEMBER,))
    owner_columns = tuple(column.column() for column in catalog.columns)
    viewer_columns = tuple(column for column in owner_columns if column.alias == "label")

    async def read(statement, actor=reader, *, parameters=None, limit=4):
        return await service.query(
            principal=actor,
            connection=selected.alias,
            statement=statement,
            parameters=parameters or {},
            limit=limit,
        )

    started = monotonic()
    measures: list[tuple[str, int]] = []

    async def draft(question, actor=reader, *, columns=owner_columns, limit=4):
        case_started = monotonic()
        statement = _draft_statement(question, catalog.alias, columns)
        page = await read(statement, actor, limit=limit)
        measures.append((question, round(1000 * (monotonic() - case_started))))
        return page

    count = await draft("how many rows?")
    assert count.rows == ((4,),)
    total = await draft("total amount")
    assert total.rows == (("15.0000",),)
    average = await draft("average amount")
    assert Decimal(average.rows[0][0]) == Decimal("5")
    dated = await draft("show amount, occurred, and sale date")
    assert dated.rows == (
        ("12.3400", "2025-01-03T13:30:00+00:00", "2025-01-03"),
        (None, None, None),
        ("2.6600", None, None),
        ("0.0000", "2025-04-02T03:45:00+00:00", "2025-04-01"),
    )
    assert dated.display_timezone == "America/Toronto"
    truncated = await draft("show label")
    assert truncated.truncated and not truncated.next_cursor
    assert truncated.rows == (("first",), (None,))
    scoped = await draft("show label", viewer, columns=viewer_columns)
    assert scoped.rows == (("viewer-only row",),)
    empty = await read(
        "SELECT amount FROM sales WHERE amount > :minimum", parameters={"minimum": "100.0000"}
    )
    assert empty.rows == () and not empty.truncated
    for question, columns in (
        ("total amount", viewer_columns),
        ("show amount where label is missing", owner_columns),
    ):
        with pytest.raises(ValidationError) as refusal:
            _draft_statement(question, catalog.alias, columns)
        assert refusal.value.code == "database_draft_invalid"
    with pytest.raises(AppError) as denied:
        await read("SELECT amount FROM sales", viewer)
    assert denied.value.code == "direct_query_column_denied"
    current = selected.model_copy(
        update={
            "views": (
                catalog.model_copy(
                    update={"relation": "missing_fixture_view"},
                ),
            )
        }
    )
    with pytest.raises(AppError) as unavailable:
        await read("SELECT label FROM sales")
    assert unavailable.value.code in {
        "direct_query_target_unavailable",
        "direct_query_view_unavailable",
    }
    assert "missing_fixture_view" not in unavailable.value.detail
    assert all("foreign tenant row" not in str(item) for item in ledger.events)
    total_ms = round(1000 * (monotonic() - started))
    print(
        "Golden synthetic workload: 11 attempted, 11 passed, 0 unrun; "
        f"{total_ms} ms total; draft/read timings {measures}; "
        "expected refusals 2 draft, 1 permission, 1 sanitized source failure."
    )

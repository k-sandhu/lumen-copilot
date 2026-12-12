"""Governance tests for direct PostgreSQL query execution and pagination."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import pytest

from app.auth.principal import Principal
from app.core.direct_postgres_settings import DirectPostgresTarget
from app.core.errors import AppError
from app.domain.entities import Role
from app.services.direct_postgres_service import DirectPostgresService

TENANT = UUID(int=1)
OTHER_TENANT = UUID(int=2)
READER = UUID(int=3)
VIEWER = UUID(int=4)
GROUP = UUID(int=5)


def target() -> DirectPostgresTarget:
    return DirectPostgresTarget.model_validate(
        {
            "alias": "warehouse",
            "enabled": True,
            "generation": 1,
            "tenant_id": TENANT,
            "host": "pg.fixture.test",
            "port": 5432,
            "database": "reporting_data",
            "role": "direct_reader",
            "password": "fixture_secret",
            "source_principals": {READER: "source-reader", VIEWER: "source-viewer"},
            "views": [
                {
                    "alias": "sales",
                    "schema": "reporting",
                    "relation": "visible_sales",
                    "tenant_column": "tenant_key",
                    "principal_column": "owner_key",
                    "page_key": "row_id",
                    "display_timezone": "America/Toronto",
                    "columns": [
                        {
                            "alias": "amount",
                            "physical": "amount",
                            "kind": "decimal",
                            "unit": "CAD",
                            "precision": 4,
                        },
                        {"alias": "label", "physical": "label", "kind": "text"},
                    ],
                    "grants": [
                        {"groups": [GROUP], "columns": ["amount", "label"]},
                        {"users": [VIEWER], "columns": ["label"]},
                    ],
                }
            ],
        }
    )


@dataclass
class Ledger:
    events: list

    async def emit(self, **event):
        self.events.append(event)


class Connector:
    def __init__(self):
        self.calls = []

    async def rows(self, *, target, view, query, deadline):
        self.calls.append((target, view, query, deadline))
        from app.connectors.postgres import RowPage

        assert query.values[:2] == (str(TENANT), "source-reader")
        offset = query.values[-1]
        return RowPage(rows=(("12.3400", "fixture-only row"),), has_more=offset == 0)


@pytest.mark.parametrize("change", ["groups", "identity", "generation"])
async def test_recheck_after_remote_read_before_publication(change):
    approved = target()
    connector, ledger = Connector(), Ledger([])

    def lookup(_alias):
        if not connector.calls or change == "groups":
            return approved
        if change == "generation":
            return approved.model_copy(update={"generation": 2})
        return approved.model_copy(update={"source_principals": {READER: "other-subject"}})

    async def groups(_principal):
        if connector.calls and change == "groups":
            return frozenset()
        return frozenset({GROUP})

    service = DirectPostgresService(
        target_lookup=lookup,
        connector=connector,
        groups_for_user=groups,
        audit=ledger,
        cursor_key="fixture-only",
        request_id="revoked-during-read",
        source_ip="127.0.0.1",
    )
    with pytest.raises(AppError) as error:
        await service.query(
            principal=Principal(READER, TENANT, (Role.MEMBER,)),
            connection="warehouse",
            statement="SELECT amount, label FROM sales",
            parameters={},
        )
    assert error.value.status == 404 and len(connector.calls) == 1
    assert len(ledger.events) == 1 and ledger.events[0]["outcome"].value == "denied"
    assert "fixture-only row" not in str(ledger.events)


@pytest.mark.parametrize("actor,tenant", [(VIEWER, TENANT), (READER, OTHER_TENANT)])
async def test_wrong_column_or_tenant_fails_before_opening_a_connection(actor, tenant) -> None:
    connector, ledger = Connector(), Ledger([])
    service = DirectPostgresService(
        target_lookup=lambda alias: target(),
        connector=connector,
        groups_for_user=lambda _: pytest.fail("foreign tenant or explicit wrong-column read"),
        audit=ledger,
        cursor_key="synthetic-signing-key",
        request_id="fixture-request",
        source_ip="127.0.0.1",
    )

    # The explicit grant case performs a current group read before column authorization.
    async def no_groups(_principal):
        return frozenset()

    if tenant == TENANT:
        service = DirectPostgresService(
            target_lookup=lambda alias: target(),
            connector=connector,
            groups_for_user=no_groups,
            audit=ledger,
            cursor_key="synthetic-signing-key",
            request_id="fixture-request",
            source_ip="127.0.0.1",
        )
    with pytest.raises(AppError):
        await service.query(
            principal=Principal(actor, tenant, (Role.MEMBER,)),
            connection="warehouse",
            statement="SELECT amount FROM sales",
            parameters={},
        )
    assert not connector.calls
    assert ledger.events[-1]["outcome"].value == "denied"


async def test_page_rechecks_live_membership_and_generation_with_safe_audit() -> None:
    connector, ledger = Connector(), Ledger([])
    current_target = target()
    current_groups = frozenset({GROUP})

    async def groups(_principal):
        return current_groups

    service = DirectPostgresService(
        target_lookup=lambda alias: current_target if alias == current_target.alias else None,
        connector=connector,
        groups_for_user=groups,
        audit=ledger,
        cursor_key="synthetic-signing-key",
        request_id="fixture-request",
        source_ip="127.0.0.1",
    )
    query = {
        "principal": Principal(READER, TENANT, (Role.MEMBER,)),
        "connection": "warehouse",
        "statement": "SELECT amount, label FROM sales",
        "parameters": {},
        "limit": 1,
    }
    first = await service.query(**query)
    assert first.next_cursor
    assert first.columns[0].unit == "CAD"
    assert first.columns[0].precision == 4
    assert first.display_timezone == "America/Toronto"
    assert first.rows == (("12.3400", "fixture-only row"),)
    assert first.evidence.occurred_at.utcoffset().total_seconds() == 0
    second = await service.query(**query, cursor=first.next_cursor)
    assert second.evidence == first.evidence
    assert second.next_cursor is None

    current_groups = frozenset()
    with pytest.raises(AppError):
        await service.query(**query, cursor=first.next_cursor)
    assert len(connector.calls) == 2

    current_groups = frozenset({GROUP})
    original_target = current_target
    replacement = current_target.views[0].model_copy(update={"display_timezone": "UTC"})
    current_target = current_target.model_copy(update={"views": (replacement,)})
    with pytest.raises(AppError) as policy_change:
        await service.query(**query, cursor=first.next_cursor)
    assert policy_change.value.code == "direct_query_invalid_cursor"

    current_target = original_target.model_copy(
        update={"source_principals": {READER: "different-source-reader", VIEWER: "source-viewer"}}
    )
    with pytest.raises(AppError) as changed_source_principal:
        await service.query(**query, cursor=first.next_cursor)
    assert changed_source_principal.value.code == "direct_query_invalid_cursor"

    current_target = original_target.model_copy(update={"generation": 2})
    with pytest.raises(AppError) as invalid:
        await service.query(**query, cursor=first.next_cursor)
    assert invalid.value.code == "direct_query_invalid_cursor"
    assert len(connector.calls) == 2
    assert [item["outcome"].value for item in ledger.events] == [
        "allowed",
        "allowed",
        "denied",
        "denied",
        "denied",
        "denied",
    ]
    assert all(item["durable"] for item in ledger.events)
    audit = str(ledger.events)
    for secret in ("SELECT amount", "fixture_secret", "fixture-only row", first.next_cursor):
        assert secret not in audit


async def test_connector_bounds_busy_queue_and_deadline_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import ssl

    from app.connectors.postgres import DirectReadFailure, PostgresConnector, RowPage
    from app.connectors.postgres_sql import compile_query
    from app.domain.direct_query import parse_query

    configured = target().model_copy(update={"max_concurrency": 1, "max_queue": 1})
    connector = PostgresConnector("postgresql://app.invalid:5432/lumen")
    transport = await connector._ssl(configured)
    assert isinstance(transport, ssl.SSLContext)
    assert transport.check_hostname and transport.verify_mode == ssl.CERT_REQUIRED
    same_database = PostgresConnector("postgresql://pg.fixture.test:5432/reporting_data")
    view = configured.views[0].view()
    compiled = compile_query(
        parse_query("SELECT label FROM sales"),
        view,
        allowed_columns=frozenset({"label"}),
        parameters={},
        tenant_value=str(TENANT),
        principal_value="source-reader",
        limit=2,
        offset=0,
    )
    loop = asyncio.get_running_loop()
    with pytest.raises(DirectReadFailure) as same:
        await same_database.rows(
            target=configured, view=view, query=compiled, deadline=loop.time() + 1
        )
    assert same.value.reason == "direct_query_target_unavailable"

    started, release = asyncio.Event(), asyncio.Event()

    async def wait(*_args):
        started.set()
        await release.wait()
        return RowPage(rows=(), has_more=False)

    monkeypatch.setattr(connector, "_read", wait)

    def read(deadline):
        return connector.rows(target=configured, view=view, query=compiled, deadline=deadline)

    first = asyncio.create_task(read(loop.time() + 1))
    await started.wait()
    queued = asyncio.create_task(read(loop.time() + 0.05))
    await asyncio.sleep(0)
    with pytest.raises(DirectReadFailure) as busy:
        await read(loop.time() + 1)
    assert busy.value.reason == "direct_query_busy"
    with pytest.raises(DirectReadFailure) as expired:
        await queued
    assert expired.value.reason == "direct_query_timeout"
    release.set()
    await first
    assert (await read(loop.time() + 1)).rows == ()

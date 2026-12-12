"""TLS-pinned privilege and schema attestation on a disposable PostgreSQL fixture."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from app.connectors.postgres import DirectReadFailure, PostgresConnector
from app.connectors.postgres_catalog import inspect_catalog
from app.connectors.postgres_network import PinnedDestination, PostgresNetwork
from app.connectors.postgres_sql import compile_query
from app.core.database_catalog_settings import DatabaseCatalogPolicy
from app.domain.direct_query import parse_query

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("DIRECT_POSTGRES_CATALOG_LIVE") != "1",
        reason="Requires a disposable local TLS PostgreSQL fixture.",
    ),
]

_SQL = """
CREATE ROLE catalog_reader LOGIN PASSWORD 'catalog_reader_fixture_only';
REVOKE TEMP ON DATABASE lumentest_catalog_source FROM PUBLIC;
CREATE SCHEMA verified;
CREATE TABLE verified.raw_sales (id bigint, tenant text, actor text, label text);
CREATE VIEW verified.sales WITH (security_barrier=true) AS
    SELECT id, tenant, actor, label FROM verified.raw_sales;
GRANT USAGE ON SCHEMA verified TO catalog_reader;
GRANT SELECT ON verified.sales TO catalog_reader;
"""


async def test_actual_tls_role_and_schema_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    from ipaddress import ip_address

    port = int(os.environ["DIRECT_POSTGRES_CATALOG_PORT"])
    ca = Path(os.environ["DIRECT_POSTGRES_CATALOG_CA"]).resolve(strict=True)
    cfg = DatabaseCatalogPolicy.model_validate(
        {
            "policy_alias": "warehouse",
            "label": "Fixture warehouse",
            "tenant_id": uuid4(),
            "generation": 1,
            "host": "warehouse.example.test",
            "port": port,
            "database": "lumentest_catalog_source",
            "role": "catalog_reader",
            "secret_ref": uuid4(),
            "ca_file": ca,
            "pinned_ip": "93.184.216.34",
            "allow_networks": ["93.184.216.0/24"],
            "deny_networks": ["10.0.0.0/8"],
            "source_principals": {uuid4(): "demo"},
            "views": [
                {
                    "alias": "sales",
                    "schema": "verified",
                    "relation": "sales",
                    "tenant_column": "tenant",
                    "principal_column": "actor",
                    "page_key": "id",
                    "columns": [{"alias": "label", "physical": "label", "kind": "text"}],
                }
            ],
        }
    )

    # Bypass resolution only for this exact synthetic loopback fixture.
    # The production connector still performs its real TLS upgrade.
    async def pin_fixture(self):
        assert self.port == port and self.hostname in {
            "warehouse.example.test",
            "incorrect.example.test",
        }
        return PinnedDestination(self.hostname, port, ip_address("127.0.0.1"))

    monkeypatch.setattr(PostgresNetwork, "pin", pin_fixture)
    admin = await asyncpg.connect(
        host="127.0.0.1",
        port=port,
        database="lumentest_catalog_source",
        user="fixture_admin",
        password="catalog_fixture_admin_only",
        ssl=False,
        timeout=2,
    )
    try:
        assert await admin.fetchval("SELECT current_database()") == cfg.database
        assert await admin.fetchval("SHOW ssl") == "on"
        await admin.execute(_SQL)
        credential = "catalog_reader_fixture_only"
        stamp = await inspect_catalog(cfg, credential)
        assert len(stamp) == 64
        await admin.execute(
            "INSERT INTO verified.raw_sales VALUES "
            "(1,$1,'demo','approved synthetic row'),(2,$1,'foreign','foreign synthetic row')",
            str(cfg.tenant_id),
        )
        selected = cfg.target(credential, fingerprint=stamp, source_id=uuid4(), revision=1)
        view = cfg.views[0].view()
        compiled = compile_query(
            parse_query("SELECT label FROM sales"),
            view,
            allowed_columns=frozenset({"label"}),
            parameters={},
            tenant_value=str(cfg.tenant_id),
            principal_value="demo",
            limit=2,
            offset=0,
        )
        connector = PostgresConnector("postgresql://app.invalid:5432/app")

        async def page():
            return await connector.rows(
                target=selected,
                view=view,
                query=compiled,
                deadline=asyncio.get_running_loop().time() + 4,
                execution_id=uuid4(),
            )

        result = await page()
        assert result.rows == (("approved synthetic row",),)
        with pytest.raises(DirectReadFailure) as invalid_cert:
            await inspect_catalog(
                cfg.model_copy(update={"host": "incorrect.example.test"}), credential
            )
        assert invalid_cert.value.reason == "database_catalog_unavailable"

        for become, restore in (
            ("ALTER ROLE catalog_reader BYPASSRLS", "ALTER ROLE catalog_reader NOBYPASSRLS"),
            ("ALTER ROLE catalog_reader SUPERUSER", "ALTER ROLE catalog_reader NOSUPERUSER"),
            (
                "GRANT UPDATE ON verified.raw_sales TO catalog_reader",
                "REVOKE UPDATE ON verified.raw_sales FROM catalog_reader",
            ),
            (
                "GRANT SELECT ON verified.raw_sales TO catalog_reader",
                "REVOKE SELECT ON verified.raw_sales FROM catalog_reader",
            ),
        ):
            await admin.execute(become)
            with pytest.raises(DirectReadFailure):
                await inspect_catalog(cfg, credential)
            await admin.execute(restore)

        await admin.execute(
            "CREATE OR REPLACE VIEW verified.sales WITH (security_barrier=true) AS "
            "SELECT id, tenant, actor, upper(label) AS label FROM verified.raw_sales"
        )
        assert await inspect_catalog(cfg, credential) != stamp
        with pytest.raises(DirectReadFailure) as drift:
            await page()
        assert drift.value.reason == "database_catalog_drifted"
        await admin.execute("ALTER VIEW verified.sales RESET (security_barrier)")
        with pytest.raises(DirectReadFailure):
            await inspect_catalog(cfg, credential)
        await admin.execute("DROP VIEW verified.sales")
        with pytest.raises(DirectReadFailure):
            await inspect_catalog(cfg, credential)
        async with asyncio.timeout(2):
            while await admin.fetchval(  # noqa: ASYNC110 — observe server session disappearance
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE application_name='lumen-catalog' OR application_name LIKE 'lumen-direct-%')"
            ):
                await asyncio.sleep(0.025)
    finally:
        await admin.execute(
            "DROP SCHEMA IF EXISTS verified CASCADE; DROP ROLE IF EXISTS catalog_reader"
        )
        await admin.close(timeout=2)

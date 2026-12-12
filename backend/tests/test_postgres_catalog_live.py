"""TLS-pinned privilege and schema attestation on a disposable PostgreSQL fixture."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from app.connectors.postgres import DirectReadFailure
from app.connectors.postgres_catalog import inspect_catalog
from app.connectors.postgres_network import PinnedDestination, PostgresNetwork
from app.core.database_catalog_settings import DatabaseCatalogPolicy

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
        await admin.execute("ALTER VIEW verified.sales RESET (security_barrier)")
        with pytest.raises(DirectReadFailure):
            await inspect_catalog(cfg, credential)
        await admin.execute("DROP VIEW verified.sales")
        with pytest.raises(DirectReadFailure):
            await inspect_catalog(cfg, credential)
        async with asyncio.timeout(2):
            while await admin.fetchval(  # noqa: ASYNC110 — observe server session disappearance
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE application_name='lumen-catalog')"
            ):
                await asyncio.sleep(0.025)
    finally:
        await admin.execute(
            "DROP SCHEMA IF EXISTS verified CASCADE; DROP ROLE IF EXISTS catalog_reader"
        )
        await admin.close(timeout=2)

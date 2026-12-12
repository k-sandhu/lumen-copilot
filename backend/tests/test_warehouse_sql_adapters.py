"""Unit, conformance, and negative security tests for BigQuery & Snowflake SQL adapters (#1065)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import text

from app.api.deps import get_settings_dep
from app.auth import hash_password, verify_access_token
from app.auth.principal import Principal
from app.connectors.bigquery_sql import (
    BIGQUERY_MANIFEST,
    BigQueryConnector,
    compile_bigquery_query,
)
from app.connectors.postgres import DirectReadFailure
from app.connectors.snowflake_sql import (
    SnowflakeConnector,
    build_snowflake_keypair_jwt,
    compile_snowflake_query,
)
from app.connectors.sql_protocol import (
    PreparedQuery,
    QueryConnector,
    QueryConnectorManifest,
    pinned_https_request,
    validate_readonly_sql,
    validate_warehouse_endpoint,
)
from app.connectors.sql_registry import (
    MalformedQueryManifestError,
    QueryConnectorRegistry,
    UnknownQueryDialectError,
    default_query_registry,
    get_query_connector,
    registered_query_dialects,
)
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.warehouse_settings import DirectWarehouseTarget
from app.db.repositories import AuditEventRepository, UserRepository
from app.domain.direct_query import ColumnType, QueryRejected, parse_query
from app.domain.entities import Role, SecretKind
from app.domain.warehouse_query import QueryCapability, QueryCostEstimate, SqlDialect
from app.services.audit import AuditSink
from app.services.secrets_service import build_secrets_service
from app.services.warehouse_query_service import WarehouseQueryService
from tests import test_saved_searches_api as fixture
from tests.test_saved_searches_api import _auth, _login

app = fixture.app
client = fixture.client
sessionmaker = fixture.sessionmaker

TENANT = UUID(int=101)
OTHER_TENANT = UUID(int=202)
READER = UUID(int=303)
VIEWER = UUID(int=404)
GROUP = UUID(int=505)
BASE = "/api/v1/database/"


def _ephemeral_rsa_pem() -> tuple[str, Any]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return pem, key.public_key()


def _views_payload() -> list[dict[str, Any]]:
    return [
        {
            "alias": "sales",
            "schema": "reporting",
            "relation": "governed_sales",
            "tenant_column": "tenant_key",
            "principal_column": "owner_key",
            "page_key": "row_id",
            "display_timezone": "UTC",
            "columns": [
                {
                    "alias": "id",
                    "physical": "row_id",
                    "kind": "integer",
                    "filterable": True,
                    "orderable": True,
                    "aggregatable": True,
                },
                {
                    "alias": "region",
                    "physical": "sales_region",
                    "kind": "text",
                    "filterable": True,
                    "orderable": True,
                },
                {
                    "alias": "amount",
                    "physical": "cost",
                    "kind": "decimal",
                    "filterable": True,
                    "orderable": True,
                    "aggregatable": True,
                    "unit": "USD",
                    "precision": 4,
                },
                {
                    "alias": "sale_date",
                    "physical": "day",
                    "kind": "date",
                    "filterable": True,
                    "orderable": True,
                },
                {
                    "alias": "recorded_at",
                    "physical": "created_ts",
                    "kind": "timestamp",
                    "filterable": True,
                    "orderable": True,
                },
                {
                    "alias": "active",
                    "physical": "is_active",
                    "kind": "boolean",
                    "filterable": True,
                },
                {
                    "alias": "secret_note",
                    "physical": "internal_note",
                    "kind": "text",
                    "filterable": True,
                },
            ],
            "grants": [
                {
                    "groups": [GROUP],
                    "columns": ["id", "region", "amount", "sale_date", "recorded_at", "active"],
                },
                {"users": [VIEWER], "columns": ["region"]},
            ],
        }
    ]


def _bq_target(**overrides: Any) -> DirectWarehouseTarget:
    payload: dict[str, Any] = {
        "alias": "bq_analytics",
        "dialect": "bigquery",
        "enabled": True,
        "generation": 1,
        "tenant_id": TENANT,
        "region": "us-central1",
        "auth_mode": "oauth_bearer",
        "credential": "bq-test-oauth-token",
        "project_id": "lumen-analytics-prod",
        "dataset_id": "reporting",
        "max_bytes_billed": 50_000_000,
        "source_principals": {READER: "bq-reader", VIEWER: "bq-viewer"},
        "views": _views_payload(),
    }
    payload.update(overrides)
    return DirectWarehouseTarget.model_validate(payload)


def _sf_target(**overrides: Any) -> DirectWarehouseTarget:
    payload: dict[str, Any] = {
        "alias": "sf_analytics",
        "dialect": "snowflake",
        "enabled": True,
        "generation": 1,
        "tenant_id": TENANT,
        "region": "us-east-1",
        "auth_mode": "pat",
        "credential": "sf-test-pat-token",
        "account": "acme_prod",
        "warehouse": "ANALYTICS_WH",
        "database": "ANALYTICS_DB",
        "schema": "REPORTING",
        "role": "LUMEN_READONLY_ROLE",
        "max_bytes_scanned": 50_000_000,
        "max_partitions_scanned": 50,
        "source_principals": {READER: "sf-reader", VIEWER: "sf-viewer"},
        "views": _views_payload(),
    }
    payload.update(overrides)
    return DirectWarehouseTarget.model_validate(payload)


@dataclass
class _AuditLedger:
    events: list[dict[str, Any]]

    async def emit(self, **event: Any) -> None:
        self.events.append(event)


# ---------------------------------------------------------------------------
# 1. QueryConnector registry & manifest conformance (ADR-0037)
# ---------------------------------------------------------------------------


def test_query_connector_registry_discovers_bigquery_and_snowflake() -> None:
    dialects = registered_query_dialects()
    assert {SqlDialect.BIGQUERY, SqlDialect.SNOWFLAKE} <= dialects
    for dialect in (SqlDialect.BIGQUERY, SqlDialect.SNOWFLAKE):
        manifest = default_query_registry().manifest(dialect)
        assert manifest.supports_sync is False
        assert QueryCapability.SCAN_COST_ESTIMATE in manifest.capabilities
        connector = get_query_connector(dialect, required_capability=QueryCapability.EXECUTE)
        assert isinstance(connector, QueryConnector)
        assert connector.dialect is dialect


def test_query_connector_registry_rejects_malformed_and_duplicate_manifests() -> None:
    with pytest.raises(MalformedQueryManifestError, match="duplicate"):
        QueryConnectorRegistry((BIGQUERY_MANIFEST, BIGQUERY_MANIFEST))

    with pytest.raises(MalformedQueryManifestError, match="sync capability"):
        QueryConnectorRegistry(
            (
                QueryConnectorManifest(
                    dialect=SqlDialect.BIGQUERY,
                    version="1.0",
                    capabilities=BIGQUERY_MANIFEST.capabilities,
                    factory=BigQueryConnector,
                    supports_sync=True,
                ),
            )
        )

    with pytest.raises(MalformedQueryManifestError, match="factory"):
        QueryConnectorRegistry(
            (
                QueryConnectorManifest(
                    dialect=SqlDialect.BIGQUERY,
                    version="1.0",
                    capabilities=BIGQUERY_MANIFEST.capabilities,
                    factory="not_callable",  # type: ignore[arg-type]
                ),
            )
        )

    with pytest.raises(MalformedQueryManifestError, match="unknown capabilities"):
        QueryConnectorRegistry(
            (
                QueryConnectorManifest(
                    dialect=SqlDialect.BIGQUERY,
                    version="1.0",
                    capabilities=frozenset({"write_table"}),  # type: ignore[arg-type]
                    factory=BigQueryConnector,
                ),
            )
        )

    with pytest.raises(UnknownQueryDialectError):
        default_query_registry().manifest("mysql")


# ---------------------------------------------------------------------------
# 2. Read-only SQL AST allowlist & dialect escape corpus (INV-8, AC-N)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dialect", "statement"),
    [
        # BigQuery-specific escapes & writes
        (SqlDialect.BIGQUERY, "SELECT * FROM EXTERNAL_QUERY('conn', 'SELECT 1')"),
        (
            SqlDialect.BIGQUERY,
            "EXPORT DATA OPTIONS(uri='gs://bucket/*') AS SELECT region FROM sales",
        ),
        (SqlDialect.BIGQUERY, "LOAD DATA INTO sales FROM FILES(uris=['gs://bucket/a.csv'])"),
        (SqlDialect.BIGQUERY, "CREATE TEMP TABLE t AS SELECT region FROM sales"),
        (SqlDialect.BIGQUERY, "EXECUTE IMMEDIATE 'DROP TABLE sales'"),
        (SqlDialect.BIGQUERY, "DECLARE x INT64; SELECT region FROM sales"),
        (SqlDialect.BIGQUERY, "SELECT region FROM ML.PREDICT(MODEL m, TABLE sales)"),
        # Snowflake-specific escapes & writes
        (SqlDialect.SNOWFLAKE, "COPY INTO @my_stage FROM sales"),
        (SqlDialect.SNOWFLAKE, "PUT file:///etc/passwd @my_stage"),
        (SqlDialect.SNOWFLAKE, "GET @my_stage file:///tmp/"),
        (SqlDialect.SNOWFLAKE, "EXECUTE IMMEDIATE $$ BEGIN DELETE FROM sales; END; $$"),
        (SqlDialect.SNOWFLAKE, "ALTER SESSION SET QUERY_TAG = 'pwn'"),
        (SqlDialect.SNOWFLAKE, "USE ROLE ACCOUNTADMIN"),
        (SqlDialect.SNOWFLAKE, "SELECT SYSTEM$CANCEL_ALL_QUERIES()"),
        (SqlDialect.SNOWFLAKE, "SELECT region FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))"),
        (SqlDialect.SNOWFLAKE, "SHOW TABLES"),
        # Shared DML/DDL/multi-statement/comment/injection attempts
        (SqlDialect.BIGQUERY, "INSERT INTO sales (region) VALUES (:r)"),
        (SqlDialect.BIGQUERY, "UPDATE sales SET region = :r"),
        (SqlDialect.BIGQUERY, "DELETE FROM sales WHERE region = :r"),
        (SqlDialect.BIGQUERY, "MERGE INTO sales USING other ON sales.id = other.id"),
        (SqlDialect.BIGQUERY, "DROP TABLE sales"),
        (SqlDialect.SNOWFLAKE, "TRUNCATE TABLE sales"),
        (SqlDialect.SNOWFLAKE, "GRANT SELECT ON sales TO PUBLIC"),
        (SqlDialect.BIGQUERY, "SELECT region FROM sales; SELECT secret_note FROM sales"),
        (SqlDialect.SNOWFLAKE, "SELECT region FROM sales; DROP TABLE sales"),
        (SqlDialect.BIGQUERY, "SELECT region FROM sales -- trailing comment"),
        (SqlDialect.SNOWFLAKE, "SELECT region /* block */ FROM sales"),
        (SqlDialect.BIGQUERY, "SELECT region FROM sales # hash comment"),
        (SqlDialect.BIGQUERY, "SELECT region FROM sales WHERE region = 'inline-literal'"),
        (SqlDialect.SNOWFLAKE, "WITH c AS (SELECT region FROM sales) SELECT region FROM c"),
        (SqlDialect.BIGQUERY, "SELECT region FROM sales UNION SELECT region FROM sales"),
        (SqlDialect.SNOWFLAKE, "SELECT * FROM sales"),
    ],
)
def test_readonly_sql_validator_rejects_dialect_escapes_and_dml(
    dialect: SqlDialect, statement: str
) -> None:
    with pytest.raises(QueryRejected):
        validate_readonly_sql(statement, dialect=dialect)


def test_compilers_emit_dialect_quoted_parameterized_sql_without_caller_text() -> None:
    bq = _bq_target()
    sf = _sf_target()
    view = bq.views[0].view()
    parsed = validate_readonly_sql(
        "SELECT region, SUM(amount) AS total FROM sales WHERE sale_date >= :start GROUP BY region",
        dialect=SqlDialect.BIGQUERY,
    )
    allowed = frozenset({"region", "amount", "sale_date"})

    bq_prepared = compile_bigquery_query(
        parsed,
        view,
        project_id=bq.project_id or "",
        allowed_columns=allowed,
        parameters={"start": "2026-01-01"},
        tenant_value=str(TENANT),
        principal_value="bq-reader",
        limit=11,
        offset=0,
        max_bytes_billed=bq.max_bytes_billed,
    )
    assert "`lumen-analytics-prod`.`reporting`.`governed_sales`" in bq_prepared.sql
    assert "`tenant_key` = @p_tenant" in bq_prepared.sql
    assert "`owner_key` = @p_principal" in bq_prepared.sql
    assert "LIMIT @p_limit OFFSET @p_offset" in bq_prepared.sql
    assert "2026-01-01" not in bq_prepared.sql

    sf_prepared = compile_snowflake_query(
        parsed,
        view,
        database=sf.database or "",
        allowed_columns=allowed,
        parameters={"start": "2026-01-01"},
        tenant_value=str(TENANT),
        principal_value="sf-reader",
        limit=11,
        offset=0,
        max_bytes_scanned=sf.max_bytes_scanned,
        max_partitions_scanned=sf.max_partitions_scanned,
    )
    assert '"ANALYTICS_DB"."reporting"."governed_sales"' in sf_prepared.sql
    assert '"tenant_key" = ?' in sf_prepared.sql
    assert '"owner_key" = ?' in sf_prepared.sql
    assert "LIMIT ? OFFSET ?" in sf_prepared.sql
    assert "2026-01-01" not in sf_prepared.sql


# ---------------------------------------------------------------------------
# 3. BigQuery read-only adapter: dry-run budget, execution, fidelity, cancel
# ---------------------------------------------------------------------------


async def test_bigquery_dry_run_exceeding_max_bytes_billed_refuses_before_execution() -> None:
    requests_seen: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        requests_seen.append((request.method, str(request.url), body))
        # Dry run reports 90 MB > 50 MB max_bytes_billed
        return httpx.Response(
            200,
            json={"statistics": {"totalBytesProcessed": "90000000"}},
        )

    connector = BigQueryConnector(transport=httpx.MockTransport(handler))
    target = _bq_target(max_bytes_billed=50_000_000)
    view = target.views[0].view()
    query = parse_query("SELECT region, amount FROM sales")
    deadline = asyncio.get_running_loop().time() + 10.0

    with pytest.raises(DirectReadFailure) as exc:
        await connector.prepare(
            target=target,
            view=view,
            query=query,
            allowed_columns=frozenset({"region", "amount"}),
            parameters={},
            tenant_value=str(TENANT),
            principal_value="bq-reader",
            limit=11,
            offset=0,
            deadline=deadline,
        )
    assert exc.value.reason == "warehouse_scan_budget_exceeded"
    # Only the dryRun request was issued; zero billable execution jobs submitted!
    assert len(requests_seen) == 1
    assert requests_seen[0][2]["configuration"]["dryRun"] is True
    assert requests_seen[0][2]["configuration"]["query"]["maximumBytesBilled"] == "50000000"


async def test_bigquery_execute_preserves_exact_types_and_enforces_ceilings() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, str(request.url), body))
        if request.method == "POST" and "/jobs" in str(request.url):
            assert body is not None
            cfg = body["configuration"]
            if cfg["dryRun"] is True:
                return httpx.Response(200, json={"statistics": {"totalBytesProcessed": "1048576"}})
            assert cfg["query"]["createDisposition"] == "CREATE_NEVER"
            assert cfg["query"]["writeDisposition"] == "WRITE_EMPTY"
            assert cfg["query"]["useLegacySql"] is False
            assert cfg["query"]["maximumBytesBilled"] == "50000000"
            return httpx.Response(200, json={"jobReference": {"jobId": "bq-job-42"}})
        if request.method == "GET" and "/queries/bq-job-42" in str(request.url):
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(200, json={"jobComplete": False})
            return httpx.Response(
                200,
                json={
                    "jobComplete": True,
                    "totalBytesProcessed": "1048576",
                    "schema": {
                        "fields": [
                            {"name": "id", "type": "INT64"},
                            {"name": "region", "type": "STRING"},
                            {"name": "amount", "type": "NUMERIC"},
                            {"name": "sale_date", "type": "DATE"},
                            {"name": "recorded_at", "type": "TIMESTAMP"},
                            {"name": "active", "type": "BOOL"},
                            {"name": "_direct_wide", "type": "BOOL"},
                        ]
                    },
                    "rows": [
                        {
                            "f": [
                                {"v": "9007199254740993"},
                                {"v": "north"},
                                {"v": "12345678901234567890.1234"},
                                {"v": "2026-06-15"},
                                {"v": "1781524800.123456"},
                                {"v": "true"},
                                {"v": "false"},
                            ]
                        },
                        {
                            "f": [
                                {"v": "9007199254740994"},
                                {"v": None},
                                {"v": None},
                                {"v": None},
                                {"v": "2026-06-15T12:00:00Z"},
                                {"v": "false"},
                                {"v": "false"},
                            ]
                        },
                    ],
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    connector = BigQueryConnector(
        transport=httpx.MockTransport(handler),
        allowed_regions={"bigquery": ("us-central1",)},
    )
    target = _bq_target(region="us-central1")
    view = target.views[0].view()
    query = parse_query("SELECT id, region, amount, sale_date, recorded_at, active FROM sales")
    deadline = asyncio.get_running_loop().time() + 10.0

    prepared = await connector.prepare(
        target=target,
        view=view,
        query=query,
        allowed_columns=frozenset({"id", "region", "amount", "sale_date", "recorded_at", "active"}),
        parameters={},
        tenant_value=str(TENANT),
        principal_value="bq-reader",
        limit=11,
        offset=0,
        deadline=deadline,
    )
    assert prepared.cost_estimate.enforced is True
    assert prepared.cost_estimate.estimated_bytes == 1048576

    page = await connector.execute(
        target=target,
        view=view,
        prepared=prepared,
        deadline=deadline,
        execution_id=uuid4(),
    )
    assert page.has_more is False
    assert page.truncated is False
    assert page.receipt.job_id == "bq-job-42"
    assert page.receipt.bytes_processed == 1048576
    assert "us-central1-bigquery.googleapis.com" in calls[0][1]

    row0, row1 = page.rows
    assert row0[0] == 9007199254740993  # exact 64-bit integer beyond IEEE-754 double precision
    assert row0[1] == "north"
    assert row0[2] == "12345678901234567890.1234"  # exact Decimal string
    assert row0[3] == "2026-06-15"
    assert row0[4] == datetime(2026, 6, 15, 12, 0, 0, 123456, tzinfo=UTC).isoformat()
    assert row0[5] is True
    assert row1[1] is None and row1[2] is None and row1[3] is None
    assert row1[4] == "2026-06-15T12:00:00+00:00"
    assert row1[5] is False


async def test_bigquery_midflight_cancellation_calls_server_cancel() -> None:
    cancelled_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/cancel"):
            cancelled_urls.append(str(request.url))
            return httpx.Response(200, json={"kind": "bigquery#jobCancelResponse"})
        if request.method == "POST" and request.url.path.endswith("/jobs"):
            body = json.loads(request.content.decode())
            if body["configuration"]["dryRun"]:
                return httpx.Response(200, json={"statistics": {"totalBytesProcessed": "512"}})
            return httpx.Response(200, json={"jobReference": {"jobId": "bq-cancel-me"}})
        if request.method == "GET":
            return httpx.Response(200, json={"jobComplete": False})
        raise AssertionError(f"Unexpected {request}")

    connector = BigQueryConnector(transport=httpx.MockTransport(handler))
    target = _bq_target()
    view = target.views[0].view()
    deadline = asyncio.get_running_loop().time() + 10.0
    prepared = await connector.prepare(
        target=target,
        view=view,
        query=parse_query("SELECT region FROM sales"),
        allowed_columns=frozenset({"region"}),
        parameters={},
        tenant_value=str(TENANT),
        principal_value="bq-reader",
        limit=5,
        offset=0,
        deadline=deadline,
    )

    async def stop_now() -> None:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await connector.execute(
            target=target,
            view=view,
            prepared=prepared,
            deadline=deadline,
            check_running=stop_now,
        )
    assert any("jobs/bq-cancel-me/cancel" in u for u in cancelled_urls)


async def test_bigquery_describe_health_and_service_account_jwt() -> None:
    pem, pub = _ephemeral_rsa_pem()
    seen_token_grant: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            form = request.content.decode()
            seen_token_grant.append(form)
            assertion = form.split("assertion=")[1]
            decoded = jwt.decode(
                assertion,
                pub,
                algorithms=["RS256"],
                audience="https://oauth2.googleapis.com/token",
            )
            assert decoded["scope"] == "https://www.googleapis.com/auth/bigquery.readonly"
            return httpx.Response(200, json={"access_token": "short-lived-ro-token"})
        assert request.headers["authorization"] == "Bearer short-lived-ro-token"
        if request.url.path.endswith("/queries"):
            body = json.loads(request.content.decode())
            assert "INFORMATION_SCHEMA" in body["query"]
            return httpx.Response(
                200,
                json={
                    "rows": [
                        {"f": [{"v": "sales_region"}, {"v": "STRING"}, {"v": "NO"}]},
                        {"f": [{"v": "cost"}, {"v": "NUMERIC"}, {"v": "YES"}]},
                        {"f": [{"v": "row_id"}, {"v": "INT64"}, {"v": "NO"}]},
                    ]
                },
            )
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json={"statistics": {"totalBytesProcessed": "0"}})
        raise AssertionError(f"Unexpected {request.url}")

    sa_json = json.dumps(
        {
            "client_email": "lumen-ro@lumen-analytics-prod.iam.gserviceaccount.com",
            "private_key": pem,
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )
    target = _bq_target(auth_mode="service_account_json", credential=sa_json)
    connector = BigQueryConnector(transport=httpx.MockTransport(handler))
    deadline = asyncio.get_running_loop().time() + 10.0

    schema = await connector.describe(target=target, view=target.views[0].view(), deadline=deadline)
    assert schema.catalog == "lumen-analytics-prod"
    assert schema.name == "governed_sales"
    assert [(c.name, c.logical_kind, c.nullable) for c in schema.columns] == [
        ("sales_region", ColumnType.TEXT, False),
        ("cost", ColumnType.DECIMAL, True),
        ("row_id", ColumnType.INTEGER, False),
    ]

    health = await connector.health(target=target, deadline=deadline)
    assert health.healthy is True
    assert health.dialect is SqlDialect.BIGQUERY
    assert len(seen_token_grant) == 2


async def test_bigquery_region_residency_policy_denies_unlisted_region() -> None:
    connector = BigQueryConnector(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
        allowed_regions={"bigquery": ("europe-west1",)},
    )
    target = _bq_target(region="us-central1")
    deadline = asyncio.get_running_loop().time() + 10.0
    with pytest.raises(DirectReadFailure) as exc:
        await connector.prepare(
            target=target,
            view=target.views[0].view(),
            query=parse_query("SELECT region FROM sales"),
            allowed_columns=frozenset({"region"}),
            parameters={},
            tenant_value=str(TENANT),
            principal_value="bq-reader",
            limit=5,
            offset=0,
            deadline=deadline,
        )
    assert exc.value.reason == "warehouse_region_denied"


# ---------------------------------------------------------------------------
# 4. Snowflake read-only adapter: EXPLAIN cap, timeout, key-pair JWT, cancel
# ---------------------------------------------------------------------------


def test_snowflake_rejects_privileged_roles_and_global_region() -> None:
    for role in ("ACCOUNTADMIN", "SYSADMIN", "SECURITYADMIN", "ORGADMIN", "USERADMIN"):
        with pytest.raises(ValueError, match="Privileged Snowflake"):
            _sf_target(role=role)
    with pytest.raises(ValueError, match="global"):
        _sf_target(region="global")


async def test_snowflake_explain_scan_budget_refuses_before_execution() -> None:
    requests_seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        requests_seen.append(body)
        plan = {
            "GlobalStats": {"partitionsAssigned": 120, "bytesAssigned": 100_000_000},
            "Operations": [[{"id": 0, "operation": "Result"}]],
        }
        return httpx.Response(
            200, json={"statementHandle": "sf-exp-1", "data": [[json.dumps(plan)]]}
        )

    connector = SnowflakeConnector(transport=httpx.MockTransport(handler))
    target = _sf_target(max_bytes_scanned=50_000_000, max_partitions_scanned=50)
    deadline = asyncio.get_running_loop().time() + 10.0

    with pytest.raises(DirectReadFailure) as exc:
        await connector.prepare(
            target=target,
            view=target.views[0].view(),
            query=parse_query("SELECT region FROM sales"),
            allowed_columns=frozenset({"region"}),
            parameters={},
            tenant_value=str(TENANT),
            principal_value="sf-reader",
            limit=11,
            offset=0,
            deadline=deadline,
        )
    assert exc.value.reason == "warehouse_scan_budget_exceeded"
    assert len(requests_seen) == 1
    assert requests_seen[0]["statement"].startswith("EXPLAIN USING JSON SELECT ")
    assert requests_seen[0]["parameters"]["MULTI_STATEMENT_COUNT"] == "1"


async def test_snowflake_explain_rejects_write_operator() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        plan = {
            "GlobalStats": {"partitionsAssigned": 1, "bytesAssigned": 1024},
            "Operations": [[{"id": 0, "operation": "CopyIntoLocation"}]],
        }
        return httpx.Response(
            200, json={"statementHandle": "sf-exp-2", "data": [[json.dumps(plan)]]}
        )

    connector = SnowflakeConnector(transport=httpx.MockTransport(handler))
    target = _sf_target()
    deadline = asyncio.get_running_loop().time() + 10.0
    with pytest.raises(DirectReadFailure) as exc:
        await connector.prepare(
            target=target,
            view=target.views[0].view(),
            query=parse_query("SELECT region FROM sales"),
            allowed_columns=frozenset({"region"}),
            parameters={},
            tenant_value=str(TENANT),
            principal_value="sf-reader",
            limit=5,
            offset=0,
            deadline=deadline,
        )
    assert exc.value.reason == "direct_query_role_denied"


async def test_snowflake_execute_async_polling_types_and_keypair_jwt() -> None:
    pem, pub = _ephemeral_rsa_pem()
    poll_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        assert request.headers["x-snowflake-authorization-token-type"] == "KEYPAIR_JWT"
        token = request.headers["authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, pub, algorithms=["RS256"])
        assert claims["sub"] == "ACME_PROD.LUMEN_SVC"
        assert claims["iss"].startswith("ACME_PROD.LUMEN_SVC.SHA256:")

        if request.method == "POST" and request.url.path == "/api/v2/statements":
            body = json.loads(request.content.decode())
            assert body["parameters"]["MULTI_STATEMENT_COUNT"] == "1"
            assert int(body["parameters"]["STATEMENT_TIMEOUT_IN_SECONDS"]) >= 1
            if body["statement"].startswith("EXPLAIN USING JSON "):
                plan = {
                    "GlobalStats": {"partitionsAssigned": 2, "bytesAssigned": 2048},
                    "Operations": [[{"id": 0, "operation": "TableScan"}]],
                }
                return httpx.Response(
                    200, json={"statementHandle": "sf-exp-ok", "data": [[json.dumps(plan)]]}
                )
            assert body["role"] == "LUMEN_READONLY_ROLE"
            assert body["warehouse"] == "ANALYTICS_WH"
            return httpx.Response(202, json={"statementHandle": "sf-run-99"})

        if request.method == "GET" and request.url.path == "/api/v2/statements/sf-run-99":
            poll_calls += 1
            if poll_calls == 1:
                return httpx.Response(202, json={"statementHandle": "sf-run-99"})
            return httpx.Response(
                200,
                json={
                    "statementHandle": "sf-run-99",
                    "resultSetMetaData": {
                        "rowType": [
                            {"name": "id", "type": "fixed"},
                            {"name": "region", "type": "text"},
                            {"name": "amount", "type": "fixed"},
                            {"name": "sale_date", "type": "date"},
                            {"name": "recorded_at", "type": "timestamp_tz"},
                            {"name": "active", "type": "boolean"},
                            {"name": "_direct_wide", "type": "boolean"},
                        ]
                    },
                    "data": [
                        [
                            "9007199254740993",
                            "west",
                            "98765432109876543210.5678",
                            "20619",  # 2026-06-15 epoch days from 1970-01-01
                            "1781524800.654321 1440",
                            "true",
                            "false",
                        ],
                        [
                            "9007199254740994",
                            None,
                            None,
                            "2026-06-16",
                            "2026-06-16T08:30:00+00:00",
                            "false",
                            "false",
                        ],
                    ],
                },
            )
        raise AssertionError(f"Unexpected {request.method} {request.url}")

    target = _sf_target(
        auth_mode="key_pair_jwt",
        username="LUMEN_SVC",
        credential=pem,
    )
    connector = SnowflakeConnector(
        transport=httpx.MockTransport(handler),
        allowed_regions={"snowflake": ("us-east-1",)},
    )
    view = target.views[0].view()
    deadline = asyncio.get_running_loop().time() + 10.0

    prepared = await connector.prepare(
        target=target,
        view=view,
        query=parse_query("SELECT id, region, amount, sale_date, recorded_at, active FROM sales"),
        allowed_columns=frozenset({"id", "region", "amount", "sale_date", "recorded_at", "active"}),
        parameters={},
        tenant_value=str(TENANT),
        principal_value="sf-reader",
        limit=11,
        offset=0,
        deadline=deadline,
    )
    assert prepared.cost_estimate.estimated_bytes == 2048
    assert prepared.cost_estimate.estimated_partitions == 2

    page = await connector.execute(
        target=target,
        view=view,
        prepared=prepared,
        deadline=deadline,
        execution_id=uuid4(),
    )
    assert page.receipt.job_id == "sf-run-99"
    assert page.receipt.partitions_scanned == 2
    row0, row1 = page.rows
    assert row0[0] == 9007199254740993
    assert row0[1] == "west"
    assert row0[2] == "98765432109876543210.5678"
    assert row0[3] == "2026-06-15"
    assert row0[4] == datetime(2026, 6, 15, 12, 0, 0, 654321, tzinfo=UTC).isoformat()
    assert row0[5] is True
    assert row1[1] is None and row1[2] is None
    assert row1[3] == "2026-06-16"
    assert row1[4] == "2026-06-16T08:30:00+00:00"
    assert row1[5] is False


async def test_snowflake_midflight_stop_calls_server_cancel_and_describe_health() -> None:
    cancelled: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/statements/sf-slow-1/cancel":
            cancelled.append(request.url.path)
            return httpx.Response(200, json={"code": "090001"})
        if request.method == "POST" and request.url.path == "/api/v2/statements":
            body = json.loads(request.content.decode())
            stmt = body["statement"]
            if stmt == "SELECT 1":
                return httpx.Response(200, json={"statementHandle": "h1", "data": [["1"]]})
            if "INFORMATION_SCHEMA" in stmt:
                return httpx.Response(
                    200,
                    json={
                        "statementHandle": "d1",
                        "data": [
                            ["SALES_REGION", "VARCHAR", "NO", None],
                            ["ROW_ID", "NUMBER", "NO", "0"],
                            ["COST", "NUMBER", "YES", "4"],
                        ],
                    },
                )
            if stmt.startswith("EXPLAIN USING JSON "):
                plan = {
                    "GlobalStats": {"partitionsAssigned": 1, "bytesAssigned": 512},
                    "Operations": [[{"id": 0, "operation": "TableScan"}]],
                }
                return httpx.Response(
                    200, json={"statementHandle": "e1", "data": [[json.dumps(plan)]]}
                )
            return httpx.Response(202, json={"statementHandle": "sf-slow-1"})
        if request.method == "GET":
            return httpx.Response(202, json={"statementHandle": "sf-slow-1"})
        raise AssertionError(f"Unexpected {request}")

    target = _sf_target(auth_mode="oauth_bearer")
    connector = SnowflakeConnector(transport=httpx.MockTransport(handler))
    deadline = asyncio.get_running_loop().time() + 10.0

    schema = await connector.describe(target=target, view=target.views[0].view(), deadline=deadline)
    assert [(c.name, c.logical_kind) for c in schema.columns] == [
        ("SALES_REGION", ColumnType.TEXT),
        ("ROW_ID", ColumnType.INTEGER),
        ("COST", ColumnType.DECIMAL),
    ]
    health = await connector.health(target=target, deadline=deadline)
    assert health.healthy is True

    prepared = await connector.prepare(
        target=target,
        view=target.views[0].view(),
        query=parse_query("SELECT region FROM sales"),
        allowed_columns=frozenset({"region"}),
        parameters={},
        tenant_value=str(TENANT),
        principal_value="sf-reader",
        limit=5,
        offset=0,
        deadline=deadline,
    )

    async def stop_check() -> None:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await connector.execute(
            target=target,
            view=target.views[0].view(),
            prepared=prepared,
            deadline=deadline,
            check_running=stop_check,
        )
    assert cancelled == ["/api/v2/statements/sf-slow-1/cancel"]


def test_snowflake_keypair_jwt_rejects_corrupt_pem() -> None:
    with pytest.raises(DirectReadFailure) as exc:
        build_snowflake_keypair_jwt(
            account="acme_prod", username="svc", credential_raw="not-a-valid-pem"
        )
    assert exc.value.reason == "direct_query_target_unavailable"


# ---------------------------------------------------------------------------
# 5. SSRF & endpoint validation negative tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dialect", "url", "account"),
    [
        (SqlDialect.BIGQUERY, "http://bigquery.googleapis.com/bigquery/v2", None),
        (SqlDialect.BIGQUERY, "file:///etc/passwd", None),
        (SqlDialect.BIGQUERY, "https://user:pass@bigquery.googleapis.com/bigquery/v2", None),
        (SqlDialect.BIGQUERY, "https://169.254.169.254/latest/meta-data/", None),
        (SqlDialect.BIGQUERY, "https://127.0.0.1/bigquery/v2", None),
        (SqlDialect.BIGQUERY, "https://evil.example.com/bigquery/v2", None),
        (SqlDialect.BIGQUERY, "https://metadata.google.internal/computeMetadata/v1", None),
        (
            SqlDialect.SNOWFLAKE,
            "http://acme_prod.snowflakecomputing.com/api/v2/statements",
            "acme_prod",
        ),
        (
            SqlDialect.SNOWFLAKE,
            "https://other_acct.snowflakecomputing.com/api/v2/statements",
            "acme_prod",
        ),
        (SqlDialect.SNOWFLAKE, "https://10.0.0.5/api/v2/statements", "acme_prod"),
    ],
)
def test_ssrf_endpoint_validation_rejects_unsafe_urls(
    dialect: SqlDialect, url: str, account: str | None
) -> None:
    with pytest.raises(DirectReadFailure) as exc:
        validate_warehouse_endpoint(
            url,
            dialect=dialect,
            expected_account=account,
            blocked_hosts=frozenset({"postgres.internal", "redis.internal"}),
        )
    assert exc.value.reason == "warehouse_egress_denied"


@pytest.mark.parametrize(
    "resolved_ip",
    [
        "127.0.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "10.0.0.1",
        "192.168.1.50",
        "100.64.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "fd00:ec2::254",
    ],
)
async def test_ssrf_dns_resolution_rejects_blocked_and_metadata_ips(resolved_ip: str) -> None:
    async def fake_resolver(_host: str) -> str:
        return resolved_ip

    deadline = asyncio.get_running_loop().time() + 5.0
    with pytest.raises(DirectReadFailure) as exc:
        await pinned_https_request(
            "GET",
            "https://bigquery.googleapis.com/bigquery/v2/projects/test/jobs",
            dialect=SqlDialect.BIGQUERY,
            headers={},
            deadline=deadline,
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
            resolver=fake_resolver,
        )
    assert exc.value.reason == "warehouse_egress_denied"


async def test_ssrf_redirects_are_refused_fail_closed() -> None:
    deadline = asyncio.get_running_loop().time() + 5.0
    with pytest.raises(DirectReadFailure) as exc:
        await pinned_https_request(
            "POST",
            "https://bigquery.googleapis.com/bigquery/v2/projects/test/jobs",
            dialect=SqlDialect.BIGQUERY,
            headers={},
            deadline=deadline,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
            ),
        )
    assert exc.value.reason == "warehouse_egress_denied"


async def test_bigquery_execute_rejects_unprepared_query_fail_closed() -> None:
    connector = BigQueryConnector(
        transport=httpx.MockTransport(lambda _r: pytest.fail("must not hit network"))
    )
    target = _bq_target()
    unprepared = PreparedQuery(
        dialect=SqlDialect.BIGQUERY,
        sql="SELECT 1",
        parameters=(),
        columns=(),
        row_limit=10,
        offset=0,
        cost_estimate=QueryCostEstimate(
            estimated_bytes=None, max_bytes_allowed=50_000_000, enforced=False
        ),
    )
    with pytest.raises(DirectReadFailure) as exc:
        await connector.execute(
            target=target,
            view=target.views[0].view(),
            prepared=unprepared,
            deadline=asyncio.get_running_loop().time() + 5.0,
        )
    assert exc.value.reason == "warehouse_scan_budget_exceeded"


# ---------------------------------------------------------------------------
# 6. Service governance & FastAPI end-to-end tests (INV-1, INV-2, INV-5, INV-6)
# ---------------------------------------------------------------------------


async def test_service_cross_tenant_unauthorized_column_and_audit_emission() -> None:
    ledger = _AuditLedger([])
    http_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json={})

    approved = _bq_target()
    connector = BigQueryConnector(transport=httpx.MockTransport(handler))
    service = WarehouseQueryService(
        target_lookup=lambda alias: approved if alias == approved.alias else None,
        connector_factory=lambda _t: connector,
        groups_for_user=lambda _p: asyncio.sleep(0, result=frozenset()),
        audit=ledger,  # type: ignore[arg-type]
        cursor_key="test-cursor-secret",
        request_id="req-inv-check",
        source_ip="127.0.0.1",
    )

    # INV-1: cross-tenant lookup returns opaque 404 with zero outbound requests
    with pytest.raises(AppError) as err_tenant:
        await service.query(
            principal=Principal(READER, OTHER_TENANT, (Role.MEMBER,)),
            connection="bq_analytics",
            statement="SELECT region FROM sales",
            parameters={},
        )
    assert err_tenant.value.status == 404
    assert http_calls == 0

    # INV-2: viewer cannot query ungranted column (amount) -> 422, zero outbound calls
    with pytest.raises(AppError) as err_col:
        await service.query(
            principal=Principal(VIEWER, TENANT, (Role.MEMBER,)),
            connection="bq_analytics",
            statement="SELECT amount FROM sales",
            parameters={},
        )
    assert err_col.value.status == 422
    assert err_col.value.code == "direct_query_column_denied"
    assert http_calls == 0

    # INV-6: both denials emitted durable audit records
    assert len(ledger.events) == 2
    assert all(ev["outcome"].value == "denied" for ev in ledger.events)


async def test_workspace_e2e_bigquery_and_snowflake_with_vault_secret_and_controls(
    app: Any, client: Any, sessionmaker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    alice_token = await _login(client, "alice@acme.test")
    alice = verify_access_token(alice_token, settings)
    alice_headers = _auth(alice_token)

    # Create a real vault secret (SecretKind.OTHER) for Snowflake credential
    async with sessionmaker.begin() as db:
        vault = build_secrets_service(
            db,
            settings=settings,
            tenant_id=alice.tenant_id,
            owner_id=alice.user_id,
            roles=(Role.ADMIN,),
            audit=AuditSink(AuditEventRepository(db, alice.tenant_id)),
            request_id="seed-warehouse-secret",
            source_ip="127.0.0.1",
        )
        sf_secret = await vault.store_secret(
            name="snowflake-readonly-pat",
            kind=SecretKind.OTHER,
            plaintext="super-secret-snowflake-pat-999",
        )
        await UserRepository(db, alice.tenant_id).create(
            email="wh-admin@acme.test",
            password_hash=hash_password("devpassword"),
            roles=[Role.ADMIN],
        )

    admin_headers = _auth(await _login(client, "wh-admin@acme.test"))

    # Build views granting Alice access to region & amount
    views = _views_payload()
    views[0]["grants"] = [{"users": [alice.user_id], "columns": ["region", "amount"]}]

    bq_target = _bq_target(
        tenant_id=alice.tenant_id,
        source_principals={alice.user_id: "alice-bq"},
        views=views,
        max_bytes_billed=20_000_000,
    )
    sf_target = _sf_target(
        tenant_id=alice.tenant_id,
        source_principals={alice.user_id: "alice-sf"},
        views=views,
        credential=None,
        secret_ref=sf_secret.id,
    )

    app.dependency_overrides[get_settings_dep] = lambda: settings.model_copy(
        update={
            "direct_warehouse_targets": (bq_target, sf_target),
            "warehouse_allowed_regions": {
                "bigquery": ("us-central1",),
                "snowflake": ("us-east-1",),
            },
        }
    )

    bq_dry_run_bytes = {"bytes": "1048576"}
    seen_sf_auth: list[str] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        if "bigquery.googleapis.com" in str(request.url):
            if request.method == "POST" and request.url.path.endswith("/jobs"):
                body = json.loads(request.content.decode())
                if body["configuration"]["dryRun"]:
                    return httpx.Response(
                        200,
                        json={"statistics": {"totalBytesProcessed": bq_dry_run_bytes["bytes"]}},
                    )
                return httpx.Response(200, json={"jobReference": {"jobId": "bq-e2e-1"}})
            return httpx.Response(
                200,
                json={
                    "jobComplete": True,
                    "totalBytesProcessed": "1048576",
                    "schema": {
                        "fields": [
                            {"name": "region", "type": "STRING"},
                            {"name": "amount", "type": "NUMERIC"},
                            {"name": "_direct_wide", "type": "BOOL"},
                        ]
                    },
                    "rows": [
                        {"f": [{"v": "emea-private-row"}, {"v": "42.5000"}, {"v": "false"}]},
                    ],
                },
            )
        if "snowflakecomputing.com" in str(request.url):
            seen_sf_auth.append(request.headers["authorization"])
            body = json.loads(request.content.decode())
            if body["statement"].startswith("EXPLAIN USING JSON "):
                plan = {
                    "GlobalStats": {"partitionsAssigned": 1, "bytesAssigned": 4096},
                    "Operations": [[{"id": 0, "operation": "TableScan"}]],
                }
                return httpx.Response(
                    200, json={"statementHandle": "sf-e2e-exp", "data": [[json.dumps(plan)]]}
                )
            return httpx.Response(
                200,
                json={
                    "statementHandle": "sf-e2e-1",
                    "resultSetMetaData": {
                        "rowType": [
                            {"name": "region", "type": "text"},
                            {"name": "amount", "type": "fixed"},
                            {"name": "_direct_wide", "type": "boolean"},
                        ]
                    },
                    "data": [["apac-private-row", "99.9500", "false"]],
                },
            )
        raise AssertionError(f"Unexpected URL {request.url}")

    # Inject mock HTTP transport into the warehouse service builder
    from app.services import warehouse_query_service as wh_mod

    original_builder = wh_mod.build_warehouse_query_service
    mock_transport = httpx.MockTransport(mock_handler)

    def _patched_builder(**kwargs: Any) -> WarehouseQueryService:
        kwargs["transport"] = mock_transport
        return original_builder(**kwargs)

    monkeypatch.setattr(
        "app.services.database_workspace.build_warehouse_query_service", _patched_builder
    )

    # 1. Catalog exposes both warehouses to Alice and leaks zero secrets/endpoints
    cat = await client.get(BASE + "catalog", headers=alice_headers)
    assert cat.status_code == 200
    aliases = {s["connection"] for s in cat.json()["sources"]}
    assert aliases == {"bq_analytics", "sf_analytics"}
    for secret_str in ("super-secret-snowflake-pat-999", "bq-test-oauth-token", "acme_prod"):
        assert secret_str not in cat.text

    # 2. INV-1: Cross-tenant user (carol@globex.test) gets empty catalog & opaque 404 on query
    carol_headers = _auth(await _login(client, "carol@globex.test"))
    assert (await client.get(BASE + "catalog", headers=carol_headers)).json() == {"sources": []}
    cross_res = await client.post(
        BASE + "query",
        headers=carol_headers,
        json={
            "connection": "bq_analytics",
            "view": "sales",
            "statement": "SELECT region FROM sales",
            "parameters": {},
        },
    )
    assert cross_res.status_code == 404

    # 3. Execute BigQuery query end-to-end
    bq_res = await client.post(
        BASE + "query",
        headers=alice_headers,
        json={
            "connection": "bq_analytics",
            "view": "sales",
            "statement": "SELECT region, amount FROM sales",
            "parameters": {},
        },
    )
    assert bq_res.status_code == 200, bq_res.text
    assert bq_res.json()["rows"] == [["emea-private-row", "42.5000"]]

    # Chat uses the same cost-gated connectors and preserves exact decimal evidence.
    for connection, value in (("bq_analytics", "42.5000"), ("sf_analytics", "99.9500")):
        draft = await client.post(
            BASE + "chat/plan",
            headers=alice_headers,
            json={"connection": connection, "view": "sales", "question": "show region and amount"},
        )
        assert draft.status_code == 200, draft.text
        chat = await client.post(
            BASE + "chat/run",
            headers=alice_headers,
            json={**draft.json(), "operation_id": str(uuid4())},
        )
        assert chat.status_code == 200, chat.text
        data = chat.json()
        locator = {"citation": data["citations"][1], "snapshot": data["snapshot"]}
        cell = await client.post(BASE + "chat/cell", headers=alice_headers, json=locator)
        assert cell.status_code == 200 and cell.json()["value"] == value

    # 4. BigQuery scan budget exceeded -> blocked before execution (503)
    bq_dry_run_bytes["bytes"] = "999999999"
    over_res = await client.post(
        BASE + "query",
        headers=alice_headers,
        json={
            "connection": "bq_analytics",
            "view": "sales",
            "statement": "SELECT region FROM sales",
            "parameters": {},
        },
    )
    assert over_res.status_code == 503
    assert over_res.json()["code"] == "warehouse_scan_budget_exceeded"

    # 5. Execute Snowflake query end-to-end with vault-resolved PAT secret
    sf_res = await client.post(
        BASE + "query",
        headers=alice_headers,
        json={
            "connection": "sf_analytics",
            "view": "sales",
            "statement": "SELECT region, amount FROM sales",
            "parameters": {},
        },
    )
    assert sf_res.status_code == 200, sf_res.text
    assert sf_res.json()["rows"] == [["apac-private-row", "99.9500"]]
    assert seen_sf_auth and all(h == "Bearer super-secret-snowflake-pat-999" for h in seen_sf_auth)

    # 6. INV-8: DML/escape attempt rejected with 422
    bad_sql = await client.post(
        BASE + "query",
        headers=alice_headers,
        json={
            "connection": "sf_analytics",
            "view": "sales",
            "statement": "COPY INTO @evil FROM sales",
            "parameters": {},
        },
    )
    assert bad_sql.status_code == 422

    # 7. INV-5: Non-admin forbidden from /controls; admin can pause sf_analytics
    assert (await client.get(BASE + "controls", headers=alice_headers)).status_code == 403
    ctrl = await client.get(BASE + "controls", headers=admin_headers)
    assert ctrl.status_code == 200
    assert {s["connection"] for s in ctrl.json()["sources"]} >= {"bq_analytics", "sf_analytics"}
    pause = await client.patch(
        BASE + "controls",
        headers=admin_headers,
        json={"connection": "sf_analytics", "paused": True, "revision": 0},
    )
    assert pause.status_code == 200 and pause.json()["paused"] is True
    paused_query = await client.post(
        BASE + "query",
        headers=alice_headers,
        json={
            "connection": "sf_analytics",
            "view": "sales",
            "statement": "SELECT region FROM sales",
            "parameters": {},
        },
    )
    assert paused_query.status_code == 404

    withheld = await client.post(BASE + "chat/cell", headers=alice_headers, json=locator)
    assert withheld.status_code == 404 and "99.9500" not in withheld.text

    # 8. INV-6: Verify durable audit records exist and NEVER leak SQL, cells, or vault secrets
    async with sessionmaker() as session:
        rows = (await session.execute(text("SELECT * FROM audit_events"))).all()
        blob = str(rows)
        assert "warehouse_scan_budget_exceeded" in blob
        assert "allowed" in blob and "denied" in blob
        for leaked in (
            "emea-private-row",
            "apac-private-row",
            "super-secret-snowflake-pat-999",
            "SELECT region",
            "COPY INTO",
        ):
            assert leaked not in blob

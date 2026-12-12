"""Read-only Snowflake SQL API v2 compiler and QueryConnector adapter (#1065)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from app.connectors.postgres import Cell, DirectReadFailure
from app.connectors.postgres_sql import WIDE_FLAG, BoundValue, ResultColumn
from app.connectors.sql_protocol import (
    AsyncHostResolver,
    BoundParameter,
    PreparedQuery,
    QueryConnectorManifest,
    WarehouseRowPage,
    encode_warehouse_cell,
    pinned_https_request,
    typed_bind_value,
    validate_region_residency,
)
from app.core.warehouse_settings import PRIVILEGED_SNOWFLAKE_ROLES, DirectWarehouseTarget
from app.domain.direct_query import (
    MAX_OFFSET,
    Aggregate,
    Column,
    ColumnType,
    Projection,
    QueryRejected,
    SelectQuery,
    View,
)
from app.domain.warehouse_query import (
    QueryCapability,
    QueryCostEstimate,
    QueryExecutionReceipt,
    SchemaColumnInfo,
    SchemaTableInfo,
    SqlDialect,
    WarehouseAuthMode,
    WarehouseHealth,
)

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,127}$")
_OPERATORS = {"=": "=", "!=": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
_NULL_OPERATORS = {"is null": "IS NULL", "is not null": "IS NOT NULL"}
_NUMERIC = frozenset({ColumnType.INTEGER, ColumnType.DECIMAL})
_ORDERED_AGGREGATE = _NUMERIC | {ColumnType.DATE, ColumnType.TIMESTAMP}
_CELL_BYTES = 16_384
_POLL_INTERVAL_SECONDS = 0.05

_FORBIDDEN_EXPLAIN_OPERATIONS = frozenset(
    {
        "insert",
        "update",
        "delete",
        "merge",
        "unload",
        "copy",
        "externaltable",
        "create",
        "drop",
        "alter",
        "truncate",
    }
)

_SF_TYPE_MAP: dict[str, ColumnType] = {
    "TEXT": ColumnType.TEXT,
    "VARCHAR": ColumnType.TEXT,
    "STRING": ColumnType.TEXT,
    "CHAR": ColumnType.TEXT,
    "CHARACTER": ColumnType.TEXT,
    "NUMBER": ColumnType.DECIMAL,
    "DECIMAL": ColumnType.DECIMAL,
    "NUMERIC": ColumnType.DECIMAL,
    "FIXED": ColumnType.DECIMAL,
    "INT": ColumnType.INTEGER,
    "INTEGER": ColumnType.INTEGER,
    "BIGINT": ColumnType.INTEGER,
    "SMALLINT": ColumnType.INTEGER,
    "TINYINT": ColumnType.INTEGER,
    "BYTEINT": ColumnType.INTEGER,
    "BOOLEAN": ColumnType.BOOLEAN,
    "DATE": ColumnType.DATE,
    "TIMESTAMP_TZ": ColumnType.TIMESTAMP,
    "TIMESTAMP_LTZ": ColumnType.TIMESTAMP,
}

_BINDING_TYPE_MAP: dict[ColumnType, str] = {
    ColumnType.TEXT: "TEXT",
    ColumnType.INTEGER: "FIXED",
    ColumnType.DECIMAL: "FIXED",
    ColumnType.BOOLEAN: "BOOLEAN",
    ColumnType.DATE: "DATE",
    ColumnType.TIMESTAMP: "TIMESTAMP_TZ",
}


def sf_identifier(name: str) -> str:
    if _IDENTIFIER_RE.fullmatch(name) is None:
        raise QueryRejected("invalid_view_policy")
    return f'"{name}"'


def _column(allowed: Mapping[str, Column], alias: str) -> Column:
    if (col := allowed.get(alias)) is None:
        raise QueryRejected("column_scope")
    return col


def _project(
    projection: Projection, allowed: Mapping[str, Column]
) -> tuple[str, ResultColumn, str | None]:
    column = _column(allowed, projection.column) if projection.column is not None else None
    if column is not None and not column.selectable:
        raise QueryRejected("column_scope")
    aggregate = projection.aggregate
    if aggregate is None:
        if column is None:
            raise QueryRejected()
        field = sf_identifier(column.physical)
        output = ResultColumn(
            projection.alias or column.alias, column.kind, column.unit, column.precision
        )
        if column.kind is not ColumnType.TEXT:
            return field, output, None
        oversized = f"OCTET_LENGTH({field}) > {_CELL_BYTES}"
        return f"CASE WHEN {oversized} THEN NULL ELSE {field} END", output, oversized

    if not isinstance(aggregate, Aggregate):
        raise QueryRejected()
    if column is None:
        if aggregate is not Aggregate.COUNT:
            raise QueryRejected()
        return "COUNT(*)", ResultColumn(projection.alias or "count", ColumnType.INTEGER), None
    if not column.aggregatable:
        raise QueryRejected("column_scope")

    if aggregate is Aggregate.COUNT:
        kind, unit, precision = ColumnType.INTEGER, None, None
    elif aggregate in {Aggregate.AVG, Aggregate.SUM}:
        if column.kind not in _NUMERIC:
            raise QueryRejected("aggregate_type")
        kind, unit, precision = ColumnType.DECIMAL, column.unit, column.precision
    else:
        if column.kind not in _ORDERED_AGGREGATE:
            raise QueryRejected("aggregate_type")
        kind, unit, precision = column.kind, column.unit, column.precision

    field = sf_identifier(column.physical)
    if column.kind is ColumnType.INTEGER and aggregate in {Aggregate.AVG, Aggregate.SUM}:
        field = f"CAST({field} AS NUMBER(38, 9))"
    return (
        f"{aggregate.value.upper()}({field})",
        ResultColumn(
            projection.alias or f"{aggregate.value}_{column.alias}", kind, unit, precision
        ),
        None,
    )


def _filters(
    query: SelectQuery,
    allowed: Mapping[str, Column],
    parameters: Mapping[str, object],
    bound: list[BoundParameter],
) -> list[str]:
    filters: list[str] = []
    used: set[str] = set()
    for idx, predicate in enumerate(query.predicates):
        column = _column(allowed, predicate.column)
        if not column.filterable:
            raise QueryRejected("column_scope")
        field = sf_identifier(column.physical)
        if predicate.operator in _NULL_OPERATORS and predicate.parameter is None:
            filters.append(f"{field} {_NULL_OPERATORS[predicate.operator]}")
        elif predicate.operator in _OPERATORS and predicate.parameter in parameters:
            assert predicate.parameter is not None
            used.add(predicate.parameter)
            bound.append(
                BoundParameter(
                    f"p_{idx}",
                    column.kind,
                    typed_bind_value(column.kind, parameters[predicate.parameter]),
                )
            )
            filters.append(f"{field} {_OPERATORS[predicate.operator]} ?")
        else:
            raise QueryRejected("invalid_parameter")
    if used != set(parameters):
        raise QueryRejected("invalid_parameter")
    return filters


def _group_and_order(
    query: SelectQuery, view: View, allowed: Mapping[str, Column]
) -> tuple[list[str], list[str]]:
    grouping = set(query.groups)
    aggregate = any(p.aggregate is not None for p in query.projections)
    if grouping or aggregate:
        if any(p.aggregate is None and p.column not in grouping for p in query.projections):
            raise QueryRejected("invalid_grouping")
        if any(order.column not in grouping for order in query.orders):
            raise QueryRejected("invalid_grouping")
    grouped_columns = [_column(allowed, alias) for alias in query.groups]
    if any(
        not (column.orderable if column.groupable is None else column.groupable)
        for column in grouped_columns
    ):
        raise QueryRejected("column_scope")
    grouped_fields = [column.physical for column in grouped_columns]
    groups = [f'"source".{sf_identifier(field)}' for field in grouped_fields]
    orders: list[str] = []
    ordered_fields: set[str] = set()
    for order in query.orders:
        column = _column(allowed, order.column)
        if not column.orderable or column.physical in ordered_fields:
            raise QueryRejected("column_scope")
        ordered_fields.add(column.physical)
        direction = "DESC" if order.descending else "ASC"
        orders.append(f'"source".{sf_identifier(column.physical)} {direction} NULLS LAST')
    if grouping:
        orders.extend(
            f'"source".{sf_identifier(field)} ASC NULLS LAST'
            for field in grouped_fields
            if field not in ordered_fields
        )
    elif not aggregate and view.page_key not in ordered_fields:
        orders.append(f'"source".{sf_identifier(view.page_key)} ASC NULLS LAST')
    return groups, orders


def compile_snowflake_query(
    query: SelectQuery,
    view: View,
    *,
    database: str,
    allowed_columns: frozenset[str],
    parameters: Mapping[str, object],
    tenant_value: str,
    principal_value: str,
    limit: int,
    offset: int,
    max_bytes_scanned: int,
    max_partitions_scanned: int,
) -> PreparedQuery:
    """Compile a validated SelectQuery AST into a parameterized Snowflake SQL SELECT."""
    if (
        query.view != view.alias
        or type(limit) is not int
        or type(offset) is not int
        or not 1 <= limit <= 101
        or not 0 <= offset <= MAX_OFFSET
        or not allowed_columns
        or not isinstance(tenant_value, str)
        or not isinstance(principal_value, str)
        or not tenant_value
        or not principal_value
    ):
        raise QueryRejected("invalid_query_scope")

    allowed = {column.alias: column for column in view.columns if column.alias in allowed_columns}
    projections = [_project(p, allowed) for p in query.projections]
    columns = tuple(output for _, output, _ in projections)
    names = {col.name for col in columns}
    if not columns or len(names) != len(columns) or WIDE_FLAG in names:
        raise QueryRejected("invalid_projection")

    rendered = [f"{sql} AS {sf_identifier(output.name)}" for sql, output, _ in projections]
    too_wide = [f"({sql})" for _, _, sql in projections if sql is not None]
    if too_wide:
        rendered.append(f"({' OR '.join(too_wide)}) AS {sf_identifier(WIDE_FLAG)}")

    bound: list[BoundParameter] = [
        BoundParameter("p_tenant", ColumnType.TEXT, tenant_value),
        BoundParameter("p_principal", ColumnType.TEXT, principal_value),
    ]
    predicates = [
        f"{sf_identifier(view.tenant_column)} = ?",
        f"{sf_identifier(view.principal_column)} = ?",
        *_filters(query, allowed, parameters, bound),
    ]
    groups, orders = _group_and_order(query, view, allowed)
    relation = (
        f"{sf_identifier(database)}.{sf_identifier(view.schema)}.{sf_identifier(view.relation)}"
    )
    parts = [
        "SELECT " + ", ".join(rendered),
        f'FROM {relation} AS "source"',
        "WHERE " + " AND ".join(predicates),
    ]
    if groups:
        parts.append("GROUP BY " + ", ".join(groups))
    if orders:
        parts.append("ORDER BY " + ", ".join(orders))
    bound.append(BoundParameter("p_limit", ColumnType.INTEGER, limit))
    bound.append(BoundParameter("p_offset", ColumnType.INTEGER, offset))
    parts.append("LIMIT ? OFFSET ?")
    return PreparedQuery(
        dialect=SqlDialect.SNOWFLAKE,
        sql=" ".join(parts),
        parameters=tuple(bound),
        columns=columns,
        row_limit=limit - 1,
        offset=offset,
        cost_estimate=QueryCostEstimate(
            estimated_bytes=None,
            max_bytes_allowed=max_bytes_scanned,
            estimated_partitions=None,
            max_partitions_allowed=max_partitions_scanned,
            enforced=False,
        ),
    )


def _sf_binding_value(value: BoundValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _serialize_sf_bindings(parameters: Sequence[BoundParameter]) -> dict[str, dict[str, str]]:
    return {
        str(idx): {
            "type": _BINDING_TYPE_MAP[param.kind],
            "value": _sf_binding_value(param.value),
        }
        for idx, param in enumerate(parameters, start=1)
    }


def build_snowflake_keypair_jwt(*, account: str, username: str, credential_raw: str) -> str:
    """Build a short-lived RS256 JWT for Snowflake SQL API v2 key-pair authentication."""
    passphrase: bytes | None = None
    pem_text = credential_raw.strip()
    if pem_text.startswith("{"):
        try:
            parsed = json.loads(pem_text)
            pem_text = str(parsed["private_key_pem"])
            raw_pass = parsed.get("passphrase")
            if raw_pass is not None:
                passphrase = str(raw_pass).encode("utf-8")
        except (ValueError, KeyError, TypeError):
            raise DirectReadFailure("direct_query_target_unavailable") from None

    try:
        private_key = serialization.load_pem_private_key(
            pem_text.encode("utf-8"),
            password=passphrase,
        )
        if not isinstance(private_key, RSAPrivateKey):
            raise DirectReadFailure("direct_query_target_unavailable")
        public_der = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        fingerprint = base64.b64encode(hashlib.sha256(public_der).digest()).decode("ascii")
        acct_upper = account.split(".")[0].upper()
        user_upper = username.upper()
        qualified_user = f"{acct_upper}.{user_upper}"
        now = int(time.time())
        token: str = jwt.encode(
            {
                "iss": f"{qualified_user}.SHA256:{fingerprint}",
                "sub": qualified_user,
                "iat": now,
                "exp": now + 60,
            },
            private_key,
            algorithm="RS256",
        )
        return token
    except Exception:  # noqa: BLE001 — never leak private key details
        raise DirectReadFailure("direct_query_target_unavailable") from None


class SnowflakeConnector:
    """Read-only Snowflake SQL API v2 adapter with EXPLAIN scan-budget and timeout enforcement."""

    dialect = SqlDialect.SNOWFLAKE

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: AsyncHostResolver | None = None,
        allowed_regions: Mapping[str, Sequence[str]] | None = None,
        blocked_hosts: frozenset[str] = frozenset(),
    ) -> None:
        self._transport = transport
        self._resolver = resolver
        self._allowed_regions = allowed_regions
        self._blocked_hosts = blocked_hosts
        self.manifest = SNOWFLAKE_MANIFEST

    def _base_url(self, target: DirectWarehouseTarget) -> str:
        if target.endpoint_url is not None:
            return target.endpoint_url.rstrip("/")
        assert target.account is not None
        dns_account = target.account.replace("_", "-").lower()
        return f"https://{dns_account}.snowflakecomputing.com"

    def _check_target(self, target: DirectWarehouseTarget) -> tuple[str, str, str, str, str]:
        if (
            target.sql_dialect is not SqlDialect.SNOWFLAKE
            or not target.account
            or not target.warehouse
            or not target.database
            or not target.role
        ):
            raise DirectReadFailure("direct_query_target_unavailable")
        if target.role.upper() in PRIVILEGED_SNOWFLAKE_ROLES:
            raise DirectReadFailure("direct_query_role_denied")
        validate_region_residency(
            target.region,
            dialect=SqlDialect.SNOWFLAKE,
            allowed_regions=self._allowed_regions,
        )
        return (
            target.account,
            target.warehouse,
            target.database,
            target.role,
            self._base_url(target),
        )

    def _auth_headers(self, target: DirectWarehouseTarget) -> dict[str, str]:
        if target.credential is None:
            raise DirectReadFailure("direct_query_target_unavailable")
        raw = target.credential.get_secret_value().strip()
        if not raw:
            raise DirectReadFailure("direct_query_target_unavailable")

        if target.auth_mode is WarehouseAuthMode.KEY_PAIR_JWT:
            if not target.account or not target.username:
                raise DirectReadFailure("direct_query_target_unavailable")
            token = build_snowflake_keypair_jwt(
                account=target.account,
                username=target.username,
                credential_raw=raw,
            )
            token_type = "KEYPAIR_JWT"
        elif target.auth_mode is WarehouseAuthMode.OAUTH_BEARER:
            token = raw
            token_type = "OAUTH"
        elif target.auth_mode is WarehouseAuthMode.PAT:
            token = raw
            token_type = "PROGRAMMATIC_ACCESS_TOKEN"
        else:
            raise DirectReadFailure("direct_query_target_unavailable")

        return {
            "Authorization": f"Bearer {token}",
            "X-Snowflake-Authorization-Token-Type": token_type,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "LumenCopilot-SnowflakeReadOnly/1.0",
        }

    async def _request(
        self,
        method: str,
        url: str,
        *,
        target: DirectWarehouseTarget,
        deadline: float,
        json_body: Mapping[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        resp = await pinned_https_request(
            method,
            url,
            dialect=SqlDialect.SNOWFLAKE,
            headers=self._auth_headers(target),
            json_body=json_body,
            deadline=deadline,
            expected_account=target.account,
            blocked_hosts=self._blocked_hosts,
            allow_private=target.allow_private,
            transport=self._transport,
            resolver=self._resolver,
        )
        if resp.status_code == 401 or resp.status_code == 403:
            raise DirectReadFailure("direct_query_role_denied")
        if resp.status_code == 408 or resp.status_code == 504:
            raise DirectReadFailure("direct_query_timeout")
        if resp.status_code >= 400:
            try:
                err_payload = resp.json()
                code = str(err_payload.get("code", ""))
            except ValueError:
                code = ""
            # 000604 = Snowflake statement timeout / cancelled by timeout
            if code in {"000604", "390114"}:
                raise DirectReadFailure("direct_query_timeout")
            if code in {"003001", "090105"}:
                raise DirectReadFailure("direct_query_role_denied")
            raise DirectReadFailure("direct_query_target_unavailable")
        try:
            payload = resp.json()
        except ValueError:
            raise DirectReadFailure("direct_query_result_shape") from None
        if not isinstance(payload, dict):
            raise DirectReadFailure("direct_query_result_shape")
        return resp.status_code, payload

    @staticmethod
    def _parse_explain_plan(
        payload: dict[str, Any], target: DirectWarehouseTarget
    ) -> tuple[int, int]:
        """Extract and validate GlobalStats bytes/partitions and operator allowlist."""
        rows = payload.get("data")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], list) or not rows[0]:
            raise DirectReadFailure("warehouse_scan_budget_exceeded")
        raw_plan = rows[0][0]
        try:
            plan = json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan
        except ValueError:
            raise DirectReadFailure("warehouse_scan_budget_exceeded") from None
        if not isinstance(plan, dict):
            raise DirectReadFailure("warehouse_scan_budget_exceeded")

        # Verify no write/DDL/copy/external-table operator appears in any explain branch.
        operations = plan.get("Operations") or []
        if isinstance(operations, list):
            for branch in operations:
                nodes = branch if isinstance(branch, list) else [branch]
                for node in nodes:
                    if not isinstance(node, dict):
                        continue
                    op_name = str(node.get("operation", "")).strip().lower()
                    if any(bad in op_name for bad in _FORBIDDEN_EXPLAIN_OPERATIONS):
                        raise DirectReadFailure("direct_query_role_denied")

        stats = plan.get("GlobalStats")
        if not isinstance(stats, dict):
            raise DirectReadFailure("warehouse_scan_budget_exceeded")
        raw_bytes = stats.get("bytesAssigned")
        raw_parts = stats.get("partitionsAssigned")
        if raw_bytes is None or raw_parts is None:
            raise DirectReadFailure("warehouse_scan_budget_exceeded")
        try:
            bytes_assigned = int(str(raw_bytes))
            parts_assigned = int(str(raw_parts))
        except ValueError:
            raise DirectReadFailure("warehouse_scan_budget_exceeded") from None

        if (
            bytes_assigned < 0
            or parts_assigned < 0
            or bytes_assigned > target.max_bytes_scanned
            or parts_assigned > target.max_partitions_scanned
        ):
            raise DirectReadFailure("warehouse_scan_budget_exceeded")
        return bytes_assigned, parts_assigned

    async def prepare(
        self,
        *,
        target: DirectWarehouseTarget,
        view: View,
        query: SelectQuery,
        allowed_columns: frozenset[str],
        parameters: Mapping[str, object],
        tenant_value: str,
        principal_value: str,
        limit: int,
        offset: int,
        deadline: float,
    ) -> PreparedQuery:
        """Compile SQL and run EXPLAIN USING JSON to enforce scan byte & partition caps."""
        _, warehouse, database, role, base_url = self._check_target(target)
        compiled = compile_snowflake_query(
            query,
            view,
            database=database,
            allowed_columns=allowed_columns,
            parameters=parameters,
            tenant_value=tenant_value,
            principal_value=principal_value,
            limit=limit,
            offset=offset,
            max_bytes_scanned=target.max_bytes_scanned,
            max_partitions_scanned=target.max_partitions_scanned,
        )
        timeout_sec = max(1, int(deadline - asyncio.get_running_loop().time()))
        explain_body: dict[str, Any] = {
            "statement": f"EXPLAIN USING JSON {compiled.sql}",
            "timeout": timeout_sec,
            "database": database,
            "schema": view.schema,
            "warehouse": warehouse,
            "role": role,
            "bindings": _serialize_sf_bindings(compiled.parameters),
            "parameters": {
                "STATEMENT_TIMEOUT_IN_SECONDS": str(timeout_sec),
                "MULTI_STATEMENT_COUNT": "1",
                "QUERY_TAG": "lumen-direct-explain",
            },
        }
        status_code, payload = await self._request(
            "POST",
            f"{base_url}/api/v2/statements",
            target=target,
            deadline=deadline,
            json_body=explain_body,
        )
        if status_code == 202:
            handle = payload.get("statementHandle")
            if not isinstance(handle, str) or not handle:
                raise DirectReadFailure("warehouse_scan_budget_exceeded")
            payload = await self._poll_statement(
                target=target,
                base_url=base_url,
                handle=handle,
                deadline=deadline,
                check_running=None,
            )

        bytes_assigned, parts_assigned = self._parse_explain_plan(payload, target)
        return PreparedQuery(
            dialect=compiled.dialect,
            sql=compiled.sql,
            parameters=compiled.parameters,
            columns=compiled.columns,
            row_limit=compiled.row_limit,
            offset=compiled.offset,
            cost_estimate=QueryCostEstimate(
                estimated_bytes=bytes_assigned,
                max_bytes_allowed=target.max_bytes_scanned,
                estimated_partitions=parts_assigned,
                max_partitions_allowed=target.max_partitions_scanned,
                enforced=True,
            ),
        )

    async def _poll_statement(
        self,
        *,
        target: DirectWarehouseTarget,
        base_url: str,
        handle: str,
        deadline: float,
        check_running: Callable[[], Awaitable[None]] | None,
    ) -> dict[str, Any]:
        poll_url = f"{base_url}/api/v2/statements/{quote(handle, safe='')}"
        try:
            while True:
                if check_running is not None:
                    await check_running()
                if asyncio.get_running_loop().time() >= deadline:
                    raise DirectReadFailure("direct_query_timeout")
                status_code, payload = await self._request(
                    "GET",
                    poll_url,
                    target=target,
                    deadline=deadline,
                )
                if status_code == 200:
                    return payload
                if status_code != 202:
                    raise DirectReadFailure("direct_query_target_unavailable")
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        except BaseException:
            cancel_deadline = asyncio.get_running_loop().time() + 2.0
            try:
                await self.cancel(target=target, job_id=handle, deadline=cancel_deadline)
            except Exception:  # noqa: BLE001 — preserve original error/cancellation
                pass
            raise

    async def execute(
        self,
        *,
        target: DirectWarehouseTarget,
        view: View,
        prepared: PreparedQuery,
        deadline: float,
        execution_id: UUID | None = None,
        check_running: Callable[[], Awaitable[None]] | None = None,
    ) -> WarehouseRowPage:
        """Execute a prepared Snowflake query with server-side timeout and single-statement lock."""
        if prepared.dialect is not SqlDialect.SNOWFLAKE or not prepared.cost_estimate.enforced:
            raise DirectReadFailure("warehouse_scan_budget_exceeded")
        if (
            prepared.cost_estimate.estimated_bytes is None
            or prepared.cost_estimate.estimated_bytes > target.max_bytes_scanned
            or (
                prepared.cost_estimate.estimated_partitions is not None
                and prepared.cost_estimate.estimated_partitions > target.max_partitions_scanned
            )
        ):
            raise DirectReadFailure("warehouse_scan_budget_exceeded")

        _, warehouse, database, role, base_url = self._check_target(target)
        remaining_sec = max(1, int(deadline - asyncio.get_running_loop().time()))
        query_tag = (
            f"lumen-direct-{execution_id.hex}" if execution_id is not None else "lumen-direct-read"
        )
        body: dict[str, Any] = {
            "statement": prepared.sql,
            "timeout": remaining_sec,
            "database": database,
            "schema": view.schema,
            "warehouse": warehouse,
            "role": role,
            "bindings": _serialize_sf_bindings(prepared.parameters),
            "parameters": {
                "STATEMENT_TIMEOUT_IN_SECONDS": str(remaining_sec),
                "MULTI_STATEMENT_COUNT": "1",
                "ROWS_PER_RESULTSET": str(prepared.row_limit + 1),
                "BINARY_OUTPUT_FORMAT": "HEX",
                "DATE_OUTPUT_FORMAT": "YYYY-MM-DD",
                "TIMESTAMP_TZ_OUTPUT_FORMAT": 'YYYY-MM-DD"T"HH24:MI:SS.FF6TZHTZM',
                "TIMESTAMP_LTZ_OUTPUT_FORMAT": 'YYYY-MM-DD"T"HH24:MI:SS.FF6TZHTZM',
                "QUERY_TAG": query_tag,
            },
        }
        status_code, payload = await self._request(
            "POST",
            f"{base_url}/api/v2/statements",
            target=target,
            deadline=deadline,
            json_body=body,
        )
        handle = payload.get("statementHandle")
        if not isinstance(handle, str) or not handle:
            raise DirectReadFailure("direct_query_result_shape")
        if status_code == 202:
            payload = await self._poll_statement(
                target=target,
                base_url=base_url,
                handle=handle,
                deadline=deadline,
                check_running=check_running,
            )
        return self._decode_results(payload, prepared, target, handle)

    @staticmethod
    def _decode_results(
        payload: dict[str, Any],
        prepared: PreparedQuery,
        target: DirectWarehouseTarget,
        handle: str,
    ) -> WarehouseRowPage:
        meta = payload.get("resultSetMetaData")
        if not isinstance(meta, dict):
            raise DirectReadFailure("direct_query_result_shape")
        row_types = meta.get("rowType")
        if not isinstance(row_types, list):
            raise DirectReadFailure("direct_query_result_shape")
        field_names = [str(f.get("name", "")) for f in row_types if isinstance(f, dict)]
        expected_names = [col.name for col in prepared.columns]
        if [n.lower() for n in field_names[: len(expected_names)]] != [
            n.lower() for n in expected_names
        ]:
            raise DirectReadFailure("direct_query_result_shape")
        lower_names = [n.lower() for n in field_names]
        wide_idx = (
            lower_names.index(WIDE_FLAG.lower()) if WIDE_FLAG.lower() in lower_names else None
        )

        raw_rows = payload.get("data") or []
        if not isinstance(raw_rows, list):
            raise DirectReadFailure("direct_query_result_shape")

        rows: list[tuple[Cell, ...]] = []
        size = 2
        has_more = False
        truncated = False
        occurred_at = datetime.now(UTC)

        for raw_row in raw_rows:
            if not isinstance(raw_row, list) or len(raw_row) < len(prepared.columns):
                raise DirectReadFailure("direct_query_result_shape")
            if len(rows) == prepared.row_limit:
                has_more = True
                break
            if wide_idx is not None:
                wide_val = raw_row[wide_idx]
                if wide_val in (True, "true", "TRUE", "1"):
                    truncated = True
                    break
            decoded = tuple(
                encode_warehouse_cell(
                    raw_row[idx],
                    col,
                    dialect=SqlDialect.SNOWFLAKE,
                )
                for idx, col in enumerate(prepared.columns)
            )
            size += len(json.dumps(decoded, ensure_ascii=False).encode()) + bool(rows)
            if size > target.max_bytes:
                truncated = True
                has_more = bool(rows)
                break
            rows.append(decoded)

        receipt = QueryExecutionReceipt(
            job_id=handle,
            dialect=SqlDialect.SNOWFLAKE,
            occurred_at=occurred_at,
            bytes_processed=prepared.cost_estimate.estimated_bytes,
            partitions_scanned=prepared.cost_estimate.estimated_partitions,
        )
        return WarehouseRowPage(
            rows=tuple(rows),
            has_more=has_more,
            truncated=truncated,
            occurred_at=occurred_at,
            receipt=receipt,
        )

    async def cancel(
        self,
        *,
        target: DirectWarehouseTarget,
        job_id: str,
        deadline: float,
    ) -> bool:
        """Issue true server-side Snowflake statement cancellation."""
        if not job_id or "/" in job_id or ".." in job_id:
            return False
        _, _, _, _, base_url = self._check_target(target)
        url = f"{base_url}/api/v2/statements/{quote(job_id, safe='')}/cancel"
        await self._request("POST", url, target=target, deadline=deadline)
        return True

    async def describe(
        self,
        *,
        target: DirectWarehouseTarget,
        view: View,
        deadline: float,
    ) -> SchemaTableInfo:
        """Inspect Snowflake INFORMATION_SCHEMA.COLUMNS for the approved view."""
        _, warehouse, database, role, base_url = self._check_target(target)
        timeout_sec = max(1, int(deadline - asyncio.get_running_loop().time()))
        sql = (
            'SELECT "COLUMN_NAME", "DATA_TYPE", "IS_NULLABLE", "NUMERIC_SCALE" '
            f'FROM {sf_identifier(database)}."INFORMATION_SCHEMA"."COLUMNS" '
            'WHERE "TABLE_SCHEMA" = ? AND "TABLE_NAME" = ? '
            'ORDER BY "ORDINAL_POSITION" ASC LIMIT 256'
        )
        body: dict[str, Any] = {
            "statement": sql,
            "timeout": timeout_sec,
            "database": database,
            "schema": "INFORMATION_SCHEMA",
            "warehouse": warehouse,
            "role": role,
            "bindings": {
                "1": {"type": "TEXT", "value": view.schema},
                "2": {"type": "TEXT", "value": view.relation},
            },
            "parameters": {
                "STATEMENT_TIMEOUT_IN_SECONDS": str(timeout_sec),
                "MULTI_STATEMENT_COUNT": "1",
                "QUERY_TAG": "lumen-direct-describe",
            },
        }
        _, payload = await self._request(
            "POST",
            f"{base_url}/api/v2/statements",
            target=target,
            deadline=deadline,
            json_body=body,
        )
        columns: list[SchemaColumnInfo] = []
        for raw_row in payload.get("data") or []:
            if not isinstance(raw_row, list) or len(raw_row) < 3:
                continue
            col_name = str(raw_row[0] or "")
            raw_type = str(raw_row[1] or "").upper()
            base_type = raw_type.split("(")[0].strip()
            nullable = str(raw_row[2] or "YES").upper() != "NO"
            scale = raw_row[3] if len(raw_row) > 3 else None
            logical = _SF_TYPE_MAP.get(base_type)
            if base_type in {"NUMBER", "FIXED", "DECIMAL", "NUMERIC"} and str(scale) == "0":
                logical = ColumnType.INTEGER
            columns.append(
                SchemaColumnInfo(
                    name=col_name,
                    source_type=raw_type,
                    logical_kind=logical,
                    nullable=nullable,
                )
            )
        return SchemaTableInfo(
            catalog=database,
            schema=view.schema,
            name=view.relation,
            columns=tuple(columns),
        )

    async def health(
        self,
        *,
        target: DirectWarehouseTarget,
        deadline: float,
    ) -> WarehouseHealth:
        """Read-only reachability probe over verified TLS with read-only role attestation."""
        try:
            _, warehouse, database, role, base_url = self._check_target(target)
            timeout_sec = max(1, min(5, int(deadline - asyncio.get_running_loop().time())))
            body: dict[str, Any] = {
                "statement": "SELECT 1",
                "timeout": timeout_sec,
                "database": database,
                "schema": target.schema_name or "INFORMATION_SCHEMA",
                "warehouse": warehouse,
                "role": role,
                "parameters": {
                    "STATEMENT_TIMEOUT_IN_SECONDS": str(timeout_sec),
                    "MULTI_STATEMENT_COUNT": "1",
                    "QUERY_TAG": "lumen-direct-health",
                },
            }
            await self._request(
                "POST",
                f"{base_url}/api/v2/statements",
                target=target,
                deadline=deadline,
                json_body=body,
            )
        except DirectReadFailure as exc:
            return WarehouseHealth(healthy=False, dialect=SqlDialect.SNOWFLAKE, detail=exc.reason)
        return WarehouseHealth(healthy=True, dialect=SqlDialect.SNOWFLAKE)


SNOWFLAKE_MANIFEST = QueryConnectorManifest(
    dialect=SqlDialect.SNOWFLAKE,
    version="1.0",
    capabilities=frozenset(
        {
            QueryCapability.DESCRIBE,
            QueryCapability.PREPARE,
            QueryCapability.EXECUTE,
            QueryCapability.CANCEL,
            QueryCapability.HEALTH,
            QueryCapability.SCAN_COST_ESTIMATE,
        }
    ),
    factory=SnowflakeConnector,
    supports_sync=False,
)

__all__ = [
    "SNOWFLAKE_MANIFEST",
    "SnowflakeConnector",
    "build_snowflake_keypair_jwt",
    "compile_snowflake_query",
    "sf_identifier",
]

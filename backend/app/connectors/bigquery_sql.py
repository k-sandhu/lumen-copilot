"""Read-only Google BigQuery SQL compiler and REST QueryConnector adapter (#1065)."""

from __future__ import annotations

import asyncio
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
from app.core.warehouse_settings import DirectWarehouseTarget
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

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z_0-9]{0,62}$")
_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_DATASET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,1023}$")
_OPERATORS = {"=": "=", "!=": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
_NULL_OPERATORS = {"is null": "IS NULL", "is not null": "IS NOT NULL"}
_NUMERIC = frozenset({ColumnType.INTEGER, ColumnType.DECIMAL})
_ORDERED_AGGREGATE = _NUMERIC | {ColumnType.DATE, ColumnType.TIMESTAMP}
_CELL_BYTES = 16_384
_POLL_INTERVAL_SECONDS = 0.05
_READONLY_SCOPE = "https://www.googleapis.com/auth/bigquery.readonly"
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
_MULTI_REGIONS = frozenset({"us", "eu"})
_INFO_SCHEMA_MAX_BYTES = 10_485_760  # 10 MiB hard cap for metadata introspection

_BQ_TYPE_MAP: dict[str, ColumnType] = {
    "STRING": ColumnType.TEXT,
    "INT64": ColumnType.INTEGER,
    "INTEGER": ColumnType.INTEGER,
    "NUMERIC": ColumnType.DECIMAL,
    "BIGNUMERIC": ColumnType.DECIMAL,
    "DECIMAL": ColumnType.DECIMAL,
    "BIGDECIMAL": ColumnType.DECIMAL,
    "BOOL": ColumnType.BOOLEAN,
    "BOOLEAN": ColumnType.BOOLEAN,
    "DATE": ColumnType.DATE,
    "TIMESTAMP": ColumnType.TIMESTAMP,
}

_PARAM_TYPE_MAP: dict[ColumnType, str] = {
    ColumnType.TEXT: "STRING",
    ColumnType.INTEGER: "INT64",
    ColumnType.DECIMAL: "NUMERIC",
    ColumnType.BOOLEAN: "BOOL",
    ColumnType.DATE: "DATE",
    ColumnType.TIMESTAMP: "TIMESTAMP",
}


def bq_identifier(name: str) -> str:
    if _IDENTIFIER_RE.fullmatch(name) is None:
        raise QueryRejected("invalid_view_policy")
    return f"`{name}`"


def _bq_project(project_id: str) -> str:
    if _PROJECT_RE.fullmatch(project_id) is None:
        raise QueryRejected("invalid_view_policy")
    return f"`{project_id}`"


def _bq_dataset(dataset_id: str) -> str:
    if _DATASET_RE.fullmatch(dataset_id) is None:
        raise QueryRejected("invalid_view_policy")
    return f"`{dataset_id}`"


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
        field = bq_identifier(column.physical)
        output = ResultColumn(
            projection.alias or column.alias, column.kind, column.unit, column.precision
        )
        if column.kind is not ColumnType.TEXT:
            return field, output, None
        oversized = f"BYTE_LENGTH({field}) > {_CELL_BYTES}"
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

    field = bq_identifier(column.physical)
    if column.kind is ColumnType.INTEGER and aggregate in {Aggregate.AVG, Aggregate.SUM}:
        field = f"CAST({field} AS NUMERIC)"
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
        field = bq_identifier(column.physical)
        if predicate.operator in _NULL_OPERATORS and predicate.parameter is None:
            filters.append(f"{field} {_NULL_OPERATORS[predicate.operator]}")
        elif predicate.operator in _OPERATORS and predicate.parameter in parameters:
            assert predicate.parameter is not None
            used.add(predicate.parameter)
            param_name = f"p_{idx}"
            bound.append(
                BoundParameter(
                    param_name,
                    column.kind,
                    typed_bind_value(column.kind, parameters[predicate.parameter]),
                )
            )
            filters.append(f"{field} {_OPERATORS[predicate.operator]} @{param_name}")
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
    groups = [f"`source`.{bq_identifier(field)}" for field in grouped_fields]
    orders: list[str] = []
    ordered_fields: set[str] = set()
    for order in query.orders:
        column = _column(allowed, order.column)
        if not column.orderable or column.physical in ordered_fields:
            raise QueryRejected("column_scope")
        ordered_fields.add(column.physical)
        direction = "DESC" if order.descending else "ASC"
        orders.append(f"`source`.{bq_identifier(column.physical)} {direction} NULLS LAST")
    if grouping:
        orders.extend(
            f"`source`.{bq_identifier(field)} ASC NULLS LAST"
            for field in grouped_fields
            if field not in ordered_fields
        )
    elif not aggregate and view.page_key not in ordered_fields:
        orders.append(f"`source`.{bq_identifier(view.page_key)} ASC NULLS LAST")
    return groups, orders


def compile_bigquery_query(
    query: SelectQuery,
    view: View,
    *,
    project_id: str,
    allowed_columns: frozenset[str],
    parameters: Mapping[str, object],
    tenant_value: str,
    principal_value: str,
    limit: int,
    offset: int,
    max_bytes_billed: int,
) -> PreparedQuery:
    """Compile a validated SelectQuery AST into a parameterized BigQuery Standard SQL SELECT."""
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

    rendered = [f"{sql} AS {bq_identifier(output.name)}" for sql, output, _ in projections]
    too_wide = [f"({sql})" for _, _, sql in projections if sql is not None]
    if too_wide:
        rendered.append(f"({' OR '.join(too_wide)}) AS {bq_identifier(WIDE_FLAG)}")

    bound: list[BoundParameter] = [
        BoundParameter("p_tenant", ColumnType.TEXT, tenant_value),
        BoundParameter("p_principal", ColumnType.TEXT, principal_value),
    ]
    predicates = [
        f"{bq_identifier(view.tenant_column)} = @p_tenant",
        f"{bq_identifier(view.principal_column)} = @p_principal",
        *_filters(query, allowed, parameters, bound),
    ]
    groups, orders = _group_and_order(query, view, allowed)
    relation = (
        f"{_bq_project(project_id)}.{_bq_dataset(view.schema)}.{bq_identifier(view.relation)}"
    )
    parts = [
        "SELECT " + ", ".join(rendered),
        f"FROM {relation} AS `source`",
        "WHERE " + " AND ".join(predicates),
    ]
    if groups:
        parts.append("GROUP BY " + ", ".join(groups))
    if orders:
        parts.append("ORDER BY " + ", ".join(orders))
    bound.append(BoundParameter("p_limit", ColumnType.INTEGER, limit))
    bound.append(BoundParameter("p_offset", ColumnType.INTEGER, offset))
    parts.append("LIMIT @p_limit OFFSET @p_offset")
    return PreparedQuery(
        dialect=SqlDialect.BIGQUERY,
        sql=" ".join(parts),
        parameters=tuple(bound),
        columns=columns,
        row_limit=limit - 1,
        offset=offset,
        cost_estimate=QueryCostEstimate(
            estimated_bytes=None,
            max_bytes_allowed=max_bytes_billed,
            enforced=False,
        ),
    )


def _bq_param_value(value: BoundValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _serialize_bq_parameters(parameters: Sequence[BoundParameter]) -> list[dict[str, Any]]:
    return [
        {
            "name": param.name,
            "parameterType": {"type": _PARAM_TYPE_MAP[param.kind]},
            "parameterValue": {"value": _bq_param_value(param.value)},
        }
        for param in parameters
    ]


class BigQueryConnector:
    """Read-only BigQuery REST v2 adapter with dry-run scan-cost enforcement."""

    dialect = SqlDialect.BIGQUERY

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
        self.manifest = BIGQUERY_MANIFEST

    def _base_url(self, target: DirectWarehouseTarget) -> str:
        if target.endpoint_url is not None:
            return target.endpoint_url.rstrip("/")
        region_low = target.region.lower()
        if region_low in _MULTI_REGIONS:
            return "https://bigquery.googleapis.com/bigquery/v2"
        return f"https://{region_low}-bigquery.googleapis.com/bigquery/v2"

    def _check_target(self, target: DirectWarehouseTarget) -> tuple[str, str]:
        if target.sql_dialect is not SqlDialect.BIGQUERY or not target.project_id:
            raise DirectReadFailure("direct_query_target_unavailable")
        validate_region_residency(
            target.region,
            dialect=SqlDialect.BIGQUERY,
            allowed_regions=self._allowed_regions,
        )
        return target.project_id, self._base_url(target)

    async def _bearer_token(self, target: DirectWarehouseTarget, deadline: float) -> str:
        if target.credential is None:
            raise DirectReadFailure("direct_query_target_unavailable")
        raw = target.credential.get_secret_value().strip()
        if not raw:
            raise DirectReadFailure("direct_query_target_unavailable")
        if target.auth_mode is WarehouseAuthMode.OAUTH_BEARER:
            return raw
        if target.auth_mode is WarehouseAuthMode.SERVICE_ACCOUNT_JSON:
            try:
                info = json.loads(raw)
                client_email = str(info["client_email"])
                private_key = str(info["private_key"])
                token_uri = str(info.get("token_uri") or _DEFAULT_TOKEN_URI)
            except (ValueError, KeyError, TypeError):
                raise DirectReadFailure("direct_query_target_unavailable") from None
            now = int(time.time())
            try:
                assertion = jwt.encode(
                    {
                        "iss": client_email,
                        "scope": _READONLY_SCOPE,
                        "aud": token_uri,
                        "iat": now,
                        "exp": now + 300,
                    },
                    private_key,
                    algorithm="RS256",
                )
            except Exception:  # noqa: BLE001 — never leak private key details
                raise DirectReadFailure("direct_query_target_unavailable") from None

            resp = await pinned_https_request(
                "POST",
                token_uri,
                dialect=SqlDialect.BIGQUERY,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data_body={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
                deadline=deadline,
                allowed_hosts=frozenset({"oauth2.googleapis.com"}),
                blocked_hosts=self._blocked_hosts,
                allow_private=target.allow_private,
                transport=self._transport,
                resolver=self._resolver,
            )
            if resp.status_code != 200:
                raise DirectReadFailure("direct_query_target_unavailable")
            try:
                token = resp.json().get("access_token")
            except ValueError:
                raise DirectReadFailure("direct_query_target_unavailable") from None
            if not isinstance(token, str) or not token:
                raise DirectReadFailure("direct_query_target_unavailable")
            return token
        raise DirectReadFailure("direct_query_target_unavailable")

    async def _request(
        self,
        method: str,
        url: str,
        *,
        target: DirectWarehouseTarget,
        token: str,
        deadline: float,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        resp = await pinned_https_request(
            method,
            url,
            dialect=SqlDialect.BIGQUERY,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            json_body=json_body,
            deadline=deadline,
            blocked_hosts=self._blocked_hosts,
            allow_private=target.allow_private,
            transport=self._transport,
            resolver=self._resolver,
        )
        if resp.status_code == 403:
            raise DirectReadFailure("direct_query_role_denied")
        if resp.status_code == 408 or resp.status_code == 504:
            raise DirectReadFailure("direct_query_timeout")
        if resp.status_code >= 400:
            # Classify BigQuery billing/bytes-exceeded errors without echoing source SQL.
            try:
                err_payload = resp.json()
                errors = err_payload.get("error", {}).get("errors", [])
                reasons = {str(e.get("reason", "")) for e in errors if isinstance(e, dict)}
            except ValueError:
                reasons = set()
            if "bytesBilledLimitExceeded" in reasons or "billingTierLimitExceeded" in reasons:
                raise DirectReadFailure("warehouse_scan_budget_exceeded")
            if "accessDenied" in reasons or "forbidden" in reasons:
                raise DirectReadFailure("direct_query_role_denied")
            raise DirectReadFailure("direct_query_target_unavailable")
        try:
            payload = resp.json()
        except ValueError:
            raise DirectReadFailure("direct_query_result_shape") from None
        if not isinstance(payload, dict):
            raise DirectReadFailure("direct_query_result_shape")
        return payload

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
        """Compile SQL and run BigQuery dryRun=true to enforce scan-cost ceiling before billing."""
        project_id, base_url = self._check_target(target)
        compiled = compile_bigquery_query(
            query,
            view,
            project_id=project_id,
            allowed_columns=allowed_columns,
            parameters=parameters,
            tenant_value=tenant_value,
            principal_value=principal_value,
            limit=limit,
            offset=offset,
            max_bytes_billed=target.max_bytes_billed,
        )
        token = await self._bearer_token(target, deadline)
        body = {
            "configuration": {
                "dryRun": True,
                "query": {
                    "query": compiled.sql,
                    "useLegacySql": False,
                    "parameterMode": "NAMED",
                    "queryParameters": _serialize_bq_parameters(compiled.parameters),
                    "maximumBytesBilled": str(target.max_bytes_billed),
                },
            },
            "jobReference": {"location": target.region},
        }
        payload = await self._request(
            "POST",
            f"{base_url}/projects/{quote(project_id, safe='')}/jobs",
            target=target,
            token=token,
            deadline=deadline,
            json_body=body,
        )
        stats = payload.get("statistics")
        if not isinstance(stats, dict):
            raise DirectReadFailure("warehouse_scan_budget_exceeded")
        raw_bytes = stats.get("totalBytesProcessed")
        if raw_bytes is None:
            query_stats = stats.get("query")
            if isinstance(query_stats, dict):
                raw_bytes = query_stats.get("totalBytesProcessed")
        if raw_bytes is None:
            raise DirectReadFailure("warehouse_scan_budget_exceeded")
        try:
            estimated_bytes = int(str(raw_bytes))
        except ValueError:
            raise DirectReadFailure("warehouse_scan_budget_exceeded") from None
        if estimated_bytes < 0 or estimated_bytes > target.max_bytes_billed:
            raise DirectReadFailure("warehouse_scan_budget_exceeded")

        return PreparedQuery(
            dialect=compiled.dialect,
            sql=compiled.sql,
            parameters=compiled.parameters,
            columns=compiled.columns,
            row_limit=compiled.row_limit,
            offset=compiled.offset,
            cost_estimate=QueryCostEstimate(
                estimated_bytes=estimated_bytes,
                max_bytes_allowed=target.max_bytes_billed,
                enforced=True,
            ),
        )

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
        """Execute a prepared, cost-checked query with hard maximumBytesBilled enforcement."""
        if prepared.dialect is not SqlDialect.BIGQUERY or not prepared.cost_estimate.enforced:
            raise DirectReadFailure("warehouse_scan_budget_exceeded")
        if (
            prepared.cost_estimate.estimated_bytes is None
            or prepared.cost_estimate.estimated_bytes > target.max_bytes_billed
        ):
            raise DirectReadFailure("warehouse_scan_budget_exceeded")

        project_id, base_url = self._check_target(target)
        token = await self._bearer_token(target, deadline)
        remaining_ms = max(1, int((deadline - asyncio.get_running_loop().time()) * 1000))
        labels = {"lumen_execution_id": execution_id.hex} if execution_id is not None else {}

        job_body: dict[str, Any] = {
            "configuration": {
                "dryRun": False,
                "jobTimeoutMs": str(remaining_ms),
                "labels": labels,
                "query": {
                    "query": prepared.sql,
                    "useLegacySql": False,
                    "parameterMode": "NAMED",
                    "queryParameters": _serialize_bq_parameters(prepared.parameters),
                    "maximumBytesBilled": str(target.max_bytes_billed),
                    "createDisposition": "CREATE_NEVER",
                    "writeDisposition": "WRITE_EMPTY",
                },
            },
            "jobReference": {"location": target.region},
        }
        job_resp = await self._request(
            "POST",
            f"{base_url}/projects/{quote(project_id, safe='')}/jobs",
            target=target,
            token=token,
            deadline=deadline,
            json_body=job_body,
        )
        job_ref = job_resp.get("jobReference")
        job_id = job_ref.get("jobId") if isinstance(job_ref, dict) else None
        if not isinstance(job_id, str) or not job_id:
            raise DirectReadFailure("direct_query_result_shape")

        location_param = quote(target.region, safe="")
        results_url = (
            f"{base_url}/projects/{quote(project_id, safe='')}/queries/"
            f"{quote(job_id, safe='')}?location={location_param}"
            f"&maxResults={prepared.row_limit + 1}"
        )
        try:
            while True:
                if check_running is not None:
                    await check_running()
                if asyncio.get_running_loop().time() >= deadline:
                    raise DirectReadFailure("direct_query_timeout")
                res = await self._request(
                    "GET",
                    results_url,
                    target=target,
                    token=token,
                    deadline=deadline,
                )
                if res.get("jobComplete") is True:
                    break
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        except BaseException:
            # Always attempt server-side cancellation when stopped, timed out, or errored.
            cancel_deadline = asyncio.get_running_loop().time() + 2.0
            try:
                await self.cancel(target=target, job_id=job_id, deadline=cancel_deadline)
            except Exception:  # noqa: BLE001 — preserve original error/cancellation
                pass
            raise

        return self._decode_results(res, prepared, target, job_id)

    @staticmethod
    def _decode_results(
        payload: dict[str, Any],
        prepared: PreparedQuery,
        target: DirectWarehouseTarget,
        job_id: str,
    ) -> WarehouseRowPage:
        schema_fields = payload.get("schema", {}).get("fields", [])
        if not isinstance(schema_fields, list):
            raise DirectReadFailure("direct_query_result_shape")
        field_names = [str(f.get("name", "")) for f in schema_fields if isinstance(f, dict)]
        expected_names = [col.name for col in prepared.columns]
        has_wide_flag = WIDE_FLAG in field_names
        if field_names[: len(expected_names)] != expected_names:
            raise DirectReadFailure("direct_query_result_shape")
        wide_idx = field_names.index(WIDE_FLAG) if has_wide_flag else None

        raw_rows = payload.get("rows") or []
        if not isinstance(raw_rows, list):
            raise DirectReadFailure("direct_query_result_shape")

        rows: list[tuple[Cell, ...]] = []
        size = 2
        has_more = False
        truncated = False
        occurred_at = datetime.now(UTC)

        for raw_row in raw_rows:
            cells_obj = raw_row.get("f") if isinstance(raw_row, dict) else None
            if not isinstance(cells_obj, list) or len(cells_obj) < len(prepared.columns):
                raise DirectReadFailure("direct_query_result_shape")
            if len(rows) == prepared.row_limit:
                has_more = True
                break
            if wide_idx is not None:
                wide_val = cells_obj[wide_idx].get("v")
                if wide_val in (True, "true", "TRUE", "1"):
                    truncated = True
                    break
            decoded = tuple(
                encode_warehouse_cell(
                    cells_obj[idx].get("v"),
                    col,
                    dialect=SqlDialect.BIGQUERY,
                )
                for idx, col in enumerate(prepared.columns)
            )
            size += len(json.dumps(decoded, ensure_ascii=False).encode()) + bool(rows)
            if size > target.max_bytes:
                truncated = True
                has_more = bool(rows)
                break
            rows.append(decoded)

        raw_processed = payload.get("totalBytesProcessed")
        bytes_processed = (
            int(str(raw_processed))
            if raw_processed is not None and str(raw_processed).isdigit()
            else prepared.cost_estimate.estimated_bytes
        )
        receipt = QueryExecutionReceipt(
            job_id=job_id,
            dialect=SqlDialect.BIGQUERY,
            occurred_at=occurred_at,
            bytes_processed=bytes_processed,
            bytes_billed=bytes_processed,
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
        """Issue true server-side BigQuery job cancellation."""
        if not job_id or "/" in job_id or ".." in job_id:
            return False
        project_id, base_url = self._check_target(target)
        token = await self._bearer_token(target, deadline)
        url = (
            f"{base_url}/projects/{quote(project_id, safe='')}/jobs/"
            f"{quote(job_id, safe='')}/cancel?location={quote(target.region, safe='')}"
        )
        await self._request("POST", url, target=target, token=token, deadline=deadline)
        return True

    async def describe(
        self,
        *,
        target: DirectWarehouseTarget,
        view: View,
        deadline: float,
    ) -> SchemaTableInfo:
        """Inspect BigQuery INFORMATION_SCHEMA.COLUMNS for the approved view."""
        project_id, base_url = self._check_target(target)
        token = await self._bearer_token(target, deadline)
        dataset = _bq_dataset(view.schema)
        sql = (
            "SELECT column_name, data_type, is_nullable "
            f"FROM {_bq_project(project_id)}.{dataset}.`INFORMATION_SCHEMA`.`COLUMNS` "
            "WHERE table_name = @table_name "
            "ORDER BY ordinal_position ASC LIMIT 256"
        )
        body = {
            "query": sql,
            "useLegacySql": False,
            "location": target.region,
            "parameterMode": "NAMED",
            "maximumBytesBilled": str(min(target.max_bytes_billed, _INFO_SCHEMA_MAX_BYTES)),
            "queryParameters": [
                {
                    "name": "table_name",
                    "parameterType": {"type": "STRING"},
                    "parameterValue": {"value": view.relation},
                }
            ],
        }
        payload = await self._request(
            "POST",
            f"{base_url}/projects/{quote(project_id, safe='')}/queries",
            target=target,
            token=token,
            deadline=deadline,
            json_body=body,
        )
        columns: list[SchemaColumnInfo] = []
        for raw_row in payload.get("rows") or []:
            cells = raw_row.get("f") if isinstance(raw_row, dict) else None
            if not isinstance(cells, list) or len(cells) < 3:
                continue
            col_name = str(cells[0].get("v") or "")
            raw_type = str(cells[1].get("v") or "").upper()
            base_type = raw_type.split("(")[0].strip()
            nullable = str(cells[2].get("v") or "YES").upper() != "NO"
            columns.append(
                SchemaColumnInfo(
                    name=col_name,
                    source_type=raw_type,
                    logical_kind=_BQ_TYPE_MAP.get(base_type),
                    nullable=nullable,
                )
            )
        return SchemaTableInfo(
            catalog=project_id,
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
        """Read-only zero-cost dry-run reachability check over verified TLS."""
        try:
            project_id, base_url = self._check_target(target)
            token = await self._bearer_token(target, deadline)
            body = {
                "configuration": {
                    "dryRun": True,
                    "query": {
                        "query": "SELECT 1",
                        "useLegacySql": False,
                        "maximumBytesBilled": str(_INFO_SCHEMA_MAX_BYTES),
                    },
                },
                "jobReference": {"location": target.region},
            }
            await self._request(
                "POST",
                f"{base_url}/projects/{quote(project_id, safe='')}/jobs",
                target=target,
                token=token,
                deadline=deadline,
                json_body=body,
            )
        except DirectReadFailure as exc:
            return WarehouseHealth(healthy=False, dialect=SqlDialect.BIGQUERY, detail=exc.reason)
        return WarehouseHealth(healthy=True, dialect=SqlDialect.BIGQUERY)


BIGQUERY_MANIFEST = QueryConnectorManifest(
    dialect=SqlDialect.BIGQUERY,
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
    factory=BigQueryConnector,
    supports_sync=False,
)

__all__ = [
    "BIGQUERY_MANIFEST",
    "BigQueryConnector",
    "bq_identifier",
    "compile_bigquery_query",
]

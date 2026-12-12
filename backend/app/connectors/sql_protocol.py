"""Dialect-agnostic QueryConnector protocol, read-only SQL guardrails, and SSRF-pinned HTTP."""

from __future__ import annotations

import asyncio
import ipaddress
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.connectors.postgres import Cell, DirectReadFailure
from app.connectors.postgres_network import approved_hostname
from app.connectors.postgres_sql import BoundValue, ResultColumn
from app.core.warehouse_settings import DirectWarehouseTarget
from app.domain.direct_query import (
    MAX_STATEMENT_LENGTH,
    ColumnType,
    QueryRejected,
    SelectQuery,
    View,
    parse_query,
)
from app.domain.warehouse_query import (
    QueryCapability,
    QueryCostEstimate,
    QueryExecutionReceipt,
    SchemaTableInfo,
    SqlDialect,
    WarehouseHealth,
)
from app.net.egress import (
    EgressBlockedError,
    is_blocked_ip,
    pin_url_to_ip,
    resolve_safe_ip_async,
)

# Cloud metadata & platform addresses blocked even when allow_private is enabled.
_PLATFORM_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("168.63.129.16/32"),
    ipaddress.ip_network("fd00:ec2::254/128"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::/128"),
)

_BIGQUERY_HOST_RE = re.compile(r"^(?:[a-z0-9-]+-)?bigquery\.googleapis\.com$")
_SNOWFLAKE_HOST_RE = re.compile(
    r"^[a-z0-9][a-z0-9_-]{0,127}(?:\.[a-z0-9-]+){0,3}\.snowflakecomputing\.com$"
)
_OAUTH2_GOOGLE_HOST = "oauth2.googleapis.com"

# Dialect-wide and warehouse-specific forbidden tokens / escape patterns.
# Even though `parse_query` is already a closed positive allowlist, explicit
# pre-classification guarantees clear, fail-closed rejection reasons and covers
# warehouse-specific escape syntax before any compiler runs (AC-N, INV-8).
_COMMENT_OR_SCRIPT_RE = re.compile(r"--|/\*|\*/|#|`|\$\$")
_DML_DDL_KEYWORDS = frozenset(
    {
        "insert",
        "update",
        "delete",
        "merge",
        "upsert",
        "drop",
        "create",
        "alter",
        "truncate",
        "replace",
        "grant",
        "revoke",
        "call",
        "exec",
        "execute",
        "begin",
        "commit",
        "rollback",
        "declare",
        "set",
        "copy",
        "export",
        "load",
        "put",
        "get",
        "remove",
        "list",
        "show",
        "describe",
        "use",
        "explain",
        "with",
        "union",
        "intersect",
        "except",
        "into",
        "temp",
        "temporary",
        "transient",
        "assert",
        "raise",
    }
)
_BIGQUERY_FORBIDDEN_RE = re.compile(
    r"\b(?:external_query|export\s+data|load\s+data|execute\s+immediate|"
    r"create\s+(?:or\s+replace\s+)?(?:temp|temporary)?\s*(?:table|view|function|procedure)|"
    r"ml\.\w+|bq\.\w+|remote\s+with\s+connection)\b",
    re.IGNORECASE,
)
_SNOWFLAKE_FORBIDDEN_RE = re.compile(
    r"\b(?:copy\s+into|execute\s+immediate|alter\s+session|use\s+(?:role|warehouse|database|schema)|"
    r"system\$\w+|result_scan|generator|flatten|lateral|stage|pipe|task|stream)\b",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_DECIMAL_RE = re.compile(r"-?[0-9]{1,32}(?:\.[0-9]{1,18})?")
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

_SNOWFLAKE_EPOCH_DATE = date(1970, 1, 1)

type AsyncHostResolver = Callable[[str], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class BoundParameter:
    """One typed bind parameter emitted by a dialect SQL compiler."""

    name: str
    kind: ColumnType
    value: BoundValue


@dataclass(frozen=True, slots=True)
class PreparedQuery:
    """Validated, re-emitted, cost-checked SQL ready for bounded execution."""

    dialect: SqlDialect
    sql: str
    parameters: tuple[BoundParameter, ...]
    columns: tuple[ResultColumn, ...]
    row_limit: int
    offset: int
    cost_estimate: QueryCostEstimate


@dataclass(frozen=True, slots=True)
class WarehouseRowPage:
    """Bounded result page plus execution receipt from a cloud warehouse."""

    rows: tuple[tuple[Cell, ...], ...]
    has_more: bool
    truncated: bool
    occurred_at: datetime
    receipt: QueryExecutionReceipt


@dataclass(frozen=True, slots=True)
class QueryConnectorManifest:
    """Explicit versioned capability manifest for a SQL QueryConnector (ADR-0037)."""

    dialect: SqlDialect
    version: str
    capabilities: frozenset[QueryCapability]
    factory: Callable[..., QueryConnector]
    supports_sync: bool = False


@runtime_checkable
class QueryConnector(Protocol):
    """Dialect-agnostic read-only analytical query boundary (ADR-0037, #1065)."""

    dialect: SqlDialect
    manifest: QueryConnectorManifest

    async def describe(
        self,
        *,
        target: DirectWarehouseTarget,
        view: View,
        deadline: float,
    ) -> SchemaTableInfo: ...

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
    ) -> PreparedQuery: ...

    async def execute(
        self,
        *,
        target: DirectWarehouseTarget,
        view: View,
        prepared: PreparedQuery,
        deadline: float,
        execution_id: UUID | None = None,
        check_running: Callable[[], Awaitable[None]] | None = None,
    ) -> WarehouseRowPage: ...

    async def cancel(
        self,
        *,
        target: DirectWarehouseTarget,
        job_id: str,
        deadline: float,
    ) -> bool: ...

    async def health(
        self,
        *,
        target: DirectWarehouseTarget,
        deadline: float,
    ) -> WarehouseHealth: ...


def validate_readonly_sql(sql: str, *, dialect: SqlDialect) -> SelectQuery:
    """Reject DML/DDL/scripting/escapes/multi-statements and parse into closed SelectQuery AST."""
    if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_STATEMENT_LENGTH:
        raise QueryRejected("invalid_query")
    if "\x00" in sql:
        raise QueryRejected("invalid_query")
    if _COMMENT_OR_SCRIPT_RE.search(sql) is not None:
        raise QueryRejected("forbidden_sql_construct")

    stripped = sql.strip()
    # Multi-statement check: at most one trailing semicolon is permitted.
    semicolon_count = stripped.count(";")
    if semicolon_count > 1 or (semicolon_count == 1 and not stripped.endswith(";")):
        raise QueryRejected("multi_statement_rejected")

    if dialect is SqlDialect.BIGQUERY and _BIGQUERY_FORBIDDEN_RE.search(stripped) is not None:
        raise QueryRejected("forbidden_sql_construct")
    if dialect is SqlDialect.SNOWFLAKE and _SNOWFLAKE_FORBIDDEN_RE.search(stripped) is not None:
        raise QueryRejected("forbidden_sql_construct")

    words = {match.group(0).lower() for match in _WORD_RE.finditer(stripped)}
    if words & _DML_DDL_KEYWORDS:
        raise QueryRejected("forbidden_sql_construct")

    return parse_query(stripped)


def validate_region_residency(
    region: str,
    *,
    dialect: SqlDialect,
    allowed_regions: Mapping[str, Sequence[str]] | None,
) -> None:
    """Enforce ADR-0033 regional residency allowlist fail-closed."""
    normalized = region.strip().lower()
    if not normalized or normalized == "global":
        raise DirectReadFailure("warehouse_region_denied")
    if not allowed_regions:
        return
    permitted = allowed_regions.get(dialect.value)
    if permitted is None:
        raise DirectReadFailure("warehouse_region_denied")
    if normalized not in {item.strip().lower() for item in permitted}:
        raise DirectReadFailure("warehouse_region_denied")


def typed_bind_value(kind: ColumnType, value: object) -> BoundValue:
    """Strictly validate and convert a caller bind parameter to its typed domain value."""
    try:
        if kind is ColumnType.TEXT and isinstance(value, str):
            if "\x00" not in value and len(value.encode()) <= 4096:
                return value
        elif kind is ColumnType.INTEGER and type(value) is int and -(2**63) <= value < 2**63:
            return value
        elif kind is ColumnType.BOOLEAN and isinstance(value, bool):
            return value
        elif kind is ColumnType.DECIMAL and isinstance(value, str) and _DECIMAL_RE.fullmatch(value):
            dec = Decimal(value)
            if dec.is_finite():
                return dec
        elif kind is ColumnType.DATE and isinstance(value, str) and _DATE_RE.fullmatch(value):
            return date.fromisoformat(value)
        elif kind is ColumnType.TIMESTAMP and isinstance(value, str) and len(value) <= 48:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None and "T" in value:
                return parsed.astimezone(UTC)
    except (ValueError, InvalidOperation, OverflowError):
        pass
    raise QueryRejected("invalid_parameter")


def encode_warehouse_cell(value: object, column: ResultColumn, *, dialect: SqlDialect) -> Cell:
    """Decode a warehouse JSON cell preserving 64-bit int, Decimal, UTC timestamp, and NULL."""
    if value is None:
        return None
    kind = column.kind
    if kind is ColumnType.TEXT:
        if isinstance(value, str):
            return value
        raise DirectReadFailure("direct_query_result_shape")

    if kind is ColumnType.INTEGER:
        if type(value) is int:
            parsed_int = value
        elif isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,20}", value.strip()):
            parsed_int = int(value.strip())
        else:
            raise DirectReadFailure("direct_query_result_shape")
        if not (-(2**63) <= parsed_int < 2**63):
            raise DirectReadFailure("direct_query_result_shape")
        return parsed_int

    if kind is ColumnType.BOOLEAN:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            low = value.strip().lower()
            if low in {"true", "1"}:
                return True
            if low in {"false", "0"}:
                return False
        raise DirectReadFailure("direct_query_result_shape")

    if kind is ColumnType.DECIMAL:
        if isinstance(value, bool):
            raise DirectReadFailure("direct_query_result_shape")
        if isinstance(value, Decimal):
            dec = value
        elif isinstance(value, str | int):
            try:
                dec = Decimal(str(value).strip())
            except InvalidOperation:
                raise DirectReadFailure("direct_query_result_shape") from None
        else:
            raise DirectReadFailure("direct_query_result_shape")
        if not dec.is_finite():
            raise DirectReadFailure("direct_query_result_shape")
        return str(dec)

    if kind is ColumnType.DATE:
        if type(value) is date:
            return value.isoformat()
        if isinstance(value, str):
            text = value.strip()
            if _DATE_RE.fullmatch(text):
                try:
                    return date.fromisoformat(text).isoformat()
                except ValueError:
                    raise DirectReadFailure("direct_query_result_shape") from None
            if dialect is SqlDialect.SNOWFLAKE and re.fullmatch(r"-?[0-9]{1,7}", text):
                return (_SNOWFLAKE_EPOCH_DATE + timedelta(days=int(text))).isoformat()
        raise DirectReadFailure("direct_query_result_shape")

    if kind is ColumnType.TIMESTAMP:
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value.astimezone(UTC).isoformat()
        if isinstance(value, str):
            text = value.strip()
            # Handle ISO-8601 with timezone (including trailing 'Z').
            if "T" in text or (" " in text and ("+" in text or text.endswith("Z"))):
                try:
                    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
                    dt = datetime.fromisoformat(iso)
                    if dt.tzinfo is not None:
                        return dt.astimezone(UTC).isoformat()
                except ValueError:
                    pass
            # BigQuery REST returns epoch seconds as decimal string (e.g. "1704067200.123456").
            # Snowflake SQL API may return "<epoch>.<frac> <tz_offset_minutes>".
            epoch_token = text.split()[0] if dialect is SqlDialect.SNOWFLAKE else text
            try:
                epoch_dec = Decimal(epoch_token)
                if not epoch_dec.is_finite():
                    raise DirectReadFailure("direct_query_result_shape")
                seconds = int(epoch_dec)
                microseconds = int((epoch_dec - seconds) * Decimal(1_000_000))
                if microseconds < 0:
                    seconds -= 1
                    microseconds += 1_000_000
                dt = datetime.fromtimestamp(seconds, tz=UTC).replace(microsecond=microseconds)
                return dt.isoformat()
            except (InvalidOperation, ValueError, OverflowError, OSError):
                raise DirectReadFailure("direct_query_result_shape") from None
        raise DirectReadFailure("direct_query_result_shape")

    raise DirectReadFailure("direct_query_result_shape")


def validate_warehouse_endpoint(
    url: str,
    *,
    dialect: SqlDialect,
    expected_account: str | None = None,
    allowed_hosts: frozenset[str] | None = None,
    blocked_hosts: frozenset[str] = frozenset(),
) -> tuple[str, str, int]:
    """Validate an outbound cloud warehouse URL against SSRF and host allowlists.

    Returns ``(normalized_url, hostname, port)`` or raises ``DirectReadFailure``.
    """
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise DirectReadFailure("warehouse_egress_denied")

    raw_host = parsed.hostname.rstrip(".").lower()
    # Reject raw IP literals unconditionally (TLS SNI + FQDN pinning required).
    try:
        ipaddress.ip_address(raw_host)
    except ValueError:
        pass
    else:
        raise DirectReadFailure("warehouse_egress_denied")

    try:
        host = approved_hostname(raw_host)
    except ValueError:
        raise DirectReadFailure("warehouse_egress_denied") from None

    if host in blocked_hosts or host in {"localhost", "metadata.google.internal"}:
        raise DirectReadFailure("warehouse_egress_denied")

    if allowed_hosts is not None:
        if host not in allowed_hosts:
            raise DirectReadFailure("warehouse_egress_denied")
    elif dialect is SqlDialect.BIGQUERY:
        if _BIGQUERY_HOST_RE.fullmatch(host) is None and host != _OAUTH2_GOOGLE_HOST:
            raise DirectReadFailure("warehouse_egress_denied")
    elif dialect is SqlDialect.SNOWFLAKE:
        if _SNOWFLAKE_HOST_RE.fullmatch(host) is None:
            raise DirectReadFailure("warehouse_egress_denied")
        if expected_account is not None:
            acct = expected_account.replace("_", "-").lower()
            if not (host == f"{acct}.snowflakecomputing.com" or host.startswith(f"{acct}.")):
                raise DirectReadFailure("warehouse_egress_denied")
    else:
        raise DirectReadFailure("warehouse_egress_denied")

    port = parsed.port or 443
    if not 1 <= port <= 65535:
        raise DirectReadFailure("warehouse_egress_denied")
    return url, host, port


async def _resolve_and_pin_host(
    host: str,
    *,
    allow_private: bool,
    resolver: AsyncHostResolver | None,
) -> str:
    """Resolve ``host`` via resolve-all/reject-any and verify the IP is permitted."""
    try:
        if resolver is not None:
            safe_ip = await resolver(host)
        else:
            safe_ip = await resolve_safe_ip_async(host)
        parsed_ip = ipaddress.ip_address(safe_ip)
    except (EgressBlockedError, ValueError, OSError):
        raise DirectReadFailure("warehouse_egress_denied") from None

    if isinstance(parsed_ip, ipaddress.IPv6Address) and parsed_ip.ipv4_mapped is not None:
        parsed_ip = parsed_ip.ipv4_mapped

    # Platform metadata, loopback, and unspecified addresses are NEVER permitted.
    if any(parsed_ip in net for net in _PLATFORM_NETWORKS):
        raise DirectReadFailure("warehouse_egress_denied")

    if not allow_private and is_blocked_ip(parsed_ip):
        raise DirectReadFailure("warehouse_egress_denied")
    return str(parsed_ip)


async def pinned_https_request(
    method: str,
    url: str,
    *,
    dialect: SqlDialect,
    headers: Mapping[str, str],
    deadline: float,
    json_body: Mapping[str, Any] | None = None,
    data_body: Mapping[str, str] | None = None,
    expected_account: str | None = None,
    allowed_hosts: frozenset[str] | None = None,
    blocked_hosts: frozenset[str] = frozenset(),
    allow_private: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: AsyncHostResolver | None = None,
) -> httpx.Response:
    """Perform a single SSRF-validated, IP-pinned, redirect-free HTTPS request."""
    _, host, port = validate_warehouse_endpoint(
        url,
        dialect=dialect,
        expected_account=expected_account,
        allowed_hosts=allowed_hosts,
        blocked_hosts=blocked_hosts,
    )
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise DirectReadFailure("direct_query_timeout")

    req_headers = dict(headers)
    if transport is not None:
        # Hermetic test transport: endpoint/host/scheme validation already ran above.
        # If a custom resolver is also supplied in a test, exercise IP validation too.
        if resolver is not None:
            await _resolve_and_pin_host(host, allow_private=allow_private, resolver=resolver)
        target_url = url
        extensions: dict[str, object] = {}
    else:
        safe_ip = await _resolve_and_pin_host(host, allow_private=allow_private, resolver=resolver)
        target_url = pin_url_to_ip(url, safe_ip)
        host_header = host if port == 443 else f"{host}:{port}"
        req_headers["Host"] = host_header
        extensions = {"sni_hostname": host}

    timeout = httpx.Timeout(remaining, connect=min(remaining, 5.0))
    try:
        async with asyncio.timeout_at(deadline):
            async with httpx.AsyncClient(
                transport=transport,
                follow_redirects=False,
                trust_env=False,
                verify=True,
                timeout=timeout,
            ) as client:
                response = await client.request(
                    method,
                    target_url,
                    headers=req_headers,
                    json=json_body,
                    data=data_body,
                    extensions=extensions or None,
                )
    except (TimeoutError, httpx.TimeoutException):
        raise DirectReadFailure("direct_query_timeout") from None
    except httpx.HTTPError:
        raise DirectReadFailure("direct_query_target_unavailable") from None

    # Redirects are never followed across warehouse boundaries (ADR-0037).
    if 300 <= response.status_code < 400:
        raise DirectReadFailure("warehouse_egress_denied")
    return response


__all__ = [
    "AsyncHostResolver",
    "BoundParameter",
    "PreparedQuery",
    "QueryConnector",
    "QueryConnectorManifest",
    "WarehouseRowPage",
    "encode_warehouse_cell",
    "pinned_https_request",
    "typed_bind_value",
    "validate_readonly_sql",
    "validate_region_residency",
    "validate_warehouse_endpoint",
]

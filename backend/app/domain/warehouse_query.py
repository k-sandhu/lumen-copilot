"""Pure domain types for governed cloud data-warehouse SQL queries (ADR-0037, #1065)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.domain.direct_query import ColumnType


class SqlDialect(StrEnum):
    """Supported governed SQL query dialects."""

    POSTGRES = "postgres"
    BIGQUERY = "bigquery"
    SNOWFLAKE = "snowflake"


class WarehouseAuthMode(StrEnum):
    """Supported credential modes for cloud data warehouses."""

    OAUTH_BEARER = "oauth_bearer"
    SERVICE_ACCOUNT_JSON = "service_account_json"
    KEY_PAIR_JWT = "key_pair_jwt"
    PAT = "pat"


class QueryCapability(StrEnum):
    """Explicit capabilities declared by a QueryConnector manifest (ADR-0037)."""

    DESCRIBE = "describe"
    PREPARE = "prepare"
    EXECUTE = "execute"
    CANCEL = "cancel"
    HEALTH = "health"
    SCAN_COST_ESTIMATE = "scan_cost_estimate"


@dataclass(frozen=True, slots=True)
class QueryCostEstimate:
    """Pre-flight scan cost estimate enforced before execution."""

    estimated_bytes: int | None
    max_bytes_allowed: int | None
    estimated_partitions: int | None = None
    max_partitions_allowed: int | None = None
    enforced: bool = True


@dataclass(frozen=True, slots=True)
class QueryExecutionReceipt:
    """Authoritative execution receipt returned by a warehouse adapter."""

    job_id: str
    dialect: SqlDialect
    occurred_at: datetime
    bytes_processed: int | None = None
    bytes_billed: int | None = None
    partitions_scanned: int | None = None


@dataclass(frozen=True, slots=True)
class SchemaColumnInfo:
    """One column returned from warehouse INFORMATION_SCHEMA introspection."""

    name: str
    source_type: str
    logical_kind: ColumnType | None
    nullable: bool


@dataclass(frozen=True, slots=True)
class SchemaTableInfo:
    """Schema introspection metadata for a single warehouse view/relation."""

    catalog: str
    schema: str
    name: str
    columns: tuple[SchemaColumnInfo, ...]


@dataclass(frozen=True, slots=True)
class WarehouseHealth:
    """Read-only reachability probe result for a warehouse target."""

    healthy: bool
    dialect: SqlDialect
    detail: str | None = None


__all__ = [
    "QueryCapability",
    "QueryCostEstimate",
    "QueryExecutionReceipt",
    "SchemaColumnInfo",
    "SchemaTableInfo",
    "SqlDialect",
    "WarehouseAuthMode",
    "WarehouseHealth",
]

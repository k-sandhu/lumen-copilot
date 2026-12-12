"""Operator-owned configuration for governed cloud data-warehouse targets (#1065)."""

from __future__ import annotations

import ipaddress
import re
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, model_validator

from app.core.direct_postgres_settings import DirectViewSetting
from app.domain.warehouse_query import SqlDialect, WarehouseAuthMode

_LogicalName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
_PhysicalName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")]
_SourcePrincipal = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_RegionName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
_GcpProjectId = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_BigQueryDataset = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,1023}$")
_SnowflakeAccount = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_SnowflakeIdent = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,127}$")

PRIVILEGED_SNOWFLAKE_ROLES = frozenset(
    {
        "ACCOUNTADMIN",
        "ORGADMIN",
        "SECURITYADMIN",
        "SYSADMIN",
        "USERADMIN",
        "GLOBALORGADMIN",
    }
)

BIGQUERY_AUTH_MODES = frozenset(
    {WarehouseAuthMode.OAUTH_BEARER, WarehouseAuthMode.SERVICE_ACCOUNT_JSON}
)
SNOWFLAKE_AUTH_MODES = frozenset(
    {WarehouseAuthMode.KEY_PAIR_JWT, WarehouseAuthMode.OAUTH_BEARER, WarehouseAuthMode.PAT}
)

SnowflakeWarehouseSize = Literal["X-SMALL", "SMALL", "MEDIUM", "LARGE"]


class _OperatorModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class DirectWarehouseTarget(_OperatorModel):
    """Operator-owned read-only cloud warehouse target (BigQuery or Snowflake)."""

    alias: _LogicalName
    dialect: Literal["bigquery", "snowflake"]
    enabled: bool = False
    generation: int = Field(ge=1)
    tenant_id: UUID
    region: _RegionName
    endpoint_url: str | None = Field(default=None, max_length=512)
    auth_mode: WarehouseAuthMode
    secret_ref: UUID | None = Field(default=None, repr=False)
    credential: SecretStr | None = Field(default=None, repr=False)
    allow_private: bool = False

    # BigQuery-specific fields
    project_id: str | None = None
    dataset_id: str | None = None
    max_bytes_billed: int = Field(default=100_000_000, ge=10_485_760, le=100_000_000_000)

    # Snowflake-specific fields
    account: str | None = None
    warehouse: str | None = None
    database: str | None = None
    schema_name: str | None = Field(default=None, alias="schema")
    role: str | None = None
    username: str | None = None
    max_warehouse_size: SnowflakeWarehouseSize = "MEDIUM"
    max_bytes_scanned: int = Field(default=1_000_000_000, ge=1_048_576, le=100_000_000_000)
    max_partitions_scanned: int = Field(default=1000, ge=1, le=100_000)

    # Shared governance controls (parity with DirectPostgresTarget)
    source_principals: dict[UUID, _SourcePrincipal] = Field(min_length=1, max_length=10_000)
    views: tuple[DirectViewSetting, ...] = Field(min_length=1, max_length=100)
    max_concurrency: int = Field(default=4, ge=1, le=16)
    max_daily: int = Field(default=5000, ge=1, le=100000)
    max_queue: int = Field(default=8, ge=0, le=64)
    timeout_seconds: float = Field(default=15, gt=0, le=30)
    max_rows: int = Field(default=20, ge=1, le=100)
    max_bytes: int = Field(default=64_000, ge=512, le=512_000)

    @property
    def sql_dialect(self) -> SqlDialect:
        return SqlDialect(self.dialect)

    @model_validator(mode="after")
    def _validate_target(self) -> Self:
        if self.region.lower() == "global":
            raise ValueError("Cloud warehouse region must be explicit; 'global' is forbidden.")
        if self.secret_ref is None and (
            self.credential is None or not self.credential.get_secret_value().strip()
        ):
            raise ValueError("Warehouse target requires a vault secret_ref or credential.")
        if self.endpoint_url is not None:
            parsed = urlsplit(self.endpoint_url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("Warehouse endpoint_url must be a clean HTTPS origin.")
            try:
                ipaddress.ip_address(parsed.hostname)
            except ValueError:
                pass
            else:
                raise ValueError("Warehouse endpoint_url must use a verified hostname, not an IP.")

        if len({view.alias for view in self.views}) != len(self.views):
            raise ValueError("Warehouse view aliases must be unique.")
        if any(
            "\x00" in principal or not principal.strip()
            for principal in self.source_principals.values()
        ):
            raise ValueError("Warehouse source identity is invalid.")
        if len(set(self.source_principals.values())) != len(self.source_principals):
            raise ValueError("Warehouse source identities must map to distinct users.")

        if self.dialect == "bigquery":
            if self.auth_mode not in BIGQUERY_AUTH_MODES:
                raise ValueError("Unsupported BigQuery auth_mode.")
            if not self.project_id or _GcpProjectId.fullmatch(self.project_id) is None:
                raise ValueError("BigQuery target requires a valid GCP project_id.")
            if not self.dataset_id or _BigQueryDataset.fullmatch(self.dataset_id) is None:
                raise ValueError("BigQuery target requires a valid dataset_id.")
        elif self.dialect == "snowflake":
            if self.auth_mode not in SNOWFLAKE_AUTH_MODES:
                raise ValueError("Unsupported Snowflake auth_mode.")
            if not self.account or _SnowflakeAccount.fullmatch(self.account) is None:
                raise ValueError("Snowflake target requires a valid account identifier.")
            if not self.warehouse or _SnowflakeIdent.fullmatch(self.warehouse) is None:
                raise ValueError("Snowflake target requires a valid warehouse identifier.")
            if not self.database or _SnowflakeIdent.fullmatch(self.database) is None:
                raise ValueError("Snowflake target requires a valid database identifier.")
            if not self.role or _SnowflakeIdent.fullmatch(self.role) is None:
                raise ValueError("Snowflake target requires an explicit read-only role.")
            if self.role.upper() in PRIVILEGED_SNOWFLAKE_ROLES:
                raise ValueError("Privileged Snowflake administrative roles are forbidden.")
            if self.schema_name is not None and _SnowflakeIdent.fullmatch(self.schema_name) is None:
                raise ValueError("Snowflake schema identifier is invalid.")
            if self.auth_mode is WarehouseAuthMode.KEY_PAIR_JWT and (
                not self.username or _SnowflakeIdent.fullmatch(self.username) is None
            ):
                raise ValueError("Snowflake key_pair_jwt auth requires a valid username.")
        return self


__all__ = [
    "BIGQUERY_AUTH_MODES",
    "PRIVILEGED_SNOWFLAKE_ROLES",
    "SNOWFLAKE_AUTH_MODES",
    "DirectWarehouseTarget",
    "SnowflakeWarehouseSize",
]

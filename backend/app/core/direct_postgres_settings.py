"""Operator-owned configuration for the direct PostgreSQL boundary."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    IPvAnyAddress,
    IPvAnyNetwork,
    SecretStr,
    StringConstraints,
    model_validator,
)

from app.domain.direct_query import Column, ColumnType, View

_LogicalName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
_PhysicalName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")]
_SourcePrincipal = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_Hostname = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


class _OperatorModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class DirectColumnSetting(_OperatorModel):
    alias: _LogicalName
    physical: _PhysicalName
    kind: ColumnType
    filterable: bool = False
    orderable: bool = False
    aggregatable: bool = False
    unit: str | None = Field(default=None, min_length=1, max_length=32)
    precision: int | None = Field(default=None, ge=0, le=38)
    selectable: bool = True
    discoverable: bool = True
    groupable: bool | None = None

    def column(self) -> Column:
        return Column(
            self.alias,
            self.physical,
            self.kind,
            self.filterable,
            self.orderable,
            self.aggregatable,
            self.unit,
            self.precision,
            self.selectable,
            self.groupable,
        )


class DirectViewGrant(_OperatorModel):
    users: frozenset[UUID] = frozenset()
    groups: frozenset[UUID] = frozenset()
    columns: frozenset[_LogicalName] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def _validate_subjects(self) -> Self:
        if not (self.users or self.groups):
            raise ValueError("A direct view grant needs explicit users or groups.")
        return self


class DirectViewSetting(_OperatorModel):
    alias: _LogicalName
    schema_name: _PhysicalName = Field(alias="schema")
    relation: _PhysicalName
    tenant_column: _PhysicalName
    principal_column: _PhysicalName
    page_key: _PhysicalName
    display_timezone: str = Field(default="UTC", min_length=1, max_length=60)
    columns: tuple[DirectColumnSetting, ...] = Field(min_length=1, max_length=32)
    grants: tuple[DirectViewGrant, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def _validate_policy(self) -> Self:
        aliases = {column.alias for column in self.columns}
        physical = {column.physical for column in self.columns}
        guards = {self.tenant_column, self.principal_column}
        if len(aliases) != len(self.columns) or len(physical) != len(self.columns):
            raise ValueError("Direct view columns must be unique.")
        if len(guards) != 2 or physical & guards or self.page_key in guards:
            raise ValueError("Direct view scope columns must be private and distinct.")
        if any(not grant.columns <= aliases for grant in self.grants):
            raise ValueError("Direct view grant includes an unknown column.")
        try:
            ZoneInfo(self.display_timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Direct view display timezone is invalid.") from None
        return self

    def view(self) -> View:
        return View(
            self.alias,
            self.schema_name,
            self.relation,
            self.tenant_column,
            self.principal_column,
            self.page_key,
            tuple(column.column() for column in self.columns),
        )


class ManagedCatalogBoundary(_OperatorModel):
    """Endpoint pin and independently verified physical metadata for a managed source."""

    pinned_ip: IPvAnyAddress
    allow_networks: tuple[IPvAnyNetwork, ...] = Field(min_length=1)
    deny_networks: tuple[IPvAnyNetwork, ...] = Field(min_length=1)
    allow_private: bool = False
    views: tuple[DirectViewSetting, ...] = Field(min_length=1)
    fingerprint: str | None = Field(default=None, min_length=64, max_length=64)
    source_id: UUID | None = None
    revision: int | None = Field(default=None, ge=1)


class QueryCeiling(_OperatorModel):
    concurrency: int = Field(default=2, ge=1, le=64)
    queue: int = Field(default=4, ge=0, le=128)
    timeout_seconds: float = Field(default=30, gt=0, le=30)
    rows: int = Field(default=100, ge=1, le=100)
    max_bytes: int = Field(default=512000, ge=512, le=512000)


class DirectPostgresTarget(_OperatorModel):
    alias: _LogicalName
    enabled: bool = False
    generation: int = Field(ge=1)
    tenant_id: UUID
    host: str
    port: int = Field(ge=1, le=65535)
    database: _PhysicalName
    role: _PhysicalName
    password: SecretStr
    managed_catalog: ManagedCatalogBoundary | None = Field(default=None, repr=False)
    ca_file: Path | None = None
    source_principals: dict[UUID, _SourcePrincipal] = Field(min_length=1, max_length=10_000)
    views: tuple[DirectViewSetting, ...] = Field(min_length=1, max_length=100)
    max_concurrency: int = Field(default=4, ge=1, le=16)
    max_daily: int = Field(default=5000, ge=1, le=100000)
    max_queue: int = Field(default=8, ge=0, le=64)
    timeout_seconds: float = Field(default=5, gt=0, le=30)
    max_rows: int = Field(default=20, ge=1, le=100)
    max_bytes: int = Field(default=64_000, ge=512, le=512_000)

    @model_validator(mode="after")
    def _validate_target(self) -> Self:
        if not _Hostname.fullmatch(self.host) or any(
            not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
            for label in self.host.split(".")
        ):
            raise ValueError("Direct PostgreSQL target host is invalid.")
        if not self.password.get_secret_value():
            raise ValueError("Direct PostgreSQL target password is missing.")
        if self.ca_file is not None and not self.ca_file.is_absolute():
            raise ValueError("Direct PostgreSQL CA file must have an absolute path.")
        if len({view.alias for view in self.views}) != len(self.views):
            raise ValueError("Direct PostgreSQL view aliases must be unique.")
        if any(
            "\x00" in principal or not principal.strip()
            for principal in self.source_principals.values()
        ):
            raise ValueError("Direct PostgreSQL source identity is invalid.")
        if len(set(self.source_principals.values())) != len(self.source_principals):
            raise ValueError("Direct PostgreSQL source identities must map to distinct users.")
        return self

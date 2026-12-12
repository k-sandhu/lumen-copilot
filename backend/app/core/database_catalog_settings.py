"""Operator-controlled PostgreSQL catalog envelopes (spec 0051)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Self
from uuid import UUID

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

from app.core.direct_postgres_settings import (
    DirectColumnSetting,
    DirectPostgresTarget,
    DirectViewGrant,
    DirectViewSetting,
    ManagedCatalogBoundary,
)

CatalogAlias = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
_Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z_][a-zA-Z_0-9]{0,62}$")]
_Subject = Annotated[str, StringConstraints(min_length=1, max_length=255)]


class CatalogOperatorColumn(DirectColumnSetting):
    discoverable: bool = True
    selectable: bool = True
    groupable: bool = False
    model_visible: bool = False
    export_allowed: bool = False

    def allowed_operations(self) -> dict[str, bool | str]:
        return {
            "discoverable": self.discoverable,
            "selectable": self.selectable,
            "filterable": self.filterable,
            "groupable": self.groupable,
            "sortable": self.orderable,
            "model_visible": self.model_visible,
            "export_policy": "allow" if self.export_allowed else "deny",
        }


class CatalogOperatorView(DirectViewSetting):
    columns: tuple[CatalogOperatorColumn, ...] = Field(min_length=1, max_length=32)
    grants: tuple[DirectViewGrant, ...] = Field(default=(), max_length=100)


class DatabaseCatalogPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    policy_alias: CatalogAlias
    label: str = Field(min_length=1, max_length=100)
    tenant_id: UUID
    generation: int = Field(ge=1)
    host: str = Field(min_length=3, max_length=253)
    port: int = Field(ge=1, le=65535)
    database: _Identifier
    role: _Identifier
    secret_ref: UUID = Field(repr=False)
    ca_file: Path | None = Field(default=None, repr=False)
    pinned_ip: IPvAnyAddress = Field(repr=False)
    allow_networks: tuple[IPvAnyNetwork, ...] = Field(min_length=1, max_length=64, repr=False)
    deny_networks: tuple[IPvAnyNetwork, ...] = Field(min_length=1, max_length=256, repr=False)
    allow_private: bool = False
    activate_queries: bool = False
    views: tuple[CatalogOperatorView, ...] = Field(min_length=1, max_length=100, repr=False)
    source_principals: dict[UUID, _Subject] = Field(min_length=1, max_length=10000, repr=False)

    @model_validator(mode="after")
    def _scopes(self) -> Self:
        if self.ca_file is not None and not self.ca_file.is_absolute():
            raise ValueError("Database catalog trust material must use an absolute path.")
        if len({view.alias for view in self.views}) != len(self.views):
            raise ValueError("Database catalog views must have distinct aliases.")
        subjects = tuple(self.source_principals.values())
        if len(set(subjects)) != len(subjects) or any(
            "\x00" in subject or not subject.strip() for subject in subjects
        ):
            raise ValueError("Database source identities must be non-empty and distinct.")
        return self

    def target(
        self,
        password: str,
        *,
        fingerprint: str | None = None,
        source_id: UUID | None = None,
        revision: int | None = None,
        views: tuple[DirectViewSetting, ...] | None = None,
    ) -> DirectPostgresTarget:
        return DirectPostgresTarget(
            alias=self.policy_alias,
            enabled=True,
            generation=self.generation,
            tenant_id=self.tenant_id,
            host=self.host,
            port=self.port,
            database=self.database,
            role=self.role,
            password=SecretStr(password),
            ca_file=self.ca_file,
            source_principals=self.source_principals,
            views=self.views if views is None else views,
            managed_catalog=ManagedCatalogBoundary(
                pinned_ip=self.pinned_ip,
                allow_networks=self.allow_networks,
                deny_networks=self.deny_networks,
                allow_private=self.allow_private,
                views=self.views,
                fingerprint=fingerprint,
                source_id=source_id,
                revision=revision,
            ),
        )

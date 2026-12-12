"""Validated curation metadata and effective physical view restrictions."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime
from typing import Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.connectors.postgres_network import approved_hostname
from app.core.config import Settings
from app.core.database_catalog_settings import (
    CatalogAlias,
    CatalogOperatorView,
    DatabaseCatalogPolicy,
)
from app.core.direct_postgres_settings import (
    DirectColumnSetting,
    DirectViewGrant,
    DirectViewSetting,
)
from app.domain.direct_query import ColumnType, SelectQuery, View
from app.domain.entities import Secret


class _CatalogModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ColumnPolicy(_CatalogModel):
    discoverable: StrictBool
    selectable: StrictBool
    filterable: StrictBool
    groupable: StrictBool
    sortable: StrictBool
    model_visible: StrictBool
    export_policy: Literal["deny", "allow"]


class ColumnCuration(_CatalogModel):
    alias: CatalogAlias
    description: str = Field(min_length=1, max_length=1000)
    unit: str | None = Field(default=None, max_length=48)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    policy: ColumnPolicy


class ViewGrant(_CatalogModel):
    kind: Literal["user", "group"]
    subject_id: UUID
    columns: list[CatalogAlias] = Field(min_length=1, max_length=64)

    def direct_grant(self) -> DirectViewGrant:
        subjects = frozenset({self.subject_id})
        return DirectViewGrant(
            users=subjects if self.kind == "user" else frozenset(),
            groups=subjects if self.kind == "group" else frozenset(),
            columns=frozenset(self.columns),
        )


class CatalogExampleTemplate(_CatalogModel):
    query: SelectQuery
    parameter_types: dict[str, tuple[ColumnType, ...]]

    @classmethod
    def from_verified_query(cls, query: SelectQuery, view: View) -> Self:
        """Keep reusable logical nodes without the submitted bind names or values."""
        kinds = {column.alias: column.kind for column in view.columns}
        names: dict[str, str] = {}
        parameter_types: dict[str, set[ColumnType]] = {}
        predicates = []
        for predicate in query.predicates:
            if predicate.parameter is not None:
                name = names.setdefault(predicate.parameter, f"p{len(names) + 1}")
                parameter_types.setdefault(name, set()).add(kinds[predicate.column])
                predicate = replace(predicate, parameter=name)
            predicates.append(predicate)
        return cls(
            query=replace(query, predicates=tuple(predicates)),
            parameter_types={name: tuple(sorted(types)) for name, types in parameter_types.items()},
        )


class CatalogExample(_CatalogModel):
    id: UUID
    question: str = Field(min_length=1, max_length=2000)
    verified_at: datetime
    view_revision: int
    policy_generation: int = Field(ge=1)
    fingerprint: str = Field(min_length=64, max_length=64)
    template: CatalogExampleTemplate


class ViewCuration(_CatalogModel):
    description: str = Field(min_length=1, max_length=1000)
    columns: list[ColumnCuration] = Field(min_length=1, max_length=64)
    grants: list[ViewGrant] = Field(max_length=100)
    revision: int = Field(ge=1)
    examples: list[CatalogExample] = Field(default_factory=list, max_length=32)


class CatalogContents(_CatalogModel):
    views: dict[CatalogAlias, ViewCuration] = Field(default_factory=dict, max_length=100)


def credential_stamp(secret: Secret) -> str:
    """A rotation-sensitive digest of the encrypted credential, never its plaintext."""
    return hashlib.sha256(
        secret.nonce + secret.ciphertext + str(secret.key_version).encode()
    ).hexdigest()


def catalog_policies(settings: Settings, tenant: UUID) -> dict[str, DatabaseCatalogPolicy]:
    blocked = {
        (urlsplit(address).hostname or "").rstrip(".").lower()
        for address in (
            settings.database_url,
            settings.redis_url,
            settings.celery_broker_url,
            settings.celery_result_backend,
            settings.opensearch_url,
            settings.s3_endpoint_url,
        )
    }
    policies = {}
    for policy in settings.database_catalog_policies:
        if policy.tenant_id != tenant:
            continue
        try:
            host = approved_hostname(policy.host)
        except ValueError:
            continue
        if host not in blocked:
            policies[policy.policy_alias] = policy
    return policies


def effective_view(operator: CatalogOperatorView, edits: ViewCuration) -> DirectViewSetting:
    allowed = {column.alias: column for column in operator.columns}
    columns = tuple(
        DirectColumnSetting(
            alias=field.alias,
            physical=allowed[field.alias].physical,
            kind=allowed[field.alias].kind,
            filterable=field.policy.filterable and allowed[field.alias].filterable,
            orderable=field.policy.sortable and allowed[field.alias].orderable,
            groupable=field.policy.groupable and allowed[field.alias].groupable,
            selectable=field.policy.selectable and allowed[field.alias].selectable,
            discoverable=field.policy.discoverable and allowed[field.alias].discoverable,
            aggregatable=allowed[field.alias].aggregatable,
            unit=allowed[field.alias].unit,
            precision=allowed[field.alias].precision,
        )
        for field in edits.columns
    )
    return DirectViewSetting.model_construct(
        alias=operator.alias,
        schema_name=operator.schema_name,
        relation=operator.relation,
        tenant_column=operator.tenant_column,
        principal_column=operator.principal_column,
        page_key=operator.page_key,
        display_timezone=operator.display_timezone,
        columns=columns,
        grants=tuple(grant.direct_grant() for grant in edits.grants),
    )

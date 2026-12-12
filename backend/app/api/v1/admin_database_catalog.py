"""Tenant admin database catalog routes (spec 0051)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    SettingsDep,
    authenticated_denial_context,
    require_roles,
)
from app.api.v1.database import Alias, Key, Value, _until_disconnect
from app.domain.direct_query import ColumnType
from app.domain.entities import Role
from app.services.admin_catalog import AdminCatalog, build_admin_catalog

router = APIRouter(
    prefix="/admin/database-catalog",
    tags=["admin"],
    dependencies=[Depends(require_roles(Role.ADMIN))],
)

Revision = Annotated[int, Field(ge=1, le=9007199254740991)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Description = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
]
Unit = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
SecretRef = Annotated[UUID, Field(strict=False, json_schema_extra={"writeOnly": True})]
ViewAlias = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
SourceState = Literal["ready", "validated", "drifted", "disabled"]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class AdminDatabaseRevisionInput(_Body):
    revision: Revision


class AdminDatabaseConnectionInput(_Body):
    model_config = ConfigDict(json_schema_extra={"writeOnly": True})

    host: Annotated[str, Field(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9.-]+$")]
    port: int = Field(ge=1, le=65535)
    database: str = Field(min_length=1, max_length=63)
    tls_mode: Literal["verify-full"]


class AdminDatabaseSourceCreate(_Body):
    name: Name
    policy_alias: Alias
    connection: AdminDatabaseConnectionInput
    secret_ref: SecretRef


class AdminDatabaseSourceUpdate(AdminDatabaseRevisionInput):
    model_config = ConfigDict(
        json_schema_extra={
            "minProperties": 2,
            "dependentRequired": {"connection": ["secret_ref"], "secret_ref": ["connection"]},
        }
    )

    name: Name | None = None
    connection: AdminDatabaseConnectionInput | None = None
    secret_ref: SecretRef | None = None

    @model_validator(mode="after")
    def validate_update(self) -> Self:
        if self.model_fields_set == {"revision"}:
            raise ValueError("Supply an update.")
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Omit unused fields.")
        if (self.connection is None) != (self.secret_ref is None):
            raise ValueError("Supply the connection and credential reference together.")
        return self


class AdminDatabaseFieldPolicy(_Body):
    discoverable: bool
    selectable: bool
    filterable: bool
    groupable: bool
    sortable: bool
    model_visible: bool
    export_policy: Literal["deny", "allow"]


class AdminDatabaseFieldInput(_Body):
    alias: Alias
    description: Description
    unit: Unit | None
    currency: Currency | None
    policy: AdminDatabaseFieldPolicy


class AdminDatabaseGrant(_Body):
    kind: Literal["user", "group"]
    subject_id: Annotated[UUID, Field(strict=False)]
    columns: list[Alias] = Field(
        min_length=1, max_length=64, json_schema_extra={"uniqueItems": True}
    )

    @model_validator(mode="after")
    def unique_columns(self) -> Self:
        if len(self.columns) != len(set(self.columns)):
            raise ValueError("Each granted field must be unique.")
        return self


class AdminDatabaseViewInput(AdminDatabaseRevisionInput):
    description: Description
    columns: list[AdminDatabaseFieldInput] = Field(min_length=1, max_length=64)
    grants: list[AdminDatabaseGrant] = Field(max_length=100)


class AdminDatabaseExampleInput(AdminDatabaseRevisionInput):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]
    statement: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)
    ]
    parameters: dict[Key, Value] = Field(max_length=8, json_schema_extra={"writeOnly": True})


class AdminDatabasePolicy(_Output):
    policy_alias: Alias
    label: str


class AdminDatabasePolicies(_Output):
    items: list[AdminDatabasePolicy]


class AdminDatabaseSource(_Output):
    id: UUID
    name: str
    policy_alias: Alias
    state: SourceState
    revision: Revision
    validated_at: datetime | None
    query_available: bool


class AdminDatabaseSourcePage(_Output):
    items: list[AdminDatabaseSource] = Field(max_length=100)
    next_cursor: str | None


class AdminDatabaseField(_Output):
    alias: Alias
    label: str
    description: str | None
    kind: ColumnType
    unit: str | None
    currency: str | None
    policy: AdminDatabaseFieldPolicy
    allowed_policy: AdminDatabaseFieldPolicy


class AdminDatabaseExample(_Output):
    id: UUID
    question: str
    verified_at: datetime
    status: Literal["verified", "stale"]


class AdminDatabaseView(_Output):
    alias: Alias
    label: str
    description: str | None
    columns: list[AdminDatabaseField] = Field(max_length=64)
    grants: list[AdminDatabaseGrant] = Field(max_length=100)
    examples: list[AdminDatabaseExample] = Field(max_length=32)


class AdminDatabaseSourceDetail(_Output):
    source: AdminDatabaseSource
    views: list[AdminDatabaseView]


def _catalog_service(
    request: Request,
    principal: CurrentUser,
    tenant: CurrentTenant,
    settings: SettingsDep,
    session: DbSession,
    make_audit_sink: AuditSinkFactory,
) -> AdminCatalog:
    return build_admin_catalog(
        principal=principal,
        settings=settings,
        session=session,
        audit=make_audit_sink(tenant),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant, principal=principal, request=request
        ),
    )


Catalog = Annotated[AdminCatalog, Depends(_catalog_service)]


@router.get("/policies", operation_id="listAdminDatabasePolicies")
async def list_policies(service: Catalog) -> AdminDatabasePolicies:
    return AdminDatabasePolicies.model_validate(await service.list_policies())


@router.get("/sources", operation_id="listAdminDatabaseSources")
async def list_sources(
    service: Catalog,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
) -> AdminDatabaseSourcePage:
    return AdminDatabaseSourcePage.model_validate(
        await service.list_sources(limit=limit, cursor=cursor)
    )


@router.post("/sources", status_code=201, operation_id="createAdminDatabaseSource")
async def create_source(
    body: AdminDatabaseSourceCreate, service: Catalog
) -> AdminDatabaseSourceDetail:
    return AdminDatabaseSourceDetail.model_validate(
        await service.create_source(
            name=body.name,
            policy_alias=body.policy_alias,
            connection=body.connection.model_dump(),
            secret_ref=body.secret_ref,
        )
    )


@router.get("/sources/{source_id}", operation_id="getAdminDatabaseSource")
async def get_source(source_id: UUID, service: Catalog) -> AdminDatabaseSourceDetail:
    return AdminDatabaseSourceDetail.model_validate(await service.get_source(source_id=source_id))


@router.patch("/sources/{source_id}", operation_id="updateAdminDatabaseSource")
async def update_source(
    source_id: UUID, body: AdminDatabaseSourceUpdate, service: Catalog
) -> AdminDatabaseSourceDetail:
    return AdminDatabaseSourceDetail.model_validate(
        await service.update_source(
            source_id=source_id,
            revision=body.revision,
            name=body.name,
            connection=body.connection.model_dump() if body.connection is not None else None,
            secret_ref=body.secret_ref,
        )
    )


@router.post("/sources/{source_id}/validate", operation_id="validateAdminDatabaseSource")
async def validate_source(
    request: Request, source_id: UUID, body: AdminDatabaseRevisionInput, service: Catalog
) -> AdminDatabaseSourceDetail:
    result = await _until_disconnect(
        request, service.validate_source(source_id=source_id, revision=body.revision)
    )
    return AdminDatabaseSourceDetail.model_validate(result)


@router.post("/sources/{source_id}/disable", operation_id="disableAdminDatabaseSource")
async def disable_source(
    source_id: UUID, body: AdminDatabaseRevisionInput, service: Catalog
) -> AdminDatabaseSourceDetail:
    return AdminDatabaseSourceDetail.model_validate(
        await service.disable_source(source_id=source_id, revision=body.revision)
    )


@router.put("/sources/{source_id}/views/{view_alias}", operation_id="curateAdminDatabaseView")
async def curate_view(
    source_id: UUID, view_alias: ViewAlias, body: AdminDatabaseViewInput, service: Catalog
) -> AdminDatabaseSourceDetail:
    return AdminDatabaseSourceDetail.model_validate(
        await service.curate_view(
            source_id=source_id,
            view_alias=view_alias,
            revision=body.revision,
            description=body.description,
            columns=[column.model_dump() for column in body.columns],
            grants=[grant.model_dump() for grant in body.grants],
        )
    )


@router.post(
    "/sources/{source_id}/views/{view_alias}/examples/verify",
    operation_id="verifyAdminDatabaseExample",
)
async def verify_example(
    source_id: UUID, view_alias: ViewAlias, body: AdminDatabaseExampleInput, service: Catalog
) -> AdminDatabaseSourceDetail:
    return AdminDatabaseSourceDetail.model_validate(
        await service.verify_example(
            source_id=source_id,
            view_alias=view_alias,
            revision=body.revision,
            question=body.question,
            statement=body.statement,
            parameters=body.parameters,
        )
    )

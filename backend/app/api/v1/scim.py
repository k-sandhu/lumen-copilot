"""SCIM 2.0 provisioning and admin bearer-token routes (ADR-0043 §6, Issue #1112).

Auto-discovered by ``app.api.v1`` (ADR-0008 §3) via the module-level ``router``:

* **Admin SCIM token management** (``/api/v1/admin/scim-tokens``):
  Admin-only (``require_roles(Role.ADMIN)``, INV-5), tenant-scoped via
  ``CurrentTenant`` (INV-1), durable denials via ``PermissionDeniedContext``.
  Returns ``application/json`` (and ``application/problem+json`` on errors).
* **SCIM 2.0 protocol surface** (``/api/v1/scim/v2/*``):
  Authenticated exclusively by per-tenant SCIM bearer tokens via
  ``CurrentScimPrincipal`` (strictly separated from user JWTs, INV-4).
  Emits RFC 7643/7644 ``application/scim+json`` responses (``User``, ``Group``,
  ``ListResponse``, ``ServiceProviderConfig``, ``Schemas``, ``ResourceTypes``;
  errors rendered as ``urn:ietf:params:scim:api:messages:2.0:Error`` by the
  app-level handler).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.deps import (
    AuditSinkFactory,
    CurrentScimPrincipal,
    CurrentTenant,
    CurrentUser,
    DbSession,
    authenticated_denial_context,
    extract_request_id,
    require_roles,
)
from app.core.errors import NotFoundError
from app.domain.entities import Group, Role, ScimToken, User
from app.services.scim_service import (
    MAX_SCIM_TOKEN_NAME_LENGTH,
    ScimService,
    ScimTokenService,
)

SCIM_CONTENT_TYPE = "application/scim+json"
SCIM_SCHEMA_USER = "urn:ietf:params:scim:schemas:core:2.0:User"
SCIM_SCHEMA_GROUP = "urn:ietf:params:scim:schemas:core:2.0:Group"
SCIM_SCHEMA_LIST_RESPONSE = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCIM_SCHEMA_PATCH_OP = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
SCIM_SCHEMA_ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
SCIM_SCHEMA_SP_CONFIG = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"
SCIM_SCHEMA_RESOURCE_TYPE = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"
SCIM_SCHEMA_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Schema"

router = APIRouter()

_admin_router = APIRouter(
    prefix="/admin/scim-tokens",
    tags=["admin"],
    dependencies=[Depends(require_roles(Role.ADMIN))],
)

_scim_router = APIRouter(
    prefix="/scim/v2",
    tags=["scim"],
)


# ---------------------------------------------------------------------------
# Admin SCIM Token Wire Models & Routes (/api/v1/admin/scim-tokens)
# ---------------------------------------------------------------------------


class ScimTokenCreateRequest(BaseModel):
    """Mint a per-tenant SCIM 2.0 bearer token."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=MAX_SCIM_TOKEN_NAME_LENGTH)
    expires_at: datetime | None = None


class ScimTokenResponse(BaseModel):
    """Storage-safe SCIM token metadata (never includes raw token or hash)."""

    model_config = {"extra": "forbid"}

    id: UUID
    name: str
    token_prefix: str
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime


class ScimTokenCreatedResponse(ScimTokenResponse):
    """One-time creation response carrying the raw bearer token secret."""

    token: str


class ScimTokenListResponse(BaseModel):
    model_config = {"extra": "forbid"}

    items: list[ScimTokenResponse]


def _to_token_response(token: ScimToken) -> ScimTokenResponse:
    return ScimTokenResponse(
        id=token.id,
        name=token.name,
        token_prefix=token.token_prefix,
        expires_at=token.expires_at,
        revoked_at=token.revoked_at,
        last_used_at=token.last_used_at,
        created_at=token.created_at,
    )


def _build_token_service(
    *,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    request: Request,
) -> ScimTokenService:
    return ScimTokenService(
        session,
        tenant_id=tenant_id,
        actor_id=principal.user_id,
        roles=principal.roles,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink,
            tenant_id=tenant_id,
            principal=principal,
            request=request,
        ),
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )


@_admin_router.get("", response_model=ScimTokenListResponse)
async def list_scim_tokens(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> ScimTokenListResponse:
    """List per-tenant SCIM tokens (metadata only; never returns raw tokens)."""
    service = _build_token_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    tokens = await service.list_tokens()
    return ScimTokenListResponse(items=[_to_token_response(t) for t in tokens])


@_admin_router.post(
    "", response_model=ScimTokenCreatedResponse, status_code=status.HTTP_201_CREATED
)
async def create_scim_token(
    payload: ScimTokenCreateRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> ScimTokenCreatedResponse:
    """Mint a per-tenant SCIM bearer token; the raw token is shown once."""
    service = _build_token_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    record, raw_token = await service.create_token(
        name=payload.name,
        expires_at=payload.expires_at,
    )
    await session.commit()
    return ScimTokenCreatedResponse(
        id=record.id,
        name=record.name,
        token_prefix=record.token_prefix,
        expires_at=record.expires_at,
        revoked_at=record.revoked_at,
        last_used_at=record.last_used_at,
        created_at=record.created_at,
        token=raw_token,
    )


@_admin_router.get("/{token_id}", response_model=ScimTokenResponse)
async def get_scim_token(
    token_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> ScimTokenResponse:
    """Fetch one SCIM token's metadata (cross-tenant → 404, INV-1)."""
    service = _build_token_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    record = await service.get_token(token_id)
    return _to_token_response(record)


@_admin_router.delete("/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_scim_token(
    token_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> Response:
    """Immediately revoke a SCIM bearer token (cross-tenant → 404, INV-1)."""
    service = _build_token_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    await service.revoke_token(token_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# SCIM 2.0 Wire Models, Serialization & Routes (/api/v1/scim/v2/*)
# ---------------------------------------------------------------------------


class ScimEmailPayload(BaseModel):
    model_config = {"extra": "allow"}

    value: str
    type: str | None = None
    primary: bool | None = None


class ScimNamePayload(BaseModel):
    model_config = {"extra": "allow"}

    formatted: str | None = None
    givenName: str | None = None
    familyName: str | None = None


class ScimUserUpsertRequest(BaseModel):
    """RFC 7643 SCIM User create / replace payload."""

    model_config = {"extra": "allow"}

    schemas: list[str] = Field(default_factory=lambda: [SCIM_SCHEMA_USER])
    userName: str
    externalId: str | None = None
    displayName: str | None = None
    name: ScimNamePayload | None = None
    emails: list[ScimEmailPayload] | None = None
    active: bool = True


class ScimGroupMemberRef(BaseModel):
    model_config = {"extra": "allow"}

    value: str
    display: str | None = None


class ScimGroupUpsertRequest(BaseModel):
    """RFC 7643 SCIM Group create / replace payload."""

    model_config = {"extra": "allow"}

    schemas: list[str] = Field(default_factory=lambda: [SCIM_SCHEMA_GROUP])
    displayName: str
    externalId: str | None = None
    externalEmail: str | None = None
    mail: str | None = None
    emails: list[ScimEmailPayload] | None = None
    members: list[ScimGroupMemberRef] = Field(default_factory=list)


class ScimPatchRequest(BaseModel):
    """RFC 7644 SCIM PatchOp request envelope."""

    model_config = {"extra": "allow"}

    schemas: list[str] = Field(default_factory=lambda: [SCIM_SCHEMA_PATCH_OP])
    Operations: list[dict[str, Any]] = Field(min_length=1)


def _iso_utc(dt: datetime) -> str:
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.isoformat()


def _scim_json(
    payload: Mapping[str, Any], *, status_code: int = status.HTTP_200_OK
) -> JSONResponse:
    return JSONResponse(
        content=dict(payload), status_code=status_code, media_type=SCIM_CONTENT_TYPE
    )


def _parse_scim_uuid(raw_id: str, *, resource: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise NotFoundError(f"{resource} not found.") from exc


def _resolve_display_name(payload: ScimUserUpsertRequest) -> str | None:
    if payload.displayName and payload.displayName.strip():
        return payload.displayName.strip()
    if payload.name is not None:
        if payload.name.formatted and payload.name.formatted.strip():
            return payload.name.formatted.strip()
        parts = [
            p.strip() for p in (payload.name.givenName, payload.name.familyName) if p and p.strip()
        ]
        if parts:
            return " ".join(parts)
    return None


def _resolve_group_email(payload: ScimGroupUpsertRequest) -> str | None:
    if payload.externalEmail and payload.externalEmail.strip():
        return payload.externalEmail.strip()
    if payload.mail and payload.mail.strip():
        return payload.mail.strip()
    if payload.emails:
        for entry in payload.emails:
            if entry.value and entry.value.strip():
                return entry.value.strip()
    return None


def _serialize_user(user: User, request: Request) -> dict[str, Any]:
    base = str(request.base_url).rstrip("/")
    resource: dict[str, Any] = {
        "schemas": [SCIM_SCHEMA_USER],
        "id": str(user.id),
        "userName": user.email,
        "active": user.is_active,
        "emails": [{"value": user.email, "type": "work", "primary": True}],
        "meta": {
            "resourceType": "User",
            "created": _iso_utc(user.created_at),
            "lastModified": _iso_utc(user.updated_at),
            "location": f"{base}/api/v1/scim/v2/Users/{user.id}",
        },
    }
    if user.scim_external_id is not None:
        resource["externalId"] = user.scim_external_id
    if user.display_name is not None:
        resource["displayName"] = user.display_name
        resource["name"] = {"formatted": user.display_name}
    return resource


def _serialize_group(group: Group, members: list[User], request: Request) -> dict[str, Any]:
    base = str(request.base_url).rstrip("/")
    resource: dict[str, Any] = {
        "schemas": [SCIM_SCHEMA_GROUP],
        "id": str(group.id),
        "displayName": group.name,
        "members": [
            {
                "value": str(member.id),
                "display": member.display_name or member.email,
                "$ref": f"{base}/api/v1/scim/v2/Users/{member.id}",
            }
            for member in members
        ],
        "meta": {
            "resourceType": "Group",
            "created": _iso_utc(group.created_at),
            "lastModified": _iso_utc(group.updated_at),
            "location": f"{base}/api/v1/scim/v2/Groups/{group.id}",
        },
    }
    if group.external_id is not None:
        resource["externalId"] = group.external_id
    if group.external_email is not None:
        resource["externalEmail"] = group.external_email
    return resource


def _serialize_list_response(
    *,
    resources: list[dict[str, Any]],
    total_results: int,
    start_index: int,
) -> dict[str, Any]:
    return {
        "schemas": [SCIM_SCHEMA_LIST_RESPONSE],
        "totalResults": total_results,
        "startIndex": max(1, start_index),
        "itemsPerPage": len(resources),
        "Resources": resources,
    }


def _build_scim_service(
    *,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
    request: Request,
) -> ScimService:
    return ScimService(
        session,
        scim_principal=scim_principal,
        audit=make_audit_sink(scim_principal.tenant_id),
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )


# --- Discovery endpoints (RFC 7643 §5 / RFC 7644 §4) ------------------------


@_scim_router.get("/ServiceProviderConfig")
async def scim_service_provider_config(
    request: Request,
    _scim: CurrentScimPrincipal,
) -> JSONResponse:
    base = str(request.base_url).rstrip("/")
    return _scim_json(
        {
            "schemas": [SCIM_SCHEMA_SP_CONFIG],
            "patch": {"supported": True},
            "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
            "filter": {"supported": True, "maxResults": 200},
            "changePassword": {"supported": False},
            "sort": {"supported": False},
            "etag": {"supported": False},
            "authenticationSchemes": [
                {
                    "type": "oauthbearertoken",
                    "name": "OAuth Bearer Token",
                    "description": "Per-tenant SCIM 2.0 bearer token.",
                    "primary": True,
                }
            ],
            "meta": {
                "resourceType": "ServiceProviderConfig",
                "location": f"{base}/api/v1/scim/v2/ServiceProviderConfig",
            },
        }
    )


@_scim_router.get("/ResourceTypes")
async def scim_resource_types(
    request: Request,
    _scim: CurrentScimPrincipal,
) -> JSONResponse:
    base = str(request.base_url).rstrip("/")
    resources = [
        {
            "schemas": [SCIM_SCHEMA_RESOURCE_TYPE],
            "id": "User",
            "name": "User",
            "endpoint": "/Users",
            "schema": SCIM_SCHEMA_USER,
            "meta": {
                "resourceType": "ResourceType",
                "location": f"{base}/api/v1/scim/v2/ResourceTypes/User",
            },
        },
        {
            "schemas": [SCIM_SCHEMA_RESOURCE_TYPE],
            "id": "Group",
            "name": "Group",
            "endpoint": "/Groups",
            "schema": SCIM_SCHEMA_GROUP,
            "meta": {
                "resourceType": "ResourceType",
                "location": f"{base}/api/v1/scim/v2/ResourceTypes/Group",
            },
        },
    ]
    return _scim_json(
        _serialize_list_response(resources=resources, total_results=len(resources), start_index=1)
    )


@_scim_router.get("/Schemas")
async def scim_schemas(
    _scim: CurrentScimPrincipal,
) -> JSONResponse:
    resources = [
        {
            "schemas": [SCIM_SCHEMA_SCHEMA],
            "id": SCIM_SCHEMA_USER,
            "name": "User",
            "description": "User Account",
        },
        {
            "schemas": [SCIM_SCHEMA_SCHEMA],
            "id": SCIM_SCHEMA_GROUP,
            "name": "Group",
            "description": "External Identity Group",
        },
    ]
    return _scim_json(
        _serialize_list_response(resources=resources, total_results=len(resources), start_index=1)
    )


# --- SCIM Users (/api/v1/scim/v2/Users) -------------------------------------


@_scim_router.get("/Users")
async def scim_list_users(
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
    filter_expr: str | None = Query(default=None, alias="filter"),
    start_index: int = Query(default=1, alias="startIndex", ge=1),
    count: int = Query(default=100, ge=0, le=200),
) -> JSONResponse:
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    users, total = await service.list_users(
        filter_expr=filter_expr, start_index=start_index, count=count
    )
    await session.commit()
    return _scim_json(
        _serialize_list_response(
            resources=[_serialize_user(u, request) for u in users],
            total_results=total,
            start_index=start_index,
        )
    )


@_scim_router.post("/Users", status_code=status.HTTP_201_CREATED)
async def scim_create_user(
    payload: ScimUserUpsertRequest,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> JSONResponse:
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    user = await service.create_user(
        user_name=payload.userName,
        external_id=payload.externalId,
        display_name=_resolve_display_name(payload),
        active=payload.active,
    )
    await session.commit()
    return _scim_json(_serialize_user(user, request), status_code=status.HTTP_201_CREATED)


@_scim_router.get("/Users/{user_id}")
async def scim_get_user(
    user_id: str,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> JSONResponse:
    uid = _parse_scim_uuid(user_id, resource="User")
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    user = await service.get_user(uid)
    await session.commit()
    return _scim_json(_serialize_user(user, request))


@_scim_router.put("/Users/{user_id}")
async def scim_replace_user(
    user_id: str,
    payload: ScimUserUpsertRequest,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> JSONResponse:
    uid = _parse_scim_uuid(user_id, resource="User")
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    user = await service.replace_user(
        uid,
        user_name=payload.userName,
        external_id=payload.externalId,
        display_name=_resolve_display_name(payload),
        active=payload.active,
    )
    await session.commit()
    return _scim_json(_serialize_user(user, request))


@_scim_router.patch("/Users/{user_id}")
async def scim_patch_user(
    user_id: str,
    payload: ScimPatchRequest,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> JSONResponse:
    uid = _parse_scim_uuid(user_id, resource="User")
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    user = await service.patch_user(uid, operations=payload.Operations)
    await session.commit()
    return _scim_json(_serialize_user(user, request))


@_scim_router.delete("/Users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def scim_delete_user(
    user_id: str,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> Response:
    uid = _parse_scim_uuid(user_id, resource="User")
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    await service.delete_user(uid)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- SCIM Groups (/api/v1/scim/v2/Groups) -----------------------------------


@_scim_router.get("/Groups")
async def scim_list_groups(
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
    filter_expr: str | None = Query(default=None, alias="filter"),
    start_index: int = Query(default=1, alias="startIndex", ge=1),
    count: int = Query(default=100, ge=0, le=200),
) -> JSONResponse:
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    pairs, total = await service.list_groups(
        filter_expr=filter_expr, start_index=start_index, count=count
    )
    await session.commit()
    return _scim_json(
        _serialize_list_response(
            resources=[_serialize_group(g, members, request) for g, members in pairs],
            total_results=total,
            start_index=start_index,
        )
    )


@_scim_router.post("/Groups", status_code=status.HTTP_201_CREATED)
async def scim_create_group(
    payload: ScimGroupUpsertRequest,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> JSONResponse:
    member_ids = [_parse_scim_uuid(m.value, resource="User") for m in payload.members]
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    group, members = await service.create_group(
        display_name=payload.displayName,
        external_id=payload.externalId,
        external_email=_resolve_group_email(payload),
        member_ids=member_ids,
    )
    await session.commit()
    return _scim_json(
        _serialize_group(group, members, request), status_code=status.HTTP_201_CREATED
    )


@_scim_router.get("/Groups/{group_id}")
async def scim_get_group(
    group_id: str,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> JSONResponse:
    gid = _parse_scim_uuid(group_id, resource="Group")
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    group, members = await service.get_group(gid)
    await session.commit()
    return _scim_json(_serialize_group(group, members, request))


@_scim_router.put("/Groups/{group_id}")
async def scim_replace_group(
    group_id: str,
    payload: ScimGroupUpsertRequest,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> JSONResponse:
    gid = _parse_scim_uuid(group_id, resource="Group")
    member_ids = [_parse_scim_uuid(m.value, resource="User") for m in payload.members]
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    group, members = await service.replace_group(
        gid,
        display_name=payload.displayName,
        external_id=payload.externalId,
        external_email=_resolve_group_email(payload),
        member_ids=member_ids,
    )
    await session.commit()
    return _scim_json(_serialize_group(group, members, request))


@_scim_router.patch("/Groups/{group_id}")
async def scim_patch_group(
    group_id: str,
    payload: ScimPatchRequest,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> JSONResponse:
    gid = _parse_scim_uuid(group_id, resource="Group")
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    group, members = await service.patch_group(gid, operations=payload.Operations)
    await session.commit()
    return _scim_json(_serialize_group(group, members, request))


@_scim_router.delete("/Groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def scim_delete_group(
    group_id: str,
    request: Request,
    session: DbSession,
    scim_principal: CurrentScimPrincipal,
    make_audit_sink: AuditSinkFactory,
) -> Response:
    gid = _parse_scim_uuid(group_id, resource="Group")
    service = _build_scim_service(
        session=session,
        scim_principal=scim_principal,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    await service.delete_group(gid)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


router.include_router(_admin_router)
router.include_router(_scim_router)

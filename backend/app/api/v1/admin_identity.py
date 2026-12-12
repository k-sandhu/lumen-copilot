"""Admin Identity routes — per-tenant OIDC IdPs, domains & auth policy (ADR-0043, #1111).

All routes are gated at the router level by ``require_roles(Role.ADMIN)`` (INV-5)
and scoped to the token-bound ``CurrentTenant`` (INV-1). Cross-tenant resource
lookups return **404** (existence non-disclosure) with durable ``permission.denied``
auditing through ``IdentityProviderService`` (registered in ``denial_registry.py``).

Client secrets are write-only via CC-C vault inside the service; this router
never imports ``secrets_service`` or ``app.core.crypto`` and never returns
secret values.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, Field

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    OidcHttpClientDep,
    SettingsDep,
    authenticated_denial_context,
    extract_request_id,
    require_roles,
)
from app.auth.oidc import OidcDiscoveryDocument
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.domain.entities import (
    AuthMode,
    DomainVerificationMethod,
    IdentityProvider,
    IdentityProviderProtocol,
    IdentityProviderVendor,
    Role,
    TenantAuthPolicy,
    TenantDomain,
)
from app.services.identity_provider_service import (
    IdentityProviderService,
    SamlProviderTestResult,
    build_identity_provider_service,
)

router = APIRouter(
    prefix="/admin",
    tags=["admin-identity"],
    dependencies=[Depends(require_roles(Role.ADMIN))],
)


# --- Wire models (mirror contracts/openapi.yaml) ---------------------------


class IdentityProviderCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=120)
    protocol: IdentityProviderProtocol = IdentityProviderProtocol.OIDC
    provider_vendor: IdentityProviderVendor
    # OIDC fields
    issuer_url: str | None = Field(default=None, min_length=1)
    client_id: str | None = Field(default=None, min_length=1, max_length=255)
    client_secret: str | None = Field(default=None, min_length=1)
    enabled: bool = False
    scopes: list[str] = Field(default_factory=lambda: ["openid", "email", "profile"])
    allowed_hosted_domains: list[str] | None = None
    entra_tenant_id: str | None = Field(default=None, max_length=64)
    pinned_key_thumbprints: list[str] | None = None
    # SAML 2.0 fields
    saml_entity_id: str | None = Field(default=None, min_length=1)
    saml_sso_url: str | None = Field(default=None, min_length=1)
    saml_idp_certs: list[str] | None = None
    saml_metadata_xml: str | None = None
    saml_sp_private_key: str | None = Field(default=None, min_length=1)
    saml_nameid_format: str | None = Field(default=None, max_length=255)
    saml_attribute_mapping: dict[str, str] | None = None
    # Shared policy
    jit_enabled: bool = True
    allow_email_linking: bool = True
    role_claim_mapping: dict[str, str] | None = None
    clock_skew_seconds: int = Field(default=60, ge=0, le=120)


# Backwards-compatible alias
OidcProviderCreateRequest = IdentityProviderCreateRequest


class IdentityProviderUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=120)
    provider_vendor: IdentityProviderVendor | None = None
    # OIDC fields
    issuer_url: str | None = Field(default=None, min_length=1)
    client_id: str | None = Field(default=None, min_length=1, max_length=255)
    client_secret: str | None = Field(default=None, min_length=1)
    clear_client_secret: bool = False
    enabled: bool | None = None
    scopes: list[str] | None = None
    allowed_hosted_domains: list[str] | None = None
    entra_tenant_id: str | None = Field(default=None, max_length=64)
    pinned_key_thumbprints: list[str] | None = None
    # SAML 2.0 fields
    saml_entity_id: str | None = Field(default=None, min_length=1)
    saml_sso_url: str | None = Field(default=None, min_length=1)
    saml_idp_certs: list[str] | None = None
    saml_metadata_xml: str | None = None
    saml_sp_private_key: str | None = Field(default=None, min_length=1)
    clear_saml_sp_key: bool = False
    saml_nameid_format: str | None = Field(default=None, max_length=255)
    saml_attribute_mapping: dict[str, str] | None = None
    clear_saml_attribute_mapping: bool = False
    # Shared policy
    jit_enabled: bool | None = None
    allow_email_linking: bool | None = None
    role_claim_mapping: dict[str, str] | None = None
    clear_role_claim_mapping: bool = False
    clock_skew_seconds: int | None = Field(default=None, ge=0, le=120)


OidcProviderUpdateRequest = IdentityProviderUpdateRequest


class IdentityProviderResponse(BaseModel):
    model_config = {"extra": "forbid"}

    id: UUID
    name: str
    protocol: str
    provider_vendor: str
    enabled: bool
    issuer_url: str | None
    client_id: str | None
    has_client_secret: bool
    scopes: list[str]
    allowed_hosted_domains: list[str] | None
    entra_tenant_id: str | None
    pinned_key_thumbprints: list[str] | None
    discovery_fetched_at: datetime | None
    saml_entity_id: str | None = None
    saml_sso_url: str | None = None
    saml_idp_certs: list[str] | None = None
    saml_nameid_format: str | None = None
    saml_attribute_mapping: dict[str, str] | None = None
    has_saml_sp_key: bool = False
    saml_acs_url: str | None = None
    saml_metadata_url: str | None = None
    jit_enabled: bool
    allow_email_linking: bool
    role_claim_mapping: dict[str, str] | None
    clock_skew_seconds: int
    created_at: datetime
    updated_at: datetime


class IdentityProviderListResponse(BaseModel):
    model_config = {"extra": "forbid"}

    items: list[IdentityProviderResponse]


class IdentityProviderTestResponse(BaseModel):
    model_config = {"extra": "forbid"}

    provider_id: UUID
    status: Literal["ok"] = "ok"
    protocol: str = "oidc"
    issuer: str | None = None
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    jwks_uri: str | None = None
    saml_entity_id: str | None = None
    saml_sso_url: str | None = None
    active_certificate_count: int | None = None


class TenantDomainCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    domain: str = Field(min_length=3, max_length=255)
    verification_method: DomainVerificationMethod = DomainVerificationMethod.DNS_TXT


class TenantDomainVerifyRequest(BaseModel):
    model_config = {"extra": "forbid"}

    verification_method: DomainVerificationMethod = DomainVerificationMethod.OPERATOR_BOOTSTRAP


class TenantDomainResponse(BaseModel):
    model_config = {"extra": "forbid"}

    id: UUID
    domain: str
    verification_token: str
    verification_method: str
    verified_at: datetime | None
    created_at: datetime


class TenantDomainListResponse(BaseModel):
    model_config = {"extra": "forbid"}

    items: list[TenantDomainResponse]


class TenantAuthPolicyUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    auth_mode: AuthMode
    default_idp_id: UUID | None = None
    scim_enabled: bool | None = None
    break_glass_max_admins: int = Field(default=2, ge=1, le=5)


class TenantAuthPolicyResponse(BaseModel):
    model_config = {"extra": "forbid"}

    tenant_id: UUID
    auth_mode: AuthMode
    default_idp_id: UUID | None
    scim_enabled: bool
    break_glass_max_admins: int
    updated_at: datetime


class BreakGlassUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    is_break_glass: bool


class BreakGlassStatusResponse(BaseModel):
    model_config = {"extra": "forbid"}

    member_id: UUID
    is_break_glass: bool


# --- Helpers ----------------------------------------------------------------


def _provider_response(
    provider: IdentityProvider, *, settings: Settings
) -> IdentityProviderResponse:
    base = settings.effective_oidc_redirect_base_url
    is_saml = provider.protocol is IdentityProviderProtocol.SAML
    return IdentityProviderResponse(
        id=provider.id,
        name=provider.name,
        protocol=provider.protocol.value,
        provider_vendor=provider.provider_vendor.value,
        enabled=provider.enabled,
        issuer_url=provider.issuer_url,
        client_id=provider.client_id,
        has_client_secret=provider.client_secret_ref is not None,
        scopes=list(provider.scopes),
        allowed_hosted_domains=(
            list(provider.allowed_hosted_domains)
            if provider.allowed_hosted_domains is not None
            else None
        ),
        entra_tenant_id=provider.entra_tenant_id,
        pinned_key_thumbprints=(
            list(provider.pinned_key_thumbprints)
            if provider.pinned_key_thumbprints is not None
            else None
        ),
        discovery_fetched_at=provider.discovery_fetched_at,
        saml_entity_id=provider.saml_entity_id,
        saml_sso_url=provider.saml_sso_url,
        saml_idp_certs=(
            list(provider.saml_idp_certs) if provider.saml_idp_certs is not None else None
        ),
        saml_nameid_format=provider.saml_nameid_format,
        saml_attribute_mapping=(
            dict(provider.saml_attribute_mapping)
            if provider.saml_attribute_mapping is not None
            else None
        ),
        has_saml_sp_key=provider.saml_sp_key_secret_ref is not None,
        saml_acs_url=f"{base}/api/v1/auth/saml/acs" if is_saml else None,
        saml_metadata_url=f"{base}/api/v1/auth/saml/{provider.id}/metadata" if is_saml else None,
        jit_enabled=provider.jit_enabled,
        allow_email_linking=provider.allow_email_linking,
        role_claim_mapping=(
            dict(provider.role_claim_mapping) if provider.role_claim_mapping is not None else None
        ),
        clock_skew_seconds=provider.clock_skew_seconds,
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


def _domain_response(domain: TenantDomain) -> TenantDomainResponse:
    return TenantDomainResponse(
        id=domain.id,
        domain=domain.domain,
        verification_token=domain.verification_token,
        verification_method=domain.verification_method.value,
        verified_at=domain.verified_at,
        created_at=domain.created_at,
    )


def _policy_response(policy: TenantAuthPolicy) -> TenantAuthPolicyResponse:
    return TenantAuthPolicyResponse(
        tenant_id=policy.tenant_id,
        auth_mode=policy.auth_mode,
        default_idp_id=policy.default_idp_id,
        scim_enabled=policy.scim_enabled,
        break_glass_max_admins=policy.break_glass_max_admins,
        updated_at=policy.updated_at,
    )


def _build_service(
    *,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    request: Request,
    oidc_http: OidcHttpClientDep,
) -> IdentityProviderService:
    request_id = extract_request_id(request) or "unknown"
    source_ip = request.client.host if request.client else "unknown"
    return build_identity_provider_service(
        session,
        settings=settings,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        roles=principal.roles,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
        request_id=request_id,
        source_ip=source_ip,
        http_client=oidc_http,
    )


# --- Provider endpoints -----------------------------------------------------


@router.get("/identity/providers", response_model=IdentityProviderListResponse)
async def list_identity_providers(
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> IdentityProviderListResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    items = await service.list_providers()
    return IdentityProviderListResponse(
        items=[_provider_response(p, settings=settings) for p in items]
    )


@router.post(
    "/identity/providers",
    response_model=IdentityProviderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_identity_provider(
    body: IdentityProviderCreateRequest,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> IdentityProviderResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    if body.protocol is IdentityProviderProtocol.SAML:
        created = await service.create_saml_provider(
            name=body.name,
            provider_vendor=body.provider_vendor,
            saml_entity_id=body.saml_entity_id,
            saml_sso_url=body.saml_sso_url,
            saml_idp_certs=body.saml_idp_certs,
            saml_metadata_xml=body.saml_metadata_xml,
            saml_sp_private_key=body.saml_sp_private_key,
            saml_nameid_format=body.saml_nameid_format,
            saml_attribute_mapping=body.saml_attribute_mapping,
            enabled=body.enabled,
            jit_enabled=body.jit_enabled,
            allow_email_linking=body.allow_email_linking,
            role_claim_mapping=body.role_claim_mapping,
            clock_skew_seconds=body.clock_skew_seconds,
        )
    else:
        created = await service.create_oidc_provider(
            name=body.name,
            provider_vendor=body.provider_vendor,
            issuer_url=body.issuer_url or "",
            client_id=body.client_id or "",
            client_secret=body.client_secret,
            enabled=body.enabled,
            scopes=body.scopes,
            allowed_hosted_domains=body.allowed_hosted_domains,
            entra_tenant_id=body.entra_tenant_id,
            pinned_key_thumbprints=body.pinned_key_thumbprints,
            jit_enabled=body.jit_enabled,
            allow_email_linking=body.allow_email_linking,
            role_claim_mapping=body.role_claim_mapping,
            clock_skew_seconds=body.clock_skew_seconds,
        )
    await session.commit()
    return _provider_response(created, settings=settings)


@router.get("/identity/providers/{provider_id}", response_model=IdentityProviderResponse)
async def get_identity_provider(
    provider_id: UUID,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> IdentityProviderResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    provider = await service.get_provider(provider_id)
    if provider is None:
        raise NotFoundError("Identity provider not found.")
    return _provider_response(provider, settings=settings)


@router.put("/identity/providers/{provider_id}", response_model=IdentityProviderResponse)
async def update_identity_provider(
    provider_id: UUID,
    body: IdentityProviderUpdateRequest,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> IdentityProviderResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    updated = await service.update_provider(
        provider_id,
        name=body.name,
        provider_vendor=body.provider_vendor,
        issuer_url=body.issuer_url,
        client_id=body.client_id,
        client_secret=body.client_secret,
        clear_client_secret=body.clear_client_secret,
        enabled=body.enabled,
        scopes=body.scopes,
        allowed_hosted_domains=body.allowed_hosted_domains,
        entra_tenant_id=body.entra_tenant_id,
        pinned_key_thumbprints=body.pinned_key_thumbprints,
        saml_entity_id=body.saml_entity_id,
        saml_sso_url=body.saml_sso_url,
        saml_idp_certs=body.saml_idp_certs,
        saml_metadata_xml=body.saml_metadata_xml,
        saml_sp_private_key=body.saml_sp_private_key,
        clear_saml_sp_key=body.clear_saml_sp_key,
        saml_nameid_format=body.saml_nameid_format,
        saml_attribute_mapping=body.saml_attribute_mapping,
        clear_saml_attribute_mapping=body.clear_saml_attribute_mapping,
        jit_enabled=body.jit_enabled,
        allow_email_linking=body.allow_email_linking,
        role_claim_mapping=body.role_claim_mapping,
        clear_role_claim_mapping=body.clear_role_claim_mapping,
        clock_skew_seconds=body.clock_skew_seconds,
    )
    if updated is None:
        raise NotFoundError("Identity provider not found.")
    await session.commit()
    return _provider_response(updated, settings=settings)


@router.delete("/identity/providers/{provider_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_identity_provider(
    provider_id: UUID,
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> Response:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    deleted = await service.delete_provider(provider_id)
    if not deleted:
        raise NotFoundError("Identity provider not found.")
    await session.commit()
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.post("/identity/providers/{provider_id}/test", response_model=IdentityProviderTestResponse)
async def test_identity_provider(
    provider_id: UUID,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> IdentityProviderTestResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    result = await service.test_provider(provider_id)
    if result is None:
        raise NotFoundError("Identity provider not found.")
    provider, probe = result
    await session.commit()
    if isinstance(probe, SamlProviderTestResult):
        return IdentityProviderTestResponse(
            provider_id=provider.id,
            protocol="saml",
            saml_entity_id=probe.saml_entity_id,
            saml_sso_url=probe.saml_sso_url,
            active_certificate_count=probe.active_certificate_count,
        )
    assert isinstance(probe, OidcDiscoveryDocument)
    return IdentityProviderTestResponse(
        provider_id=provider.id,
        protocol="oidc",
        issuer=probe.issuer,
        authorization_endpoint=probe.authorization_endpoint,
        token_endpoint=probe.token_endpoint,
        jwks_uri=probe.jwks_uri,
    )


# --- Domain endpoints -------------------------------------------------------


@router.get("/identity/domains", response_model=TenantDomainListResponse)
async def list_tenant_domains(
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> TenantDomainListResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    items = await service.list_domains()
    return TenantDomainListResponse(items=[_domain_response(d) for d in items])


@router.post(
    "/identity/domains",
    response_model=TenantDomainResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_tenant_domain(
    body: TenantDomainCreateRequest,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> TenantDomainResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    created = await service.add_domain(
        domain=body.domain,
        verification_method=body.verification_method,
    )
    await session.commit()
    return _domain_response(created)


@router.post("/identity/domains/{domain_id}/verify", response_model=TenantDomainResponse)
async def verify_tenant_domain(
    domain_id: UUID,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
    body: TenantDomainVerifyRequest | None = None,
) -> TenantDomainResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    method = (
        body.verification_method
        if body is not None
        else DomainVerificationMethod.OPERATOR_BOOTSTRAP
    )
    verified = await service.verify_domain(domain_id, verification_method=method)
    if verified is None:
        raise NotFoundError("Domain not found.")
    await session.commit()
    return _domain_response(verified)


@router.delete("/identity/domains/{domain_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tenant_domain(
    domain_id: UUID,
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> Response:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    deleted = await service.delete_domain(domain_id)
    if not deleted:
        raise NotFoundError("Domain not found.")
    await session.commit()
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


# --- Auth policy & break-glass endpoints ------------------------------------


@router.get("/identity/policy", response_model=TenantAuthPolicyResponse)
async def get_tenant_auth_policy(
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> TenantAuthPolicyResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    policy = await service.get_auth_policy()
    return _policy_response(policy)


@router.put("/identity/policy", response_model=TenantAuthPolicyResponse)
async def update_tenant_auth_policy(
    body: TenantAuthPolicyUpdateRequest,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> TenantAuthPolicyResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    updated = await service.update_auth_policy(
        auth_mode=body.auth_mode,
        default_idp_id=body.default_idp_id,
        scim_enabled=body.scim_enabled,
        break_glass_max_admins=body.break_glass_max_admins,
    )
    await session.commit()
    return _policy_response(updated)


@router.put("/members/{member_id}/break-glass", response_model=BreakGlassStatusResponse)
async def set_member_break_glass(
    member_id: UUID,
    body: BreakGlassUpdateRequest,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    oidc_http: OidcHttpClientDep,
) -> BreakGlassStatusResponse:
    service = _build_service(
        session=session,
        settings=settings,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
        oidc_http=oidc_http,
    )
    updated = await service.set_member_break_glass(member_id, is_break_glass=body.is_break_glass)
    if updated is None:
        raise NotFoundError("Member not found.")
    await session.commit()
    return BreakGlassStatusResponse(
        member_id=updated.id,
        is_break_glass=updated.is_break_glass,
    )

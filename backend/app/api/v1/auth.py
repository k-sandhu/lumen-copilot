"""Auth routes — login, refresh, logout, me (CC-3 / spec 0004 §2.3).

Contract-first: shapes match ``contracts/openapi.yaml`` (``LoginRequest`` →
``TokenResponse``; ``CurrentUser``). Routers validate in → call **one** service
→ shape out (ADR-0004): all orchestration is in ``services.auth_service``; this
layer only (de)serializes, sets/clears the refresh cookie, and threads
correlation context.

The refresh token rides an **httpOnly, SameSite=strict** cookie (never the JSON
body) so client JS cannot read it; the short-lived access token is returned in
the body for the client to send as a bearer header. ``/auth/login`` and
``/auth/refresh`` are unauthenticated (contract ``security: []``); ``/auth/me``
and ``/auth/logout`` require the bearer token.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Cookie, Form, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from app.api.deps import (
    CurrentTenant,
    CurrentUser,
    DbSession,
    DurableAuditTransactionsDep,
    JwksCacheDep,
    ObjectStoreDep,
    OidcHttpClientDep,
    OidcStateStoreDep,
    SamlReplayStoreDep,
    SamlStateStoreDep,
    SettingsDep,
    extract_request_id,
)
from app.auth import InvalidTokenError
from app.core.config import Settings
from app.core.errors import ForbiddenError
from app.db.repositories import TenantRepository, UserRepository
from app.services.auth_service import AuthService, IssuedTokens
from app.services.sso_service import SsoService

router = APIRouter(prefix="/auth", tags=["auth"])

# The httpOnly refresh-token cookie. Scoped to the refresh/logout paths so it is
# not sent on every request — only where it is consumed.
_REFRESH_COOKIE = "lumen_refresh_token"
_REFRESH_COOKIE_PATH = "/api/v1/auth"


# --- Wire models (mirror contracts/openapi.yaml) ---------------------------


class LoginRequest(BaseModel):
    """``#/components/schemas/LoginRequest`` — email + password.

    ``email`` is a plain string (the contract's ``format: email`` is an OpenAPI
    hint): credential checking happens against the store, and a non-existent or
    malformed address yields the same generic 401, so strict address parsing
    here would only add a dependency without changing behavior.
    """

    model_config = {"extra": "forbid"}

    email: str = Field(min_length=1)
    password: str = Field(min_length=1)


class TokenResponse(BaseModel):
    """``#/components/schemas/TokenResponse`` — the access token + lifetime."""

    model_config = {"extra": "forbid"}

    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


class SsoDiscoverRequest(BaseModel):
    """``#/components/schemas/SsoDiscoverRequest`` — email domain SSO lookup."""

    model_config = {"extra": "forbid"}

    email: str = Field(min_length=1)


class SsoDiscoverResponse(BaseModel):
    """``#/components/schemas/SsoDiscoverResponse`` — local, OIDC, or SAML SSO routing."""

    model_config = {"extra": "forbid"}

    mode: Literal["local", "oidc", "saml"]
    provider_id: str | None = None
    provider_name: str | None = None


class OidcStartResponse(BaseModel):
    """``#/components/schemas/OidcStartResponse`` — PKCE authorization URL."""

    model_config = {"extra": "forbid"}

    authorization_url: str
    provider_id: str


class SamlStartResponse(BaseModel):
    """``#/components/schemas/SamlStartResponse`` — SAML 2.0 HTTP-Redirect AuthnRequest URL."""

    model_config = {"extra": "forbid"}

    redirect_url: str
    request_id: str
    provider_id: str
    acs_url: str
    sp_entity_id: str


class NativeLoginRequest(BaseModel):
    """``#/components/schemas/NativeLoginRequest`` — desktop password login."""

    model_config = {"extra": "forbid"}

    email: str = Field(min_length=1)
    password: str = Field(min_length=1)
    device_id: str = Field(min_length=1, max_length=128)
    client_kind: Literal["desktop"] = "desktop"


class NativeAuthorizeRequest(BaseModel):
    """``#/components/schemas/NativeAuthorizeRequest`` — start OAuth2 PKCE (S256)."""

    model_config = {"extra": "forbid"}

    code_challenge: str = Field(min_length=43, max_length=128)
    code_challenge_method: Literal["S256"] = "S256"
    redirect_uri: str = Field(min_length=1, max_length=512)
    device_id: str = Field(min_length=1, max_length=128)
    state: str | None = Field(default=None, max_length=256)


class NativeAuthorizeResponse(BaseModel):
    """``#/components/schemas/NativeAuthorizeResponse`` — single-use PKCE code."""

    model_config = {"extra": "forbid"}

    code: str
    expires_in: int
    state: str | None = None


class NativeAuthorizationCodeTokenRequest(BaseModel):
    """PKCE authorization-code exchange body for ``POST /auth/native/token``."""

    model_config = {"extra": "forbid"}

    grant_type: Literal["authorization_code"]
    code: str = Field(min_length=1)
    code_verifier: str = Field(min_length=43, max_length=128)
    redirect_uri: str = Field(min_length=1, max_length=512)
    device_id: str = Field(min_length=1, max_length=128)
    client_kind: Literal["desktop"] = "desktop"


class NativePasswordTokenRequest(BaseModel):
    """App-managed password grant body for ``POST /auth/native/token``."""

    model_config = {"extra": "forbid"}

    grant_type: Literal["password"]
    email: str = Field(min_length=1)
    password: str = Field(min_length=1)
    device_id: str = Field(min_length=1, max_length=128)
    client_kind: Literal["desktop"] = "desktop"


NativeTokenRequest = Annotated[
    NativeAuthorizationCodeTokenRequest | NativePasswordTokenRequest,
    Field(discriminator="grant_type"),
]


class NativeRefreshRequest(BaseModel):
    """``#/components/schemas/NativeRefreshRequest`` — rotating desktop body refresh."""

    model_config = {"extra": "forbid"}

    refresh_token: str = Field(min_length=1)
    device_id: str = Field(min_length=1, max_length=128)
    client_kind: Literal["desktop"] = "desktop"


class NativeLogoutRequest(BaseModel):
    """``#/components/schemas/NativeLogoutRequest`` — desktop logout + revocation."""

    model_config = {"extra": "forbid"}

    refresh_token: str | None = None
    device_id: str = Field(min_length=1, max_length=128)
    client_kind: Literal["desktop"] = "desktop"
    revoke_all_device_tokens: bool = False


class NativeTokenResponse(BaseModel):
    """``#/components/schemas/NativeTokenResponse`` — access + refresh tokens in body."""

    model_config = {"extra": "forbid"}

    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    device_id: str


class CurrentUserResponse(BaseModel):
    """``#/components/schemas/CurrentUser`` — id, email, tenant, roles, logo."""

    model_config = {"extra": "forbid"}

    id: str
    email: str
    tenant_id: str
    tenant_name: str
    roles: list[str]
    created_at: datetime
    # The tenant's application logo as a short-TTL presigned GET URL, or null when
    # none is set (the shell then renders the default brand mark). Per-tenant
    # branding — the same for every user of the tenant (admin uploads it).
    logo_url: str | None = None
    # The caller's own profile avatar as a short-TTL presigned GET URL, or null when
    # none is set (the shell then renders the initials fallback). Per-user — the user
    # uploads it for their own account (PUT /me/avatar).
    avatar_url: str | None = None


# --- Helpers ----------------------------------------------------------------


def _set_refresh_cookie(response: Response, tokens: IssuedTokens, settings: Settings) -> None:
    """Attach the rotating refresh token as an httpOnly cookie.

    ``secure`` is on outside ``local`` (HTTPS-only there); kept off locally so
    plain-HTTP dev still works. ``SameSite=strict`` blocks cross-site sends.
    """
    response.set_cookie(
        key=_REFRESH_COOKIE,
        value=tokens.refresh_token,
        max_age=settings.refresh_token_ttl_seconds,
        httponly=True,
        secure=settings.environment != "local",
        samesite="strict",
        path=_REFRESH_COOKIE_PATH,
    )


def _token_response(tokens: IssuedTokens) -> TokenResponse:
    return TokenResponse(
        access_token=tokens.access.token,
        expires_in=tokens.access.expires_in,
    )


def _native_token_response(tokens: IssuedTokens) -> NativeTokenResponse:
    assert tokens.device_id is not None
    return NativeTokenResponse(
        access_token=tokens.access.token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.access.expires_in,
        device_id=tokens.device_id,
    )


def _set_no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"


def _reject_browser_origin(request: Request) -> None:
    """Fail closed when a browser ``Origin`` header is present on native token routes.

    Per ADR-0045 §2.2 / §3.2 and issue #1117 AC-N, native refresh-token-in-body
    endpoints must never be callable from web pages: the Rust desktop transport
    calls them natively without a browser ``Origin`` header.
    """
    origin = request.headers.get("origin")
    if origin is not None and origin.strip() != "":
        raise ForbiddenError("Native auth endpoints do not accept browser Origin headers.")


# --- Routes -----------------------------------------------------------------


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    durable_audit: DurableAuditTransactionsDep,
) -> TokenResponse:
    """Exchange email + password for an access token (sets refresh cookie).

    Invalid credentials → a generic 401 with no account-existence disclosure
    (the service raises ``InvalidCredentialsError``; spec 0004 §2.3). Failed
    attempts for existing accounts commit ``auth.login_failed`` through the
    independent durable audit provider so the 401 rollback never drops them.
    """
    service = AuthService(session, settings, durable_audit=durable_audit)
    tokens = await service.login(
        email=body.email,
        password=body.password,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    _set_refresh_cookie(response, tokens, settings)
    return _token_response(tokens)


@router.post("/sso/discover", response_model=SsoDiscoverResponse)
async def sso_discover(
    body: SsoDiscoverRequest,
    session: DbSession,
    settings: SettingsDep,
    state_store: OidcStateStoreDep,
    jwks_cache: JwksCacheDep,
    oidc_http: OidcHttpClientDep,
) -> SsoDiscoverResponse:
    """Resolve an email's verified domain to an enabled OIDC IdP, or local mode."""
    service = SsoService(
        session,
        settings=settings,
        state_store=state_store,
        jwks_cache=jwks_cache,
        http_client=oidc_http,
    )
    result = await service.discover(email=body.email)
    mode: Literal["local", "oidc", "saml"] = (
        "oidc" if result.mode == "oidc" else ("saml" if result.mode == "saml" else "local")
    )
    return SsoDiscoverResponse(
        mode=mode,
        provider_id=str(result.provider_id) if result.provider_id is not None else None,
        provider_name=result.provider_name,
    )


@router.get("/oidc/start", response_model=OidcStartResponse)
async def oidc_start(
    provider_id: Annotated[UUID, Query()],
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    state_store: OidcStateStoreDep,
    jwks_cache: JwksCacheDep,
    oidc_http: OidcHttpClientDep,
    redirect: Annotated[bool, Query()] = False,
) -> OidcStartResponse | RedirectResponse:
    """Initiate an OIDC Authorization Code + PKCE (S256) + nonce login flow."""
    service = SsoService(
        session,
        settings=settings,
        state_store=state_store,
        jwks_cache=jwks_cache,
        http_client=oidc_http,
    )
    result = await service.start_oidc(provider_id=provider_id)
    await session.commit()
    if redirect:
        redirect_resp = RedirectResponse(
            result.authorization_url, status_code=status.HTTP_302_FOUND
        )
        redirect_resp.headers["Cache-Control"] = "no-store"
        redirect_resp.headers["Referrer-Policy"] = "no-referrer"
        return redirect_resp
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return OidcStartResponse(
        authorization_url=result.authorization_url,
        provider_id=str(result.provider_id),
    )


@router.get("/oidc/callback", response_model=TokenResponse)
async def oidc_callback(
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    state_store: OidcStateStoreDep,
    jwks_cache: JwksCacheDep,
    oidc_http: OidcHttpClientDep,
    state: Annotated[str | None, Query()] = None,
    code: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> TokenResponse:
    """Complete an OIDC callback: consume state, verify ID token, issue Lumen session."""
    service = SsoService(
        session,
        settings=settings,
        state_store=state_store,
        jwks_cache=jwks_cache,
        http_client=oidc_http,
    )
    try:
        tokens = await service.handle_oidc_callback(
            state=state,
            code=code,
            error=error,
            request_id=extract_request_id(request) or "unknown",
            source_ip=request.client.host if request.client else "unknown",
        )
    except InvalidTokenError:
        await session.commit()
        raise
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    _set_refresh_cookie(response, tokens, settings)
    return _token_response(tokens)


@router.get("/saml/start", response_model=SamlStartResponse)
async def saml_start(
    provider_id: Annotated[UUID, Query()],
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    state_store: OidcStateStoreDep,
    jwks_cache: JwksCacheDep,
    oidc_http: OidcHttpClientDep,
    saml_state_store: SamlStateStoreDep,
    saml_replay_store: SamlReplayStoreDep,
    redirect: Annotated[bool, Query()] = False,
    relay_state: Annotated[str | None, Query(max_length=512)] = None,
    provider_scoped_acs: Annotated[bool, Query()] = False,
) -> SamlStartResponse | RedirectResponse:
    """Initiate an SP-initiated SAML 2.0 HTTP-Redirect AuthnRequest flow."""
    service = SsoService(
        session,
        settings=settings,
        state_store=state_store,
        jwks_cache=jwks_cache,
        http_client=oidc_http,
        saml_state_store=saml_state_store,
        saml_replay_store=saml_replay_store,
    )
    result = await service.start_saml(
        provider_id=provider_id,
        relay_state=relay_state,
        provider_scoped_acs=provider_scoped_acs,
    )
    await session.commit()
    if redirect:
        redirect_resp = RedirectResponse(result.redirect_url, status_code=status.HTTP_302_FOUND)
        redirect_resp.headers["Cache-Control"] = "no-store"
        redirect_resp.headers["Referrer-Policy"] = "no-referrer"
        return redirect_resp
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return SamlStartResponse(
        redirect_url=result.redirect_url,
        request_id=result.request_id,
        provider_id=str(result.provider_id),
        acs_url=result.acs_url,
        sp_entity_id=result.sp_entity_id,
    )


@router.post("/saml/acs", response_model=TokenResponse)
async def saml_acs(
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    state_store: OidcStateStoreDep,
    jwks_cache: JwksCacheDep,
    oidc_http: OidcHttpClientDep,
    saml_state_store: SamlStateStoreDep,
    saml_replay_store: SamlReplayStoreDep,
    SAMLResponse: Annotated[str | None, Form()] = None,
    RelayState: Annotated[str | None, Form()] = None,
) -> TokenResponse:
    """SAML 2.0 HTTP-POST Assertion Consumer Service (ACS) endpoint."""
    _ = RelayState
    service = SsoService(
        session,
        settings=settings,
        state_store=state_store,
        jwks_cache=jwks_cache,
        http_client=oidc_http,
        saml_state_store=saml_state_store,
        saml_replay_store=saml_replay_store,
    )
    try:
        tokens = await service.handle_saml_acs(
            saml_response=SAMLResponse,
            request_id=extract_request_id(request) or "unknown",
            source_ip=request.client.host if request.client else "unknown",
        )
    except InvalidTokenError:
        await session.commit()
        raise
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    _set_refresh_cookie(response, tokens, settings)
    return _token_response(tokens)


@router.post("/saml/{provider_id}/acs", response_model=TokenResponse)
async def saml_provider_acs(
    provider_id: UUID,
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    state_store: OidcStateStoreDep,
    jwks_cache: JwksCacheDep,
    oidc_http: OidcHttpClientDep,
    saml_state_store: SamlStateStoreDep,
    saml_replay_store: SamlReplayStoreDep,
    SAMLResponse: Annotated[str | None, Form()] = None,
    RelayState: Annotated[str | None, Form()] = None,
) -> TokenResponse:
    """Provider-scoped SAML 2.0 HTTP-POST ACS endpoint (ADR-0043 §4)."""
    _ = RelayState
    service = SsoService(
        session,
        settings=settings,
        state_store=state_store,
        jwks_cache=jwks_cache,
        http_client=oidc_http,
        saml_state_store=saml_state_store,
        saml_replay_store=saml_replay_store,
    )
    try:
        tokens = await service.handle_saml_acs(
            saml_response=SAMLResponse,
            provider_id=provider_id,
            request_id=extract_request_id(request) or "unknown",
            source_ip=request.client.host if request.client else "unknown",
        )
    except InvalidTokenError:
        await session.commit()
        raise
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    _set_refresh_cookie(response, tokens, settings)
    return _token_response(tokens)


@router.get("/saml/{provider_id}/metadata")
async def saml_sp_metadata(
    provider_id: UUID,
    session: DbSession,
    settings: SettingsDep,
    state_store: OidcStateStoreDep,
    jwks_cache: JwksCacheDep,
    oidc_http: OidcHttpClientDep,
) -> Response:
    """Expose SAML 2.0 SP EntityDescriptor metadata XML for IdP import."""
    service = SsoService(
        session,
        settings=settings,
        state_store=state_store,
        jwks_cache=jwks_cache,
        http_client=oidc_http,
    )
    xml = await service.get_saml_metadata(provider_id=provider_id)
    return Response(content=xml, media_type="application/samlmetadata+xml")


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    refresh_token: Annotated[str | None, Cookie(alias=_REFRESH_COOKIE)] = None,
) -> TokenResponse:
    """Rotate the refresh cookie into a fresh access token + refresh cookie.

    A missing/expired/revoked/replayed token → 401 (INV-4).
    """
    service = AuthService(session, settings)
    try:
        tokens = await service.refresh(
            raw_refresh_token=refresh_token,
            request_id=extract_request_id(request) or "unknown",
            source_ip=request.client.host if request.client else "unknown",
        )
    except InvalidTokenError:
        await session.commit()
        raise
    await session.commit()
    _set_refresh_cookie(response, tokens, settings)
    return _token_response(tokens)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    response: Response,
    principal: CurrentUser,
    session: DbSession,
    settings: SettingsDep,
    refresh_token: Annotated[str | None, Cookie(alias=_REFRESH_COOKIE)] = None,
) -> Response:
    """Revoke the refresh token and clear the cookie (requires a bearer token)."""
    service = AuthService(session, settings)
    await service.logout(
        principal,
        raw_refresh_token=refresh_token,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    response.delete_cookie(key=_REFRESH_COOKIE, path=_REFRESH_COOKIE_PATH)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


# --- Native desktop auth routes (ADR-0045 §3.2, #1117) ----------------------


@router.post("/native/login", response_model=NativeTokenResponse)
async def native_login(
    body: NativeLoginRequest,
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    durable_audit: DurableAuditTransactionsDep,
) -> NativeTokenResponse:
    """Authenticate a native desktop client and return access + refresh tokens in JSON."""
    _reject_browser_origin(request)
    _set_no_store(response)
    service = AuthService(session, settings, durable_audit=durable_audit)
    tokens = await service.native_login(
        email=body.email,
        password=body.password,
        device_id=body.device_id,
        client_kind=body.client_kind,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    return _native_token_response(tokens)


@router.post("/native/authorize", response_model=NativeAuthorizeResponse)
async def native_authorize(
    body: NativeAuthorizeRequest,
    response: Response,
    principal: CurrentUser,
    session: DbSession,
    settings: SettingsDep,
) -> NativeAuthorizeResponse:
    """Mint a single-use 60s OAuth2 PKCE (S256) authorization code for a signed-in user."""
    _set_no_store(response)
    service = AuthService(session, settings)
    issued = await service.native_authorize(
        principal,
        code_challenge=body.code_challenge,
        code_challenge_method=body.code_challenge_method,
        redirect_uri=body.redirect_uri,
        device_id=body.device_id,
        state=body.state,
    )
    await session.commit()
    return NativeAuthorizeResponse(
        code=issued.code,
        expires_in=issued.expires_in,
        state=issued.state,
    )


@router.post("/native/token", response_model=NativeTokenResponse)
async def native_token(
    body: NativeTokenRequest,
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
    durable_audit: DurableAuditTransactionsDep,
) -> NativeTokenResponse:
    """Exchange a PKCE authorization code or password grant for native desktop tokens."""
    _reject_browser_origin(request)
    _set_no_store(response)
    service = AuthService(session, settings, durable_audit=durable_audit)
    req_id = extract_request_id(request) or "unknown"
    src_ip = request.client.host if request.client else "unknown"
    try:
        if isinstance(body, NativeAuthorizationCodeTokenRequest):
            tokens = await service.native_exchange_code(
                code=body.code,
                code_verifier=body.code_verifier,
                redirect_uri=body.redirect_uri,
                device_id=body.device_id,
                client_kind=body.client_kind,
                request_id=req_id,
                source_ip=src_ip,
            )
        else:
            tokens = await service.native_login(
                email=body.email,
                password=body.password,
                device_id=body.device_id,
                client_kind=body.client_kind,
                request_id=req_id,
                source_ip=src_ip,
            )
    except InvalidTokenError:
        await session.commit()
        raise
    await session.commit()
    return _native_token_response(tokens)


@router.post("/native/refresh", response_model=NativeTokenResponse)
async def native_refresh(
    body: NativeRefreshRequest,
    request: Request,
    response: Response,
    session: DbSession,
    settings: SettingsDep,
) -> NativeTokenResponse:
    """Rotate a device-bound native desktop refresh token (replay revokes the family)."""
    _reject_browser_origin(request)
    _set_no_store(response)
    service = AuthService(session, settings)
    try:
        tokens = await service.native_refresh(
            raw_refresh_token=body.refresh_token,
            device_id=body.device_id,
            client_kind=body.client_kind,
            request_id=extract_request_id(request) or "unknown",
            source_ip=request.client.host if request.client else "unknown",
        )
    except InvalidTokenError:
        await session.commit()
        raise
    await session.commit()
    return _native_token_response(tokens)


@router.post("/native/logout", status_code=status.HTTP_204_NO_CONTENT)
async def native_logout(
    body: NativeLogoutRequest,
    request: Request,
    response: Response,
    principal: CurrentUser,
    session: DbSession,
    settings: SettingsDep,
) -> Response:
    """Revoke native desktop refresh token(s) without touching web cookies."""
    _reject_browser_origin(request)
    _set_no_store(response)
    service = AuthService(session, settings)
    await service.native_logout(
        principal,
        raw_refresh_token=body.refresh_token,
        device_id=body.device_id,
        client_kind=body.client_kind,
        revoke_all_device_tokens=body.revoke_all_device_tokens,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/me", response_model=CurrentUserResponse)
async def get_current_user(
    principal: CurrentUser,
    session: DbSession,
    tenant_id: CurrentTenant,
    object_store: ObjectStoreDep,
) -> CurrentUserResponse:
    """The authenticated principal (id, tenant, roles, logo) — from the token, hydrated.

    The token carries id/tenant/roles; we read the user row (tenant-scoped) for
    the email + ``created_at`` and the tenant row for ``tenant_name`` (so the UI
    never has to surface the raw tenant UUID, #247) and the per-tenant application
    ``logo_key``. When a logo is set, we mint a short-TTL presigned GET URL for the
    shell to render (else ``logo_url`` is null → the default brand mark). The user's
    own ``avatar_key`` is presigned the same way into ``avatar_url`` (null → the shell
    renders the initials fallback). A token whose subject no longer exists is treated
    as unauthenticated (401).

    Depends on ``CurrentTenant`` (not just the principal's ``tenant_id``) so the
    RLS GUC is bound on this request session before the tenant-scoped read (#17);
    the resolved tenant equals ``principal.tenant_id``.
    """
    user = await UserRepository(session, tenant_id).get(principal.user_id)
    if user is None or not user.is_active:
        raise InvalidTokenError()
    tenant = await TenantRepository(session).get(tenant_id)
    if tenant is None:  # pragma: no cover — a resolved principal always has a tenant
        raise InvalidTokenError()
    logo_url = (
        await object_store.presign_get(str(tenant_id), tenant.logo_key)
        if tenant.logo_key is not None
        else None
    )
    # The caller's own profile avatar, presigned the same way (per-user, not
    # per-tenant): null when unset → the shell renders the initials fallback.
    avatar_url = (
        await object_store.presign_get(str(tenant_id), user.avatar_key)
        if user.avatar_key is not None
        else None
    )
    return CurrentUserResponse(
        id=str(user.id),
        email=user.email,
        tenant_id=str(user.tenant_id),
        tenant_name=tenant.name,
        roles=[r.value for r in user.roles],
        created_at=user.created_at,
        logo_url=logo_url,
        avatar_url=avatar_url,
    )

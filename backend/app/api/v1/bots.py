"""Slack & Microsoft Teams Bot webhook and admin governance routes (#1132, spec 0054).

Auto-discovered by ``app.api.v1`` (ADR-0008 §3) via the module-level ``router``:

* ``POST /api/v1/bots/slack/events`` — Slack Events API webhook (HMAC-SHA256 + 5-min replay window);
* ``POST /api/v1/bots/slack/commands`` — Slack ``/lumen`` slash command webhook (HMAC-SHA256);
* ``POST /api/v1/bots/teams/messages`` — Microsoft Teams Bot Framework webhook (Bearer JWT);
* ``GET /api/v1/admin/bots`` — Admin view of per-tenant Slack/Teams bot enablement (INV-5);
* ``PUT /api/v1/admin/bots/{platform}`` — Admin toggle for Slack/Teams bot enablement (INV-5/INV-6).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    JwksCacheDep,
    LLMGatewayDep,
    SettingsDep,
    authenticated_denial_context,
    extract_request_id,
    require_roles,
)
from app.auth.bot_auth import BotFrameworkJwtVerifier, TeamsBotJwtVerifier
from app.domain.bots import BotPolicyStatus
from app.domain.entities import Role
from app.retrieval import RetrievalService
from app.services.bot_service import (
    BotAdminService,
    BotService,
    BotThreadFetcher,
    BotUserDirectory,
)

router = APIRouter()

_bots_router = APIRouter(prefix="/bots", tags=["bots"])
_admin_bots_router = APIRouter(
    prefix="/admin/bots",
    tags=["admin"],
    dependencies=[Depends(require_roles(Role.ADMIN))],
)


# --- Injectable dependencies for offline testability ------------------------


def get_bot_retrieval_service(session: DbSession, gateway: LLMGatewayDep) -> RetrievalService:
    """Permissioned retrieval chokepoint injected into bot webhooks."""
    return RetrievalService(session, gateway=gateway)


def get_teams_bot_jwt_verifier(
    settings: SettingsDep,
    jwks_cache: JwksCacheDep,
) -> TeamsBotJwtVerifier:
    """Bot Framework JWT verifier (overridable in offline tests)."""
    return BotFrameworkJwtVerifier(settings=settings, jwks_cache=jwks_cache)


def get_bot_user_directory() -> BotUserDirectory | None:
    """Optional external user-email resolver (overridable in tests)."""
    return None


def get_bot_thread_fetcher() -> BotThreadFetcher | None:
    """Optional external thread-message fetcher (overridable in tests)."""
    return None


BotRetrievalDep = Annotated[RetrievalService, Depends(get_bot_retrieval_service)]
TeamsJwtVerifierDep = Annotated[TeamsBotJwtVerifier, Depends(get_teams_bot_jwt_verifier)]
BotUserDirectoryDep = Annotated[BotUserDirectory | None, Depends(get_bot_user_directory)]
BotThreadFetcherDep = Annotated[BotThreadFetcher | None, Depends(get_bot_thread_fetcher)]


def _build_bot_service(
    *,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    gateway: LLMGatewayDep,
    retrieval: BotRetrievalDep,
    make_audit_sink: AuditSinkFactory,
    teams_verifier: TeamsJwtVerifierDep,
    user_directory: BotUserDirectoryDep,
    thread_fetcher: BotThreadFetcherDep,
) -> BotService:
    return BotService(
        session,
        settings=settings,
        gateway=gateway,
        retrieval=retrieval,
        make_audit_sink=make_audit_sink,
        make_denials=make_audit_sink.denials,
        teams_verifier=teams_verifier,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
        user_directory=user_directory,
        thread_fetcher=thread_fetcher,
    )


# --- Slack webhook routes ---------------------------------------------------


@_bots_router.post("/slack/events")
async def slack_events_webhook(
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    gateway: LLMGatewayDep,
    retrieval: BotRetrievalDep,
    make_audit_sink: AuditSinkFactory,
    teams_verifier: TeamsJwtVerifierDep,
    user_directory: BotUserDirectoryDep,
    thread_fetcher: BotThreadFetcherDep,
) -> JSONResponse:
    """Handle signed Slack Events API webhooks (url_verification, app_mention, DM)."""
    service = _build_bot_service(
        request=request,
        session=session,
        settings=settings,
        gateway=gateway,
        retrieval=retrieval,
        make_audit_sink=make_audit_sink,
        teams_verifier=teams_verifier,
        user_directory=user_directory,
        thread_fetcher=thread_fetcher,
    )
    payload = await service.handle_slack_event(
        await request.body(),
        timestamp_header=request.headers.get("X-Slack-Request-Timestamp"),
        signature_header=request.headers.get("X-Slack-Signature"),
    )
    await session.commit()
    return JSONResponse(
        status_code=200,
        content=payload,
        headers={"Cache-Control": "private, no-store"},
    )


@_bots_router.post("/slack/commands")
async def slack_commands_webhook(
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    gateway: LLMGatewayDep,
    retrieval: BotRetrievalDep,
    make_audit_sink: AuditSinkFactory,
    teams_verifier: TeamsJwtVerifierDep,
    user_directory: BotUserDirectoryDep,
    thread_fetcher: BotThreadFetcherDep,
) -> JSONResponse:
    """Handle signed Slack ``/lumen`` slash commands."""
    service = _build_bot_service(
        request=request,
        session=session,
        settings=settings,
        gateway=gateway,
        retrieval=retrieval,
        make_audit_sink=make_audit_sink,
        teams_verifier=teams_verifier,
        user_directory=user_directory,
        thread_fetcher=thread_fetcher,
    )
    payload = await service.handle_slack_command(
        await request.body(),
        timestamp_header=request.headers.get("X-Slack-Request-Timestamp"),
        signature_header=request.headers.get("X-Slack-Signature"),
    )
    await session.commit()
    return JSONResponse(
        status_code=200,
        content=payload,
        headers={"Cache-Control": "private, no-store"},
    )


# --- Microsoft Teams Bot Framework webhook route ----------------------------


@_bots_router.post("/teams/messages")
async def teams_messages_webhook(
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    gateway: LLMGatewayDep,
    retrieval: BotRetrievalDep,
    make_audit_sink: AuditSinkFactory,
    teams_verifier: TeamsJwtVerifierDep,
    user_directory: BotUserDirectoryDep,
    thread_fetcher: BotThreadFetcherDep,
) -> JSONResponse:
    """Handle authenticated Microsoft Teams Bot Framework Activity messages."""
    service = _build_bot_service(
        request=request,
        session=session,
        settings=settings,
        gateway=gateway,
        retrieval=retrieval,
        make_audit_sink=make_audit_sink,
        teams_verifier=teams_verifier,
        user_directory=user_directory,
        thread_fetcher=thread_fetcher,
    )
    payload: dict[str, Any] = await service.handle_teams_activity(
        await request.body(),
        authorization_header=request.headers.get("Authorization"),
    )
    await session.commit()
    return JSONResponse(
        status_code=200,
        content=payload,
        headers={"Cache-Control": "private, no-store"},
    )


# --- Admin per-tenant bot governance routes (/api/v1/admin/bots) ------------


class BotPolicyUpdateRequest(BaseModel):
    """Enable or disable a bot platform for the admin's tenant."""

    model_config = {"extra": "forbid"}

    enabled: bool


class BotPolicyItemResponse(BaseModel):
    """Effective enablement status of one bot platform."""

    model_config = {"extra": "forbid"}

    platform: str
    deployment_enabled: bool
    tenant_enabled: bool
    effective_enabled: bool
    is_default: bool


class BotPolicyListResponse(BaseModel):
    model_config = {"extra": "forbid"}

    items: list[BotPolicyItemResponse]


def _to_policy_response(status: BotPolicyStatus) -> BotPolicyItemResponse:
    return BotPolicyItemResponse(
        platform=status.platform.value,
        deployment_enabled=status.deployment_enabled,
        tenant_enabled=status.tenant_enabled,
        effective_enabled=status.effective_enabled,
        is_default=status.is_default,
    )


def _build_admin_service(
    *,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> BotAdminService:
    return BotAdminService(
        session,
        tenant_id=tenant_id,
        actor_id=principal.user_id,
        settings=settings,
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


@_admin_bots_router.get("", response_model=BotPolicyListResponse)
async def list_bot_policies(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> BotPolicyListResponse:
    """List effective Slack and Microsoft Teams bot policies for this tenant."""
    service = _build_admin_service(
        request=request,
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        make_audit_sink=make_audit_sink,
    )
    policies = await service.list_policies()
    return BotPolicyListResponse(items=[_to_policy_response(p) for p in policies])


@_admin_bots_router.put("/{platform}", response_model=BotPolicyItemResponse)
async def update_bot_policy(
    platform: str,
    body: BotPolicyUpdateRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> BotPolicyItemResponse:
    """Enable or disable the Slack or Teams bot for this tenant (admin-only)."""
    service = _build_admin_service(
        request=request,
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        make_audit_sink=make_audit_sink,
    )
    updated = await service.set_platform_enabled(platform, enabled=body.enabled)
    await session.commit()
    return _to_policy_response(updated)


router.include_router(_bots_router)
router.include_router(_admin_bots_router)

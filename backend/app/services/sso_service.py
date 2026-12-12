"""OIDC SSO login orchestration — discovery, start, callback, linking, JIT (ADR-0043, #1111).

Composes the ``app.auth`` OIDC adapter (PKCE, state store, JWKS cache, strict
ID-token verification), the CC-C encrypted secrets vault (``SecretsService``),
the tenant-scoped ``db/`` repositories, and the single ``AuditSink`` (INV-6).

Security boundaries:
* Lumen remains the sole API token issuer: external ID tokens are verified at
  the callback boundary and never persisted or accepted on ``/api/v1/*``.
* State consumption is atomic (``GETDEL``): unknown/expired/replayed state fails
  closed (401) with **zero** outbound HTTP calls to any IdP.
* Once state resolves to a trusted ``tenant_id``, the DB session immediately
  binds ``bind_tenant(session, tenant_id)`` (RLS backstop, INV-1) and every
  callback failure emits a tenant-attributed ``auth.login_failed`` audit event.
* JIT provisioning creates ``Role.MEMBER`` accounts by default (least privilege)
  and requires the verified email's domain to belong to the tenant's verified
  ``tenant_domains`` (prevents cross-tenant hijacking, INV-1).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import (
    InvalidTokenError,
    JwksCache,
    OidcAuthError,
    OidcDiscoveryDocument,
    OidcEgressError,
    OidcFlowState,
    OidcStateStore,
    Principal,
    SamlAuthError,
    SamlFlowState,
    SamlReplayStore,
    SamlStateStore,
    VerifiedOidcIdentity,
    VerifiedSamlIdentity,
    build_authn_request,
    build_authorization_url,
    build_sp_metadata_xml,
    exchange_authorization_code,
    extract_in_response_to,
    fetch_discovery_document,
    generate_nonce,
    generate_pkce,
    generate_refresh_token,
    hash_refresh_token,
    mint_access_token,
    verify_id_token,
    verify_saml_response,
)
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.db.repositories import (
    AuditEventRepository,
    IdentityProviderRepository,
    RefreshTokenRepository,
    TenantDomainRepository,
    UserIdentityRepository,
    UserLookupRepository,
    UserRepository,
)
from app.db.tenant_context import bind_bypass, bind_tenant
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import (
    AuditOutcome,
    AuthSource,
    EmailAttestationSource,
    IdentityProvider,
    IdentityProviderProtocol,
    IdentityProviderVendor,
    Role,
    SecretKind,
    User,
)
from app.services.audit import AuditSink
from app.services.auth_service import IssuedTokens
from app.services.secrets_service import build_secrets_service

log = get_logger(__name__)

_OIDC_CALLBACK_PATH = "/api/v1/auth/oidc/callback"
_SAML_ACS_PATH = "/api/v1/auth/saml/acs"


@dataclass(frozen=True, slots=True)
class SsoDiscoveryResult:
    """Domain-based SSO routing result (never discloses account existence)."""

    mode: str  # "oidc" | "saml" | "local"
    provider_id: UUID | None = None
    provider_name: str | None = None


@dataclass(frozen=True, slots=True)
class OidcStartResult:
    """Authorization URL + provider id produced by ``/auth/oidc/start``."""

    authorization_url: str
    provider_id: UUID


@dataclass(frozen=True, slots=True)
class SamlStartResult:
    """Redirect URL + request id produced by ``/auth/saml/start``."""

    redirect_url: str
    request_id: str
    provider_id: UUID
    acs_url: str
    sp_entity_id: str


def _extract_email_domain(email: str) -> str | None:
    cleaned = email.strip().casefold()
    if "@" not in cleaned:
        return None
    local, domain = cleaned.rsplit("@", 1)
    if not local or not domain or "." not in domain:
        return None
    return domain


def _resolve_jit_roles(
    provider: IdentityProvider, identity: VerifiedOidcIdentity | VerifiedSamlIdentity
) -> tuple[Role, ...]:
    """Resolve roles for a newly JIT-provisioned user (least privilege: member default).

    When ``provider.role_claim_mapping`` is None (the default), elevated claims
    sent by the IdP (e.g. ``roles: ["admin"]``) are ignored and the user receives
    strictly ``(Role.MEMBER,)`` (ADR-0043 §5 / §10 INV-5).
    """
    roles: list[Role] = [Role.MEMBER]
    if provider.role_claim_mapping:
        for raw_role in identity.raw_roles:
            mapped = provider.role_claim_mapping.get(raw_role)
            if mapped is not None:
                try:
                    role_enum = Role(mapped)
                except ValueError:
                    continue
                if role_enum not in roles:
                    roles.append(role_enum)
    return tuple(roles)


class SsoService:
    """OIDC & SAML 2.0 SSO discovery, initiation, and callback orchestration."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        state_store: OidcStateStore,
        jwks_cache: JwksCache,
        http_client: httpx.AsyncClient | None = None,
        saml_state_store: SamlStateStore | None = None,
        saml_replay_store: SamlReplayStore | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._state_store = state_store
        self._jwks_cache = jwks_cache
        self._http_client = http_client
        self._saml_state_store = saml_state_store
        self._saml_replay_store = saml_replay_store

    def _audit(self, tenant_id: UUID) -> AuditSink:
        return AuditSink(AuditEventRepository(self._session, tenant_id))

    def _callback_uri(self) -> str:
        return f"{self._settings.effective_oidc_redirect_base_url}{_OIDC_CALLBACK_PATH}"

    def saml_acs_url(self, provider_id: UUID | None = None) -> str:
        base = self._settings.effective_oidc_redirect_base_url
        if provider_id is not None:
            return f"{base}/api/v1/auth/saml/{provider_id}/acs"
        return f"{base}{_SAML_ACS_PATH}"

    def saml_sp_entity_id(self, provider_id: UUID) -> str:
        base = self._settings.effective_oidc_redirect_base_url
        return f"{base}/api/v1/auth/saml/{provider_id}/metadata"

    async def _resolve_discovery(self, provider: IdentityProvider) -> OidcDiscoveryDocument:
        if not provider.issuer_url:
            raise OidcAuthError("missing_issuer")
        if provider.discovery_snapshot is not None:
            cached = OidcDiscoveryDocument.from_snapshot(provider.discovery_snapshot)
            if cached is not None and cached.issuer == provider.issuer_url:
                return cached
        try:
            doc = await fetch_discovery_document(
                issuer_url=provider.issuer_url,
                settings=self._settings,
                http_client=self._http_client,
            )
        except OidcEgressError as exc:
            raise OidcAuthError(exc.code) from exc
        await IdentityProviderRepository(self._session, provider.tenant_id).set_discovery_snapshot(
            provider.id,
            snapshot=doc.to_snapshot(),
            fetched_at=datetime.now(UTC),
        )
        return doc

    async def _record_callback_failure(
        self,
        *,
        tenant_id: UUID,
        provider_id: UUID,
        reason: str,
        request_id: str,
        source_ip: str,
        actor: AuditActor | None = None,
    ) -> None:
        await self._audit(tenant_id).emit(
            action=AuditAction.AUTH_LOGIN_FAILED,
            actor=actor if actor is not None else AuditActor.anonymous(),
            resource_type="session",
            resource_id=str(provider_id),
            outcome=AuditOutcome.DENIED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={"provider_id": str(provider_id), "reason": reason},
        )

    async def _issue_sso_tokens(self, user: User, *, auth_method: str = "oidc") -> IssuedTokens:
        principal = Principal.from_user(user, auth_method=auth_method)
        access = mint_access_token(principal, self._settings)
        raw_refresh = generate_refresh_token()
        expires_at = datetime.now(UTC) + timedelta(seconds=self._settings.refresh_token_ttl_seconds)
        await RefreshTokenRepository(self._session, user.tenant_id).create(
            user_id=user.id,
            token_hash=hash_refresh_token(raw_refresh),
            expires_at=expires_at,
        )
        return IssuedTokens(access=access, refresh_token=raw_refresh)

    # --- Use-cases ----------------------------------------------------------

    async def discover(self, *, email: str) -> SsoDiscoveryResult:
        """Resolve an email's verified domain to an enabled OIDC/SAML IdP, or local mode."""
        domain = _extract_email_domain(email)
        if domain is None:
            return SsoDiscoveryResult(mode="local")

        await bind_bypass(self._session)
        lookup = UserLookupRepository(self._session)
        verified_domain = await lookup.find_verified_domain(domain)
        if verified_domain is None:
            return SsoDiscoveryResult(mode="local")

        provider = await lookup.find_enabled_sso_provider_for_tenant(verified_domain.tenant_id)
        if provider is None:
            return SsoDiscoveryResult(mode="local")

        return SsoDiscoveryResult(
            mode=provider.protocol.value,
            provider_id=provider.id,
            provider_name=provider.name,
        )

    async def start_oidc(self, *, provider_id: UUID) -> OidcStartResult:
        """Start an Authorization Code + PKCE + nonce OIDC login flow."""
        await bind_bypass(self._session)
        provider = await UserLookupRepository(self._session).find_identity_provider_by_id(
            provider_id
        )
        if (
            provider is None
            or not provider.enabled
            or provider.protocol is not IdentityProviderProtocol.OIDC
            or not provider.issuer_url
            or not provider.client_id
        ):
            raise NotFoundError("Identity provider not found.")

        await bind_tenant(self._session, provider.tenant_id)
        discovery = await self._resolve_discovery(provider)
        pkce = generate_pkce()
        nonce = generate_nonce()
        redirect_uri = self._callback_uri()

        state_handle = await self._state_store.issue(
            OidcFlowState(
                tenant_id=provider.tenant_id,
                provider_id=provider.id,
                code_verifier=pkce.code_verifier,
                nonce=nonce,
                redirect_uri=redirect_uri,
                initiated_at=time.time(),
            ),
            ttl_seconds=self._settings.oidc_state_ttl_seconds,
        )

        hd_hint = (
            provider.allowed_hosted_domains[0]
            if (
                provider.provider_vendor is IdentityProviderVendor.GOOGLE_WORKSPACE
                and provider.allowed_hosted_domains
            )
            else None
        )
        authorization_url = build_authorization_url(
            authorization_endpoint=discovery.authorization_endpoint,
            client_id=provider.client_id,
            redirect_uri=redirect_uri,
            scopes=provider.scopes,
            state=state_handle,
            nonce=nonce,
            pkce=pkce,
            hosted_domain_hint=hd_hint,
        )
        return OidcStartResult(authorization_url=authorization_url, provider_id=provider.id)

    async def handle_oidc_callback(
        self,
        *,
        state: str | None,
        code: str | None,
        error: str | None,
        request_id: str,
        source_ip: str,
    ) -> IssuedTokens:
        """Complete an OIDC callback: consume state, exchange code, verify ID token, issue session.

        Raises:
            InvalidTokenError: any authentication, verification, state, or policy
                failure (401, INV-4). Trusted-tenant failures emit ``auth.login_failed``
                on ``self._session`` before raising.
        """
        if not state:
            log.warning("oidc.callback.missing_state", request_id=request_id)
            raise InvalidTokenError("SSO authentication failed.")

        # Atomically consume single-use state BEFORE any outbound IdP request.
        flow = await self._state_store.consume(state)
        if flow is None:
            log.warning("oidc.callback.invalid_or_replayed_state", request_id=request_id)
            raise InvalidTokenError("SSO authentication failed.")

        # Trusted tenant resolved from server-side state -> bind RLS immediately.
        await bind_tenant(self._session, flow.tenant_id)

        provider = await IdentityProviderRepository(self._session, flow.tenant_id).get(
            flow.provider_id
        )
        if (
            provider is None
            or not provider.enabled
            or provider.protocol is not IdentityProviderProtocol.OIDC
            or not provider.issuer_url
            or not provider.client_id
        ):
            await self._record_callback_failure(
                tenant_id=flow.tenant_id,
                provider_id=flow.provider_id,
                reason="provider_unavailable",
                request_id=request_id,
                source_ip=source_ip,
            )
            raise InvalidTokenError("SSO authentication failed.")

        if error:
            await self._record_callback_failure(
                tenant_id=flow.tenant_id,
                provider_id=provider.id,
                reason="idp_error",
                request_id=request_id,
                source_ip=source_ip,
            )
            raise InvalidTokenError("SSO authentication failed.")

        if not code:
            await self._record_callback_failure(
                tenant_id=flow.tenant_id,
                provider_id=provider.id,
                reason="missing_code",
                request_id=request_id,
                source_ip=source_ip,
            )
            raise InvalidTokenError("SSO authentication failed.")

        try:
            discovery = await self._resolve_discovery(provider)

            client_secret: str | None = None
            if provider.client_secret_ref is not None:
                secrets_svc = build_secrets_service(
                    self._session,
                    settings=self._settings,
                    tenant_id=flow.tenant_id,
                    owner_id=provider.created_by or flow.tenant_id,
                    roles=(Role.ADMIN,),
                    audit=self._audit(flow.tenant_id),
                    request_id=request_id,
                    source_ip=source_ip,
                )
                client_secret = await secrets_svc.get_secret_plaintext(
                    provider.client_secret_ref,
                    accessor=AuditActor.system(),
                    expected_kind=SecretKind.IDP_OIDC,
                )

            token_result = await exchange_authorization_code(
                token_endpoint=discovery.token_endpoint,
                code=code,
                redirect_uri=flow.redirect_uri,
                code_verifier=flow.code_verifier,
                client_id=provider.client_id,
                client_secret=client_secret,
                settings=self._settings,
                http_client=self._http_client,
            )

            verified_domains = await TenantDomainRepository(
                self._session, flow.tenant_id
            ).list_verified_domains()

            identity = await verify_id_token(
                id_token=token_result.id_token,
                tenant_id=flow.tenant_id,
                provider_id=provider.id,
                expected_issuer=provider.issuer_url,
                expected_client_id=provider.client_id,
                expected_nonce=flow.nonce,
                jwks_uri=discovery.jwks_uri,
                vendor=provider.provider_vendor,
                clock_skew_seconds=provider.clock_skew_seconds,
                pinned_key_thumbprints=provider.pinned_key_thumbprints,
                entra_tenant_id=provider.entra_tenant_id,
                allowed_hosted_domains=provider.allowed_hosted_domains,
                verified_domains=verified_domains,
                jwks_cache=self._jwks_cache,
                settings=self._settings,
                http_client=self._http_client,
            )
        except OidcAuthError as exc:
            await self._record_callback_failure(
                tenant_id=flow.tenant_id,
                provider_id=provider.id,
                reason=exc.reason,
                request_id=request_id,
                source_ip=source_ip,
            )
            raise
        except Exception as exc:  # noqa: BLE001 — fail closed on unexpected vault/network fault
            log.warning(
                "oidc.callback.exchange_or_verify_error",
                provider_id=str(provider.id),
                error_type=type(exc).__name__,
                request_id=request_id,
            )
            await self._record_callback_failure(
                tenant_id=flow.tenant_id,
                provider_id=provider.id,
                reason="verification_failed",
                request_id=request_id,
                source_ip=source_ip,
            )
            raise InvalidTokenError("SSO authentication failed.") from None

        user = await self._resolve_or_provision_user(
            provider=provider,
            identity=identity,
            verified_domains=verified_domains,
            request_id=request_id,
            source_ip=source_ip,
        )

        tokens = await self._issue_sso_tokens(user, auth_method="oidc")
        await self._audit(flow.tenant_id).emit(
            action=AuditAction.AUTH_LOGIN,
            actor=AuditActor.user(user.id),
            resource_type="session",
            resource_id=str(user.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={"auth_method": "oidc", "provider_id": str(provider.id)},
        )
        return tokens

    # --- SAML 2.0 SP-initiated SSO (ADR-0043 §4, #1113) ---------------------

    async def start_saml(
        self,
        *,
        provider_id: UUID,
        relay_state: str | None = None,
        provider_scoped_acs: bool = False,
    ) -> SamlStartResult:
        """Initiate an SP-initiated SAML 2.0 HTTP-Redirect AuthnRequest flow."""
        if self._saml_state_store is None:
            raise RuntimeError("SAML state store is not configured.")
        await bind_bypass(self._session)
        provider = await UserLookupRepository(self._session).find_identity_provider_by_id(
            provider_id
        )
        if (
            provider is None
            or not provider.enabled
            or provider.protocol is not IdentityProviderProtocol.SAML
            or not provider.saml_entity_id
            or not provider.saml_sso_url
            or not provider.saml_idp_certs
        ):
            raise NotFoundError("Identity provider not found.")

        await bind_tenant(self._session, provider.tenant_id)
        acs_url = self.saml_acs_url(provider.id if provider_scoped_acs else None)
        sp_entity_id = self.saml_sp_entity_id(provider.id)
        authn = build_authn_request(
            sp_entity_id=sp_entity_id,
            acs_url=acs_url,
            idp_sso_url=provider.saml_sso_url,
            nameid_format=provider.saml_nameid_format,
            relay_state=relay_state,
        )
        await self._saml_state_store.store(
            SamlFlowState(
                tenant_id=provider.tenant_id,
                provider_id=provider.id,
                request_id=authn.request_id,
                acs_url=acs_url,
                sp_entity_id=sp_entity_id,
                initiated_at=time.time(),
            ),
            ttl_seconds=self._settings.oidc_state_ttl_seconds,
        )
        return SamlStartResult(
            redirect_url=authn.redirect_url,
            request_id=authn.request_id,
            provider_id=provider.id,
            acs_url=acs_url,
            sp_entity_id=sp_entity_id,
        )

    async def get_saml_metadata(self, *, provider_id: UUID) -> str:
        """Render SP Metadata XML for a configured SAML 2.0 identity provider."""
        await bind_bypass(self._session)
        provider = await UserLookupRepository(self._session).find_identity_provider_by_id(
            provider_id
        )
        if provider is None or provider.protocol is not IdentityProviderProtocol.SAML:
            raise NotFoundError("Identity provider not found.")
        return build_sp_metadata_xml(
            sp_entity_id=self.saml_sp_entity_id(provider.id),
            acs_url=self.saml_acs_url(provider.id),
            nameid_format=provider.saml_nameid_format,
        )

    async def handle_saml_acs(
        self,
        *,
        saml_response: str | None,
        provider_id: UUID | None = None,
        request_id: str,
        source_ip: str,
    ) -> IssuedTokens:
        """Complete a SAML 2.0 HTTP-POST ACS callback, verify assertion, issue Lumen session."""
        if self._saml_state_store is None or self._saml_replay_store is None:
            raise RuntimeError("SAML state/replay store is not configured.")
        if not saml_response or not saml_response.strip():
            log.warning("saml.acs.missing_response", request_id=request_id)
            raise InvalidTokenError("SSO authentication failed.")

        # 1. XXE-safe pre-parse to extract InResponseTo (rejects unsolicited IdP-initiated SAML).
        try:
            in_response_to = extract_in_response_to(saml_response)
        except SamlAuthError as exc:
            log.warning("saml.acs.preparse_rejected", reason=exc.reason, request_id=request_id)
            raise InvalidTokenError("SSO authentication failed.") from None

        # 2. Atomically consume single-use InResponseTo state BEFORE touching tenant data.
        flow = await self._saml_state_store.consume(in_response_to)
        if flow is None:
            log.warning("saml.acs.invalid_or_replayed_state", request_id=request_id)
            raise InvalidTokenError("SSO authentication failed.")

        # 3. Trusted tenant resolved from server-side state -> bind RLS immediately (INV-1).
        await bind_tenant(self._session, flow.tenant_id)

        if provider_id is not None and provider_id != flow.provider_id:
            await self._record_callback_failure(
                tenant_id=flow.tenant_id,
                provider_id=flow.provider_id,
                reason="provider_mismatch",
                request_id=request_id,
                source_ip=source_ip,
            )
            raise InvalidTokenError("SSO authentication failed.")

        provider = await IdentityProviderRepository(self._session, flow.tenant_id).get(
            flow.provider_id
        )
        if (
            provider is None
            or not provider.enabled
            or provider.protocol is not IdentityProviderProtocol.SAML
            or not provider.saml_entity_id
            or not provider.saml_sso_url
            or not provider.saml_idp_certs
        ):
            await self._record_callback_failure(
                tenant_id=flow.tenant_id,
                provider_id=flow.provider_id,
                reason="provider_unavailable",
                request_id=request_id,
                source_ip=source_ip,
            )
            raise InvalidTokenError("SSO authentication failed.")

        # 4. Full XMLDSig + protocol/claim verification (solely inside app/auth/saml.py).
        try:
            identity = verify_saml_response(
                saml_response_b64=saml_response,
                expected_idp_entity_id=provider.saml_entity_id,
                expected_sp_entity_id=flow.sp_entity_id,
                expected_acs_url=flow.acs_url,
                expected_in_response_to=flow.request_id,
                idp_certs_pem=provider.saml_idp_certs,
                clock_skew_seconds=provider.clock_skew_seconds,
                attribute_mapping=provider.saml_attribute_mapping,
            )
        except SamlAuthError as exc:
            await self._record_callback_failure(
                tenant_id=flow.tenant_id,
                provider_id=provider.id,
                reason=exc.reason,
                request_id=request_id,
                source_ip=source_ip,
            )
            raise

        # 5. Atomic Assertion/@ID replay prevention (ADR-0043 §4).
        remaining = int(
            identity.not_on_or_after.timestamp()
            - datetime.now(UTC).timestamp()
            + provider.clock_skew_seconds
        )
        fresh = await self._saml_replay_store.mark_if_unused(
            provider_id=provider.id,
            assertion_id=identity.assertion_id,
            ttl_seconds=max(remaining, 900),
        )
        if not fresh:
            await self._record_callback_failure(
                tenant_id=flow.tenant_id,
                provider_id=provider.id,
                reason="saml_assertion_replay",
                request_id=request_id,
                source_ip=source_ip,
            )
            raise SamlAuthError("saml_assertion_replay")

        verified_domains = await TenantDomainRepository(
            self._session, flow.tenant_id
        ).list_verified_domains()

        user = await self._resolve_or_provision_user(
            provider=provider,
            identity=identity,
            verified_domains=verified_domains,
            request_id=request_id,
            source_ip=source_ip,
        )

        tokens = await self._issue_sso_tokens(user, auth_method="saml")
        await self._audit(flow.tenant_id).emit(
            action=AuditAction.AUTH_LOGIN,
            actor=AuditActor.user(user.id),
            resource_type="session",
            resource_id=str(user.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={"auth_method": "saml", "provider_id": str(provider.id)},
        )
        return tokens

    async def _resolve_or_provision_user(
        self,
        *,
        provider: IdentityProvider,
        identity: VerifiedOidcIdentity | VerifiedSamlIdentity,
        verified_domains: frozenset[str],
        request_id: str,
        source_ip: str,
    ) -> User:
        tenant_id = provider.tenant_id
        identities_repo = UserIdentityRepository(self._session, tenant_id)
        users_repo = UserRepository(self._session, tenant_id)
        now = datetime.now(UTC)

        # 1. Immutable subject binding first (ADR-0043 §5).
        existing_binding = await identities_repo.get_by_subject(provider.id, identity.subject)
        if existing_binding is not None:
            user = await users_repo.get(existing_binding.user_id)
            if user is None or not user.is_active:
                await self._record_callback_failure(
                    tenant_id=tenant_id,
                    provider_id=provider.id,
                    reason="user_deprovisioned",
                    request_id=request_id,
                    source_ip=source_ip,
                    actor=AuditActor.user(user.id) if user is not None else AuditActor.anonymous(),
                )
                raise InvalidTokenError("SSO authentication failed.")
            await identities_repo.touch_last_login(
                existing_binding.id, external_email=identity.email
            )
            return user

        # Email domain MUST belong to a verified tenant_domains entry for both
        # account linking and JIT provisioning (ADR-0043 §2 & §5, INV-1).
        email_domain = _extract_email_domain(identity.email)
        if email_domain is None or email_domain not in verified_domains:
            await self._record_callback_failure(
                tenant_id=tenant_id,
                provider_id=provider.id,
                reason="domain_not_verified",
                request_id=request_id,
                source_ip=source_ip,
            )
            raise InvalidTokenError("SSO authentication failed.")

        # 2. Link pre-existing same-tenant user by verified email if permitted.
        existing_user = await users_repo.get_by_email_casefold(identity.email)
        if existing_user is not None:
            if not existing_user.is_active:
                await self._record_callback_failure(
                    tenant_id=tenant_id,
                    provider_id=provider.id,
                    reason="user_deprovisioned",
                    request_id=request_id,
                    source_ip=source_ip,
                    actor=AuditActor.user(existing_user.id),
                )
                raise InvalidTokenError("SSO authentication failed.")
            if not provider.allow_email_linking:
                await self._record_callback_failure(
                    tenant_id=tenant_id,
                    provider_id=provider.id,
                    reason="email_linking_disabled",
                    request_id=request_id,
                    source_ip=source_ip,
                    actor=AuditActor.user(existing_user.id),
                )
                raise InvalidTokenError("SSO authentication failed.")
            prior_for_provider = await identities_repo.get_for_user_and_provider(
                existing_user.id, provider.id
            )
            if prior_for_provider is not None:
                await self._record_callback_failure(
                    tenant_id=tenant_id,
                    provider_id=provider.id,
                    reason="identity_subject_conflict",
                    request_id=request_id,
                    source_ip=source_ip,
                    actor=AuditActor.user(existing_user.id),
                )
                raise InvalidTokenError("SSO authentication failed.")

            await identities_repo.create(
                user_id=existing_user.id,
                provider_id=provider.id,
                external_subject=identity.subject,
                external_email=identity.email,
                last_login_at=now,
            )
            attested_user = await users_repo.mark_idp_attested(
                existing_user.id, source=EmailAttestationSource.IDP_SSO
            )
            await self._audit(tenant_id).emit(
                action=AuditAction.USER_IDENTITY_LINKED,
                actor=AuditActor.user(existing_user.id),
                resource_type="user",
                resource_id=str(existing_user.id),
                outcome=AuditOutcome.ALLOWED,
                request_id=request_id,
                source_ip=source_ip,
                metadata={
                    "provider_id": str(provider.id),
                    "protocol": provider.protocol.value,
                },
            )
            return attested_user or existing_user

        # 3. JIT provisioning (member role by default).
        if not provider.jit_enabled:
            await self._record_callback_failure(
                tenant_id=tenant_id,
                provider_id=provider.id,
                reason="jit_disabled",
                request_id=request_id,
                source_ip=source_ip,
            )
            raise InvalidTokenError("SSO authentication failed.")

        roles = _resolve_jit_roles(provider, identity)
        auth_source = (
            AuthSource.SAML
            if provider.protocol is IdentityProviderProtocol.SAML
            else AuthSource.OIDC
        )
        created_user = await users_repo.create(
            email=identity.email,
            password_hash=None,
            roles=roles,
            auth_source=auth_source,
            is_active=True,
            is_break_glass=False,
            email_attested_at=now,
            email_attestation_source=EmailAttestationSource.IDP_SSO,
        )
        await identities_repo.create(
            user_id=created_user.id,
            provider_id=provider.id,
            external_subject=identity.subject,
            external_email=identity.email,
            last_login_at=now,
        )
        await self._audit(tenant_id).emit(
            action=AuditAction.USER_JIT_PROVISIONED,
            actor=AuditActor.user(created_user.id),
            resource_type="user",
            resource_id=str(created_user.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={
                "provider_id": str(provider.id),
                "protocol": provider.protocol.value,
            },
        )
        return created_user


__all__ = ["OidcStartResult", "SamlStartResult", "SsoDiscoveryResult", "SsoService"]

"""Per-tenant enterprise identity provider, domain & auth-policy admin service (ADR-0043, #1111).

Admin-only (``Role.ADMIN``, INV-5), strictly tenant-scoped (INV-1), audited via
the single :class:`AuditSink` (INV-6), with durable denials through
:class:`PermissionDeniedContext` (``#579``).

Client secrets are stored **exclusively** in the CC-C encrypted secrets vault
(:class:`~app.services.secrets_service.SecretsService`, ``SecretKind.IDP_OIDC``)
and never appear in ``identity_providers`` rows, logs, audit metadata, or API
responses.
"""

from __future__ import annotations

import re
import secrets as pysecrets
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.oidc import (
    OidcAuthError,
    OidcDiscoveryDocument,
    OidcEgressError,
    fetch_discovery_document,
    validate_oidc_provider_policy,
    validate_oidc_url,
)
from app.core.config import Settings
from app.core.errors import ConflictError, ForbiddenError, ValidationError
from app.core.logging import get_logger
from app.db.repositories import (
    IdentityProviderRepository,
    TenantAuthPolicyRepository,
    TenantDomainRepository,
    UserLookupRepository,
    UserRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import (
    AuditOutcome,
    AuthMode,
    DomainVerificationMethod,
    IdentityProvider,
    IdentityProviderProtocol,
    IdentityProviderVendor,
    Role,
    SecretKind,
    TenantAuthPolicy,
    TenantDomain,
    User,
)
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource
from app.services.secrets_service import SecretsService, build_secrets_service

log = get_logger(__name__)

_SECRET_NAME_PREFIX = "idp-oidc-client-secret"
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_OIDC_VENDORS = frozenset(
    {
        IdentityProviderVendor.KEYCLOAK,
        IdentityProviderVendor.OKTA,
        IdentityProviderVendor.ENTRA,
        IdentityProviderVendor.GOOGLE_WORKSPACE,
        IdentityProviderVendor.GENERIC_OIDC,
    }
)


def _normalize_domain(raw: str) -> str:
    domain = raw.strip().casefold().rstrip(".")
    if not _DOMAIN_RE.match(domain):
        raise ValidationError(
            "Domain must be a valid fully qualified DNS domain name.",
            code="invalid_domain",
        )
    return domain


def _normalize_role_claim_mapping(
    mapping: dict[str, str] | None,
) -> dict[str, str] | None:
    if mapping is None:
        return None
    allowed_roles = {r.value for r in Role}
    cleaned: dict[str, str] = {}
    for claim_val, role_val in mapping.items():
        k = claim_val.strip()
        v = role_val.strip().lower()
        if not k or v not in allowed_roles:
            raise ValidationError(
                "role_claim_mapping must map non-empty claim values to valid Lumen roles.",
                code="invalid_role_claim_mapping",
            )
        cleaned[k] = v
    return cleaned


class IdentityProviderService:
    """Admin CRUD for OIDC IdPs, corporate domains, auth policy, and break-glass admins."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        tenant_id: UUID,
        owner_id: UUID,
        roles: tuple[Role, ...],
        secrets: SecretsService,
        audit: AuditSink,
        denials: PermissionDeniedContext,
        request_id: str,
        source_ip: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._tenant_id = tenant_id
        self._owner_id = owner_id
        self._is_admin = Role.ADMIN in roles
        self._secrets = secrets
        self._audit = audit
        self._denials = denials
        self._denials.assert_user(tenant_id, owner_id)
        self._request_id = request_id
        self._source_ip = source_ip
        self._http_client = http_client

        self._providers = IdentityProviderRepository(session, tenant_id)
        self._domains = TenantDomainRepository(session, tenant_id)
        self._policies = TenantAuthPolicyRepository(session, tenant_id)
        self._users = UserRepository(session, tenant_id)

    async def _require_admin(
        self, *, resource_type: str, attempted_action: str, resource_id: str
    ) -> None:
        if self._is_admin:
            return
        await self._denials.emit(
            resource_type=resource_type,
            resource_id=resource_id,
            attempted_action=attempted_action,
            reason="missing_required_role",
            required_roles=(Role.ADMIN.value,),
        )
        raise ForbiddenError("Identity provider administration requires the admin role.")

    async def _store_client_secret(self, provider_id: UUID, client_secret: str) -> UUID:
        ref = await self._secrets.store_secret(
            name=f"{_SECRET_NAME_PREFIX}:{provider_id}",
            kind=SecretKind.IDP_OIDC,
            plaintext=client_secret,
            include_hint=False,
        )
        return ref.id

    async def _delete_client_secret(self, secret_ref: UUID) -> None:
        try:
            await self._secrets.delete_secret(secret_ref)
        except Exception:  # noqa: BLE001 — stale ref must not block provider cleanup
            log.warning("identity_provider.client_secret_delete_failed", ref=str(secret_ref))

    async def _validate_oidc_config(
        self,
        *,
        vendor: IdentityProviderVendor,
        issuer_url: str,
        client_id: str,
        entra_tenant_id: str | None,
        allowed_hosted_domains: tuple[str, ...] | None,
        clock_skew_seconds: int,
    ) -> tuple[str, str]:
        if vendor not in _OIDC_VENDORS:
            raise ValidationError(
                f"Provider vendor {vendor.value!r} is not supported for OIDC.",
                code="unsupported_oidc_vendor",
            )
        cleaned_issuer = issuer_url.strip().rstrip("/")
        cleaned_client_id = client_id.strip()
        if not cleaned_issuer:
            raise ValidationError("issuer_url is required.", code="issuer_url_required")
        if not cleaned_client_id:
            raise ValidationError("client_id is required.", code="client_id_required")

        try:
            await validate_oidc_url(
                cleaned_issuer,
                settings=self._settings,
                resolve_dns=self._http_client is None,
                field_name="issuer_url",
            )
        except OidcEgressError as exc:
            raise ValidationError(exc.detail, code=exc.code) from None

        validate_oidc_provider_policy(
            vendor=vendor,
            issuer_url=cleaned_issuer,
            entra_tenant_id=entra_tenant_id,
            allowed_hosted_domains=allowed_hosted_domains,
            clock_skew_seconds=clock_skew_seconds,
        )
        return cleaned_issuer, cleaned_client_id

    # --- Identity provider CRUD --------------------------------------------

    async def list_providers(self) -> list[IdentityProvider]:
        await self._require_admin(
            resource_type="identity_provider",
            attempted_action="identity_provider.list",
            resource_id="list",
        )
        return await self._providers.list_all()

    async def create_oidc_provider(
        self,
        *,
        name: str,
        provider_vendor: IdentityProviderVendor,
        issuer_url: str,
        client_id: str,
        client_secret: str | None = None,
        enabled: bool = False,
        scopes: Sequence[str] = ("openid", "email", "profile"),
        allowed_hosted_domains: Sequence[str] | None = None,
        entra_tenant_id: str | None = None,
        pinned_key_thumbprints: Sequence[str] | None = None,
        jit_enabled: bool = True,
        allow_email_linking: bool = True,
        role_claim_mapping: dict[str, str] | None = None,
        clock_skew_seconds: int = 60,
    ) -> IdentityProvider:
        await self._require_admin(
            resource_type="identity_provider",
            attempted_action="identity_provider.create",
            resource_id="new",
        )
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValidationError("Provider name must not be blank.", code="invalid_provider_name")

        normalized_hd = (
            tuple(_normalize_domain(d) for d in allowed_hosted_domains)
            if allowed_hosted_domains is not None
            else None
        )
        normalized_pins = (
            tuple(p.strip() for p in pinned_key_thumbprints if p.strip())
            if pinned_key_thumbprints is not None
            else None
        )
        normalized_scopes = tuple(
            dict.fromkeys(["openid", *(s.strip() for s in scopes if s.strip())])
        )
        normalized_role_map = _normalize_role_claim_mapping(role_claim_mapping)

        cleaned_issuer, cleaned_client_id = await self._validate_oidc_config(
            vendor=provider_vendor,
            issuer_url=issuer_url,
            client_id=client_id,
            entra_tenant_id=entra_tenant_id,
            allowed_hosted_domains=normalized_hd,
            clock_skew_seconds=clock_skew_seconds,
        )

        if await self._providers.get_by_name(cleaned_name) is not None:
            raise ConflictError(
                "An identity provider with this name already exists.",
                code="identity_provider_name_exists",
            )

        provider_id = uuid4()
        secret_ref: UUID | None = None
        if client_secret is not None:
            if not client_secret.strip():
                raise ValidationError(
                    "client_secret must not be empty when supplied.",
                    code="empty_client_secret",
                )
            secret_ref = await self._store_client_secret(provider_id, client_secret)

        provider = await self._providers.create(
            provider_id=provider_id,
            name=cleaned_name,
            protocol=IdentityProviderProtocol.OIDC,
            provider_vendor=provider_vendor,
            enabled=enabled,
            issuer_url=cleaned_issuer,
            client_id=cleaned_client_id,
            client_secret_ref=secret_ref,
            scopes=normalized_scopes,
            allowed_hosted_domains=normalized_hd,
            entra_tenant_id=entra_tenant_id.strip() if entra_tenant_id else None,
            pinned_key_thumbprints=normalized_pins,
            jit_enabled=jit_enabled,
            allow_email_linking=allow_email_linking,
            role_claim_mapping=normalized_role_map,
            clock_skew_seconds=clock_skew_seconds,
            created_by=self._owner_id,
        )

        await self._audit.emit(
            action=AuditAction.IDP_CREATED,
            actor=AuditActor.user(self._owner_id),
            resource_type="identity_provider",
            resource_id=str(provider.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "protocol": provider.protocol.value,
                "provider_vendor": provider.provider_vendor.value,
                "enabled": provider.enabled,
                "has_client_secret": provider.client_secret_ref is not None,
            },
        )
        return provider

    @audited_resource(
        "identity_provider.read", "identity_provider", "provider_id", missing_result=True
    )
    async def get_provider(self, provider_id: UUID) -> IdentityProvider | None:
        await self._require_admin(
            resource_type="identity_provider",
            attempted_action="identity_provider.read",
            resource_id=str(provider_id),
        )
        return await self._providers.get(provider_id)

    @audited_resource(
        "identity_provider.update", "identity_provider", "provider_id", missing_result=True
    )
    async def update_oidc_provider(
        self,
        provider_id: UUID,
        *,
        name: str | None = None,
        provider_vendor: IdentityProviderVendor | None = None,
        issuer_url: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        clear_client_secret: bool = False,
        enabled: bool | None = None,
        scopes: Sequence[str] | None = None,
        allowed_hosted_domains: Sequence[str] | None = None,
        entra_tenant_id: str | None = None,
        pinned_key_thumbprints: Sequence[str] | None = None,
        jit_enabled: bool | None = None,
        allow_email_linking: bool | None = None,
        role_claim_mapping: dict[str, str] | None = None,
        clear_role_claim_mapping: bool = False,
        clock_skew_seconds: int | None = None,
    ) -> IdentityProvider | None:
        await self._require_admin(
            resource_type="identity_provider",
            attempted_action="identity_provider.update",
            resource_id=str(provider_id),
        )
        existing = await self._providers.get(provider_id)
        if existing is None:
            return None

        eff_name = existing.name if name is None else name.strip()
        if not eff_name:
            raise ValidationError("Provider name must not be blank.", code="invalid_provider_name")
        if eff_name != existing.name and await self._providers.get_by_name(eff_name) is not None:
            raise ConflictError(
                "An identity provider with this name already exists.",
                code="identity_provider_name_exists",
            )

        eff_vendor = existing.provider_vendor if provider_vendor is None else provider_vendor
        eff_issuer = (existing.issuer_url or "") if issuer_url is None else issuer_url
        eff_client_id = (existing.client_id or "") if client_id is None else client_id
        eff_entra_tid = (
            existing.entra_tenant_id
            if entra_tenant_id is None
            else (entra_tenant_id.strip() or None)
        )
        eff_hd = (
            existing.allowed_hosted_domains
            if allowed_hosted_domains is None
            else tuple(_normalize_domain(d) for d in allowed_hosted_domains)
        )
        eff_skew = existing.clock_skew_seconds if clock_skew_seconds is None else clock_skew_seconds

        cleaned_issuer, cleaned_client_id = await self._validate_oidc_config(
            vendor=eff_vendor,
            issuer_url=eff_issuer,
            client_id=eff_client_id,
            entra_tenant_id=eff_entra_tid,
            allowed_hosted_domains=eff_hd,
            clock_skew_seconds=eff_skew,
        )

        eff_enabled = existing.enabled if enabled is None else enabled
        if existing.enabled and not eff_enabled:
            policy = await self._policies.get()
            if policy is not None and policy.auth_mode is AuthMode.SSO_ENFORCED:
                if await self._providers.count_enabled() <= 1:
                    raise ConflictError(
                        "Cannot disable the last enabled identity provider while "
                        "sso_enforced is active.",
                        code="last_enabled_idp",
                    )

        new_secret_ref = existing.client_secret_ref
        if clear_client_secret and existing.client_secret_ref is not None:
            await self._delete_client_secret(existing.client_secret_ref)
            new_secret_ref = None
        elif client_secret is not None:
            if not client_secret.strip():
                raise ValidationError(
                    "client_secret must not be empty when supplied.",
                    code="empty_client_secret",
                )
            new_secret_ref = await self._store_client_secret(provider_id, client_secret)

        eff_scopes = (
            existing.scopes
            if scopes is None
            else tuple(dict.fromkeys(["openid", *(s.strip() for s in scopes if s.strip())]))
        )
        eff_pins = (
            existing.pinned_key_thumbprints
            if pinned_key_thumbprints is None
            else tuple(p.strip() for p in pinned_key_thumbprints if p.strip())
        )
        eff_role_map = (
            None
            if clear_role_claim_mapping
            else (
                existing.role_claim_mapping
                if role_claim_mapping is None
                else _normalize_role_claim_mapping(role_claim_mapping)
            )
        )

        updated = await self._providers.update(
            provider_id,
            name=eff_name,
            provider_vendor=eff_vendor,
            enabled=eff_enabled,
            issuer_url=cleaned_issuer,
            client_id=cleaned_client_id,
            client_secret_ref=new_secret_ref,
            scopes=eff_scopes,
            allowed_hosted_domains=eff_hd,
            entra_tenant_id=eff_entra_tid,
            pinned_key_thumbprints=eff_pins,
            jit_enabled=existing.jit_enabled if jit_enabled is None else jit_enabled,
            allow_email_linking=(
                existing.allow_email_linking if allow_email_linking is None else allow_email_linking
            ),
            role_claim_mapping=eff_role_map,
            clock_skew_seconds=eff_skew,
            updated_by=self._owner_id,
        )
        if updated is None:
            return None

        await self._audit.emit(
            action=AuditAction.IDP_UPDATED,
            actor=AuditActor.user(self._owner_id),
            resource_type="identity_provider",
            resource_id=str(updated.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "protocol": updated.protocol.value,
                "provider_vendor": updated.provider_vendor.value,
                "enabled": updated.enabled,
                "has_client_secret": updated.client_secret_ref is not None,
            },
        )
        return updated

    @audited_resource(
        "identity_provider.delete", "identity_provider", "provider_id", missing_result=True
    )
    async def delete_provider(self, provider_id: UUID) -> bool:
        await self._require_admin(
            resource_type="identity_provider",
            attempted_action="identity_provider.delete",
            resource_id=str(provider_id),
        )
        existing = await self._providers.get(provider_id)
        if existing is None:
            return False

        if existing.enabled:
            policy = await self._policies.get()
            if policy is not None and policy.auth_mode is AuthMode.SSO_ENFORCED:
                if await self._providers.count_enabled() <= 1:
                    raise ConflictError(
                        "Cannot delete the last enabled identity provider while "
                        "sso_enforced is active.",
                        code="last_enabled_idp",
                    )

        deleted = await self._providers.delete(provider_id)
        if not deleted:
            return False

        if existing.client_secret_ref is not None:
            await self._delete_client_secret(existing.client_secret_ref)

        await self._audit.emit(
            action=AuditAction.IDP_DELETED,
            actor=AuditActor.user(self._owner_id),
            resource_type="identity_provider",
            resource_id=str(provider_id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "protocol": existing.protocol.value,
                "provider_vendor": existing.provider_vendor.value,
                "enabled": existing.enabled,
            },
        )
        return True

    @audited_resource(
        "identity_provider.test", "identity_provider", "provider_id", missing_result=True
    )
    async def test_provider(
        self, provider_id: UUID
    ) -> tuple[IdentityProvider, OidcDiscoveryDocument] | None:
        await self._require_admin(
            resource_type="identity_provider",
            attempted_action="identity_provider.test",
            resource_id=str(provider_id),
        )
        provider = await self._providers.get(provider_id)
        if provider is None:
            return None
        if provider.protocol is not IdentityProviderProtocol.OIDC or not provider.issuer_url:
            raise ValidationError("Only OIDC providers can be discovery-tested.", code="not_oidc")

        try:
            doc = await fetch_discovery_document(
                issuer_url=provider.issuer_url,
                settings=self._settings,
                http_client=self._http_client,
            )
        except (OidcEgressError, OidcAuthError) as exc:
            await self._audit.emit(
                action=AuditAction.IDP_TESTED,
                actor=AuditActor.user(self._owner_id),
                resource_type="identity_provider",
                resource_id=str(provider.id),
                outcome=AuditOutcome.ERROR,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "protocol": provider.protocol.value,
                    "provider_vendor": provider.provider_vendor.value,
                    "enabled": provider.enabled,
                    "reason": getattr(exc, "reason", getattr(exc, "code", "discovery_failed")),
                },
            )
            raise ValidationError(
                "OIDC discovery verification failed.",
                code="oidc_discovery_failed",
            ) from None

        updated = await self._providers.set_discovery_snapshot(
            provider.id,
            snapshot=doc.to_snapshot(),
            fetched_at=datetime.now(UTC),
        )
        if updated is None:
            return None

        await self._audit.emit(
            action=AuditAction.IDP_TESTED,
            actor=AuditActor.user(self._owner_id),
            resource_type="identity_provider",
            resource_id=str(provider.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "protocol": updated.protocol.value,
                "provider_vendor": updated.provider_vendor.value,
                "enabled": updated.enabled,
            },
        )
        return updated, doc

    # --- Corporate domain ownership ----------------------------------------

    async def list_domains(self) -> list[TenantDomain]:
        await self._require_admin(
            resource_type="tenant_domain",
            attempted_action="tenant_domain.list",
            resource_id="list",
        )
        return await self._domains.list_all()

    async def add_domain(
        self,
        *,
        domain: str,
        verification_method: DomainVerificationMethod = DomainVerificationMethod.DNS_TXT,
    ) -> TenantDomain:
        await self._require_admin(
            resource_type="tenant_domain",
            attempted_action="tenant_domain.add",
            resource_id="new",
        )
        normalized = _normalize_domain(domain)
        if await self._domains.get_by_domain(normalized) is not None:
            raise ConflictError("Domain is already claimed by this tenant.", code="domain_exists")

        token = f"lumen-verify={pysecrets.token_urlsafe(24)}"
        created = await self._domains.create(
            domain=normalized,
            verification_token=token,
            verification_method=verification_method,
        )
        await self._audit.emit(
            action=AuditAction.TENANT_DOMAIN_ADDED,
            actor=AuditActor.user(self._owner_id),
            resource_type="tenant_domain",
            resource_id=str(created.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "domain": created.domain,
                "verification_method": created.verification_method.value,
            },
        )
        return created

    @audited_resource("tenant_domain.verify", "tenant_domain", "domain_id", missing_result=True)
    async def verify_domain(
        self,
        domain_id: UUID,
        *,
        verification_method: DomainVerificationMethod = DomainVerificationMethod.OPERATOR_BOOTSTRAP,
    ) -> TenantDomain | None:
        await self._require_admin(
            resource_type="tenant_domain",
            attempted_action="tenant_domain.verify",
            resource_id=str(domain_id),
        )
        domain = await self._domains.get(domain_id)
        if domain is None:
            return None

        # Prevent cross-tenant verified domain hijacking (INV-1 / ADR-0043 §7).
        existing_global = await UserLookupRepository(self._session).find_verified_domain(
            domain.domain
        )
        if existing_global is not None and existing_global.tenant_id != self._tenant_id:
            raise ConflictError(
                "Domain is already verified by another tenant.",
                code="domain_verified_elsewhere",
            )

        try:
            verified = await self._domains.mark_verified(
                domain_id,
                verified_by=self._owner_id,
                verification_method=verification_method,
            )
        except IntegrityError:
            raise ConflictError(
                "Domain is already verified by another tenant.",
                code="domain_verified_elsewhere",
            ) from None
        if verified is None:
            return None

        await self._audit.emit(
            action=AuditAction.TENANT_DOMAIN_VERIFIED,
            actor=AuditActor.user(self._owner_id),
            resource_type="tenant_domain",
            resource_id=str(verified.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "domain": verified.domain,
                "verification_method": verified.verification_method.value,
            },
        )
        return verified

    @audited_resource("tenant_domain.delete", "tenant_domain", "domain_id", missing_result=True)
    async def delete_domain(self, domain_id: UUID) -> bool:
        await self._require_admin(
            resource_type="tenant_domain",
            attempted_action="tenant_domain.delete",
            resource_id=str(domain_id),
        )
        existing = await self._domains.get(domain_id)
        if existing is None:
            return False
        deleted = await self._domains.delete(domain_id)
        if not deleted:
            return False
        await self._audit.emit(
            action=AuditAction.TENANT_DOMAIN_DELETED,
            actor=AuditActor.user(self._owner_id),
            resource_type="tenant_domain",
            resource_id=str(domain_id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "domain": existing.domain,
                "verification_method": existing.verification_method.value,
            },
        )
        return True

    # --- Tenant auth policy & break-glass admins ----------------------------

    async def get_auth_policy(self) -> TenantAuthPolicy:
        await self._require_admin(
            resource_type="tenant",
            attempted_action="tenant.auth_policy.read",
            resource_id=str(self._tenant_id),
        )
        existing = await self._policies.get()
        if existing is not None:
            return existing
        now = datetime.now(UTC)
        return TenantAuthPolicy(
            tenant_id=self._tenant_id,
            auth_mode=AuthMode.LOCAL_ONLY,
            default_idp_id=None,
            scim_enabled=False,
            scim_reconcile_max_age_hours=None,
            break_glass_max_admins=2,
            updated_by=None,
            created_at=now,
            updated_at=now,
        )

    async def update_auth_policy(
        self,
        *,
        auth_mode: AuthMode,
        default_idp_id: UUID | None = None,
        break_glass_max_admins: int = 2,
    ) -> TenantAuthPolicy:
        await self._require_admin(
            resource_type="tenant",
            attempted_action="tenant.auth_policy.update",
            resource_id=str(self._tenant_id),
        )
        if break_glass_max_admins < 1 or break_glass_max_admins > 5:
            raise ValidationError(
                "break_glass_max_admins must be between 1 and 5.",
                code="invalid_break_glass_max",
            )

        if default_idp_id is not None:
            idp = await self._providers.get(default_idp_id)
            if idp is None:
                raise ValidationError(
                    "default_idp_id does not reference an identity provider in this tenant.",
                    code="invalid_default_idp",
                )

        if auth_mode is AuthMode.SSO_ENFORCED:
            enabled_count = await self._providers.count_enabled()
            if enabled_count < 1:
                raise ConflictError(
                    "Enabling sso_enforced requires at least one enabled identity provider.",
                    code="sso_enforced_requires_idp",
                )
            break_glass_admins = await self._users.list_active_break_glass_admins()
            if len(break_glass_admins) < 1:
                raise ConflictError(
                    "Enabling sso_enforced requires at least one active break-glass admin "
                    "with a local password.",
                    code="sso_enforced_requires_break_glass_admin",
                )

        existing = await self._policies.get()
        updated = await self._policies.upsert(
            auth_mode=auth_mode,
            default_idp_id=default_idp_id,
            scim_enabled=existing.scim_enabled if existing is not None else False,
            scim_reconcile_max_age_hours=(
                existing.scim_reconcile_max_age_hours if existing is not None else None
            ),
            break_glass_max_admins=break_glass_max_admins,
            updated_by=self._owner_id,
        )
        await self._audit.emit(
            action=AuditAction.TENANT_AUTH_POLICY_UPDATED,
            actor=AuditActor.user(self._owner_id),
            resource_type="tenant",
            resource_id=str(self._tenant_id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "auth_mode": updated.auth_mode.value,
                "scim_enabled": updated.scim_enabled,
            },
        )
        return updated

    @audited_resource("user.break_glass.update", "user", "member_id", missing_result=True)
    async def set_member_break_glass(self, member_id: UUID, *, is_break_glass: bool) -> User | None:
        await self._require_admin(
            resource_type="user",
            attempted_action="user.break_glass.update",
            resource_id=str(member_id),
        )
        target = await self._users.get(member_id)
        if target is None:
            return None

        policy = await self._policies.get()
        max_admins = policy.break_glass_max_admins if policy is not None else 2

        if is_break_glass:
            if not target.is_active or Role.ADMIN not in target.roles or not target.password_hash:
                raise ConflictError(
                    "Only active admin users with a local password may be designated break-glass.",
                    code="break_glass_ineligible",
                )
            current = await self._users.list_active_break_glass_admins()
            if target.id not in {u.id for u in current} and len(current) >= max_admins:
                raise ConflictError(
                    f"Tenant already has the maximum of {max_admins} break-glass admins.",
                    code="break_glass_limit_reached",
                )
        else:
            if (
                policy is not None
                and policy.auth_mode is AuthMode.SSO_ENFORCED
                and target.is_break_glass
            ):
                current = await self._users.list_active_break_glass_admins()
                remaining = [u for u in current if u.id != target.id]
                if not remaining:
                    raise ConflictError(
                        "Cannot remove the last active break-glass admin while "
                        "sso_enforced is active.",
                        code="last_break_glass_admin",
                    )

        updated = await self._users.set_break_glass(member_id, is_break_glass=is_break_glass)
        if updated is None:
            return None
        await self._audit.emit(
            action=AuditAction.USER_BREAK_GLASS_UPDATED,
            actor=AuditActor.user(self._owner_id),
            resource_type="user",
            resource_id=str(updated.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={"is_break_glass": updated.is_break_glass},
        )
        return updated


def build_identity_provider_service(
    session: AsyncSession,
    *,
    settings: Settings,
    tenant_id: UUID,
    owner_id: UUID,
    roles: tuple[Role, ...],
    audit: AuditSink,
    denials: PermissionDeniedContext,
    request_id: str,
    source_ip: str,
    http_client: httpx.AsyncClient | None = None,
) -> IdentityProviderService:
    """Assemble an :class:`IdentityProviderService` with the CC-C vault wired in."""
    secrets = build_secrets_service(
        session,
        settings=settings,
        tenant_id=tenant_id,
        owner_id=owner_id,
        roles=roles,
        audit=audit,
        request_id=request_id,
        source_ip=source_ip,
    )
    return IdentityProviderService(
        session,
        settings=settings,
        tenant_id=tenant_id,
        owner_id=owner_id,
        roles=roles,
        secrets=secrets,
        audit=audit,
        denials=denials,
        request_id=request_id,
        source_ip=source_ip,
        http_client=http_client,
    )


__all__ = ["IdentityProviderService", "build_identity_provider_service"]

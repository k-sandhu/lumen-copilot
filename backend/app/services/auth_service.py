"""Auth use-cases — login, refresh, logout (spec 0004 §2.3).

The orchestration layer (ADR-0004: ``services/`` compose adapters; routers call
exactly one service). It pairs ``auth/`` (hashing, token mint/verify — the only
token validator) with the ``db/`` repositories (the only SQL) and emits the
product-audit events for auth (``auth.login`` / ``auth.login_failed`` /
``auth.logout``, spec 0004 §2.4 — through the one audit sink).

Tenant binding (spec 0004 §2.3): a principal belongs to exactly one tenant,
bound **at the token**. Because repositories are tenant-scoped, login must first
resolve which tenant an email belongs to. For the MVP (one principal → one
tenant, email unique within a tenant) we resolve the user across tenants via a
tenant-agnostic lookup, then scope every subsequent operation to that tenant.

Failures are uniform: a wrong password and an unknown account both raise
:class:`InvalidCredentialsError` → a generic 401 (no account-existence
disclosure). An invalid/expired/revoked refresh token raises
:class:`InvalidTokenError` → 401 (INV-4).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import (
    InvalidCredentialsError,
    InvalidTokenError,
    MintedAccessToken,
    Principal,
    dummy_verify_async,
    generate_auth_code,
    generate_refresh_token,
    hash_auth_code,
    hash_refresh_token,
    is_valid_native_redirect_uri,
    is_valid_pkce_challenge,
    mint_access_token,
    verify_password_async,
    verify_pkce_s256,
)
from app.core.config import Settings
from app.core.errors import ForbiddenError, ValidationError
from app.db.audit_transactions import DurableAuditTransactions
from app.db.repositories import (
    AuditEventRepository,
    NativeAuthCodeRepository,
    RefreshTokenRepository,
    TenantAuthPolicyRepository,
    UserLookupRepository,
    UserRepository,
)
from app.db.tenant_context import bind_bypass, bind_tenant
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditEvent, AuditOutcome, AuthMode, Role, User
from app.services.audit import AuditSink

_BREAK_GLASS_MAX_REFRESH_TTL_SECONDS = 3600


def _as_utc(value: datetime) -> datetime:
    """Treat a naive datetime as UTC; pass an aware one through.

    The ``expires_at`` column is ``timezone=True`` so Postgres returns an aware
    value, but SQLite (used by the offline tests) has no tz type and returns a
    naive one. Normalizing here keeps the expiry comparison correct on both —
    the stored instants are always UTC by construction (``datetime.now(UTC)``).
    """
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    """The result of a successful login/refresh.

    ``access`` is the bearer JWT (+ its lifetime for ``expires_in``);
    ``refresh_token`` is the opaque rotating token the router sets as an
    httpOnly cookie on web routes (or returns in the JSON body on native
    desktop routes).
    """

    access: MintedAccessToken
    refresh_token: str
    device_id: str | None = None
    token_family_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class IssuedNativeAuthCode:
    """Short-lived single-use OAuth2 PKCE authorization code (ADR-0045 §3.2)."""

    code: str
    expires_in: int
    state: str | None = None


_NATIVE_AUTH_CODE_TTL_SECONDS = 60
_CLIENT_KIND_WEB = "web"
_CLIENT_KIND_DESKTOP = "desktop"


class AuthService:
    """Login / refresh / logout, plus RBAC role assertion (spec 0004 §2.3)."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        *,
        durable_audit: DurableAuditTransactions | None = None,
    ) -> None:
        if durable_audit is not None:
            durable_audit.assert_independent_from(session)
        self._session = session
        self._settings = settings
        self._durable_audit = durable_audit

    # --- internal helpers ---------------------------------------------------

    def _audit(self, tenant_id: UUID) -> AuditSink:
        """The one audit sink, scoped to the resolved tenant (INV-6, #720).

        Every auth event goes through :meth:`AuditSink.emit`, so its envelope is
        validated fail-closed like every other audit write: a malformed event
        raises :class:`~app.domain.audit.AuditEnvelopeError` and nothing is
        persisted. The sink flushes, never commits — the router owns the commit,
        so the event lands atomically with the token write it records.
        """
        return AuditSink(AuditEventRepository(self._session, tenant_id))

    async def _issue_tokens(
        self,
        user: User,
        *,
        auth_method: str = "local",
        refresh_ttl_seconds: int | None = None,
        client_kind: str = _CLIENT_KIND_WEB,
        device_id: str | None = None,
        token_family_id: UUID | None = None,
    ) -> IssuedTokens:
        principal = Principal.from_user(user, auth_method=auth_method)
        access = mint_access_token(principal, self._settings)
        raw_refresh = generate_refresh_token()
        ttl = (
            refresh_ttl_seconds
            if refresh_ttl_seconds is not None
            else self._settings.refresh_token_ttl_seconds
        )
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl)
        await RefreshTokenRepository(self._session, user.tenant_id).create(
            user_id=user.id,
            token_hash=hash_refresh_token(raw_refresh),
            expires_at=expires_at,
            client_kind=client_kind,
            device_id=device_id,
            token_family_id=token_family_id,
        )
        return IssuedTokens(
            access=access,
            refresh_token=raw_refresh,
            device_id=device_id,
            token_family_id=token_family_id,
        )

    # --- use-cases ----------------------------------------------------------

    async def login(
        self,
        *,
        email: str,
        password: str,
        request_id: str,
        source_ip: str,
    ) -> IssuedTokens:
        """Verify credentials and issue an access + refresh token pair.

        Raises:
            InvalidCredentialsError: no such user OR wrong password — identical
                401 either way (no account-existence disclosure, spec 0004 §2.3).
        """
        if self._durable_audit is None:
            raise RuntimeError(
                "AuthService.login requires an independent DurableAuditTransactions provider."
            )
        # Pre-identity: the tenant is not yet known, so the email lookup is
        # tenant-agnostic by design. Opt this transaction into the RLS bypass
        # sentinel (#17) — a no-op off Postgres — so the lookup and the
        # subsequent tenant-scoped writes (refresh token + audit) are permitted
        # under row-level security. Everything written still carries the
        # resolved user's tenant_id (the repository sets it explicitly).
        await bind_bypass(self._session)
        user = await UserLookupRepository(self._session).find_by_email(email)
        if user is None:
            # Burn a verify's worth of CPU so timing does not reveal non-existence.
            # Off the event loop (#512): this path needs no account, so leaving it
            # inline lets any caller park the worker with invented addresses.
            await dummy_verify_async()
            await self._record_login_failed(
                email=email, request_id=request_id, source_ip=source_ip, tenant_id=None
            )
            raise InvalidCredentialsError()

        if not user.is_active:
            await dummy_verify_async()
            await bind_tenant(self._session, user.tenant_id)
            await self._record_login_failed(
                email=user.email,
                request_id=request_id,
                source_ip=source_ip,
                tenant_id=user.tenant_id,
                actor_id=user.id,
                reason="user_deprovisioned",
            )
            raise InvalidCredentialsError()

        if user.password_hash is None:
            await dummy_verify_async()
            await bind_tenant(self._session, user.tenant_id)
            await self._record_login_failed(
                email=user.email,
                request_id=request_id,
                source_ip=source_ip,
                tenant_id=user.tenant_id,
                actor_id=user.id,
                reason="no_local_password",
            )
            raise InvalidCredentialsError()

        await bind_tenant(self._session, user.tenant_id)
        policy = await TenantAuthPolicyRepository(self._session, user.tenant_id).get()
        sso_enforced = policy is not None and policy.auth_mode is AuthMode.SSO_ENFORCED
        is_break_glass_admin = user.is_break_glass and Role.ADMIN in user.roles

        if sso_enforced and not is_break_glass_admin:
            await dummy_verify_async()
            await self._record_login_failed(
                email=user.email,
                request_id=request_id,
                source_ip=source_ip,
                tenant_id=user.tenant_id,
                actor_id=user.id,
                reason="sso_enforced",
            )
            raise InvalidCredentialsError()
        # Argon2id is CPU-hard by design — verified on a thread so a login does
        # not stall every other request in this worker (#512).
        if not await verify_password_async(user.password_hash, password):
            # Persist ``auth.login_failed`` in an independent tenant-bound audit
            # transaction so the 401 rollback never drops the evidence (#354, INV-6).
            await self._record_login_failed(
                email=user.email,
                request_id=request_id,
                source_ip=source_ip,
                tenant_id=user.tenant_id,
                actor_id=user.id,
            )
            raise InvalidCredentialsError()

        if sso_enforced and is_break_glass_admin:
            tokens = await self._issue_tokens(
                user,
                auth_method="break_glass",
                refresh_ttl_seconds=min(
                    self._settings.refresh_token_ttl_seconds,
                    _BREAK_GLASS_MAX_REFRESH_TTL_SECONDS,
                ),
            )
            await self._audit(user.tenant_id).emit(
                action=AuditAction.AUTH_BREAK_GLASS_LOGIN,
                actor=AuditActor.user(user.id),
                resource_type="session",
                resource_id=str(user.id),
                outcome=AuditOutcome.ALLOWED,
                request_id=request_id,
                source_ip=source_ip,
                metadata={"auth_method": "break_glass"},
            )
            return tokens

        tokens = await self._issue_tokens(user)
        await self._audit(user.tenant_id).emit(
            action=AuditAction.AUTH_LOGIN,
            actor=AuditActor.user(user.id),
            resource_type="session",
            resource_id=str(user.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
        )
        return tokens

    async def refresh(
        self,
        *,
        raw_refresh_token: str | None,
        request_id: str | None = None,
        source_ip: str | None = None,
    ) -> IssuedTokens:
        """Rotate a valid refresh token into a fresh access + refresh pair.

        Rotation: the presented token is revoked and a new one issued, so a
        replayed (already-rotated) token fails. An expired, revoked, unknown, or
        missing token raises :class:`InvalidTokenError` → 401 (INV-4).
        """
        if not raw_refresh_token:
            raise InvalidTokenError()

        token_hash = hash_refresh_token(raw_refresh_token)
        # Pre-identity: the refresh cookie carries no tenant, so resolving the
        # owning token row is tenant-agnostic. Opt into the RLS bypass sentinel
        # (#17, a no-op off Postgres) for this lookup; the rotation + re-issue
        # below stay within the resolved token's tenant.
        await bind_bypass(self._session)
        token = await UserLookupRepository(self._session).find_refresh_token_owner(token_hash)
        if token is None or token.revoked_at is not None:
            raise InvalidTokenError()
        # Surface separation (ADR-0045 §3.2 / N-9): the web cookie endpoint
        # accepts ONLY web tokens. A desktop token presented as a web cookie
        # fails closed with 401 and audits ``auth.login_failed`` (INV-4/INV-6).
        if token.client_kind != _CLIENT_KIND_WEB:
            await bind_tenant(self._session, token.tenant_id)
            await self._audit(token.tenant_id).emit(
                action=AuditAction.AUTH_LOGIN_FAILED,
                actor=AuditActor.user(token.user_id),
                resource_type="session",
                resource_id=str(token.user_id),
                outcome=AuditOutcome.DENIED,
                request_id=request_id or "unknown",
                source_ip=source_ip or "unknown",
                metadata={
                    "client_surface": _CLIENT_KIND_WEB,
                    "reason": "cross_surface_token",
                },
            )
            raise InvalidTokenError()

        if _as_utc(token.expires_at) <= datetime.now(UTC):
            raise InvalidTokenError()

        # Identity resolved → re-scope the GUC from the bypass sentinel to the
        # token's tenant, so the lookups + rotation writes below run under that
        # tenant's RLS scope (#17, defense in depth).
        await bind_tenant(self._session, token.tenant_id)
        user = await UserRepository(self._session, token.tenant_id).get(token.user_id)
        if user is None or not user.is_active:
            raise InvalidTokenError()

        # Rotate: revoke the presented token, then issue a new pair.
        await RefreshTokenRepository(self._session, token.tenant_id).revoke(token_hash)
        return await self._issue_tokens(user, client_kind=_CLIENT_KIND_WEB)

    async def logout(
        self,
        principal: Principal,
        *,
        raw_refresh_token: str | None,
        request_id: str,
        source_ip: str,
    ) -> None:
        """Revoke the presented refresh token and audit the logout.

        Idempotent: an absent/already-revoked token is not an error (the client
        is logging out regardless). Revocation is tenant-scoped to the caller.
        """
        # The principal carries the tenant, so bind the RLS GUC to it for the
        # revoke + audit write (#17; a no-op off Postgres). ``/auth/logout`` does
        # not depend on ``current_tenant`` (it takes the principal directly), so
        # the GUC is bound here rather than by the request dependency.
        await bind_tenant(self._session, principal.tenant_id)
        if raw_refresh_token:
            await RefreshTokenRepository(self._session, principal.tenant_id).revoke(
                hash_refresh_token(raw_refresh_token)
            )
        await self._audit(principal.tenant_id).emit(
            action=AuditAction.AUTH_LOGOUT,
            actor=AuditActor.user(principal.user_id),
            resource_type="session",
            resource_id=str(principal.user_id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
        )

    # --- Native desktop auth use-cases (ADR-0045 §3.2, #1117) ---------------

    async def native_login(
        self,
        *,
        email: str,
        password: str,
        device_id: str,
        client_kind: str = _CLIENT_KIND_DESKTOP,
        request_id: str,
        source_ip: str,
    ) -> IssuedTokens:
        """Authenticate a native desktop client with email + password + device binding."""
        clean_device_id = device_id.strip()
        if client_kind != _CLIENT_KIND_DESKTOP or not clean_device_id:
            raise ValidationError(
                "Native desktop login requires client_kind='desktop' and device_id."
            )

        await bind_bypass(self._session)
        user = await UserLookupRepository(self._session).find_by_email(email)
        if user is None:
            await dummy_verify_async()
            raise InvalidCredentialsError()

        if not user.is_active:
            await dummy_verify_async()
            await bind_tenant(self._session, user.tenant_id)
            await self._record_login_failed(
                email=user.email,
                request_id=request_id,
                source_ip=source_ip,
                tenant_id=user.tenant_id,
                actor_id=user.id,
                reason="user_deprovisioned",
                extra_metadata={
                    "client_surface": _CLIENT_KIND_DESKTOP,
                    "device_id": clean_device_id,
                },
            )
            raise InvalidCredentialsError()

        if user.password_hash is None:
            await dummy_verify_async()
            await bind_tenant(self._session, user.tenant_id)
            await self._record_login_failed(
                email=user.email,
                request_id=request_id,
                source_ip=source_ip,
                tenant_id=user.tenant_id,
                actor_id=user.id,
                reason="no_local_password",
                extra_metadata={
                    "client_surface": _CLIENT_KIND_DESKTOP,
                    "device_id": clean_device_id,
                },
            )
            raise InvalidCredentialsError()

        if not await verify_password_async(user.password_hash, password):
            await bind_tenant(self._session, user.tenant_id)
            await self._record_login_failed(
                email=user.email,
                request_id=request_id,
                source_ip=source_ip,
                tenant_id=user.tenant_id,
                actor_id=user.id,
                extra_metadata={
                    "client_surface": _CLIENT_KIND_DESKTOP,
                    "device_id": clean_device_id,
                },
            )
            raise InvalidCredentialsError()

        await bind_tenant(self._session, user.tenant_id)
        family_id = uuid4()
        tokens = await self._issue_tokens(
            user,
            client_kind=_CLIENT_KIND_DESKTOP,
            device_id=clean_device_id,
            token_family_id=family_id,
        )
        await self._audit(user.tenant_id).emit(
            action=AuditAction.AUTH_NATIVE_LOGIN,
            actor=AuditActor.user(user.id),
            resource_type="session",
            resource_id=str(user.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={
                "client_surface": _CLIENT_KIND_DESKTOP,
                "grant_type": "password",
                "device_id": clean_device_id,
                "token_family_id": str(family_id),
            },
        )
        return tokens

    async def native_authorize(
        self,
        principal: Principal,
        *,
        code_challenge: str,
        code_challenge_method: str,
        redirect_uri: str,
        device_id: str,
        state: str | None = None,
    ) -> IssuedNativeAuthCode:
        """Mint a single-use 60s PKCE (S256) authorization code for a signed-in user."""
        clean_device_id = device_id.strip()
        if not clean_device_id:
            raise ValidationError("device_id must be non-empty.")
        if code_challenge_method != "S256" or not is_valid_pkce_challenge(code_challenge):
            raise ValidationError("Invalid PKCE S256 code_challenge.")
        if not is_valid_native_redirect_uri(redirect_uri):
            raise ValidationError("Invalid native redirect_uri.")

        await bind_tenant(self._session, principal.tenant_id)
        user = await UserRepository(self._session, principal.tenant_id).get(principal.user_id)
        if user is None or not user.is_active:
            raise InvalidTokenError()

        raw_code = generate_auth_code()
        expires_at = datetime.now(UTC) + timedelta(seconds=_NATIVE_AUTH_CODE_TTL_SECONDS)
        await NativeAuthCodeRepository(self._session, principal.tenant_id).create(
            user_id=principal.user_id,
            code_hash=hash_auth_code(raw_code),
            code_challenge=code_challenge,
            code_challenge_method="S256",
            redirect_uri=redirect_uri,
            device_id=clean_device_id,
            expires_at=expires_at,
        )
        return IssuedNativeAuthCode(
            code=raw_code,
            expires_in=_NATIVE_AUTH_CODE_TTL_SECONDS,
            state=state,
        )

    async def native_exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        redirect_uri: str,
        device_id: str,
        client_kind: str = _CLIENT_KIND_DESKTOP,
        request_id: str,
        source_ip: str,
    ) -> IssuedTokens:
        """Exchange a single-use PKCE authorization code for desktop access + refresh tokens."""
        clean_device_id = device_id.strip()
        if client_kind != _CLIENT_KIND_DESKTOP or not clean_device_id:
            raise ValidationError(
                "Native token exchange requires client_kind='desktop' and device_id."
            )
        if not code:
            raise InvalidTokenError()

        code_hash = hash_auth_code(code)
        await bind_bypass(self._session)
        record = await UserLookupRepository(self._session).find_native_auth_code(code_hash)
        if record is None:
            raise InvalidTokenError()

        await bind_tenant(self._session, record.tenant_id)

        async def _deny(reason: str) -> None:
            await self._audit(record.tenant_id).emit(
                action=AuditAction.AUTH_LOGIN_FAILED,
                actor=AuditActor.user(record.user_id),
                resource_type="session",
                resource_id=str(record.user_id),
                outcome=AuditOutcome.DENIED,
                request_id=request_id,
                source_ip=source_ip,
                metadata={
                    "client_surface": _CLIENT_KIND_DESKTOP,
                    "grant_type": "authorization_code",
                    "device_id": clean_device_id,
                    "reason": reason,
                },
            )

        if record.consumed_at is not None:
            await _deny("code_replayed")
            raise InvalidTokenError()
        if _as_utc(record.expires_at) <= datetime.now(UTC):
            await _deny("code_expired")
            raise InvalidTokenError()
        if record.redirect_uri != redirect_uri:
            await _deny("redirect_uri_mismatch")
            raise InvalidTokenError()
        if record.device_id != clean_device_id:
            await _deny("device_mismatch")
            raise InvalidTokenError()
        if not verify_pkce_s256(code_verifier, record.code_challenge):
            await _deny("pkce_verification_failed")
            raise InvalidTokenError()

        consumed = await NativeAuthCodeRepository(self._session, record.tenant_id).consume(
            code_hash
        )
        if not consumed:
            await _deny("code_replayed")
            raise InvalidTokenError()

        user = await UserRepository(self._session, record.tenant_id).get(record.user_id)
        if user is None or not user.is_active:
            raise InvalidTokenError()

        family_id = uuid4()
        tokens = await self._issue_tokens(
            user,
            client_kind=_CLIENT_KIND_DESKTOP,
            device_id=clean_device_id,
            token_family_id=family_id,
        )
        await self._audit(user.tenant_id).emit(
            action=AuditAction.AUTH_NATIVE_LOGIN,
            actor=AuditActor.user(user.id),
            resource_type="session",
            resource_id=str(user.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={
                "client_surface": _CLIENT_KIND_DESKTOP,
                "grant_type": "authorization_code",
                "device_id": clean_device_id,
                "token_family_id": str(family_id),
            },
        )
        return tokens

    async def native_refresh(
        self,
        *,
        raw_refresh_token: str | None,
        device_id: str,
        client_kind: str = _CLIENT_KIND_DESKTOP,
        request_id: str,
        source_ip: str,
    ) -> IssuedTokens:
        """Rotate a device-bound desktop refresh token with reuse-detection family revocation.

        Invariants (ADR-0045 §3.2, N-8, N-9, INV-4, INV-6):
        - Rejects non-desktop tokens (web cookie tokens presented here → 401 + audit).
        - Presenting a revoked/already-rotated desktop token revokes its entire
          ``token_family_id``, emits ``auth.native_refresh_replayed``, and raises 401.
        - Presenting a token bound to a different ``device_id`` or expired token fails
          closed with 401 and emits ``auth.login_failed``.
        - On success, revokes the presented token and issues a fresh pair in the SAME
          ``token_family_id``, emitting ``auth.native_refresh``.
        """
        clean_device_id = device_id.strip()
        if client_kind != _CLIENT_KIND_DESKTOP or not clean_device_id:
            raise ValidationError("Native refresh requires client_kind='desktop' and device_id.")
        if not raw_refresh_token:
            raise InvalidTokenError()

        token_hash = hash_refresh_token(raw_refresh_token)
        await bind_bypass(self._session)
        token = await UserLookupRepository(self._session).find_refresh_token_owner(token_hash)
        if token is None:
            raise InvalidTokenError()

        await bind_tenant(self._session, token.tenant_id)
        repo = RefreshTokenRepository(self._session, token.tenant_id)

        # Surface separation (N-9): web cookie tokens cannot use native body-refresh.
        if token.client_kind != _CLIENT_KIND_DESKTOP:
            await self._audit(token.tenant_id).emit(
                action=AuditAction.AUTH_LOGIN_FAILED,
                actor=AuditActor.user(token.user_id),
                resource_type="session",
                resource_id=str(token.user_id),
                outcome=AuditOutcome.DENIED,
                request_id=request_id,
                source_ip=source_ip,
                metadata={
                    "client_surface": _CLIENT_KIND_DESKTOP,
                    "device_id": clean_device_id,
                    "reason": "cross_surface_token",
                },
            )
            raise InvalidTokenError()

        # Replay detection (N-8): reuse of an already-rotated/revoked token revokes
        # the entire rotation family so both attacker and stolen chain are invalidated.
        if token.revoked_at is not None:
            if token.token_family_id is not None:
                await repo.revoke_family(token.token_family_id)
            await self._audit(token.tenant_id).emit(
                action=AuditAction.AUTH_NATIVE_REFRESH_REPLAYED,
                actor=AuditActor.user(token.user_id),
                resource_type="session",
                resource_id=str(token.user_id),
                outcome=AuditOutcome.DENIED,
                request_id=request_id,
                source_ip=source_ip,
                metadata={
                    "client_surface": _CLIENT_KIND_DESKTOP,
                    "device_id": clean_device_id,
                    "token_family_id": str(token.token_family_id)
                    if token.token_family_id is not None
                    else "unknown",
                },
            )
            raise InvalidTokenError()

        # Cross-device check (AC-N): token must match the presenting device_id.
        if token.device_id != clean_device_id:
            await self._audit(token.tenant_id).emit(
                action=AuditAction.AUTH_LOGIN_FAILED,
                actor=AuditActor.user(token.user_id),
                resource_type="session",
                resource_id=str(token.user_id),
                outcome=AuditOutcome.DENIED,
                request_id=request_id,
                source_ip=source_ip,
                metadata={
                    "client_surface": _CLIENT_KIND_DESKTOP,
                    "device_id": clean_device_id,
                    "reason": "device_mismatch",
                },
            )
            raise InvalidTokenError()

        if _as_utc(token.expires_at) <= datetime.now(UTC):
            await self._audit(token.tenant_id).emit(
                action=AuditAction.AUTH_LOGIN_FAILED,
                actor=AuditActor.user(token.user_id),
                resource_type="session",
                resource_id=str(token.user_id),
                outcome=AuditOutcome.DENIED,
                request_id=request_id,
                source_ip=source_ip,
                metadata={
                    "client_surface": _CLIENT_KIND_DESKTOP,
                    "device_id": clean_device_id,
                    "reason": "token_expired",
                },
            )
            raise InvalidTokenError()

        user = await UserRepository(self._session, token.tenant_id).get(token.user_id)
        if user is None or not user.is_active:
            raise InvalidTokenError()

        family_id = token.token_family_id or uuid4()
        await repo.revoke(token_hash)
        issued = await self._issue_tokens(
            user,
            client_kind=_CLIENT_KIND_DESKTOP,
            device_id=clean_device_id,
            token_family_id=family_id,
        )
        await self._audit(user.tenant_id).emit(
            action=AuditAction.AUTH_NATIVE_REFRESH,
            actor=AuditActor.user(user.id),
            resource_type="session",
            resource_id=str(user.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={
                "client_surface": _CLIENT_KIND_DESKTOP,
                "device_id": clean_device_id,
                "token_family_id": str(family_id),
            },
        )
        return issued

    async def native_logout(
        self,
        principal: Principal,
        *,
        raw_refresh_token: str | None,
        device_id: str,
        client_kind: str = _CLIENT_KIND_DESKTOP,
        revoke_all_device_tokens: bool = False,
        request_id: str,
        source_ip: str,
    ) -> None:
        """Revoke the desktop refresh token (and optionally all tokens for ``device_id``)."""
        clean_device_id = device_id.strip()
        if client_kind != _CLIENT_KIND_DESKTOP or not clean_device_id:
            raise ValidationError("Native logout requires client_kind='desktop' and device_id.")

        await bind_tenant(self._session, principal.tenant_id)
        repo = RefreshTokenRepository(self._session, principal.tenant_id)
        if raw_refresh_token:
            token_hash = hash_refresh_token(raw_refresh_token)
            existing = await repo.get_by_hash(token_hash)
            if (
                existing is not None
                and existing.user_id == principal.user_id
                and existing.client_kind == _CLIENT_KIND_DESKTOP
            ):
                await repo.revoke(token_hash)
                if existing.token_family_id is not None:
                    await repo.revoke_family(existing.token_family_id)
        if revoke_all_device_tokens or not raw_refresh_token:
            await repo.revoke_device(user_id=principal.user_id, device_id=clean_device_id)

        await self._audit(principal.tenant_id).emit(
            action=AuditAction.AUTH_LOGOUT,
            actor=AuditActor.user(principal.user_id),
            resource_type="session",
            resource_id=str(principal.user_id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={
                "client_surface": _CLIENT_KIND_DESKTOP,
                "device_id": clean_device_id,
            },
        )

    async def _record_login_failed(
        self,
        *,
        email: str,
        tenant_id: UUID | None,
        request_id: str,
        source_ip: str,
        actor_id: UUID | None = None,
        reason: str = "invalid_credentials",
        extra_metadata: dict[str, object] | None = None,
    ) -> None:
        """Persist a durable failed-login audit event (spec 0004 §2.4, #354).

        An unknown account has no tenant to scope the event to; we skip the
        write in that case (there is no tenant boundary to attribute it to) —
        the generic 401 still fires. A failed login for a *known* account is
        attributed to that user's tenant and committed in an independent,
        tenant-bound audit transaction so the 401 exception / request-session
        rollback never drops the evidence (INV-6) and never commits unrelated
        caller work (R1-001). Metadata is intentionally closed: only the
        canonical account email and stable failure reason are recorded — never
        passwords or raw secrets.
        """
        if tenant_id is None or actor_id is None:
            return
        if self._durable_audit is None:
            raise RuntimeError(
                "AuthService.login requires an independent DurableAuditTransactions provider."
            )
        event_id = uuid4()
        metadata: dict[str, object] = {"email": email, "reason": reason}
        if extra_metadata:
            metadata.update(extra_metadata)

        async def _emit(repository: AuditEventRepository) -> AuditEvent:
            return await AuditSink(repository).emit(
                event_id=event_id,
                action=AuditAction.AUTH_LOGIN_FAILED,
                actor=AuditActor.user(actor_id),
                resource_type="session",
                # The envelope requires a resource id (spec 0004 §2.4): the account
                # the attempt targeted — the same resource ``auth.login`` records.
                resource_id=str(actor_id),
                outcome=AuditOutcome.DENIED,
                request_id=request_id,
                source_ip=source_ip,
                metadata=metadata,
            )

        await self._durable_audit.execute_idempotent(tenant_id, event_id, _emit)


def require_role(principal: Principal, role: Role) -> None:
    """Assert the principal holds ``role`` — the RBAC chokepoint (INV-5).

    Role checks live in ``services/`` (spec 0004 §2.3). A principal lacking the
    role gets a 403 (authenticated but not permitted), distinct from the 401 an
    unauthenticated caller gets. This is the seam wave-2 role-gated routes call.

    Raises:
        ForbiddenError: the principal does not hold ``role`` (INV-5 → 403).
    """
    if not principal.has_role(role):
        raise ForbiddenError(f"This action requires the {role.value!r} role.")

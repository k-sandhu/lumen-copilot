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
    generate_refresh_token,
    hash_refresh_token,
    mint_access_token,
    verify_password_async,
)
from app.core.config import Settings
from app.core.errors import ForbiddenError
from app.db.audit_transactions import DurableAuditTransactions
from app.db.repositories import (
    AuditEventRepository,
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
    httpOnly cookie (it is never returned in the JSON body).
    """

    access: MintedAccessToken
    refresh_token: str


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
        )
        return IssuedTokens(access=access, refresh_token=raw_refresh)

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
        return await self._issue_tokens(user)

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

    async def _record_login_failed(
        self,
        *,
        email: str,
        tenant_id: UUID | None,
        request_id: str,
        source_ip: str,
        actor_id: UUID | None = None,
        reason: str = "invalid_credentials",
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
                metadata={"email": email, "reason": reason},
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

"""Microsoft Teams Bot Framework Bearer JWT verification (ADR-0004, #1132).

Owned strictly inside ``backend/app/auth/`` so no module outside ``app/auth/``
imports ``jwt`` or validates cryptographic bearer tokens.

Security posture (fail closed, INV-4):
* Asymmetric algorithms ONLY (``RS256/384/512``, ``ES256/384/512``, ``PS256``);
  symmetric ``HS*`` and ``none`` are unconditionally rejected.
* ``aud`` MUST match the configured ``TEAMS_BOT_APP_ID`` (blank app ID fails
  closed with 401).
* ``iss`` MUST match an allowed Microsoft Bot Framework / Entra issuer.
* ``exp`` and ``nbf`` are verified with bounded clock skew (60s).
* Production JWKS retrieval uses ``JwksCache`` + SSRF-guarded HTTPS fetch via
  :mod:`app.net.egress`; offline tests can either verify real RS256 tokens via
  :func:`verify_teams_bot_jwt_with_jwks` or inject a :class:`TeamsBotJwtVerifier`.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
import jwt

from app.auth.errors import InvalidTokenError
from app.auth.jwks import JwksCache, select_signing_key
from app.auth.oidc import ALLOWED_OIDC_ALGORITHMS, build_oidc_http_client
from app.core.config import Settings

_BOT_FRAMEWORK_ISSUERS: frozenset[str] = frozenset(
    {
        "https://api.botframework.com",
        "https://sts.windows.net/d6d49420-f39b-4df7-a1dc-d59a935871db/",
        "https://login.microsoftonline.com/d6d49420-f39b-4df7-a1dc-d59a935871db/v2.0",
        "https://sts.windows.net/f8cdef31-a31e-4b4a-93e4-5f571e91255a/",
        "https://login.microsoftonline.com/f8cdef31-a31e-4b4a-93e4-5f571e91255a/v2.0",
    }
)
_BOT_CLOCK_SKEW_SECONDS = 60
_MAX_JWKS_BYTES = 512 * 1024
# Stable namespace UUIDs for caching the deployment-level Bot Framework JWKS document.
_BOT_JWKS_TENANT_NAMESPACE = uuid.UUID("00000000-0000-0000-0000-000000000001")
_BOT_JWKS_PROVIDER_NAMESPACE = uuid.UUID("00000000-0000-0000-0000-00000000b075")


@dataclass(frozen=True, slots=True)
class TeamsBotClaims:
    """Verified Bot Framework JWT claims extracted inside ``app.auth``."""

    app_id: str
    issuer: str
    service_url: str | None = None
    aad_tenant_id: str | None = None


class TeamsBotJwtVerifier(Protocol):
    """Pluggable verifier protocol for Teams Bot Framework Bearer JWTs."""

    async def verify(self, token: str, *, expected_app_id: str) -> TeamsBotClaims:
        """Validate ``token`` for ``expected_app_id`` or raise :class:`InvalidTokenError`."""
        ...


def _is_allowed_bot_issuer(issuer: str, allowed_issuers: frozenset[str]) -> bool:
    if issuer in allowed_issuers:
        return True
    # Tenant-specific Entra issuers for single-tenant Bot Framework registrations.
    if issuer.startswith("https://sts.windows.net/") and issuer.endswith("/"):
        return True
    return issuer.startswith("https://login.microsoftonline.com/") and issuer.endswith("/v2.0")


def verify_teams_bot_jwt_with_jwks(
    token: str,
    *,
    expected_app_id: str,
    jwks_doc: dict[str, Any],
    allowed_issuers: frozenset[str] = _BOT_FRAMEWORK_ISSUERS,
) -> TeamsBotClaims:
    """Verify a Bot Framework JWT synchronously against a resolved JWKS document.

    Enforces asymmetric allowlist, ``kid`` selection, exact ``aud`` match,
    allowed issuer, and ``exp``/``nbf`` validity. Raises :class:`InvalidTokenError`
    on any failure (fail closed, INV-4).
    """
    app_id = expected_app_id.strip()
    if not app_id:
        raise InvalidTokenError("Microsoft Teams bot authentication is not configured.")
    raw_token = token.strip()
    if not raw_token:
        raise InvalidTokenError("Missing Bot Framework bearer token.")

    try:
        header = jwt.get_unverified_header(raw_token)
    except jwt.InvalidTokenError as exc:
        raise InvalidTokenError("Invalid Bot Framework bearer token.") from exc

    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in ALLOWED_OIDC_ALGORITHMS:
        raise InvalidTokenError("Invalid Bot Framework bearer token.")

    kid_raw = header.get("kid")
    kid = kid_raw if isinstance(kid_raw, str) and kid_raw else None
    try:
        signing_key = select_signing_key(jwks_doc, kid=kid, alg=alg)
    except ValueError as exc:
        raise InvalidTokenError("Invalid Bot Framework bearer token.") from exc

    if signing_key is None:
        raise InvalidTokenError("Invalid Bot Framework bearer token.")

    try:
        claims = jwt.decode(
            raw_token,
            key=signing_key.key,
            algorithms=[alg],
            audience=app_id,
            leeway=_BOT_CLOCK_SKEW_SECONDS,
            options={
                "require": ["exp", "iss", "aud"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_aud": True,
                "verify_iss": False,
            },
        )
    except jwt.InvalidTokenError as exc:
        raise InvalidTokenError("Invalid Bot Framework bearer token.") from exc

    issuer = claims.get("iss")
    if not isinstance(issuer, str) or not _is_allowed_bot_issuer(issuer, allowed_issuers):
        raise InvalidTokenError("Invalid Bot Framework bearer token.")

    service_url_raw = claims.get("serviceurl")
    service_url = (
        service_url_raw.strip()
        if isinstance(service_url_raw, str) and service_url_raw.strip()
        else None
    )
    tid_raw = claims.get("tid")
    aad_tenant_id = tid_raw.strip() if isinstance(tid_raw, str) and tid_raw.strip() else None

    return TeamsBotClaims(
        app_id=app_id,
        issuer=issuer,
        service_url=service_url,
        aad_tenant_id=aad_tenant_id,
    )


class BotFrameworkJwtVerifier:
    """Production Bot Framework JWT verifier backed by JWKS cache + SSRF-safe HTTPS."""

    def __init__(
        self,
        *,
        settings: Settings,
        jwks_cache: JwksCache,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._jwks_cache = jwks_cache
        self._http_client = http_client

    async def _fetch_jwks(self) -> dict[str, Any]:
        url = self._settings.teams_bot_jwks_url.strip()
        if not url:
            raise InvalidTokenError("Microsoft Teams bot JWKS URL is not configured.")
        if self._http_client is not None:
            response = await self._http_client.get(url)
        else:
            async with build_oidc_http_client(settings=self._settings) as client:
                response = await client.get(url)
        if response.status_code != 200 or len(response.content) > _MAX_JWKS_BYTES:
            raise InvalidTokenError("Unable to verify Bot Framework bearer token.")
        try:
            doc: object = json.loads(response.content)
        except ValueError as exc:
            raise InvalidTokenError("Unable to verify Bot Framework bearer token.") from exc
        if not isinstance(doc, dict):
            raise InvalidTokenError("Unable to verify Bot Framework bearer token.")
        return doc

    async def verify(self, token: str, *, expected_app_id: str) -> TeamsBotClaims:
        jwks_doc = await self._jwks_cache.get_or_fetch(
            tenant_id=_BOT_JWKS_TENANT_NAMESPACE,
            provider_id=_BOT_JWKS_PROVIDER_NAMESPACE,
            fetcher=self._fetch_jwks,
            force_refresh=False,
        )
        try:
            return verify_teams_bot_jwt_with_jwks(
                token,
                expected_app_id=expected_app_id,
                jwks_doc=jwks_doc,
            )
        except InvalidTokenError:
            # Retry once with cooldown-guarded JWKS refresh to handle key rotation.
            refreshed = await self._jwks_cache.get_or_fetch(
                tenant_id=_BOT_JWKS_TENANT_NAMESPACE,
                provider_id=_BOT_JWKS_PROVIDER_NAMESPACE,
                fetcher=self._fetch_jwks,
                force_refresh=True,
            )
            if refreshed is jwks_doc:
                raise
            return verify_teams_bot_jwt_with_jwks(
                token,
                expected_app_id=expected_app_id,
                jwks_doc=refreshed,
            )


__all__ = [
    "BotFrameworkJwtVerifier",
    "TeamsBotClaims",
    "TeamsBotJwtVerifier",
    "verify_teams_bot_jwt_with_jwks",
]

"""OIDC 1.0 authentication adapter (ADR-0043 §2, #1111).

Owned strictly by ``backend/app/auth/`` (ADR-0004): no module outside
``app/auth/`` imports ``jwt``, verifies OIDC ID tokens, or speaks the OIDC
discovery / token-exchange protocol.

Security posture (all fail closed):
* **Authorization Code + PKCE (``S256``, RFC 7636) + mandatory ``nonce``**;
  implicit and hybrid response types are never issued.
* **SSRF-hardened egress** via :mod:`app.net.egress` — HTTPS-only, private /
  loopback / link-local / CGNAT / metadata IP ranges blocked, DNS
  resolve-all/reject-any + IP pinning. The sole exception is the explicit
  local-only ``OIDC_ALLOW_PRIVATE_EGRESS_HOSTS`` setting when
  ``settings.environment == "local"``.
* **Strict ID-token verification**: asymmetric allowlist only
  (``RS256/384/512``, ``ES256/384/512``, ``PS256`` — ``HS*`` and ``none`` are
  unconditionally rejected), JWKS caching with 60s refresh cooldown and
  optional RFC 7638 thumbprint pinning, verbatim ``iss``, ``aud``/``azp``,
  bounded ``clock_skew_seconds`` ``[0, 120]``, ``iat``, ``nonce``, non-empty
  ``sub``, and vendor-specific verified-email / ``hd`` / ``tid`` rules.
"""

from __future__ import annotations

import base64
import hashlib
import secrets as pysecrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx
import jwt

from app.auth.errors import InvalidTokenError
from app.auth.jwks import JwksCache, select_signing_key
from app.core.config import Settings
from app.core.errors import ValidationError
from app.domain.entities import IdentityProviderVendor
from app.net.egress import (
    EgressBlockedError,
    check_ip_literal,
    pin_url_to_ip,
    resolve_safe_ip_async,
)

ALLOWED_OIDC_ALGORITHMS: frozenset[str] = frozenset(
    {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256"}
)

_VERIFIER_BYTES = 64
_NONCE_BYTES = 32
_MAX_DISCOVERY_BYTES = 256 * 1024
_MAX_JWKS_BYTES = 512 * 1024


class OidcAuthError(InvalidTokenError):
    """Fail-closed OIDC authentication failure (maps to generic 401, INV-4).

    Carries a safe internal ``reason`` discriminator for trusted-tenant
    ``auth.login_failed`` audit metadata while keeping the HTTP error detail
    generic so no token/claim validation detail leaks to unauthenticated callers.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__("SSO authentication failed.")


class OidcEgressError(Exception):
    """Raised when an OIDC discovery/JWKS/token URL fails SSRF/HTTPS policy."""

    def __init__(self, detail: str, *, code: str = "oidc_url_blocked") -> None:
        self.detail = detail
        self.code = code
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class OidcPkcePair:
    """PKCE verifier + S256 challenge (RFC 7636)."""

    code_verifier: str
    code_challenge: str
    code_challenge_method: str = "S256"


@dataclass(frozen=True, slots=True)
class OidcDiscoveryDocument:
    """Validated subset of an OIDC Provider Metadata document (RFC 8414)."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str | None = None

    def to_snapshot(self) -> dict[str, object]:
        data: dict[str, object] = {
            "issuer": self.issuer,
            "authorization_endpoint": self.authorization_endpoint,
            "token_endpoint": self.token_endpoint,
            "jwks_uri": self.jwks_uri,
        }
        if self.userinfo_endpoint is not None:
            data["userinfo_endpoint"] = self.userinfo_endpoint
        return data

    @staticmethod
    def from_snapshot(data: dict[str, object]) -> OidcDiscoveryDocument | None:
        try:
            issuer = str(data["issuer"])
            authz = str(data["authorization_endpoint"])
            token = str(data["token_endpoint"])
            jwks = str(data["jwks_uri"])
            userinfo = data.get("userinfo_endpoint")
            if not (issuer and authz and token and jwks):
                return None
            return OidcDiscoveryDocument(
                issuer=issuer,
                authorization_endpoint=authz,
                token_endpoint=token,
                jwks_uri=jwks,
                userinfo_endpoint=str(userinfo) if isinstance(userinfo, str) and userinfo else None,
            )
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True, slots=True)
class OidcTokenExchangeResult:
    """Result of exchanging an authorization code at the IdP token endpoint."""

    id_token: str
    access_token: str | None
    token_type: str | None
    expires_in: int | None


@dataclass(frozen=True, slots=True)
class VerifiedOidcIdentity:
    """Verified, vendor-normalized identity extracted from an OIDC ID token."""

    subject: str
    email: str
    email_verified: bool
    name: str | None
    hosted_domain: str | None
    entra_tenant_id: str | None
    raw_roles: tuple[str, ...]


# --- PKCE & nonce primitives -----------------------------------------------


def generate_pkce() -> OidcPkcePair:
    """Generate a high-entropy RFC 7636 PKCE verifier and ``S256`` challenge."""
    verifier = pysecrets.token_urlsafe(_VERIFIER_BYTES)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return OidcPkcePair(code_verifier=verifier, code_challenge=challenge)


def generate_nonce() -> str:
    """Generate a 256-bit single-use OIDC ``nonce``."""
    return pysecrets.token_urlsafe(_NONCE_BYTES)


# --- SSRF & URL validation --------------------------------------------------


def _local_allowed_private_hosts(settings: Settings) -> frozenset[str]:
    if settings.environment != "local":
        return frozenset()
    return frozenset(h.casefold() for h in settings.oidc_allow_private_egress_hosts)


def _is_private_host_exempt(host: str, settings: Settings) -> bool:
    return host.casefold() in _local_allowed_private_hosts(settings)


async def validate_oidc_url(
    url: str,
    *,
    settings: Settings,
    resolve_dns: bool = True,
    field_name: str = "issuer_url",
) -> str | None:
    """Validate an OIDC endpoint URL against HTTPS-only + SSRF egress policy.

    Returns the validated safe IP to pin (or ``None`` when ``resolve_dns`` is
    False or the host is explicitly exempted in ``ENVIRONMENT=local``).

    Raises:
        OidcEgressError: scheme invalid, malformed URL, credentials/query/
            fragment present, or host resolves to a blocked IP range.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise OidcEgressError(f"{field_name} is malformed.", code="oidc_url_invalid") from None

    host = (parts.hostname or "").strip()
    if not host:
        raise OidcEgressError(f"{field_name} must include a host.", code="oidc_url_invalid")
    if parts.username is not None or parts.password is not None or port == 0:
        raise OidcEgressError(f"{field_name} is not allowed.", code="oidc_url_blocked")

    scheme = parts.scheme.lower()
    exempt = _is_private_host_exempt(host, settings)
    if scheme != "https":
        if not (exempt and scheme == "http"):
            raise OidcEgressError(
                f"{field_name} must use https.",
                code="oidc_url_scheme",
            )

    if exempt:
        return None

    try:
        check_ip_literal(host)
    except EgressBlockedError:
        raise OidcEgressError(
            f"{field_name} target address is blocked by egress policy.",
            code="oidc_url_blocked",
        ) from None

    if not resolve_dns:
        return None

    try:
        return await resolve_safe_ip_async(host)
    except EgressBlockedError:
        raise OidcEgressError(
            f"{field_name} target address is blocked by egress policy.",
            code="oidc_url_blocked",
        ) from None


def validate_oidc_provider_policy(
    *,
    vendor: IdentityProviderVendor,
    issuer_url: str,
    entra_tenant_id: str | None,
    allowed_hosted_domains: tuple[str, ...] | None,
    clock_skew_seconds: int,
) -> None:
    """Validate vendor-specific OIDC configuration invariants (ADR-0043 §2, INV-8)."""
    if clock_skew_seconds < 0 or clock_skew_seconds > 120:
        raise ValidationError(
            "clock_skew_seconds must be between 0 and 120.",
            code="invalid_clock_skew",
        )

    parts = urlsplit(issuer_url)
    if parts.query or parts.fragment:
        raise ValidationError(
            "issuer_url must not contain a query string or fragment.",
            code="invalid_issuer_url",
        )

    if vendor is IdentityProviderVendor.ENTRA:
        lower_path = parts.path.lower()
        if "/common" in lower_path or "/organizations" in lower_path or "/consumers" in lower_path:
            raise ValidationError(
                "Multi-tenant Microsoft Entra issuers (/common, /organizations, /consumers) "
                "are forbidden; configure a single-tenant issuer.",
                code="entra_multitenant_forbidden",
            )
        if not entra_tenant_id or not entra_tenant_id.strip():
            raise ValidationError(
                "entra_tenant_id is required for Microsoft Entra ID providers.",
                code="entra_tenant_id_required",
            )

    if vendor is IdentityProviderVendor.GOOGLE_WORKSPACE:
        if not allowed_hosted_domains:
            raise ValidationError(
                "allowed_hosted_domains must be non-empty for Google Workspace providers.",
                code="google_hosted_domains_required",
            )


class _OidcGuardedTransport(httpx.AsyncBaseTransport):
    """SSRF-hardened transport for OIDC discovery, JWKS, and token exchange.

    Every hop passes :func:`validate_oidc_url` (HTTPS-only + DNS resolve-all/
    reject-any + IP pinning via :func:`app.net.egress.pin_url_to_ip`, preserving
    ``Host`` and TLS SNI).
    """

    def __init__(self, inner: httpx.AsyncBaseTransport, *, settings: Settings) -> None:
        self._inner = inner
        self._settings = settings

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = (request.url.host or "").casefold()
        safe_ip = await validate_oidc_url(url, settings=self._settings, resolve_dns=True)
        if safe_ip is None:
            # Local-only private host opt-in (e.g., Compose Keycloak).
            return await self._inner.handle_async_request(request)

        pinned = pin_url_to_ip(url, safe_ip)
        pinned_request = httpx.Request(
            method=request.method,
            url=pinned,
            headers=request.headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        pinned_request.headers["Host"] = request.url.netloc.decode("ascii")
        return await self._inner.handle_async_request(pinned_request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def build_oidc_http_client(
    *,
    settings: Settings,
    inner_transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Build an SSRF-guarded, non-redirecting ``httpx.AsyncClient`` for OIDC I/O."""
    inner = inner_transport if inner_transport is not None else httpx.AsyncHTTPTransport()
    return httpx.AsyncClient(
        transport=_OidcGuardedTransport(inner, settings=settings),
        timeout=settings.oidc_http_timeout_seconds,
        follow_redirects=False,
    )


# --- Discovery, authorize URL, token exchange -------------------------------


def discovery_url_for_issuer(issuer_url: str) -> str:
    """Build the RFC 8414 / OIDC Discovery metadata URL for ``issuer_url``."""
    return f"{issuer_url.rstrip('/')}/.well-known/openid-configuration"


async def fetch_discovery_document(
    *,
    issuer_url: str,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
) -> OidcDiscoveryDocument:
    """Fetch and validate an OIDC discovery document through the SSRF guard.

    Enforces:
    * exact RFC 8414 ``issuer`` equality with ``issuer_url``;
    * HTTPS + SSRF policy on every returned endpoint
      (``authorization_endpoint``, ``token_endpoint``, ``jwks_uri``, and
      optional ``userinfo_endpoint``).
    """
    meta_url = discovery_url_for_issuer(issuer_url)
    await validate_oidc_url(meta_url, settings=settings, resolve_dns=http_client is None)

    owns_client = http_client is None
    client = http_client if http_client is not None else build_oidc_http_client(settings=settings)
    try:
        response = await client.get(meta_url, headers={"Accept": "application/json"})
    except OidcEgressError:
        raise
    except httpx.HTTPError as exc:
        raise OidcAuthError("discovery_unreachable") from exc
    finally:
        if owns_client:
            await client.aclose()

    if response.status_code != 200 or len(response.content) > _MAX_DISCOVERY_BYTES:
        raise OidcAuthError("discovery_invalid_response")

    try:
        payload = response.json()
    except ValueError as exc:
        raise OidcAuthError("discovery_invalid_json") from exc

    if not isinstance(payload, dict):
        raise OidcAuthError("discovery_invalid_json")

    doc_issuer = payload.get("issuer")
    if not isinstance(doc_issuer, str) or doc_issuer != issuer_url:
        raise OidcAuthError("discovery_issuer_mismatch")

    authz = payload.get("authorization_endpoint")
    token = payload.get("token_endpoint")
    jwks_uri = payload.get("jwks_uri")
    userinfo = payload.get("userinfo_endpoint")

    if not all(isinstance(v, str) and v for v in (authz, token, jwks_uri)):
        raise OidcAuthError("discovery_missing_endpoints")

    assert isinstance(authz, str)
    assert isinstance(token, str)
    assert isinstance(jwks_uri, str)
    userinfo_str = userinfo if isinstance(userinfo, str) and userinfo else None

    for name, endpoint in (
        ("authorization_endpoint", authz),
        ("token_endpoint", token),
        ("jwks_uri", jwks_uri),
    ):
        await validate_oidc_url(
            endpoint,
            settings=settings,
            resolve_dns=http_client is None,
            field_name=name,
        )
    if userinfo_str is not None:
        await validate_oidc_url(
            userinfo_str,
            settings=settings,
            resolve_dns=http_client is None,
            field_name="userinfo_endpoint",
        )

    return OidcDiscoveryDocument(
        issuer=doc_issuer,
        authorization_endpoint=authz,
        token_endpoint=token,
        jwks_uri=jwks_uri,
        userinfo_endpoint=userinfo_str,
    )


def build_authorization_url(
    *,
    authorization_endpoint: str,
    client_id: str,
    redirect_uri: str,
    scopes: tuple[str, ...],
    state: str,
    nonce: str,
    pkce: OidcPkcePair,
    hosted_domain_hint: str | None = None,
) -> str:
    """Build the OIDC Authorization Code + PKCE (S256) + nonce URL."""
    normalized_scopes = list(dict.fromkeys(["openid", *scopes]))
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(normalized_scopes),
        "state": state,
        "nonce": nonce,
        "code_challenge": pkce.code_challenge,
        "code_challenge_method": pkce.code_challenge_method,
    }
    if hosted_domain_hint:
        params["hd"] = hosted_domain_hint
    sep = "&" if "?" in authorization_endpoint else "?"
    return f"{authorization_endpoint}{sep}{urlencode(params)}"


async def exchange_authorization_code(
    *,
    token_endpoint: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    client_id: str,
    client_secret: str | None,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
) -> OidcTokenExchangeResult:
    """Exchange an authorization code + PKCE verifier for an ID token."""
    await validate_oidc_url(
        token_endpoint,
        settings=settings,
        resolve_dns=http_client is None,
        field_name="token_endpoint",
    )

    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    if client_secret is not None:
        form["client_secret"] = client_secret

    owns_client = http_client is None
    client = http_client if http_client is not None else build_oidc_http_client(settings=settings)
    try:
        response = await client.post(
            token_endpoint,
            data=form,
            headers={"Accept": "application/json"},
        )
    except OidcEgressError as exc:
        raise OidcAuthError("token_endpoint_blocked") from exc
    except httpx.HTTPError as exc:
        raise OidcAuthError("token_exchange_failed") from exc
    finally:
        if owns_client:
            await client.aclose()

    if response.status_code != 200:
        raise OidcAuthError("token_exchange_rejected")

    try:
        payload = response.json()
    except ValueError as exc:
        raise OidcAuthError("token_exchange_invalid_json") from exc

    if not isinstance(payload, dict):
        raise OidcAuthError("token_exchange_invalid_json")

    id_token = payload.get("id_token")
    if not isinstance(id_token, str) or not id_token.strip():
        raise OidcAuthError("missing_id_token")

    access_token = payload.get("access_token")
    token_type = payload.get("token_type")
    expires_in = payload.get("expires_in")
    return OidcTokenExchangeResult(
        id_token=id_token,
        access_token=access_token if isinstance(access_token, str) else None,
        token_type=token_type if isinstance(token_type, str) else None,
        expires_in=int(expires_in) if isinstance(expires_in, int) else None,
    )


async def fetch_jwks(
    *,
    jwks_uri: str,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Fetch a JWKS document over the SSRF-guarded HTTP client."""
    await validate_oidc_url(
        jwks_uri,
        settings=settings,
        resolve_dns=http_client is None,
        field_name="jwks_uri",
    )
    owns_client = http_client is None
    client = http_client if http_client is not None else build_oidc_http_client(settings=settings)
    try:
        response = await client.get(jwks_uri, headers={"Accept": "application/json"})
    except OidcEgressError as exc:
        raise OidcAuthError("jwks_blocked") from exc
    except httpx.HTTPError as exc:
        raise OidcAuthError("jwks_unreachable") from exc
    finally:
        if owns_client:
            await client.aclose()

    if response.status_code != 200 or len(response.content) > _MAX_JWKS_BYTES:
        raise OidcAuthError("jwks_invalid_response")

    try:
        payload = response.json()
    except ValueError as exc:
        raise OidcAuthError("jwks_invalid_json") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("keys"), list):
        raise OidcAuthError("jwks_invalid_json")
    return payload


# --- Strict ID-token verification ------------------------------------------


def _extract_email_and_subject(
    claims: dict[str, Any],
    *,
    vendor: IdentityProviderVendor,
    entra_tenant_id: str | None,
    allowed_hosted_domains: tuple[str, ...] | None,
    verified_domains: frozenset[str],
) -> VerifiedOidcIdentity:
    raw_sub = claims.get("sub")
    if not isinstance(raw_sub, str) or not raw_sub.strip():
        raise OidcAuthError("missing_sub")

    subject = raw_sub.strip()
    hosted_domain: str | None = None
    claim_tid: str | None = None
    email: str | None = None
    email_verified = False

    if vendor is IdentityProviderVendor.ENTRA:
        raw_tid = claims.get("tid")
        if (
            not entra_tenant_id
            or not isinstance(raw_tid, str)
            or raw_tid.strip() != entra_tenant_id.strip()
        ):
            raise OidcAuthError("entra_tid_mismatch")
        claim_tid = raw_tid.strip()
        raw_oid = claims.get("oid")
        if isinstance(raw_oid, str) and raw_oid.strip():
            subject = raw_oid.strip()

        raw_email = claims.get("email")
        verified_flag = claims.get("xms_edov") is True or claims.get("email_verified") is True
        if isinstance(raw_email, str) and raw_email.strip() and verified_flag:
            email = raw_email.strip().casefold()
            email_verified = True
        else:
            preferred = claims.get("preferred_username")
            if (
                isinstance(preferred, str)
                and "@" in preferred
                and "#ext#" not in preferred.casefold()
            ):
                candidate = preferred.strip().casefold()
                domain = candidate.rsplit("@", 1)[-1]
                if domain in verified_domains:
                    email = candidate
                    email_verified = True
        if not email or not email_verified:
            raise OidcAuthError("unverified_email")
    elif vendor is IdentityProviderVendor.GOOGLE_WORKSPACE:
        raw_hd = claims.get("hd")
        allowed = {d.strip().casefold() for d in (allowed_hosted_domains or ()) if d.strip()}
        if not allowed or not isinstance(raw_hd, str) or raw_hd.strip().casefold() not in allowed:
            raise OidcAuthError("google_hd_mismatch")
        hosted_domain = raw_hd.strip().casefold()

        raw_email = claims.get("email")
        if (
            not isinstance(raw_email, str)
            or not raw_email.strip()
            or claims.get("email_verified") is not True
        ):
            raise OidcAuthError("unverified_email")
        email = raw_email.strip().casefold()
        email_verified = True
    else:
        raw_email = claims.get("email")
        if (
            not isinstance(raw_email, str)
            or not raw_email.strip()
            or claims.get("email_verified") is not True
        ):
            raise OidcAuthError("unverified_email")
        email = raw_email.strip().casefold()
        email_verified = True

    raw_name = claims.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None

    raw_roles_claim = claims.get("roles")
    raw_roles: tuple[str, ...] = ()
    if isinstance(raw_roles_claim, list):
        raw_roles = tuple(str(r) for r in raw_roles_claim if isinstance(r, str) and r.strip())

    return VerifiedOidcIdentity(
        subject=subject,
        email=email,
        email_verified=email_verified,
        name=name,
        hosted_domain=hosted_domain,
        entra_tenant_id=claim_tid,
        raw_roles=raw_roles,
    )


async def verify_id_token(
    *,
    id_token: str,
    tenant_id: UUID,
    provider_id: UUID,
    expected_issuer: str,
    expected_client_id: str,
    expected_nonce: str,
    jwks_uri: str,
    vendor: IdentityProviderVendor,
    clock_skew_seconds: int,
    pinned_key_thumbprints: tuple[str, ...] | None,
    entra_tenant_id: str | None,
    allowed_hosted_domains: tuple[str, ...] | None,
    verified_domains: frozenset[str],
    jwks_cache: JwksCache,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
) -> VerifiedOidcIdentity:
    """Strictly verify an OIDC ID token and return its normalized identity.

    Every failure raises :class:`OidcAuthError` (401, INV-4).
    """
    skew = max(0, min(int(clock_skew_seconds), 120))

    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.InvalidTokenError as exc:
        raise OidcAuthError("malformed_id_token") from exc

    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in ALLOWED_OIDC_ALGORITHMS:
        raise OidcAuthError("disallowed_algorithm")

    raw_kid = header.get("kid")
    kid = raw_kid if isinstance(raw_kid, str) and raw_kid else None

    async def _fetcher() -> dict[str, Any]:
        return await fetch_jwks(jwks_uri=jwks_uri, settings=settings, http_client=http_client)

    jwks_doc = await jwks_cache.get_or_fetch(
        tenant_id=tenant_id,
        provider_id=provider_id,
        fetcher=_fetcher,
        force_refresh=False,
    )

    try:
        signing_key = select_signing_key(
            jwks_doc, kid=kid, alg=alg, pinned_thumbprints=pinned_key_thumbprints
        )
    except ValueError as exc:
        raise OidcAuthError(str(exc)) from exc

    if signing_key is None:
        refreshed = await jwks_cache.get_or_fetch(
            tenant_id=tenant_id,
            provider_id=provider_id,
            fetcher=_fetcher,
            force_refresh=True,
        )
        try:
            signing_key = select_signing_key(
                refreshed, kid=kid, alg=alg, pinned_thumbprints=pinned_key_thumbprints
            )
        except ValueError as exc:
            raise OidcAuthError(str(exc)) from exc

    if signing_key is None:
        raise OidcAuthError("jwks_key_not_found")

    try:
        claims = jwt.decode(
            id_token,
            key=signing_key.key,
            algorithms=[alg],
            issuer=expected_issuer,
            audience=expected_client_id,
            leeway=skew,
            options={
                "require": ["sub", "iss", "aud", "exp", "iat", "nonce"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_iat": False,
                "verify_iss": True,
                "verify_aud": True,
            },
        )
    except jwt.ExpiredSignatureError as exc:
        raise OidcAuthError("id_token_expired") from exc
    except jwt.InvalidIssuerError as exc:
        raise OidcAuthError("issuer_mismatch") from exc
    except jwt.InvalidAudienceError as exc:
        raise OidcAuthError("audience_mismatch") from exc
    except jwt.MissingRequiredClaimError as exc:
        raise OidcAuthError(f"missing_claim_{exc.claim}") from exc
    except jwt.InvalidTokenError as exc:
        raise OidcAuthError("invalid_id_token") from exc

    # Multi-audience ID tokens MUST carry azp == client_id (OIDC Core §3.1.3.7).
    aud = claims.get("aud")
    if isinstance(aud, list) and len(aud) > 1:
        azp = claims.get("azp")
        if not isinstance(azp, str) or azp != expected_client_id:
            raise OidcAuthError("azp_mismatch")

    # Enforce iat <= now + clock_skew_seconds (ADR-0043 §2).
    iat = claims.get("iat")
    if not isinstance(iat, int | float) or float(iat) > time.time() + skew:
        raise OidcAuthError("iat_in_future")

    # Constant-time nonce comparison (mandatory single-use nonce).
    token_nonce = claims.get("nonce")
    if not isinstance(token_nonce, str) or not pysecrets.compare_digest(
        token_nonce, expected_nonce
    ):
        raise OidcAuthError("nonce_mismatch")

    return _extract_email_and_subject(
        claims,
        vendor=vendor,
        entra_tenant_id=entra_tenant_id,
        allowed_hosted_domains=allowed_hosted_domains,
        verified_domains=verified_domains,
    )


__all__ = [
    "ALLOWED_OIDC_ALGORITHMS",
    "OidcAuthError",
    "OidcDiscoveryDocument",
    "OidcEgressError",
    "OidcPkcePair",
    "OidcTokenExchangeResult",
    "VerifiedOidcIdentity",
    "build_authorization_url",
    "build_oidc_http_client",
    "discovery_url_for_issuer",
    "exchange_authorization_code",
    "fetch_discovery_document",
    "fetch_jwks",
    "generate_nonce",
    "generate_pkce",
    "validate_oidc_provider_policy",
    "validate_oidc_url",
    "verify_id_token",
]

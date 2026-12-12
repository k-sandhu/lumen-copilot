"""Token mint/verify — the only place a token is created or decoded.

Two token kinds (spec 0004 §2.3):

* **Access token** — a short-lived (<= 15 min), signed **JWT** with claims
  ``sub`` (user_id), ``tenant_id``, ``roles``, plus standard ``iss``/``iat``/
  ``exp``/``jti``. Stateless: verifying it needs only the secret, so every
  request validates without a DB hit. Decoding lives **only** here (ADR-0004) —
  no other module imports ``jwt``.
* **Refresh token** — an opaque, high-entropy random string handed to the
  client in an httpOnly cookie and stored **hashed** server-side (see
  ``db/`` ``RefreshTokenRepository``) so it is revocable and rotating. It is not
  a JWT and carries no claims; the server looks it up to refresh.

Verification failures (bad signature, expiry, wrong issuer, malformed) all raise
:class:`InvalidTokenError` → 401 (INV-4), never leaking which check failed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import jwt

from app.auth.errors import InvalidTokenError
from app.auth.principal import Principal
from app.core.config import Settings
from app.domain.entities import Role


@dataclass(frozen=True, slots=True)
class MintedAccessToken:
    """A freshly minted access token plus its lifetime (for ``expires_in``)."""

    token: str
    expires_in: int


def mint_access_token(principal: Principal, settings: Settings) -> MintedAccessToken:
    """Sign a short-lived access JWT for ``principal`` (spec 0004 §2.3, ADR-0043 §1)."""
    now = datetime.now(UTC)
    ttl = settings.access_token_ttl_seconds
    claims: dict[str, object] = {
        "sub": str(principal.user_id),
        "tenant_id": str(principal.tenant_id),
        "roles": [r.value for r in principal.roles],
        "tv": principal.token_version,
        "am": principal.auth_method,
        "iss": settings.jwt_issuer,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
        "jti": uuid.uuid4().hex,
    }
    token = jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return MintedAccessToken(token=token, expires_in=ttl)


def verify_access_token(token: str, settings: Settings) -> Principal:
    """Decode + validate an access JWT into a :class:`Principal`.

    Raises:
        InvalidTokenError: signature/issuer/expiry invalid, SCIM bearer token
            presented to a user JWT seam, or the claim set is malformed
            (missing/!uuid ``sub``/``tenant_id``, bad ``roles``/``tv``). All
            failures collapse to one 401 (INV-4) — no reason leaks to the client.
    """
    # Strict token separation (ADR-0043 §6): a SCIM bearer token is never valid
    # as a user access JWT.
    if token.startswith("lmn_scim_"):
        raise InvalidTokenError()
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            issuer=settings.jwt_issuer,
            options={"require": ["sub", "tenant_id", "exp", "iss"]},
        )
    except jwt.InvalidTokenError as exc:  # covers expiry, signature, issuer, ...
        raise InvalidTokenError() from exc

    try:
        user_id = uuid.UUID(str(claims["sub"]))
        tenant_id = uuid.UUID(str(claims["tenant_id"]))
        raw_roles = claims.get("roles", [])
        if not isinstance(raw_roles, list):
            raise ValueError("roles claim is not a list")
        roles = tuple(Role(str(r)) for r in raw_roles)
        raw_tv = claims.get("tv", 1)
        if isinstance(raw_tv, bool) or not isinstance(raw_tv, int) or raw_tv < 1:
            raise ValueError("tv claim must be a positive integer")
        raw_am = claims.get("am", "local")
        auth_method = str(raw_am)
    except (KeyError, ValueError, TypeError) as exc:
        raise InvalidTokenError() from exc

    return Principal(
        user_id=user_id,
        tenant_id=tenant_id,
        roles=roles,
        token_version=raw_tv,
        auth_method=auth_method,
    )


# --- Refresh tokens (opaque; stored hashed) ---------------------------------

# Bytes of entropy for an opaque refresh token. 32 bytes = 256 bits, URL-safe.
_REFRESH_TOKEN_BYTES = 32


def generate_refresh_token() -> str:
    """Return a fresh, high-entropy, URL-safe opaque refresh token."""
    return secrets.token_urlsafe(_REFRESH_TOKEN_BYTES)


def hash_refresh_token(token: str) -> str:
    """Hash an opaque refresh token for at-rest storage / lookup.

    A refresh token is high-entropy random (not a low-entropy password), so a
    fast one-way SHA-256 is sufficient and deterministic — deterministic so the
    server can look the row up by hash. (Passwords use Argon2id; see
    ``hashing.py``.) The raw token is never persisted.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# --- Native desktop OAuth2 PKCE (RFC 7636 / RFC 8252; ADR-0045 §3.2) --------

_AUTH_CODE_BYTES = 32
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-_]{43}$")
_NATIVE_CUSTOM_REDIRECT_URI = "lumen-copilot://auth/callback"


def generate_auth_code() -> str:
    """Return a high-entropy, single-use OAuth2 authorization code."""
    return secrets.token_urlsafe(_AUTH_CODE_BYTES)


def hash_auth_code(code: str) -> str:
    """Deterministic SHA-256 hash of a native authorization code for storage/lookup."""
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def is_valid_pkce_challenge(code_challenge: str) -> bool:
    """Validate an S256 PKCE code_challenge (43 base64url chars, no padding)."""
    return bool(_PKCE_CHALLENGE_RE.fullmatch(code_challenge))


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    """Constant-time RFC 7636 S256 PKCE verification."""
    if not _PKCE_VERIFIER_RE.fullmatch(code_verifier):
        return False
    if not is_valid_pkce_challenge(code_challenge):
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, code_challenge)


def is_valid_native_redirect_uri(uri: str) -> bool:
    """Validate an RFC 8252 native redirect URI (loopback or registered custom scheme).

    Accepts:
      - ``http://127.0.0.1:<port>/<path>`` or ``http://[::1]:<port>/<path>``
        (explicit ephemeral port, no userinfo or fragment)
      - ``lumen-copilot://auth/callback`` (exact registered custom URI scheme)
    """
    if not uri or any(ch.isspace() for ch in uri):
        return False
    if uri == _NATIVE_CUSTOM_REDIRECT_URI:
        return True
    parsed = urlsplit(uri)
    if parsed.scheme != "http":
        return False
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return False
    if parsed.hostname not in {"127.0.0.1", "::1"}:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is None or port <= 0 or port > 65535:
        return False
    return parsed.path.startswith("/")

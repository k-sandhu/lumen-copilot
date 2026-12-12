"""SCIM 2.0 bearer-token generation, hashing, and verification (ADR-0043 §6).

Single owner of SCIM bearer credentials (ADR-0004): no module outside
``app.auth`` mints, hashes, or validates SCIM tokens.

**Strict token separation (INV-4):**
* SCIM tokens use an explicit prefix (``lmn_scim_<8hex>_<256bit_secret>``) and
  authenticate exclusively via :func:`verify_scim_bearer_token` into a distinct
  :class:`ScimPrincipal` type.
* User access JWTs are rejected immediately on SCIM routes (401) before any DB
  query; SCIM tokens are rejected immediately on user JWT routes (401).
* Only ``SHA-256(raw_token)`` and the non-secret ``token_prefix`` are stored at
  rest; the raw token is returned once at creation and never persisted or logged.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.errors import InvalidTokenError
from app.db.repositories import ScimTokenLookupRepository, ScimTokenRepository
from app.db.tenant_context import bind_bypass, bind_tenant
from app.domain.entities import ScimToken

# Explicit prefix for SCIM 2.0 bearer tokens (ADR-0043 §6).
SCIM_TOKEN_PREFIX = "lmn_scim_"  # noqa: S105 — non-secret format identifier
_PREFIX_ID_HEX_BYTES = 4  # 8 hex chars
_SECRET_BYTES = 32  # 256 bits of cryptographic entropy

# Up to 2 active tokens per tenant to allow zero-downtime rollover (ADR-0043 §6).
MAX_ACTIVE_SCIM_TOKENS_PER_TENANT = 2


def _as_utc(value: datetime) -> datetime:
    """Normalize naive SQLite datetimes as UTC; pass aware datetimes through."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class MintedScimToken:
    """One freshly generated SCIM bearer token plus its storage-safe hash & prefix."""

    raw_token: str
    token_prefix: str
    token_hash: str


@dataclass(frozen=True, slots=True)
class ScimPrincipal:
    """Authenticated tenant-bound SCIM 2.0 client identity (distinct from user Principal)."""

    token_id: UUID
    tenant_id: UUID
    token_prefix: str
    token_name: str


def hash_scim_token(raw_token: str) -> str:
    """Deterministic SHA-256 hex digest of a high-entropy SCIM bearer token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_scim_token() -> MintedScimToken:
    """Mint a 256-bit SCIM bearer token (``lmn_scim_<8hex>_<secret>``)."""
    prefix_id = secrets.token_hex(_PREFIX_ID_HEX_BYTES)
    secret_part = secrets.token_urlsafe(_SECRET_BYTES)
    token_prefix = f"{SCIM_TOKEN_PREFIX}{prefix_id}"
    raw_token = f"{token_prefix}_{secret_part}"
    return MintedScimToken(
        raw_token=raw_token,
        token_prefix=token_prefix,
        token_hash=hash_scim_token(raw_token),
    )


def is_scim_token_format(raw_token: str) -> bool:
    """True iff ``raw_token`` has the SCIM bearer token structure (never a JWT)."""
    if not raw_token or not raw_token.startswith(SCIM_TOKEN_PREFIX):
        return False
    # Reject anything carrying JWT dot structure or whitespace.
    if "." in raw_token or any(ch.isspace() for ch in raw_token):
        return False
    remainder = raw_token[len(SCIM_TOKEN_PREFIX) :]
    parts = remainder.split("_", 1)
    return len(parts) == 2 and len(parts[0]) == _PREFIX_ID_HEX_BYTES * 2 and len(parts[1]) >= 16


def validate_scim_token_record(
    token: ScimToken | None, *, now: datetime | None = None
) -> ScimPrincipal:
    """Pure fail-closed gate over a persisted :class:`ScimToken` record."""
    if token is None:
        raise InvalidTokenError("Invalid SCIM bearer token.")
    if token.revoked_at is not None:
        raise InvalidTokenError("Invalid SCIM bearer token.")
    reference = now if now is not None else datetime.now(UTC)
    if token.expires_at is not None and _as_utc(token.expires_at) <= reference:
        raise InvalidTokenError("Invalid SCIM bearer token.")
    return ScimPrincipal(
        token_id=token.id,
        tenant_id=token.tenant_id,
        token_prefix=token.token_prefix,
        token_name=token.name,
    )


async def verify_scim_bearer_token(session: AsyncSession, raw_token: str | None) -> ScimPrincipal:
    """Validate an inbound SCIM bearer token and bind the session's RLS tenant (INV-1/INV-4).

    Uses a narrow ``bind_bypass`` hash lookup (pre-identity: SCIM requests do
    not carry a trusted tenant header), validates active/unexpired state, and
    immediately re-scopes the transaction via ``bind_tenant(session, tenant_id)``
    so every subsequent query executes strictly under that tenant's RLS scope.
    """
    if not raw_token or not is_scim_token_format(raw_token):
        raise InvalidTokenError("Invalid SCIM bearer token.")

    token_hash = hash_scim_token(raw_token)
    await bind_bypass(session)
    token = await ScimTokenLookupRepository(session).find_by_hash(token_hash)
    principal = validate_scim_token_record(token)

    # Tenant resolved → immediately drop bypass and bind RLS to the exact tenant.
    await bind_tenant(session, principal.tenant_id)
    await ScimTokenRepository(session, principal.tenant_id).touch_last_used(principal.token_id)
    return principal


__all__ = [
    "MAX_ACTIVE_SCIM_TOKENS_PER_TENANT",
    "SCIM_TOKEN_PREFIX",
    "MintedScimToken",
    "ScimPrincipal",
    "generate_scim_token",
    "hash_scim_token",
    "is_scim_token_format",
    "validate_scim_token_record",
    "verify_scim_bearer_token",
]

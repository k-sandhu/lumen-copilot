"""JWKS caching, cooldown refresh, and RFC 7638 thumbprint pinning (ADR-0043 §2, #1111).

Owned strictly inside ``backend/app/auth/`` so no external module imports
``jwt`` or parses JWK material directly (ADR-0004).
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from uuid import UUID

import jwt
import redis.asyncio as aioredis

DEFAULT_JWKS_TTL_SECONDS = 900  # 15 minutes (ADR-0043 §2)
DEFAULT_REFRESH_COOLDOWN_SECONDS = 60  # 60s forced-refresh cooldown (DoS guard)

_JWKS_KEY_PREFIX = "auth:oidc:jwks:"
_COOLDOWN_KEY_PREFIX = "auth:oidc:jwks_cooldown:"


def compute_jwk_thumbprint(jwk_dict: dict[str, Any]) -> str:
    """Compute the RFC 7638 JWK SHA-256 thumbprint (base64url, unpadded)."""
    kty = jwk_dict.get("kty")
    required: tuple[str, ...]
    if kty == "RSA":
        required = ("e", "kty", "n")
    elif kty == "EC":
        required = ("crv", "kty", "x", "y")
    elif kty == "OKP":
        required = ("crv", "kty", "x")
    else:
        raise ValueError(f"Unsupported JWK kty for RFC 7638 thumbprint: {kty!r}")

    canonical_obj: dict[str, str] = {}
    for field in required:
        val = jwk_dict.get(field)
        if not isinstance(val, str) or not val:
            raise ValueError(f"JWK missing required RFC 7638 member {field!r}")
        canonical_obj[field] = val

    serialized = json.dumps(canonical_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(serialized).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def select_signing_key(
    jwks_doc: dict[str, Any],
    *,
    kid: str | None,
    alg: str,
    pinned_thumbprints: tuple[str, ...] | None = None,
) -> jwt.PyJWK | None:
    """Select the matching signing JWK for ``kid``/``alg``, enforcing optional thumbprint pinning.

    Returns ``None`` if no matching key is found in ``jwks_doc`` (caller may
    trigger a cooldown-bounded refresh). Raises ``ValueError`` if a matching
    key fails thumbprint pinning (fail closed immediately without fallback).
    """
    raw_keys = jwks_doc.get("keys")
    if not isinstance(raw_keys, list):
        return None

    candidates: list[dict[str, Any]] = []
    for item in raw_keys:
        if not isinstance(item, dict):
            continue
        use = item.get("use")
        if use is not None and use != "sig":
            continue
        key_alg = item.get("alg")
        if key_alg is not None and key_alg != alg:
            continue
        if kid is not None:
            if item.get("kid") == kid:
                candidates.append(item)
        else:
            candidates.append(item)

    if kid is None and len(candidates) != 1:
        return None
    if not candidates:
        return None

    chosen = candidates[0]
    if pinned_thumbprints:
        thumbprint = compute_jwk_thumbprint(chosen)
        if thumbprint not in set(pinned_thumbprints):
            raise ValueError("jwks_thumbprint_unpinned")

    return jwt.PyJWK.from_dict(chosen)


class JwksCache(Protocol):
    """Per-(tenant, provider) JWKS cache with forced-refresh cooldown."""

    async def get_or_fetch(
        self,
        *,
        tenant_id: UUID,
        provider_id: UUID,
        fetcher: Callable[[], Awaitable[dict[str, Any]]],
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Return cached JWKS or fetch via ``fetcher`` (honoring cooldown on forced refresh)."""
        ...


class InMemoryJwksCache:
    """Offline test double implementing TTL caching and forced-refresh cooldown."""

    def __init__(
        self,
        *,
        ttl_seconds: int = DEFAULT_JWKS_TTL_SECONDS,
        cooldown_seconds: int = DEFAULT_REFRESH_COOLDOWN_SECONDS,
    ) -> None:
        self._ttl = ttl_seconds
        self._cooldown = cooldown_seconds
        self._entries: dict[tuple[UUID, UUID], tuple[dict[str, Any], float]] = {}
        self._last_forced_refresh: dict[tuple[UUID, UUID], float] = {}

    async def get_or_fetch(
        self,
        *,
        tenant_id: UUID,
        provider_id: UUID,
        fetcher: Callable[[], Awaitable[dict[str, Any]]],
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        key = (tenant_id, provider_id)
        now = time.monotonic()
        cached = self._entries.get(key)
        if cached is not None and now < cached[1]:
            if not force_refresh:
                return cached[0]
            last_forced = self._last_forced_refresh.get(key)
            if last_forced is not None and (now - last_forced) < self._cooldown:
                return cached[0]
            self._last_forced_refresh[key] = now

        doc = await fetcher()
        self._entries[key] = (doc, now + self._ttl)
        return doc


class RedisJwksCache:
    """Production JWKS cache backed by Redis with atomic cooldown key."""

    def __init__(
        self,
        redis_url: str,
        *,
        ttl_seconds: int = DEFAULT_JWKS_TTL_SECONDS,
        cooldown_seconds: int = DEFAULT_REFRESH_COOLDOWN_SECONDS,
    ) -> None:
        self._redis_url = redis_url
        self._ttl = ttl_seconds
        self._cooldown = cooldown_seconds
        self._client: aioredis.Redis | None = None

    def _get_client(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.from_url(  # type: ignore[no-untyped-call]
                self._redis_url, decode_responses=True
            )
        return self._client

    async def get_or_fetch(
        self,
        *,
        tenant_id: UUID,
        provider_id: UUID,
        fetcher: Callable[[], Awaitable[dict[str, Any]]],
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        client = self._get_client()
        cache_key = f"{_JWKS_KEY_PREFIX}{tenant_id}:{provider_id}"
        cooldown_key = f"{_COOLDOWN_KEY_PREFIX}{tenant_id}:{provider_id}"

        raw = await client.get(cache_key)
        cached_doc: dict[str, Any] | None = None
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    cached_doc = parsed
            except ValueError:
                cached_doc = None

        if cached_doc is not None:
            if not force_refresh:
                return cached_doc
            # Allow at most one forced refresh per cooldown window (DoS guard).
            acquired = await client.set(cooldown_key, "1", ex=self._cooldown, nx=True)
            if not acquired:
                return cached_doc

        doc = await fetcher()
        await client.set(cache_key, json.dumps(doc), ex=self._ttl)
        return doc

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


__all__ = [
    "DEFAULT_JWKS_TTL_SECONDS",
    "DEFAULT_REFRESH_COOLDOWN_SECONDS",
    "InMemoryJwksCache",
    "JwksCache",
    "RedisJwksCache",
    "compute_jwk_thumbprint",
    "select_signing_key",
]

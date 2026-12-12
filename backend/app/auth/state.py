"""Single-use server-side OIDC flow state store (ADR-0043 §2, #1111).

``state`` is an opaque 256-bit random handle keyed in Redis (TTL <= 10 min)
holding the server-side flow bindings (``tenant_id``, ``provider_id``, PKCE
``code_verifier``, ``nonce``, ``redirect_uri``). Nothing but the opaque handle
ever transits the browser, and consumption is atomic (``GETDEL``) so replayed,
expired, or concurrent callbacks fail closed with zero outbound token exchange.
"""

from __future__ import annotations

import hashlib
import json
import secrets as pysecrets
import time
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

import redis.asyncio as aioredis

_STATE_BYTES = 32
_KEY_PREFIX = "auth:oidc:state:"
_SAML_STATE_PREFIX = "auth:saml:state:"
_SAML_REPLAY_PREFIX = "auth:saml:replay:"
_MIN_SAML_REPLAY_TTL_SECONDS = 900


@dataclass(frozen=True, slots=True)
class OidcFlowState:
    """Server-side bindings for one in-flight OIDC Authorization Code + PKCE flow."""

    tenant_id: UUID
    provider_id: UUID
    code_verifier: str
    nonce: str
    redirect_uri: str
    initiated_at: float

    def to_json(self) -> str:
        return json.dumps(
            {
                "tenant_id": str(self.tenant_id),
                "provider_id": str(self.provider_id),
                "code_verifier": self.code_verifier,
                "nonce": self.nonce,
                "redirect_uri": self.redirect_uri,
                "initiated_at": self.initiated_at,
            }
        )

    @staticmethod
    def from_json(raw: str) -> OidcFlowState | None:
        try:
            data = json.loads(raw)
            return OidcFlowState(
                tenant_id=UUID(str(data["tenant_id"])),
                provider_id=UUID(str(data["provider_id"])),
                code_verifier=str(data["code_verifier"]),
                nonce=str(data["nonce"]),
                redirect_uri=str(data["redirect_uri"]),
                initiated_at=float(data["initiated_at"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


class OidcStateStore(Protocol):
    """Single-use server-side state records (issue → consume-exactly-once)."""

    async def issue(self, record: OidcFlowState, *, ttl_seconds: int) -> str:
        """Store ``record`` under a fresh 256-bit opaque handle; return the handle."""
        ...

    async def consume(self, handle: str) -> OidcFlowState | None:
        """Atomically fetch-and-delete the record, or ``None`` (unknown/expired/replayed)."""
        ...


class InMemoryOidcStateStore:
    """Offline test double with real monotonic expiry and single-use deletion."""

    def __init__(self) -> None:
        self._records: dict[str, tuple[OidcFlowState, float]] = {}

    async def issue(self, record: OidcFlowState, *, ttl_seconds: int) -> str:
        handle = pysecrets.token_urlsafe(_STATE_BYTES)
        self._records[handle] = (record, time.monotonic() + ttl_seconds)
        return handle

    async def consume(self, handle: str) -> OidcFlowState | None:
        entry = self._records.pop(handle, None)
        if entry is None:
            return None
        record, expires_at = entry
        if time.monotonic() >= expires_at:
            return None
        return record


class RedisOidcStateStore:
    """Production single-use OIDC flow store backed by Redis ``SET EX`` + ``GETDEL``."""

    def __init__(self, redis_url: str) -> None:
        self._redis_url = redis_url
        self._client: aioredis.Redis | None = None

    def _get_client(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.from_url(  # type: ignore[no-untyped-call]
                self._redis_url, decode_responses=True
            )
        return self._client

    async def issue(self, record: OidcFlowState, *, ttl_seconds: int) -> str:
        handle = pysecrets.token_urlsafe(_STATE_BYTES)
        client = self._get_client()
        await client.set(f"{_KEY_PREFIX}{handle}", record.to_json(), ex=ttl_seconds)
        return handle

    async def consume(self, handle: str) -> OidcFlowState | None:
        if not handle or len(handle) > 256:
            return None
        client = self._get_client()
        raw = await client.getdel(f"{_KEY_PREFIX}{handle}")
        if not isinstance(raw, str):
            return None
        return OidcFlowState.from_json(raw)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


# --- SAML 2.0 single-use InResponseTo state & Assertion/@ID replay store ----


@dataclass(frozen=True, slots=True)
class SamlFlowState:
    """Server-side bindings for one in-flight SP-initiated SAML 2.0 AuthnRequest."""

    tenant_id: UUID
    provider_id: UUID
    request_id: str
    acs_url: str
    sp_entity_id: str
    initiated_at: float

    def to_json(self) -> str:
        return json.dumps(
            {
                "tenant_id": str(self.tenant_id),
                "provider_id": str(self.provider_id),
                "request_id": self.request_id,
                "acs_url": self.acs_url,
                "sp_entity_id": self.sp_entity_id,
                "initiated_at": self.initiated_at,
            }
        )

    @staticmethod
    def from_json(raw: str) -> SamlFlowState | None:
        try:
            data = json.loads(raw)
            return SamlFlowState(
                tenant_id=UUID(str(data["tenant_id"])),
                provider_id=UUID(str(data["provider_id"])),
                request_id=str(data["request_id"]),
                acs_url=str(data["acs_url"]),
                sp_entity_id=str(data["sp_entity_id"]),
                initiated_at=float(data["initiated_at"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


class SamlStateStore(Protocol):
    """Single-use server-side SAML ``InResponseTo`` flow store (ADR-0043 §4)."""

    async def store(self, record: SamlFlowState, *, ttl_seconds: int) -> None:
        """Persist ``record`` keyed by ``record.request_id`` with a bounded TTL."""
        ...

    async def consume(self, request_id: str) -> SamlFlowState | None:
        """Atomically fetch-and-delete the flow record (``GETDEL``) or return ``None``."""
        ...


class InMemorySamlStateStore:
    """Offline test double with monotonic expiry and single-use deletion."""

    def __init__(self) -> None:
        self._records: dict[str, tuple[SamlFlowState, float]] = {}

    async def store(self, record: SamlFlowState, *, ttl_seconds: int) -> None:
        self._records[record.request_id] = (record, time.monotonic() + ttl_seconds)

    async def consume(self, request_id: str) -> SamlFlowState | None:
        entry = self._records.pop(request_id, None)
        if entry is None:
            return None
        record, expires_at = entry
        if time.monotonic() >= expires_at:
            return None
        return record


class RedisSamlStateStore:
    """Production SAML ``InResponseTo`` store backed by Redis ``SET EX`` + ``GETDEL``."""

    def __init__(self, redis_url: str) -> None:
        self._redis_url = redis_url
        self._client: aioredis.Redis | None = None

    def _get_client(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.from_url(  # type: ignore[no-untyped-call]
                self._redis_url, decode_responses=True
            )
        return self._client

    async def store(self, record: SamlFlowState, *, ttl_seconds: int) -> None:
        client = self._get_client()
        await client.set(
            f"{_SAML_STATE_PREFIX}{record.request_id}", record.to_json(), ex=ttl_seconds
        )

    async def consume(self, request_id: str) -> SamlFlowState | None:
        if not request_id or len(request_id) > 256:
            return None
        client = self._get_client()
        raw = await client.getdel(f"{_SAML_STATE_PREFIX}{request_id}")
        if not isinstance(raw, str):
            return None
        return SamlFlowState.from_json(raw)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _saml_replay_digest(provider_id: UUID, assertion_id: str) -> str:
    return hashlib.sha256(f"{provider_id}:{assertion_id}".encode()).hexdigest()


class SamlReplayStore(Protocol):
    """Atomic ``Assertion/@ID`` replay guard (ADR-0043 §4: ``SET NX EX``)."""

    async def mark_if_unused(
        self, *, provider_id: UUID, assertion_id: str, ttl_seconds: int
    ) -> bool:
        """Record ``assertion_id`` if unseen and return ``True``; return ``False`` on replay."""
        ...


class InMemorySamlReplayStore:
    """Offline test double for SAML assertion replay prevention."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}

    async def mark_if_unused(
        self, *, provider_id: UUID, assertion_id: str, ttl_seconds: int
    ) -> bool:
        now = time.monotonic()
        key = _saml_replay_digest(provider_id, assertion_id)
        existing = self._seen.get(key)
        if existing is not None and existing > now:
            return False
        effective_ttl = max(int(ttl_seconds), _MIN_SAML_REPLAY_TTL_SECONDS)
        self._seen[key] = now + effective_ttl
        return True


class RedisSamlReplayStore:
    """Production SAML assertion replay guard backed by Redis ``SET NX EX``."""

    def __init__(self, redis_url: str) -> None:
        self._redis_url = redis_url
        self._client: aioredis.Redis | None = None

    def _get_client(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.from_url(  # type: ignore[no-untyped-call]
                self._redis_url, decode_responses=True
            )
        return self._client

    async def mark_if_unused(
        self, *, provider_id: UUID, assertion_id: str, ttl_seconds: int
    ) -> bool:
        effective_ttl = max(int(ttl_seconds), _MIN_SAML_REPLAY_TTL_SECONDS)
        key = f"{_SAML_REPLAY_PREFIX}{_saml_replay_digest(provider_id, assertion_id)}"
        client = self._get_client()
        created = await client.set(key, "1", nx=True, ex=effective_ttl)
        return bool(created)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


__all__ = [
    "InMemoryOidcStateStore",
    "InMemorySamlReplayStore",
    "InMemorySamlStateStore",
    "OidcFlowState",
    "OidcStateStore",
    "RedisOidcStateStore",
    "RedisSamlReplayStore",
    "RedisSamlStateStore",
    "SamlFlowState",
    "SamlReplayStore",
    "SamlStateStore",
]

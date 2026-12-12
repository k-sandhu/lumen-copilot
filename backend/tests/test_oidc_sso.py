"""Comprehensive offline unit, API, and negative tests for per-tenant OIDC SSO (#1111, ADR-0043).

Exercises the full OIDC 1.0 Authorization Code + PKCE (S256) + nonce flow,
CC-C vault client-secret storage, JWKS verification + thumbprint pinning,
JIT provisioning, account linking, break-glass local admin fallback, admin CRUD,
SSRF egress guard, Alembic 0066 RLS sentinel DDL, and the mandatory INV-1/4/5/6/8
negative-test matrix — completely offline using deterministic RSA keys and an
in-memory SQLite database.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import pytest_asyncio
from alembic import command
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import (
    get_db_session,
    get_jwks_cache_dep,
    get_oidc_http_client_dep,
    get_oidc_state_store_dep,
)
from app.auth import (
    InMemoryJwksCache,
    InMemoryOidcStateStore,
    Principal,
    compute_jwk_thumbprint,
    hash_password,
    mint_access_token,
    verify_access_token,
)
from app.core.config import Settings, get_settings
from app.db import models
from app.db.repositories import (
    AuditEventRepository,
    SecretRepository,
    TenantRepository,
    UserIdentityRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.entities import AuthSource, EmailAttestationSource, Role, SecretKind, User
from app.main import create_app
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema
from tests.test_db_migration import _alembic_config

import app.db.models  # noqa: F401  isort: skip

_ISSUER = "https://idp.acme.test/realms/acme"
_CLIENT_ID = "lumen-acme-client"
_CLIENT_SECRET = "super-secret-oidc-client-credential-xyz987"


# --- Deterministic RSA keypair & mock OIDC IdP ------------------------------


def _generate_rsa_jwk(kid: str = "key-1") -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk["kid"] = kid
    public_jwk["use"] = "sig"
    public_jwk["alg"] = "RS256"
    return private_key, public_jwk


@dataclass
class MockOidcIdP:
    """In-process OIDC IdP transport recording every outbound request."""

    issuer: str = _ISSUER
    private_key: rsa.RSAPrivateKey = field(init=False)
    public_jwk: dict[str, Any] = field(init=False)
    next_id_token: str | None = None
    requests: list[httpx.Request] = field(default_factory=list)
    last_token_form: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.private_key, self.public_jwk = _generate_rsa_jwk()

    @property
    def thumbprint(self) -> str:
        return compute_jwk_thumbprint(self.public_jwk)

    def sign_id_token(
        self,
        claims: dict[str, Any],
        *,
        alg: str = "RS256",
        kid: str | None = "key-1",
        key: Any = None,
    ) -> str:
        headers: dict[str, str] = {}
        if kid is not None:
            headers["kid"] = kid
        signing_key = self.private_key if key is None else key
        return jwt.encode(claims, signing_key, algorithm=alg, headers=headers)

    def build_client(self) -> httpx.AsyncClient:
        async def _handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            url = str(request.url)
            if url == f"{self.issuer}/.well-known/openid-configuration":
                return httpx.Response(
                    200,
                    json={
                        "issuer": self.issuer,
                        "authorization_endpoint": f"{self.issuer}/protocol/openid-connect/auth",
                        "token_endpoint": f"{self.issuer}/protocol/openid-connect/token",
                        "jwks_uri": f"{self.issuer}/protocol/openid-connect/certs",
                    },
                )
            if url == f"{self.issuer}/protocol/openid-connect/certs":
                return httpx.Response(200, json={"keys": [self.public_jwk]})
            if url == f"{self.issuer}/protocol/openid-connect/token":
                body = request.content.decode("utf-8")
                self.last_token_form = {k: v[0] for k, v in parse_qs(body).items()}
                assert self.next_id_token is not None, "test must set mock_idp.next_id_token"
                return httpx.Response(
                    200,
                    json={
                        "access_token": "idp-access-tok",
                        "token_type": "Bearer",
                        "expires_in": 300,
                        "id_token": self.next_id_token,
                    },
                )
            return httpx.Response(404, json={"error": "not_found"})

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))


# --- Fixtures ---------------------------------------------------------------


@dataclass
class SeededTenants:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID
    admin_a: User
    member_a: User
    security_a: User
    admin_b: User


@pytest_asyncio.fixture
async def db_env() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], SeededTenants]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as seed:
            ta = await TenantRepository(seed).create(name="Acme Corp")
            tb = await TenantRepository(seed).create(name="Beta Corp")
            admin_a = await UserRepository(seed, ta.id).create(
                email="admin@acme.test",
                password_hash=hash_password("adminpass"),
                roles=[Role.ADMIN, Role.MEMBER],
            )
            member_a = await UserRepository(seed, ta.id).create(
                email="existing@acme.test",
                password_hash=hash_password("memberpass"),
                roles=[Role.MEMBER],
            )
            security_a = await UserRepository(seed, ta.id).create(
                email="sec@acme.test",
                password_hash=hash_password("secpass"),
                roles=[Role.SECURITY],
            )
            admin_b = await UserRepository(seed, tb.id).create(
                email="admin@beta.test",
                password_hash=hash_password("betapass"),
                roles=[Role.ADMIN, Role.MEMBER],
            )
            await seed.commit()
        yield (
            factory,
            SeededTenants(
                tenant_a=ta.id,
                tenant_b=tb.id,
                admin_a=admin_a,
                member_a=member_a,
                security_a=security_a,
                admin_b=admin_b,
            ),
        )
    finally:
        await engine.dispose()


@pytest.fixture
def mock_idp() -> MockOidcIdP:
    return MockOidcIdP()


@pytest.fixture
def oidc_state_store() -> InMemoryOidcStateStore:
    return InMemoryOidcStateStore()


@pytest.fixture
def jwks_cache() -> InMemoryJwksCache:
    return InMemoryJwksCache()


@pytest_asyncio.fixture
async def test_app(
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    mock_idp: MockOidcIdP,
    oidc_state_store: InMemoryOidcStateStore,
    jwks_cache: InMemoryJwksCache,
) -> AsyncIterator[FastAPI]:
    factory, _ = db_env
    idp_client = mock_idp.build_client()
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session
    application.dependency_overrides[get_oidc_state_store_dep] = lambda: oidc_state_store
    application.dependency_overrides[get_jwks_cache_dep] = lambda: jwks_cache
    application.dependency_overrides[get_oidc_http_client_dep] = lambda: idp_client
    try:
        yield application
    finally:
        application.dependency_overrides.clear()
        await idp_client.aclose()


@pytest_asyncio.fixture
async def client(test_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="https://test") as ac:
        yield ac


def _bearer(user: User) -> dict[str, str]:
    settings = get_settings()
    token = mint_access_token(Principal.from_user(user), settings).token
    return {"Authorization": f"Bearer {token}"}


async def _setup_acme_oidc(
    client: AsyncClient,
    admin_a: User,
    *,
    issuer_url: str = _ISSUER,
    vendor: str = "keycloak",
    extra_provider: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Claim + verify acme.test and create an enabled OIDC provider for Tenant A."""
    dom_resp = await client.post(
        "/api/v1/admin/identity/domains",
        headers=_bearer(admin_a),
        json={"domain": "acme.test"},
    )
    assert dom_resp.status_code == 201, dom_resp.text
    domain_id = dom_resp.json()["id"]

    ver_resp = await client.post(
        f"/api/v1/admin/identity/domains/{domain_id}/verify",
        headers=_bearer(admin_a),
    )
    assert ver_resp.status_code == 200, ver_resp.text
    assert ver_resp.json()["verified_at"] is not None

    payload: dict[str, Any] = {
        "name": "Acme Keycloak",
        "provider_vendor": vendor,
        "issuer_url": issuer_url,
        "client_id": _CLIENT_ID,
        "client_secret": _CLIENT_SECRET,
        "enabled": True,
    }
    if extra_provider:
        payload.update(extra_provider)
    idp_resp = await client.post(
        "/api/v1/admin/identity/providers",
        headers=_bearer(admin_a),
        json=payload,
    )
    assert idp_resp.status_code == 201, idp_resp.text
    return idp_resp.json()["id"], domain_id


async def _start_flow(client: AsyncClient, provider_id: str) -> tuple[str, str, str]:
    """Start OIDC flow and return ``(state, nonce, code_challenge)`` from authorization_url."""
    start = await client.get("/api/v1/auth/oidc/start", params={"provider_id": provider_id})
    assert start.status_code == 200, start.text
    auth_url = start.json()["authorization_url"]
    qs = parse_qs(urlsplit(auth_url).query)
    assert qs["response_type"] == ["code"]
    assert qs["code_challenge_method"] == ["S256"]
    return qs["state"][0], qs["nonce"][0], qs["code_challenge"][0]


def _base_claims(
    *,
    nonce: str,
    email: str = "alice@acme.test",
    sub: str = "kc-sub-alice-001",
    issuer: str = _ISSUER,
    audience: str | list[str] = _CLIENT_ID,
    email_verified: bool = True,
    exp_offset: int = 300,
    iat_offset: int = 0,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": issuer,
        "sub": sub,
        "aud": audience,
        "exp": now + exp_offset,
        "iat": now + iat_offset,
        "nonce": nonce,
        "email": email,
        "email_verified": email_verified,
    }
    if extra:
        claims.update(extra)
    return claims


async def _audit_events(
    factory: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> list[dict[str, Any]]:
    async with factory() as s:
        events = await AuditEventRepository(s, tenant_id).list_recent(limit=50)
        return [
            {
                "action": e.action,
                "outcome": e.outcome.value,
                "actor_id": e.actor_id,
                "resource_type": e.resource_type,
                "resource_id": e.resource_id,
                "metadata": e.metadata,
            }
            for e in events
        ]


# --- 1. Happy path: PKCE + vault secret + JIT provisioning + repeat login ---


async def test_valid_pkce_oidc_login_jit_provisions_member_and_audits(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    mock_idp: MockOidcIdP,
) -> None:
    factory, seeded = db_env
    provider_id, _ = await _setup_acme_oidc(client, seeded.admin_a)

    # Client secret lives encrypted in CC-C vault (SecretKind.IDP_OIDC), never in API responses.
    listed = await client.get("/api/v1/admin/identity/providers", headers=_bearer(seeded.admin_a))
    assert listed.status_code == 200
    assert _CLIENT_SECRET not in listed.text
    assert listed.json()["items"][0]["has_client_secret"] is True

    async with factory() as s:
        secret_rows = await SecretRepository(s, seeded.tenant_a).list_for_owner(seeded.admin_a.id)
        assert len(secret_rows) == 1
        assert secret_rows[0].kind is SecretKind.IDP_OIDC
        assert _CLIENT_SECRET.encode("utf-8") not in secret_rows[0].ciphertext

    # Email domain discovery routes verified domain to OIDC without account disclosure.
    disc = await client.post("/api/v1/auth/sso/discover", json={"email": "alice@acme.test"})
    assert disc.status_code == 200
    assert disc.json()["mode"] == "oidc"
    assert disc.json()["provider_id"] == provider_id

    disc_unknown = await client.post(
        "/api/v1/auth/sso/discover", json={"email": "nobody@unknown.test"}
    )
    assert disc_unknown.status_code == 200
    assert disc_unknown.json() == {"mode": "local", "provider_id": None, "provider_name": None}

    # Start OIDC PKCE flow.
    state, nonce, code_challenge = await _start_flow(client, provider_id)

    # IdP sends roles=["admin"], but role_claim_mapping is NULL -> strictly ["member"] (INV-5).
    mock_idp.next_id_token = mock_idp.sign_id_token(
        _base_claims(nonce=nonce, email="alice@acme.test", extra={"roles": ["admin"]})
    )

    cb = await client.get(
        "/api/v1/auth/oidc/callback",
        params={"state": state, "code": "auth-code-123"},
    )
    assert cb.status_code == 200, cb.text
    body = cb.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"]
    assert "lumen_refresh_token=" in cb.headers.get("set-cookie", "")
    assert cb.headers.get("cache-control") == "no-store"

    # Verify PKCE S256 verifier & decrypted vault client_secret hit the token endpoint.
    sent_verifier = mock_idp.last_token_form["code_verifier"]
    computed_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(sent_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert computed_challenge == code_challenge
    assert mock_idp.last_token_form["client_secret"] == _CLIENT_SECRET

    # Verify minted Lumen JWT is tenant-bound, member-only, and carries am=oidc.
    principal = verify_access_token(body["access_token"], get_settings())
    assert principal.tenant_id == seeded.tenant_a
    assert principal.roles == (Role.MEMBER,)
    assert principal.auth_method == "oidc"

    # Verify persisted user & identity binding.
    async with factory() as s:
        user = await UserRepository(s, seeded.tenant_a).get_by_email("alice@acme.test")
        assert user is not None
        assert user.password_hash is None
        assert user.auth_source is AuthSource.OIDC
        assert user.roles == (Role.MEMBER,)
        assert user.email_attested_at is not None
        assert user.email_attestation_source is EmailAttestationSource.IDP_SSO

        ident = await UserIdentityRepository(s, seeded.tenant_a).get_by_subject(
            uuid.UUID(provider_id), "kc-sub-alice-001"
        )
        assert ident is not None
        assert ident.user_id == user.id

    # Verify INV-6 audit trail + zero secret/code/verifier leakage.
    events = await _audit_events(factory, seeded.tenant_a)
    actions = {e["action"] for e in events}
    assert {
        AuditAction.IDP_CREATED.value,
        AuditAction.SECRET_CREATED.value,
        AuditAction.SECRET_ACCESSED.value,
        AuditAction.USER_JIT_PROVISIONED.value,
        AuditAction.AUTH_LOGIN.value,
    } <= actions
    serialized = json.dumps(events, default=str)
    assert _CLIENT_SECRET not in serialized
    assert sent_verifier not in serialized
    assert "auth-code-123" not in serialized

    # Second login resolves by immutable subject even if email was renamed at the IdP.
    state2, nonce2, _ = await _start_flow(client, provider_id)
    mock_idp.next_id_token = mock_idp.sign_id_token(
        _base_claims(nonce=nonce2, sub="kc-sub-alice-001", email="alice.smith@acme.test")
    )
    cb2 = await client.get(
        "/api/v1/auth/oidc/callback", params={"state": state2, "code": "auth-code-456"}
    )
    assert cb2.status_code == 200
    principal2 = verify_access_token(cb2.json()["access_token"], get_settings())
    assert principal2.user_id == principal.user_id


# --- 2. Linking existing verified tenant user -------------------------------


async def test_oidc_links_existing_verified_tenant_user(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    mock_idp: MockOidcIdP,
) -> None:
    factory, seeded = db_env
    provider_id, _ = await _setup_acme_oidc(client, seeded.admin_a)
    state, nonce, _ = await _start_flow(client, provider_id)

    mock_idp.next_id_token = mock_idp.sign_id_token(
        _base_claims(nonce=nonce, sub="kc-sub-existing", email=seeded.member_a.email)
    )
    cb = await client.get(
        "/api/v1/auth/oidc/callback", params={"state": state, "code": "link-code"}
    )
    assert cb.status_code == 200
    principal = verify_access_token(cb.json()["access_token"], get_settings())
    assert principal.user_id == seeded.member_a.id

    async with factory() as s:
        refreshed = await UserRepository(s, seeded.tenant_a).get(seeded.member_a.id)
        assert refreshed is not None
        assert refreshed.email_attested_at is not None
        assert refreshed.email_attestation_source is EmailAttestationSource.IDP_SSO

    events = await _audit_events(factory, seeded.tenant_a)
    actions = {e["action"] for e in events}
    assert AuditAction.USER_IDENTITY_LINKED.value in actions
    assert AuditAction.USER_JIT_PROVISIONED.value not in actions


# --- 3. Negative tests: state / nonce / replay (INV-4) ----------------------


async def test_invalid_replayed_or_missing_state_fails_closed_with_zero_outbound_calls(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    mock_idp: MockOidcIdP,
    oidc_state_store: InMemoryOidcStateStore,
) -> None:
    _, seeded = db_env
    provider_id, _ = await _setup_acme_oidc(client, seeded.admin_a)
    state, nonce, _ = await _start_flow(client, provider_id)
    mock_idp.requests.clear()

    # Missing state -> 401, zero outbound requests.
    r_missing = await client.get("/api/v1/auth/oidc/callback", params={"code": "c1"})
    assert r_missing.status_code == 401
    assert mock_idp.requests == []

    # Forged/unknown state -> 401, zero outbound requests.
    r_forged = await client.get(
        "/api/v1/auth/oidc/callback", params={"state": "forged-state", "code": "c1"}
    )
    assert r_forged.status_code == 401
    assert mock_idp.requests == []

    # Valid state succeeds once...
    mock_idp.next_id_token = mock_idp.sign_id_token(_base_claims(nonce=nonce))
    r_ok = await client.get(
        "/api/v1/auth/oidc/callback", params={"state": state, "code": "c-valid"}
    )
    assert r_ok.status_code == 200
    calls_after_first = len(mock_idp.requests)

    # ...replaying the SAME state fails closed (401) with ZERO additional outbound calls!
    r_replay = await client.get(
        "/api/v1/auth/oidc/callback", params={"state": state, "code": "c-valid"}
    )
    assert r_replay.status_code == 401
    assert len(mock_idp.requests) == calls_after_first

    # Expired state -> 401, zero outbound requests.
    expired_state = await oidc_state_store.issue(
        record=await _dummy_flow_record(seeded.tenant_a, uuid.UUID(provider_id)),
        ttl_seconds=-1,
    )
    r_expired = await client.get(
        "/api/v1/auth/oidc/callback", params={"state": expired_state, "code": "c-exp"}
    )
    assert r_expired.status_code == 401
    assert len(mock_idp.requests) == calls_after_first


async def _dummy_flow_record(tenant_id: uuid.UUID, provider_id: uuid.UUID) -> Any:
    from app.auth.state import OidcFlowState

    return OidcFlowState(
        tenant_id=tenant_id,
        provider_id=provider_id,
        code_verifier="v",
        nonce="n",
        redirect_uri="https://test/api/v1/auth/oidc/callback",
        initiated_at=time.time(),
    )


async def test_wrong_nonce_fails_closed_and_emits_login_failed_audit(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    mock_idp: MockOidcIdP,
) -> None:
    factory, seeded = db_env
    provider_id, _ = await _setup_acme_oidc(client, seeded.admin_a)
    state, _, _ = await _start_flow(client, provider_id)

    mock_idp.next_id_token = mock_idp.sign_id_token(_base_claims(nonce="completely-wrong-nonce"))
    cb = await client.get("/api/v1/auth/oidc/callback", params={"state": state, "code": "c1"})
    assert cb.status_code == 401

    events = await _audit_events(factory, seeded.tenant_a)
    failed = [e for e in events if e["action"] == AuditAction.AUTH_LOGIN_FAILED.value]
    assert failed and failed[0]["metadata"]["reason"] == "nonce_mismatch"


# --- 4. Negative tests: ID-token claims, alg, pinning, vendor checks --------


@pytest.mark.parametrize(
    ("claim_overrides", "expected_reason"),
    [
        ({"email_verified": False}, "unverified_email"),
        ({"issuer": "https://evil-tenant-b.test/realms/b"}, "issuer_mismatch"),
        ({"audience": "wrong-client-id"}, "audience_mismatch"),
        ({"audience": [_CLIENT_ID, "other-aud"]}, "azp_mismatch"),
        ({"exp_offset": -300}, "id_token_expired"),
        ({"iat_offset": 300}, "iat_in_future"),
        ({"email": "outsider@foreign-corp.test"}, "domain_not_verified"),
    ],
)
async def test_id_token_claim_negatives_fail_closed_and_audit(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    mock_idp: MockOidcIdP,
    claim_overrides: dict[str, Any],
    expected_reason: str,
) -> None:
    factory, seeded = db_env
    provider_id, _ = await _setup_acme_oidc(client, seeded.admin_a)
    state, nonce, _ = await _start_flow(client, provider_id)

    mock_idp.next_id_token = mock_idp.sign_id_token(_base_claims(nonce=nonce, **claim_overrides))
    cb = await client.get("/api/v1/auth/oidc/callback", params={"state": state, "code": "c-neg"})
    assert cb.status_code == 401

    events = await _audit_events(factory, seeded.tenant_a)
    failed = [e for e in events if e["action"] == AuditAction.AUTH_LOGIN_FAILED.value]
    assert any(e["metadata"].get("reason") == expected_reason for e in failed), failed


async def test_disallowed_hs256_and_none_algorithms_rejected(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    mock_idp: MockOidcIdP,
) -> None:
    factory, seeded = db_env
    provider_id, _ = await _setup_acme_oidc(client, seeded.admin_a)

    # HS256 symmetric token rejected before touching JWKS.
    state1, nonce1, _ = await _start_flow(client, provider_id)
    mock_idp.next_id_token = jwt.encode(
        _base_claims(nonce=nonce1), _CLIENT_SECRET, algorithm="HS256"
    )
    r1 = await client.get("/api/v1/auth/oidc/callback", params={"state": state1, "code": "c1"})
    assert r1.status_code == 401

    # alg=none unsigned token rejected.
    state2, nonce2, _ = await _start_flow(client, provider_id)
    mock_idp.next_id_token = jwt.encode(_base_claims(nonce=nonce2), "", algorithm="none")
    r2 = await client.get("/api/v1/auth/oidc/callback", params={"state": state2, "code": "c2"})
    assert r2.status_code == 401

    events = await _audit_events(factory, seeded.tenant_a)
    reasons = [
        e["metadata"].get("reason")
        for e in events
        if e["action"] == AuditAction.AUTH_LOGIN_FAILED.value
    ]
    assert reasons.count("disallowed_algorithm") == 2


async def test_unpinned_jwk_thumbprint_rejected(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    mock_idp: MockOidcIdP,
) -> None:
    factory, seeded = db_env
    provider_id, _ = await _setup_acme_oidc(
        client,
        seeded.admin_a,
        extra_provider={"pinned_key_thumbprints": ["wrong-thumbprint-does-not-match"]},
    )
    state, nonce, _ = await _start_flow(client, provider_id)
    mock_idp.next_id_token = mock_idp.sign_id_token(_base_claims(nonce=nonce))

    cb = await client.get("/api/v1/auth/oidc/callback", params={"state": state, "code": "c-pin"})
    assert cb.status_code == 401

    events = await _audit_events(factory, seeded.tenant_a)
    assert any(
        e["action"] == AuditAction.AUTH_LOGIN_FAILED.value
        and e["metadata"].get("reason") == "jwks_thumbprint_unpinned"
        for e in events
    )


async def test_google_workspace_hd_pinning_and_entra_multitenant_rejection(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    mock_idp: MockOidcIdP,
) -> None:
    _, seeded = db_env

    # Entra /common multi-tenant issuer is rejected at configuration time (422, INV-8).
    bad_entra = await client.post(
        "/api/v1/admin/identity/providers",
        headers=_bearer(seeded.admin_a),
        json={
            "name": "Bad Entra",
            "provider_vendor": "entra",
            "issuer_url": "https://login.microsoftonline.com/common/v2.0",
            "client_id": "cid",
            "entra_tenant_id": "tid-123",
        },
    )
    assert bad_entra.status_code == 422

    # Google Workspace rejects consumer/foreign hd claim at callback (401, INV-1/INV-4).
    provider_id, _ = await _setup_acme_oidc(
        client,
        seeded.admin_a,
        vendor="google_workspace",
        extra_provider={"allowed_hosted_domains": ["acme.test"]},
    )
    state, nonce, _ = await _start_flow(client, provider_id)
    mock_idp.next_id_token = mock_idp.sign_id_token(
        _base_claims(nonce=nonce, email="alice@acme.test", extra={"hd": "evil-other.test"})
    )
    cb = await client.get("/api/v1/auth/oidc/callback", params={"state": state, "code": "c-g"})
    assert cb.status_code == 401


# --- 5. Tenancy (INV-1) & RBAC (INV-5) & SSRF (INV-8) -----------------------


async def test_cross_tenant_config_access_returns_404_and_non_admin_returns_403(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    _, seeded = db_env
    provider_id, domain_id = await _setup_acme_oidc(client, seeded.admin_a)

    # Cross-tenant admin (Tenant B) -> 404 on every target-bearing endpoint (INV-1, never 403).
    for method, path in (
        ("GET", f"/api/v1/admin/identity/providers/{provider_id}"),
        ("PUT", f"/api/v1/admin/identity/providers/{provider_id}"),
        ("DELETE", f"/api/v1/admin/identity/providers/{provider_id}"),
        ("POST", f"/api/v1/admin/identity/providers/{provider_id}/test"),
        ("POST", f"/api/v1/admin/identity/domains/{domain_id}/verify"),
        ("DELETE", f"/api/v1/admin/identity/domains/{domain_id}"),
    ):
        kwargs: dict[str, Any] = {"headers": _bearer(seeded.admin_b)}
        if method == "PUT":
            kwargs["json"] = {"name": "Hijacked"}
        resp = await client.request(method, path, **kwargs)
        assert resp.status_code == 404, f"{method} {path} returned {resp.status_code}"

    # Tenant B claiming + attempting to verify Tenant A's already-verified domain -> 409 (INV-1).
    b_claim = await client.post(
        "/api/v1/admin/identity/domains",
        headers=_bearer(seeded.admin_b),
        json={"domain": "acme.test"},
    )
    assert b_claim.status_code == 201
    b_verify = await client.post(
        f"/api/v1/admin/identity/domains/{b_claim.json()['id']}/verify",
        headers=_bearer(seeded.admin_b),
    )
    assert b_verify.status_code == 409

    # Non-admin roles (member, security) -> 403 on all admin identity endpoints (INV-5).
    for non_admin in (seeded.member_a, seeded.security_a):
        r_list = await client.get("/api/v1/admin/identity/providers", headers=_bearer(non_admin))
        assert r_list.status_code == 403
        r_create = await client.post(
            "/api/v1/admin/identity/providers",
            headers=_bearer(non_admin),
            json={
                "name": "Nope",
                "provider_vendor": "keycloak",
                "issuer_url": _ISSUER,
                "client_id": "cid",
            },
        )
        assert r_create.status_code == 403
        r_policy = await client.put(
            "/api/v1/admin/identity/policy",
            headers=_bearer(non_admin),
            json={"auth_mode": "sso_optional"},
        )
        assert r_policy.status_code == 403

    # Durable permission.denied audit events recorded for Tenant A (non-admin) & Tenant B (404).
    assert any(
        e.tenant_id == seeded.tenant_a and e.action == AuditAction.PERMISSION_DENIED.value
        for e in durable_audit_ledger.events
    )
    assert any(
        e.tenant_id == seeded.tenant_b and e.action == AuditAction.PERMISSION_DENIED.value
        for e in durable_audit_ledger.events
    )


async def test_ssrf_blocked_issuer_urls_rejected_with_422(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
) -> None:
    _, seeded = db_env
    for bad_url in (
        "http://idp.acme.test/realms/acme",
        "https://127.0.0.1/realms/acme",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/realms/acme",
        "https://[::ffff:127.0.0.1]/realms/acme",
    ):
        resp = await client.post(
            "/api/v1/admin/identity/providers",
            headers=_bearer(seeded.admin_a),
            json={
                "name": f"Bad {uuid.uuid4().hex[:6]}",
                "provider_vendor": "keycloak",
                "issuer_url": bad_url,
                "client_id": "cid",
            },
        )
        assert resp.status_code == 422, f"{bad_url} was not rejected: {resp.status_code}"


# --- 6. Break-glass local admin fallback & sso_enforced (ADR-0043 §5) -------


async def test_sso_enforced_anti_lockout_and_audited_break_glass_fallback(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    factory, seeded = db_env
    provider_id, _ = await _setup_acme_oidc(client, seeded.admin_a)

    # Anti-lockout: enabling sso_enforced with zero break-glass admins -> 409 (INV-8).
    denied_policy = await client.put(
        "/api/v1/admin/identity/policy",
        headers=_bearer(seeded.admin_a),
        json={"auth_mode": "sso_enforced", "default_idp_id": provider_id},
    )
    assert denied_policy.status_code == 409

    # Designating a non-admin as break-glass -> 409 (INV-5).
    bg_member = await client.put(
        f"/api/v1/admin/members/{seeded.member_a.id}/break-glass",
        headers=_bearer(seeded.admin_a),
        json={"is_break_glass": True},
    )
    assert bg_member.status_code == 409

    # Designate admin_a as break-glass, then enable sso_enforced -> 200.
    bg_admin = await client.put(
        f"/api/v1/admin/members/{seeded.admin_a.id}/break-glass",
        headers=_bearer(seeded.admin_a),
        json={"is_break_glass": True},
    )
    assert bg_admin.status_code == 200
    assert bg_admin.json()["is_break_glass"] is True

    enforced = await client.put(
        "/api/v1/admin/identity/policy",
        headers=_bearer(seeded.admin_a),
        json={"auth_mode": "sso_enforced", "default_idp_id": provider_id},
    )
    assert enforced.status_code == 200
    assert enforced.json()["auth_mode"] == "sso_enforced"

    # Regular local member cannot log in with password under sso_enforced -> 401 + audited.
    member_login = await client.post(
        "/api/v1/auth/login",
        json={"email": seeded.member_a.email, "password": "memberpass"},
    )
    assert member_login.status_code == 401

    # Break-glass admin CAN log in locally -> 200, am="break_glass", audited auth.break_glass_login.
    bg_login = await client.post(
        "/api/v1/auth/login",
        json={"email": seeded.admin_a.email, "password": "adminpass"},
    )
    assert bg_login.status_code == 200
    principal = verify_access_token(bg_login.json()["access_token"], get_settings())
    assert principal.auth_method == "break_glass"

    # Refresh token for break-glass session is capped at <= 1 hour (ADR-0043 §5).
    async with factory() as s:
        row = (
            await s.execute(
                select(models.RefreshToken).where(models.RefreshToken.user_id == seeded.admin_a.id)
            )
        ).scalar_one()
        expires_at = (
            row.expires_at
            if row.expires_at.tzinfo is not None
            else row.expires_at.replace(tzinfo=UTC)
        )
        assert expires_at <= datetime.now(UTC) + timedelta(hours=1, seconds=5)

    assert any(
        e.tenant_id == seeded.tenant_a
        and e.action == AuditAction.AUTH_LOGIN_FAILED.value
        and e.metadata.get("reason") == "sso_enforced"
        for e in durable_audit_ledger.events
    )
    events = await _audit_events(factory, seeded.tenant_a)
    assert any(
        e["action"] == AuditAction.AUTH_BREAK_GLASS_LOGIN.value
        and e["metadata"].get("auth_method") == "break_glass"
        for e in events
    )


# --- 7. Admin discovery probe, delete & Alembic 0066 RLS sentinel check -----


async def test_provider_discovery_probe_and_delete_cleanup(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], SeededTenants],
) -> None:
    factory, seeded = db_env
    provider_id, _ = await _setup_acme_oidc(client, seeded.admin_a)

    probe = await client.post(
        f"/api/v1/admin/identity/providers/{provider_id}/test",
        headers=_bearer(seeded.admin_a),
    )
    assert probe.status_code == 200
    assert probe.json()["issuer"] == _ISSUER

    deleted = await client.delete(
        f"/api/v1/admin/identity/providers/{provider_id}",
        headers=_bearer(seeded.admin_a),
    )
    assert deleted.status_code == 204

    # Vault secret was also cleaned up on delete.
    async with factory() as s:
        assert await SecretRepository(s, seeded.tenant_a).list_for_owner(seeded.admin_a.id) == []

    events = await _audit_events(factory, seeded.tenant_a)
    actions = {e["action"] for e in events}
    assert {AuditAction.IDP_TESTED.value, AuditAction.IDP_DELETED.value} <= actions


def test_offline_0066_oidc_migration_enforces_0059_rls_sentinel_and_reverses(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _alembic_config("postgresql+asyncpg://u:p@localhost/db")
    command.upgrade(cfg, "0065_chat_forks:0066_oidc_sso_identity", sql=True)
    up = capsys.readouterr().out.lower()
    for table in (
        "tenant_auth_policies",
        "tenant_domains",
        "identity_providers",
        "user_identities",
    ):
        assert f"create table {table}" in up
        assert f"alter table {table} enable row level security" in up
        assert f"alter table {table} force row level security" in up
        assert f"create policy rls_{table} on {table}" in up
    sentinel = "nullif(nullif(current_setting('app.tenant_id', true), ''), 'bypass')::uuid"
    assert up.count(sentinel) == 8
    assert "'idp_oidc'" in up

    command.downgrade(cfg, "0066_oidc_sso_identity:0065_chat_forks", sql=True)
    down = capsys.readouterr().out.lower()
    for table in (
        "user_identities",
        "tenant_domains",
        "tenant_auth_policies",
        "identity_providers",
    ):
        assert f"drop policy if exists rls_{table} on {table}" in down
        assert f"drop table {table}" in down


def test_jwt_library_imported_only_inside_app_auth() -> None:
    """ADR-0004 / ADR-0043 §1 boundary: no module outside ``app/auth/`` imports ``jwt``."""
    app_root = Path(__file__).resolve().parent.parent / "app"
    auth_root = app_root / "auth"
    offenders: list[str] = []
    for path in app_root.rglob("*.py"):
        if auth_root in path.parents or path.parent == auth_root:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "jwt" or alias.name.startswith("jwt."):
                        offenders.append(str(path))
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                mod = node.module or ""
                if mod == "jwt" or mod.startswith("jwt."):
                    offenders.append(str(path))
    assert offenders == [], f"jwt imported outside app/auth/: {offenders}"


def test_oidc_private_egress_hosts_rejected_outside_local() -> None:
    """ADR-0043 §2: OIDC_ALLOW_PRIVATE_EGRESS_HOSTS is forbidden outside ENVIRONMENT=local."""
    from pydantic import ValidationError as PydanticValidationError

    from app.core.crypto import generate_master_key

    with pytest.raises(PydanticValidationError):
        Settings(
            _env_file=None,
            ENVIRONMENT="production",
            JWT_SECRET="prod-secret-value-1234567890",
            SECRETS_ENCRYPTION_KEY=generate_master_key(),
            CONNECTOR_OAUTH_REDIRECT_BASE_URL="https://api.acme.test",
            CONNECTOR_OAUTH_FRONTEND_RETURN_URL="https://app.acme.test/sources",
            GDRIVE_OAUTH_CLIENT_ID="gid",
            GDRIVE_OAUTH_CLIENT_SECRET="gsec",
            OIDC_ALLOW_PRIVATE_EGRESS_HOSTS="keycloak",
            DATABASE_URL="postgresql+asyncpg://t:t@localhost/t",
            REDIS_URL="redis://localhost",
            CELERY_BROKER_URL="redis://localhost",
            CELERY_RESULT_BACKEND="redis://localhost",
            S3_ENDPOINT_URL="http://localhost:9000",
            S3_ACCESS_KEY="t",
            S3_SECRET_KEY="tt",
            S3_BUCKET="b",
        )

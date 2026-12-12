"""SCIM 2.0 user/group provisioning, token separation, and external-group ACL expansion (#1112).

Covers ADR-0043 §6 & §10 offline against an in-memory SQLite database (no
Postgres/OpenSearch required):

* **Admin SCIM token lifecycle** (``/api/v1/admin/scim-tokens``): mint (one-time
  secret), list/get (zero plaintext/hash leakage), revoke, 2-active-token limit,
  non-admin → 403 + durable ``permission.denied`` (INV-5), cross-tenant → 404 (INV-1).
* **Strict token separation** (INV-4): user JWTs rejected on ``/api/v1/scim/v2/*``
  (401, RFC 7644 ``application/scim+json`` Error); SCIM bearer tokens rejected on
  ``/api/v1/*`` user/admin routes (401); revoked/expired/invalid SCIM tokens → 401.
* **SCIM 2.0 Users & Groups CRUD + PATCH** (RFC 7643/7644): create, list +
  filters, get, PUT, PATCH (pathed & pathless, Entra/Okta member add/remove),
  DELETE; cross-tenant lookups/mutations → 404 (INV-1).
* **Immediate offboarding** (INV-4 / INV-2): deactivating a user via SCIM
  ``active=false`` or ``DELETE`` immediately revokes all active refresh tokens,
  invalidates pre-existing access JWTs on the next request, deletes all group
  memberships, removes user from ACL access, and emits ``scim.user_deprovisioned``
  + ``auth.session_revoked`` (INV-6).
* **Connector external-group ACL expansion** (INV-2): synced ``kind='external'``
  groups widen ``AllowSet.acl_principals`` and ``SearchAllowFilter`` in lockstep
  (``group:<uuid>``), map Google Drive / Confluence group ACLs via
  ``AclMappingContext``, revoke immediately upon SCIM group removal, and fail
  closed on unmapped, stale (``sync_stale=True``), or non-external groups.
* **Audit completeness & secret hygiene** (INV-6): every SCIM mutation emits a
  durable tenant-scoped audit event with zero raw tokens or hashes in metadata.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db_session, get_durable_audit_transactions_dep
from app.auth import (
    InvalidTokenError,
    Principal,
    generate_scim_token,
    hash_password,
    hash_scim_token,
    is_scim_token_format,
    validate_scim_token_record,
    verify_access_token,
)
from app.connectors.base import AclMappingContext
from app.connectors.confluence.acl import map_acl as map_confluence_acl
from app.connectors.gdrive.acl import map_acl as map_gdrive_acl
from app.core.config import get_settings
from app.db.repositories import (
    AuditEventRepository,
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    GroupRepository,
    ScimTokenRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.entities import DocumentStatus, GroupKind, Role, ScimToken
from app.domain.llm import Embedding
from app.main import create_app
from app.retrieval import RetrievalService, queries
from app.retrieval.permissions import AllowSet
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip — register tables on Base.metadata

_PASSWORD = "devpassword"
_SCIM_MEDIA_TYPE = "application/scim+json"
_SCIM_ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
_SCIM_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
_SCIM_GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
_SCIM_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"


class _FakeGateway:
    """Deterministic embedder for offline retrieval tests."""

    async def embed(self, texts: list[str], **_: object) -> list[Embedding]:
        return [Embedding(vector=[0.1] * 1024) for _ in texts]


class _Seeded:
    def __init__(
        self,
        *,
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        admin_a_id: uuid.UUID,
        member_a_id: uuid.UUID,
        bob_a_id: uuid.UUID,
        security_a_id: uuid.UUID,
        admin_b_id: uuid.UUID,
        member_b_id: uuid.UUID,
    ) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.admin_a_id = admin_a_id
        self.member_a_id = member_a_id
        self.bob_a_id = bob_a_id
        self.security_a_id = security_a_id
        self.admin_b_id = admin_b_id
        self.member_b_id = member_b_id


@pytest_asyncio.fixture
async def sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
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
            tenant_a = await TenantRepository(seed).create(name="Acme")
            tenant_b = await TenantRepository(seed).create(name="Globex")
            admin_a = await UserRepository(seed, tenant_a.id).create(
                email="admin@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.ADMIN],
            )
            member_a = await UserRepository(seed, tenant_a.id).create(
                email="alice@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            bob_a = await UserRepository(seed, tenant_a.id).create(
                email="bob@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            security_a = await UserRepository(seed, tenant_a.id).create(
                email="security@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.SECURITY],
            )
            admin_b = await UserRepository(seed, tenant_b.id).create(
                email="admin@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.ADMIN],
            )
            member_b = await UserRepository(seed, tenant_b.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            await seed.commit()
        factory.lumen_seeded = _Seeded(  # type: ignore[attr-defined]
            tenant_a=tenant_a.id,
            tenant_b=tenant_b.id,
            admin_a_id=admin_a.id,
            member_a_id=member_a.id,
            bob_a_id=bob_a.id,
            security_a_id=security_a.id,
            admin_b_id=admin_b.id,
            member_b_id=member_b.id,
        )
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.lumen_seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture
def durable_audit() -> RecordingDurableAuditTransactions:
    return RecordingDurableAuditTransactions()


@pytest.fixture
def app(
    sessionmaker: async_sessionmaker[AsyncSession],
    durable_audit: RecordingDurableAuditTransactions,
) -> Iterator[FastAPI]:
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session
    application.dependency_overrides[get_durable_audit_transactions_dep] = lambda: durable_audit
    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _login(client: AsyncClient, email: str) -> tuple[str, dict[str, str]]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    token = str(resp.json()["access_token"])
    return token, dict(resp.cookies)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _mint_scim_token(
    client: AsyncClient, admin_jwt: str, *, name: str = "Okta SCIM"
) -> tuple[str, str]:
    resp = await client.post(
        "/api/v1/admin/scim-tokens",
        headers=_bearer(admin_jwt),
        json={"name": name},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return str(body["id"]), str(body["token"])


# ---------------------------------------------------------------------------
# 1. Pure unit tests — token generation, separation, AllowSet
# ---------------------------------------------------------------------------


def test_scim_token_generation_and_format_separation() -> None:
    first = generate_scim_token()
    second = generate_scim_token()
    assert first.raw_token != second.raw_token
    assert first.raw_token.startswith(f"{first.token_prefix}_")
    assert first.token_hash == hash_scim_token(first.raw_token)
    assert len(first.token_hash) == 64
    assert is_scim_token_format(first.raw_token)

    # User JWTs and malformed strings are never recognized as SCIM tokens.
    assert not is_scim_token_format("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.sig")
    assert not is_scim_token_format("lmn_scim_short")
    assert not is_scim_token_format("lmn_scim_12345678_with space")
    assert not is_scim_token_format("")

    # Strict separation: verify_access_token rejects SCIM tokens unconditionally.
    with pytest.raises(InvalidTokenError):
        verify_access_token(first.raw_token, get_settings())


def test_validate_scim_token_record_fails_closed() -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    base = ScimToken(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        name="Entra",
        token_prefix="lmn_scim_deadbeef",
        token_hash="0" * 64,
        expires_at=now + timedelta(days=30),
        revoked_at=None,
        last_used_at=None,
        created_by=None,
        revoked_by=None,
        created_at=now,
    )
    principal = validate_scim_token_record(base, now=now)
    assert principal.tenant_id == base.tenant_id
    assert principal.token_id == base.id

    with pytest.raises(InvalidTokenError):
        validate_scim_token_record(None, now=now)

    revoked = replace(base, revoked_at=now - timedelta(seconds=1))
    with pytest.raises(InvalidTokenError):
        validate_scim_token_record(revoked, now=now)

    expired = replace(base, expires_at=now - timedelta(seconds=1))
    with pytest.raises(InvalidTokenError):
        validate_scim_token_record(expired, now=now)


def test_allow_set_widens_acl_principals_for_external_groups_only() -> None:
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    regular_gid = uuid.uuid4()
    external_gid = uuid.uuid4()

    allow = AllowSet.for_user(
        tenant_id=tenant_id,
        user_id=user_id,
        group_ids=frozenset({regular_gid, external_gid}),
        external_group_ids=frozenset({external_gid}),
    )
    assert regular_gid in allow.group_ids
    assert external_gid in allow.group_ids
    assert f"group:{external_gid}" in allow.acl_principals
    # Regular admin-authored user groups must NEVER enter mirrored connector ACLs.
    assert f"group:{regular_gid}" not in allow.acl_principals
    assert f"user:{user_id}" in allow.acl_principals
    assert "tenant" in allow.acl_principals


# ---------------------------------------------------------------------------
# 2. Admin SCIM token CRUD + INV-1 / INV-4 / INV-5 / INV-6 negatives
# ---------------------------------------------------------------------------


async def test_admin_scim_token_crud_limit_and_audit(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    admin_jwt, _ = await _login(client, "admin@acme.test")

    # Create first token — raw token returned once.
    create_1 = await client.post(
        "/api/v1/admin/scim-tokens",
        headers=_bearer(admin_jwt),
        json={"name": "Okta Primary"},
    )
    assert create_1.status_code == 201, create_1.text
    t1 = create_1.json()
    raw_1 = t1["token"]
    assert raw_1.startswith(f"{t1['token_prefix']}_")
    assert t1["revoked_at"] is None

    # List & get NEVER expose raw token or token_hash.
    listing = await client.get("/api/v1/admin/scim-tokens", headers=_bearer(admin_jwt))
    assert listing.status_code == 200
    items = listing.json()["items"]
    assert len(items) == 1
    assert "token" not in items[0]
    assert "token_hash" not in items[0]
    assert items[0]["token_prefix"] == t1["token_prefix"]

    fetched = await client.get(f"/api/v1/admin/scim-tokens/{t1['id']}", headers=_bearer(admin_jwt))
    assert fetched.status_code == 200
    assert "token" not in fetched.json()
    assert "token_hash" not in fetched.json()

    # Create second active token (rollover slot) → 201.
    create_2 = await client.post(
        "/api/v1/admin/scim-tokens",
        headers=_bearer(admin_jwt),
        json={"name": "Okta Rollover"},
    )
    assert create_2.status_code == 201
    t2 = create_2.json()

    # Third active token exceeds the 2-token ceiling → 409.
    create_3 = await client.post(
        "/api/v1/admin/scim-tokens",
        headers=_bearer(admin_jwt),
        json={"name": "Too Many"},
    )
    assert create_3.status_code == 409
    assert create_3.json()["code"] == "scim_token_limit_reached"

    # Revoke first token → 204; frees a rollover slot and rejects further SCIM calls.
    rev = await client.delete(f"/api/v1/admin/scim-tokens/{t1['id']}", headers=_bearer(admin_jwt))
    assert rev.status_code == 204

    revoked_use = await client.get("/api/v1/scim/v2/Users", headers=_bearer(raw_1))
    assert revoked_use.status_code == 401
    assert revoked_use.headers["content-type"].startswith(_SCIM_MEDIA_TYPE)
    assert revoked_use.json()["schemas"] == [_SCIM_ERROR_SCHEMA]

    # Second token still works.
    active_use = await client.get("/api/v1/scim/v2/Users", headers=_bearer(t2["token"]))
    assert active_use.status_code == 200

    # New token can now be minted after revoking the first.
    create_4 = await client.post(
        "/api/v1/admin/scim-tokens",
        headers=_bearer(admin_jwt),
        json={"name": "Okta Rotated"},
    )
    assert create_4.status_code == 201

    # INV-6: verify scim.token_created and scim.token_revoked events with zero secret leakage.
    async with sessionmaker() as session:
        events = await AuditEventRepository(session, seeded.tenant_a).list_recent(limit=50)
    actions = [e.action for e in events]
    assert AuditAction.SCIM_TOKEN_CREATED.value in actions
    assert AuditAction.SCIM_TOKEN_REVOKED.value in actions
    raw_hash_1 = hash_scim_token(raw_1)
    for event in events:
        blob = json.dumps(event.metadata or {})
        assert raw_1 not in blob
        assert raw_hash_1 not in blob
        assert t2["token"] not in blob


async def test_admin_scim_tokens_negatives_inv1_inv4_inv5(
    client: AsyncClient,
    durable_audit: RecordingDurableAuditTransactions,
    seeded: _Seeded,
) -> None:
    admin_a, _ = await _login(client, "admin@acme.test")
    member_a, _ = await _login(client, "alice@acme.test")
    security_a, _ = await _login(client, "security@acme.test")
    admin_b, _ = await _login(client, "admin@globex.test")

    token_id, raw_scim_token = await _mint_scim_token(client, admin_a)

    # INV-5: non-admin (member and security) hitting /admin/scim-tokens → 403.
    for jwt_token in (member_a, security_a):
        assert (
            await client.get("/api/v1/admin/scim-tokens", headers=_bearer(jwt_token))
        ).status_code == 403
        assert (
            await client.post(
                "/api/v1/admin/scim-tokens",
                headers=_bearer(jwt_token),
                json={"name": "Forbidden"},
            )
        ).status_code == 403
        assert (
            await client.get(f"/api/v1/admin/scim-tokens/{token_id}", headers=_bearer(jwt_token))
        ).status_code == 403
        assert (
            await client.delete(f"/api/v1/admin/scim-tokens/{token_id}", headers=_bearer(jwt_token))
        ).status_code == 403

    # INV-4: missing bearer or SCIM bearer token rejected on admin/user API routes → 401.
    assert (await client.get("/api/v1/admin/scim-tokens")).status_code == 401
    assert (
        await client.get("/api/v1/admin/scim-tokens", headers=_bearer(raw_scim_token))
    ).status_code == 401
    assert (await client.get("/api/v1/auth/me", headers=_bearer(raw_scim_token))).status_code == 401

    # INV-1: tenant B admin reading or revoking tenant A's SCIM token → 404 (never 403).
    assert (
        await client.get(f"/api/v1/admin/scim-tokens/{token_id}", headers=_bearer(admin_b))
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/admin/scim-tokens/{token_id}", headers=_bearer(admin_b))
    ).status_code == 404

    # Durable permission.denied emitted for both INV-5 (tenant A) and INV-1 (tenant B).
    denied_a = [
        e
        for e in durable_audit.events
        if e.tenant_id == seeded.tenant_a and e.action == AuditAction.PERMISSION_DENIED.value
    ]
    denied_b = [
        e
        for e in durable_audit.events
        if e.tenant_id == seeded.tenant_b and e.action == AuditAction.PERMISSION_DENIED.value
    ]
    assert denied_a
    assert denied_b


# ---------------------------------------------------------------------------
# 3. SCIM 2.0 auth separation, discovery, & Users CRUD + immediate deprovision
# ---------------------------------------------------------------------------


async def test_scim_v2_rejects_user_jwt_and_invalid_tokens(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    admin_a, _ = await _login(client, "admin@acme.test")

    # User JWT (even admin!) MUST be rejected on /scim/v2/* with 401 SCIM Error.
    for path in (
        "/api/v1/scim/v2/Users",
        "/api/v1/scim/v2/Groups",
        "/api/v1/scim/v2/ServiceProviderConfig",
    ):
        resp = await client.get(path, headers=_bearer(admin_a))
        assert resp.status_code == 401
        assert resp.headers["content-type"].startswith(_SCIM_MEDIA_TYPE)
        assert resp.json()["schemas"] == [_SCIM_ERROR_SCHEMA]
        assert resp.json()["status"] == "401"

    # Missing or random token → 401.
    assert (await client.get("/api/v1/scim/v2/Users")).status_code == 401
    assert (
        await client.get(
            "/api/v1/scim/v2/Users", headers=_bearer("lmn_scim_deadbeef_notarealscimtoken123456")
        )
    ).status_code == 401

    # Expired SCIM token → 401.
    expired_mint = generate_scim_token()
    async with sessionmaker() as session:
        await ScimTokenRepository(session, seeded.tenant_a).create(
            name="Expired",
            token_prefix=expired_mint.token_prefix,
            token_hash=expired_mint.token_hash,
            expires_at=datetime.now(UTC) - timedelta(minutes=5),
            created_by=seeded.admin_a_id,
        )
        await session.commit()
    resp_exp = await client.get("/api/v1/scim/v2/Users", headers=_bearer(expired_mint.raw_token))
    assert resp_exp.status_code == 401
    assert resp_exp.json()["schemas"] == [_SCIM_ERROR_SCHEMA]


async def test_scim_users_crud_filters_discovery_and_cross_tenant_404(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    admin_a, _ = await _login(client, "admin@acme.test")
    admin_b, _ = await _login(client, "admin@globex.test")
    _, scim_a = await _mint_scim_token(client, admin_a, name="Acme SCIM")
    _, scim_b = await _mint_scim_token(client, admin_b, name="Globex SCIM")

    # Discovery endpoints
    sp_cfg = await client.get("/api/v1/scim/v2/ServiceProviderConfig", headers=_bearer(scim_a))
    assert sp_cfg.status_code == 200
    assert sp_cfg.headers["content-type"].startswith(_SCIM_MEDIA_TYPE)
    assert sp_cfg.json()["patch"]["supported"] is True

    schemas = await client.get("/api/v1/scim/v2/Schemas", headers=_bearer(scim_a))
    assert schemas.status_code == 200
    assert schemas.json()["schemas"] == [_SCIM_LIST_SCHEMA]

    res_types = await client.get("/api/v1/scim/v2/ResourceTypes", headers=_bearer(scim_a))
    assert res_types.status_code == 200
    assert res_types.json()["totalResults"] == 2

    # POST create SCIM user
    created = await client.post(
        "/api/v1/scim/v2/Users",
        headers=_bearer(scim_a),
        json={
            "schemas": [_SCIM_USER_SCHEMA],
            "userName": "Dana@Acme.Test",
            "externalId": "okta-u-dana",
            "name": {"givenName": "Dana", "familyName": "Scully"},
            "active": True,
        },
    )
    assert created.status_code == 201, created.text
    assert created.headers["content-type"].startswith(_SCIM_MEDIA_TYPE)
    body = created.json()
    dana_id = body["id"]
    assert body["schemas"] == [_SCIM_USER_SCHEMA]
    assert body["userName"] == "dana@acme.test"
    assert body["externalId"] == "okta-u-dana"
    assert body["displayName"] == "Dana Scully"
    assert body["active"] is True

    # Auto-attested via SCIM with least-privilege MEMBER role and no local password.
    async with sessionmaker() as session:
        dana = await UserRepository(session, seeded.tenant_a).get(uuid.UUID(dana_id))
    assert dana is not None
    assert dana.password_hash is None
    assert dana.roles == (Role.MEMBER,)
    assert dana.email_attested_at is not None
    assert dana.email_attestation_source == "scim"

    # Duplicate userName → 409 uniqueness
    dup = await client.post(
        "/api/v1/scim/v2/Users",
        headers=_bearer(scim_a),
        json={"userName": "dana@acme.test"},
    )
    assert dup.status_code == 409
    assert dup.json()["scimType"] == "uniqueness"

    # GET list + filter by userName & externalId
    filtered = await client.get(
        "/api/v1/scim/v2/Users",
        headers=_bearer(scim_a),
        params={"filter": 'externalId eq "okta-u-dana"'},
    )
    assert filtered.status_code == 200
    assert filtered.json()["schemas"] == [_SCIM_LIST_SCHEMA]
    assert filtered.json()["totalResults"] == 1
    assert filtered.json()["Resources"][0]["id"] == dana_id

    # Invalid filter → 422 SCIM invalidFilter
    bad_filter = await client.get(
        "/api/v1/scim/v2/Users",
        headers=_bearer(scim_a),
        params={"filter": 'unsupportedAttr co "x"'},
    )
    assert bad_filter.status_code == 422
    assert bad_filter.json()["scimType"] == "invalidFilter"

    # PUT replace
    replaced = await client.put(
        f"/api/v1/scim/v2/Users/{dana_id}",
        headers=_bearer(scim_a),
        json={
            "schemas": [_SCIM_USER_SCHEMA],
            "userName": "dana.scully@acme.test",
            "externalId": "okta-u-dana",
            "displayName": "Agent Dana Scully",
            "active": True,
        },
    )
    assert replaced.status_code == 200
    assert replaced.json()["userName"] == "dana.scully@acme.test"
    assert replaced.json()["displayName"] == "Agent Dana Scully"

    # PATCH update displayName
    patched = await client.patch(
        f"/api/v1/scim/v2/Users/{dana_id}",
        headers=_bearer(scim_a),
        json={
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "replace", "path": "displayName", "value": "Dr. Dana Scully"}],
        },
    )
    assert patched.status_code == 200
    assert patched.json()["displayName"] == "Dr. Dana Scully"

    # INV-1: Tenant B SCIM token attempting GET/PUT/PATCH/DELETE on Tenant A's user → 404!
    assert (
        await client.get(f"/api/v1/scim/v2/Users/{dana_id}", headers=_bearer(scim_b))
    ).status_code == 404
    assert (
        await client.put(
            f"/api/v1/scim/v2/Users/{dana_id}",
            headers=_bearer(scim_b),
            json={"userName": "hijack@globex.test"},
        )
    ).status_code == 404
    assert (
        await client.patch(
            f"/api/v1/scim/v2/Users/{dana_id}",
            headers=_bearer(scim_b),
            json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/scim/v2/Users/{dana_id}", headers=_bearer(scim_b))
    ).status_code == 404

    # INV-6: verify user provisioned + updated audit events exist in tenant A.
    async with sessionmaker() as session:
        events = await AuditEventRepository(session, seeded.tenant_a).list_recent(limit=50)
    actions = [e.action for e in events]
    assert AuditAction.SCIM_USER_PROVISIONED.value in actions
    assert AuditAction.SCIM_USER_UPDATED.value in actions


async def test_scim_deprovisioning_immediately_revokes_sessions_and_acl_access(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    admin_a, _ = await _login(client, "admin@acme.test")
    _, scim_a = await _mint_scim_token(client, admin_a, name="Acme SCIM")

    # Alice logs in and holds a valid access JWT + refresh cookie.
    alice_jwt, alice_cookies = await _login(client, "alice@acme.test")
    assert (await client.get("/api/v1/auth/me", headers=_bearer(alice_jwt))).status_code == 200

    # Sync an external group containing Alice so she holds group & external-ACL access.
    grp_resp = await client.post(
        "/api/v1/scim/v2/Groups",
        headers=_bearer(scim_a),
        json={
            "displayName": "Engineering",
            "externalId": "okta-grp-eng",
            "externalEmail": "eng@acme.test",
            "members": [{"value": str(seeded.member_a_id)}],
        },
    )
    assert grp_resp.status_code == 201
    group_id = uuid.UUID(grp_resp.json()["id"])

    async with sessionmaker() as session:
        all_gids, ext_gids = await GroupRepository(session, seeded.tenant_a).user_group_principals(
            seeded.member_a_id
        )
    assert group_id in all_gids
    assert group_id in ext_gids

    # Deprovision Alice via SCIM PATCH active=false.
    deprov = await client.patch(
        f"/api/v1/scim/v2/Users/{seeded.member_a_id}",
        headers=_bearer(scim_a),
        json={
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "replace", "path": "active", "value": False}],
        },
    )
    assert deprov.status_code == 200, deprov.text
    assert deprov.json()["active"] is False

    # 1. Pre-existing non-expired access JWT is rejected IMMEDIATELY (401, INV-4).
    me_after = await client.get("/api/v1/auth/me", headers=_bearer(alice_jwt))
    assert me_after.status_code == 401

    # 2. Active refresh token is revoked IMMEDIATELY (401, INV-4).
    refresh_after = await client.post("/api/v1/auth/refresh", cookies=alice_cookies)
    assert refresh_after.status_code == 401

    # 3. Password login is blocked IMMEDIATELY (401, INV-4).
    login_after = await client.post(
        "/api/v1/auth/login",
        json={"email": "alice@acme.test", "password": _PASSWORD},
    )
    assert login_after.status_code == 401

    # 4. Group memberships & external ACL principals vanish immediately (INV-2).
    async with sessionmaker() as session:
        all_gids_after, ext_gids_after = await GroupRepository(
            session, seeded.tenant_a
        ).user_group_principals(seeded.member_a_id)
        attested_emails = await UserRepository(session, seeded.tenant_a).attested_email_map()
        alice_row = await UserRepository(session, seeded.tenant_a).get(seeded.member_a_id)
        events = await AuditEventRepository(session, seeded.tenant_a).list_recent(limit=50)

    assert all_gids_after == frozenset()
    assert ext_gids_after == frozenset()
    assert "alice@acme.test" not in attested_emails
    # User row is preserved (soft deactivation, never hard-deleted).
    assert alice_row is not None
    assert alice_row.is_active is False
    assert alice_row.deprovisioned_at is not None
    assert alice_row.token_version >= 2

    # 5. Both scim.user_deprovisioned and auth.session_revoked audited (INV-6).
    actions = [e.action for e in events]
    assert AuditAction.SCIM_USER_DEPROVISIONED.value in actions
    assert AuditAction.AUTH_SESSION_REVOKED.value in actions

    # Also prove DELETE /scim/v2/Users/{id} deprovisions Bob cleanly without hard delete.
    bob_jwt, bob_cookies = await _login(client, "bob@acme.test")
    del_resp = await client.delete(
        f"/api/v1/scim/v2/Users/{seeded.bob_a_id}", headers=_bearer(scim_a)
    )
    assert del_resp.status_code == 204
    assert (await client.get("/api/v1/auth/me", headers=_bearer(bob_jwt))).status_code == 401
    assert (await client.post("/api/v1/auth/refresh", cookies=bob_cookies)).status_code == 401


# ---------------------------------------------------------------------------
# 4. SCIM 2.0 Groups CRUD, membership patch, Admin UI 409 lock, & INV-2 ACLs
# ---------------------------------------------------------------------------


async def test_scim_groups_crud_patch_and_admin_immutability(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    admin_a, _ = await _login(client, "admin@acme.test")
    admin_b, _ = await _login(client, "admin@globex.test")
    _, scim_a = await _mint_scim_token(client, admin_a, name="Acme SCIM")
    _, scim_b = await _mint_scim_token(client, admin_b, name="Globex SCIM")

    # Create a manual admin group (kind='user') — SCIM must NOT see or touch it (404).
    manual = await client.post(
        "/api/v1/admin/groups",
        headers=_bearer(admin_a),
        json={"name": "Manual Admins"},
    )
    assert manual.status_code == 201
    manual_id = manual.json()["id"]
    assert (
        await client.get(f"/api/v1/scim/v2/Groups/{manual_id}", headers=_bearer(scim_a))
    ).status_code == 404

    # Create SCIM external group with Alice.
    created = await client.post(
        "/api/v1/scim/v2/Groups",
        headers=_bearer(scim_a),
        json={
            "schemas": [_SCIM_GROUP_SCHEMA],
            "displayName": "Platform Team",
            "externalId": "entra-grp-platform",
            "externalEmail": "platform@acme.test",
            "members": [{"value": str(seeded.member_a_id)}],
        },
    )
    assert created.status_code == 201, created.text
    gbody = created.json()
    group_id = gbody["id"]
    assert gbody["schemas"] == [_SCIM_GROUP_SCHEMA]
    assert gbody["displayName"] == "Platform Team"
    assert gbody["externalId"] == "entra-grp-platform"
    assert [m["value"] for m in gbody["members"]] == [str(seeded.member_a_id)]

    # Manual Admin UI edits on kind='external' groups MUST fail with 409 (ADR-0043 §6).
    assert (
        await client.patch(
            f"/api/v1/admin/groups/{group_id}",
            headers=_bearer(admin_a),
            json={"name": "Local Drift"},
        )
    ).status_code == 409
    assert (
        await client.post(
            f"/api/v1/admin/groups/{group_id}/members",
            headers=_bearer(admin_a),
            json={"user_id": str(seeded.bob_a_id)},
        )
    ).status_code == 409
    assert (
        await client.delete(
            f"/api/v1/admin/groups/{group_id}/members/{seeded.member_a_id}",
            headers=_bearer(admin_a),
        )
    ).status_code == 409
    assert (
        await client.delete(f"/api/v1/admin/groups/{group_id}", headers=_bearer(admin_a))
    ).status_code == 409

    # SCIM PATCH: add Bob, then remove Alice via Entra/Okta filter path syntax.
    patch_add = await client.patch(
        f"/api/v1/scim/v2/Groups/{group_id}",
        headers=_bearer(scim_a),
        json={
            "Operations": [
                {"op": "add", "path": "members", "value": [{"value": str(seeded.bob_a_id)}]},
            ]
        },
    )
    assert patch_add.status_code == 200
    assert {m["value"] for m in patch_add.json()["members"]} == {
        str(seeded.member_a_id),
        str(seeded.bob_a_id),
    }

    patch_remove = await client.patch(
        f"/api/v1/scim/v2/Groups/{group_id}",
        headers=_bearer(scim_a),
        json={
            "Operations": [
                {"op": "remove", "path": f'members[value eq "{seeded.member_a_id}"]'},
            ]
        },
    )
    assert patch_remove.status_code == 200
    assert [m["value"] for m in patch_remove.json()["members"]] == [str(seeded.bob_a_id)]

    # INV-1: adding a cross-tenant user (member_b) to tenant A's group → 404.
    cross_member = await client.patch(
        f"/api/v1/scim/v2/Groups/{group_id}",
        headers=_bearer(scim_a),
        json={
            "Operations": [
                {"op": "add", "path": "members", "value": [{"value": str(seeded.member_b_id)}]},
            ]
        },
    )
    assert cross_member.status_code == 404

    # INV-1: Tenant B SCIM token attempting GET/PUT/PATCH/DELETE on Tenant A's group → 404.
    assert (
        await client.get(f"/api/v1/scim/v2/Groups/{group_id}", headers=_bearer(scim_b))
    ).status_code == 404
    assert (
        await client.put(
            f"/api/v1/scim/v2/Groups/{group_id}",
            headers=_bearer(scim_b),
            json={"displayName": "Hijacked"},
        )
    ).status_code == 404
    assert (
        await client.patch(
            f"/api/v1/scim/v2/Groups/{group_id}",
            headers=_bearer(scim_b),
            json={"Operations": [{"op": "replace", "path": "displayName", "value": "Hijacked"}]},
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/scim/v2/Groups/{group_id}", headers=_bearer(scim_b))
    ).status_code == 404

    # Filter list by displayName
    filtered = await client.get(
        "/api/v1/scim/v2/Groups",
        headers=_bearer(scim_a),
        params={"filter": 'displayName eq "Platform Team"'},
    )
    assert filtered.status_code == 200
    assert filtered.json()["totalResults"] == 1
    assert filtered.json()["Resources"][0]["id"] == group_id

    # DELETE group via SCIM → 204 + scim.group_deleted audited.
    deleted = await client.delete(f"/api/v1/scim/v2/Groups/{group_id}", headers=_bearer(scim_a))
    assert deleted.status_code == 204
    assert (
        await client.get(f"/api/v1/scim/v2/Groups/{group_id}", headers=_bearer(scim_a))
    ).status_code == 404

    async with sessionmaker() as session:
        events = await AuditEventRepository(session, seeded.tenant_a).list_recent(limit=50)
    actions = [e.action for e in events]
    assert AuditAction.SCIM_GROUP_SYNCED.value in actions
    assert AuditAction.SCIM_GROUP_DELETED.value in actions


async def test_external_group_acl_expansion_admits_revokes_and_fails_closed(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
) -> None:
    """End-to-end INV-2 proof: connector map_acl → mirrored doc → retrieval + SearchAllowFilter."""
    admin_a, _ = await _login(client, "admin@acme.test")
    _, scim_a = await _mint_scim_token(client, admin_a, name="Acme SCIM")

    # Sync external group "eng@acme.test" with Alice as member.
    grp_resp = await client.post(
        "/api/v1/scim/v2/Groups",
        headers=_bearer(scim_a),
        json={
            "displayName": "Engineering",
            "externalId": "entra-eng-001",
            "externalEmail": "eng@acme.test",
            "members": [{"value": str(seeded.member_a_id)}],
        },
    )
    assert grp_resp.status_code == 201
    group_id = uuid.UUID(grp_resp.json()["id"])

    # Also add Bob to a regular manual (kind='user') group — must NEVER widen mirrored ACLs.
    async with sessionmaker() as session:
        groups_repo = GroupRepository(session, seeded.tenant_a)
        manual_group = await groups_repo.create(
            name="Manual Group", created_by=seeded.admin_a_id, kind=GroupKind.USER
        )
        await groups_repo.add_member(
            group_id=manual_group.id, user_id=seeded.bob_a_id, added_by=seeded.admin_a_id
        )
        # Build frozen AclMappingContext from live tenant DB snapshot (ADR-0043 §6).
        emails = await UserRepository(session, seeded.tenant_a).attested_email_map()
        group_emails, group_ext_ids = await groups_repo.active_external_group_maps()
        acl_ctx = AclMappingContext(
            email_to_user_id=emails,
            evaluated_at=datetime.now(UTC),
            group_email_to_id=group_emails,
            group_external_id_to_id=group_ext_ids,
        )

        # 1. Google Drive group ACL for synced group -> group:<uuid>; unmapped group -> empty!
        mapped_drive = map_gdrive_acl(
            {
                "permissions": [
                    {"type": "group", "role": "reader", "emailAddress": "ENG@Acme.Test"},
                ],
                "inheritedPermissionsDisabled": False,
            },
            acl_ctx,
        )
        assert mapped_drive == frozenset({f"group:{group_id}"})

        unmapped_drive = map_gdrive_acl(
            {
                "permissions": [
                    {"type": "group", "role": "reader", "emailAddress": "unmapped@acme.test"},
                ],
                "inheritedPermissionsDisabled": False,
            },
            acl_ctx,
        )
        assert unmapped_drive == frozenset()

        # 2. Confluence group ACL for synced group externalId -> group:<uuid>; unmapped -> empty!
        mapped_conf = map_confluence_acl(
            {
                "space_permissions": [
                    {
                        "subject": {"type": "group", "id": "entra-eng-001"},
                        "operation": {"key": "read", "targetType": "space"},
                    }
                ],
                "read_restrictions": [],
            },
            acl_ctx,
        )
        assert mapped_conf == frozenset({f"group:{group_id}"})

        unmapped_conf = map_confluence_acl(
            {
                "space_permissions": [
                    {
                        "subject": {"type": "group", "id": "unknown-group-id"},
                        "operation": {"key": "read", "targetType": "space"},
                    }
                ],
                "read_restrictions": [],
            },
            acl_ctx,
        )
        assert unmapped_conf == frozenset()

        # Persist two mirrored connector documents: one for synced group, one for unmapped group.
        coll = await CollectionRepository(session, seeded.tenant_a).create(
            owner_id=seeded.admin_a_id, name="GDrive Mirror"
        )
        docs_repo = DocumentRepository(session, seeded.tenant_a)
        chunks_repo = ChunkRepository(session, seeded.tenant_a)
        fresh_ts = datetime.now(UTC)

        synced_doc = await docs_repo.create(
            owner_id=seeded.admin_a_id,
            collection_id=coll.id,
            filename="eng-roadmap.md",
            mime_type="text/markdown",
            size_bytes=42,
            storage_key=f"{seeded.tenant_a}/eng-roadmap",
            acl_enforced=True,
            status=DocumentStatus.READY,
            acl_principals=sorted(mapped_drive),
            acl_synced_at=fresh_ts,
        )
        await chunks_repo.replace_for_document(
            synced_doc.id,
            [ChunkInput(text="Secret engineering roadmap", char_start=0, char_end=24)],
        )

        unmapped_doc = await docs_repo.create(
            owner_id=seeded.admin_a_id,
            collection_id=coll.id,
            filename="shadow-group.md",
            mime_type="text/markdown",
            size_bytes=42,
            storage_key=f"{seeded.tenant_a}/shadow-group",
            acl_enforced=True,
            status=DocumentStatus.READY,
            acl_principals=sorted(unmapped_drive),
            acl_synced_at=fresh_ts,
        )
        await chunks_repo.replace_for_document(
            unmapped_doc.id, [ChunkInput(text="Unmapped group doc", char_start=0, char_end=18)]
        )
        await session.commit()

    alice_principal = Principal(
        user_id=seeded.member_a_id, tenant_id=seeded.tenant_a, roles=(Role.MEMBER,)
    )
    bob_principal = Principal(
        user_id=seeded.bob_a_id, tenant_id=seeded.tenant_a, roles=(Role.MEMBER,)
    )

    # Verify Postgres INV-2 chokepoint + OpenSearch SearchAllowFilter parity:
    async with sessionmaker() as session:
        retrieval = RetrievalService(session, gateway=_FakeGateway())  # type: ignore[arg-type]

        alice_allow = await retrieval._resolve_allow_set(alice_principal)
        alice_filter = await retrieval._allow_filter(alice_allow)
        assert f"group:{group_id}" in alice_allow.acl_principals
        assert f"group:{group_id}" in alice_filter.acl_principals

        # Alice is ADMITTED to the synced-group doc, DENIED the unmapped-group doc.
        assert (
            await queries.get_permitted_document(
                session, allow_set=alice_allow, document_id=synced_doc.id
            )
            is not None
        )
        assert (
            await queries.get_permitted_document(
                session, allow_set=alice_allow, document_id=unmapped_doc.id
            )
            is None
        )

        # Bob (non-member of external group, even though in manual_group) is DENIED both.
        bob_allow = await retrieval._resolve_allow_set(bob_principal)
        bob_filter = await retrieval._allow_filter(bob_allow)
        assert f"group:{group_id}" not in bob_allow.acl_principals
        assert f"group:{manual_group.id}" not in bob_allow.acl_principals
        assert f"group:{group_id}" not in bob_filter.acl_principals
        assert (
            await queries.get_permitted_document(
                session, allow_set=bob_allow, document_id=synced_doc.id
            )
            is None
        )

    # Marking sync_stale=True fails closed immediately in BOTH map_acl and AllowSet!
    async with sessionmaker() as session:
        groups_repo = GroupRepository(session, seeded.tenant_a)
        await groups_repo.update_external_group(group_id, sync_stale=True)
        await session.commit()

        stale_emails, stale_ext_ids = await groups_repo.active_external_group_maps()
        assert "eng@acme.test" not in stale_emails
        assert "entra-eng-001" not in stale_ext_ids

        retrieval = RetrievalService(session, gateway=_FakeGateway())  # type: ignore[arg-type]
        alice_stale_allow = await retrieval._resolve_allow_set(alice_principal)
        assert f"group:{group_id}" not in alice_stale_allow.acl_principals
        assert (
            await queries.get_permitted_document(
                session, allow_set=alice_stale_allow, document_id=synced_doc.id
            )
            is None
        )

        # Clear stale flag so we can test SCIM membership removal next.
        await groups_repo.update_external_group(group_id, sync_stale=False)
        await session.commit()

    # Remove Alice from the external group via SCIM PATCH → immediate revocation on next request!
    rm_resp = await client.patch(
        f"/api/v1/scim/v2/Groups/{group_id}",
        headers=_bearer(scim_a),
        json={
            "Operations": [
                {"op": "remove", "path": f'members[value eq "{seeded.member_a_id}"]'},
            ]
        },
    )
    assert rm_resp.status_code == 200
    assert rm_resp.json()["members"] == []

    async with sessionmaker() as session:
        retrieval = RetrievalService(session, gateway=_FakeGateway())  # type: ignore[arg-type]
        alice_after_removal = await retrieval._resolve_allow_set(alice_principal)
        alice_filter_after = await retrieval._allow_filter(alice_after_removal)
        assert f"group:{group_id}" not in alice_after_removal.acl_principals
        assert f"group:{group_id}" not in alice_filter_after.acl_principals
        assert (
            await queries.get_permitted_document(
                session, allow_set=alice_after_removal, document_id=synced_doc.id
            )
            is None
        )

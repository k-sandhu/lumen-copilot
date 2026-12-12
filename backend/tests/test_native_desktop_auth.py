"""Native desktop auth + WebSocket Bearer header tests (ADR-0045, issue #1117).

Covers:
- AC-1: Native login, OAuth2 PKCE (S256) authorize + token exchange, rotating
  body refresh with family tracking, and native logout — without touching web
  SameSite=Strict httpOnly cookies.
- AC-2: WebSocket ``/ws/chat/{stream_id}`` ``Authorization: Bearer <jwt>``
  upgrade header auth alongside browser ``?access_token=`` fallback.
- AC-N / N-8 / N-9 / N-10 negatives:
  - Browser ``Origin`` header rejected fail-closed (403) on native token routes.
  - Replayed rotated desktop refresh token returns 401, revokes entire
    ``token_family_id``, and audits ``auth.native_refresh_replayed``.
  - Cross-surface token misuse (web→native and native→web) returns 401 and
    audits ``auth.login_failed``.
  - Cross-device desktop refresh returns 401 and audits ``auth.login_failed``.
  - Conflicting WS ``Authorization`` header + ``?access_token=``, malformed
    ``Authorization`` header, and invalid Bearer JWT fail closed pre-accept.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from app.api.deps import get_db_session
from app.auth import hash_password
from app.db import models
from app.db.repositories import TenantRepository, UserRepository
from app.domain.entities import Role
from app.main import create_app
from app.realtime import InMemoryBackplane, StreamOwner
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip

_ALICE_EMAIL = "alice@acme.test"
_BOB_EMAIL = "bob@acme.test"
_PASSWORD = "desktop-password-123"
_DEVICE_A = "device-macbook-01"
_DEVICE_B = "device-windows-02"


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass
class _Seeded:
    tenant_id: UUID
    alice_id: UUID
    bob_id: UUID


@pytest_asyncio.fixture
async def db_env() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], _Seeded]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as seed_session:
            tenant = await TenantRepository(seed_session).create(name="Acme")
            alice = await UserRepository(seed_session, tenant.id).create(
                email=_ALICE_EMAIL,
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            bob = await UserRepository(seed_session, tenant.id).create(
                email=_BOB_EMAIL,
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            await seed_session.commit()
        yield factory, _Seeded(tenant_id=tenant.id, alice_id=alice.id, bob_id=bob.id)
    finally:
        await engine.dispose()


@pytest.fixture
def backplane(monkeypatch: pytest.MonkeyPatch) -> InMemoryBackplane:
    bp = InMemoryBackplane()
    monkeypatch.setattr("app.realtime.chat_ws.get_backplane", lambda: bp)
    return bp


@pytest.fixture
def app(
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
    backplane: InMemoryBackplane,
) -> Iterator[FastAPI]:
    factory, _ = db_env
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session
    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://test") as ac:
        yield ac


async def _audit_events(
    factory: async_sessionmaker[AsyncSession],
) -> list[models.AuditEvent]:
    async with factory() as session:
        rows = (
            await session.execute(select(models.AuditEvent).order_by(models.AuditEvent.ts.asc()))
        ).scalars()
        return list(rows)


# --- AC-1: Native login, refresh rotation, logout ---------------------------


async def test_native_login_returns_body_tokens_without_cookie_and_audits(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
) -> None:
    factory, seeded = db_env
    resp = await client.post(
        "/api/v1/auth/native/login",
        json={
            "email": _ALICE_EMAIL,
            "password": _PASSWORD,
            "device_id": _DEVICE_A,
            "client_kind": "desktop",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "private, no-store"
    assert "set-cookie" not in {k.lower() for k in resp.headers}

    body = resp.json()
    assert set(body) == {"access_token", "refresh_token", "token_type", "expires_in", "device_id"}
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 900
    assert body["device_id"] == _DEVICE_A
    assert body["access_token"]
    assert body["refresh_token"]

    # Returned access JWT works on /auth/me.
    me = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"}
    )
    assert me.status_code == 200
    assert me.json()["email"] == _ALICE_EMAIL

    events = await _audit_events(factory)
    assert len(events) == 1
    assert events[0].action == "auth.native_login"
    assert events[0].actor_id == seeded.alice_id
    assert events[0].outcome == "allowed"
    assert events[0].event_metadata["client_surface"] == "desktop"
    assert events[0].event_metadata["device_id"] == _DEVICE_A
    assert events[0].event_metadata["grant_type"] == "password"
    assert body["refresh_token"] not in repr(events[0].event_metadata)


async def test_native_pkce_authorize_and_token_exchange_loopback_and_custom_scheme(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
) -> None:
    factory, _ = db_env
    # Step 1: user already holds a bearer token (e.g. via system browser login).
    web_login = await client.post(
        "/api/v1/auth/login", json={"email": _ALICE_EMAIL, "password": _PASSWORD}
    )
    assert web_login.status_code == 200
    bearer = web_login.json()["access_token"]

    for redirect_uri in (
        "http://127.0.0.1:49152/callback",
        "lumen-copilot://auth/callback",
    ):
        verifier = "a" * 64
        challenge = _pkce_challenge(verifier)
        authz = await client.post(
            "/api/v1/auth/native/authorize",
            headers={"Authorization": f"Bearer {bearer}"},
            json={
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "redirect_uri": redirect_uri,
                "device_id": _DEVICE_A,
                "state": "opaque-state-123",
            },
        )
        assert authz.status_code == 200
        assert authz.headers.get("cache-control") == "private, no-store"
        authz_body = authz.json()
        assert authz_body["expires_in"] == 60
        assert authz_body["state"] == "opaque-state-123"
        code = authz_body["code"]

        # Step 2: native host exchanges code + verifier for desktop tokens.
        exchanged = await client.post(
            "/api/v1/auth/native/token",
            json={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
                "device_id": _DEVICE_A,
                "client_kind": "desktop",
            },
        )
        assert exchanged.status_code == 200
        assert "set-cookie" not in {k.lower() for k in exchanged.headers}
        assert exchanged.json()["refresh_token"]

        # Single-use: replaying the same code fails with 401 and audits login_failed.
        replay = await client.post(
            "/api/v1/auth/native/token",
            json={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
                "device_id": _DEVICE_A,
            },
        )
        assert replay.status_code == 401

    events = await _audit_events(factory)
    actions = [e.action for e in events]
    assert actions.count("auth.native_login") == 2
    assert actions.count("auth.login_failed") == 2


async def test_native_pkce_rejects_bad_redirect_uri_and_bad_verifier(
    client: AsyncClient,
) -> None:
    web_login = await client.post(
        "/api/v1/auth/login", json={"email": _ALICE_EMAIL, "password": _PASSWORD}
    )
    bearer = web_login.json()["access_token"]
    verifier = "v" * 64
    challenge = _pkce_challenge(verifier)

    bad_redirect = await client.post(
        "/api/v1/auth/native/authorize",
        headers={"Authorization": f"Bearer {bearer}"},
        json={
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "redirect_uri": "https://evil.example.com/callback",
            "device_id": _DEVICE_A,
        },
    )
    assert bad_redirect.status_code == 422

    ok = await client.post(
        "/api/v1/auth/native/authorize",
        headers={"Authorization": f"Bearer {bearer}"},
        json={
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "redirect_uri": "http://127.0.0.1:54321/callback",
            "device_id": _DEVICE_A,
        },
    )
    assert ok.status_code == 200
    code = ok.json()["code"]

    wrong_verifier = await client.post(
        "/api/v1/auth/native/token",
        json={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": "z" * 64,
            "redirect_uri": "http://127.0.0.1:54321/callback",
            "device_id": _DEVICE_A,
        },
    )
    assert wrong_verifier.status_code == 401


async def test_native_refresh_rotates_and_replay_revokes_entire_family(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
) -> None:
    """N-8: replaying an already-rotated desktop token revokes the whole family."""
    factory, seeded = db_env
    login = await client.post(
        "/api/v1/auth/native/login",
        json={"email": _ALICE_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_A},
    )
    assert login.status_code == 200
    rt1 = login.json()["refresh_token"]

    # Legitimate rotation: rt1 → rt2.
    rot = await client.post(
        "/api/v1/auth/native/refresh",
        json={"refresh_token": rt1, "device_id": _DEVICE_A, "client_kind": "desktop"},
    )
    assert rot.status_code == 200
    assert rot.headers.get("cache-control") == "private, no-store"
    assert "set-cookie" not in {k.lower() for k in rot.headers}
    rt2 = rot.json()["refresh_token"]
    assert rt2 != rt1

    # Attacker replays already-rotated rt1 → 401 + revokes entire token family (incl. rt2!).
    replay = await client.post(
        "/api/v1/auth/native/refresh",
        json={"refresh_token": rt1, "device_id": _DEVICE_A},
    )
    assert replay.status_code == 401

    # Now even the newer rt2 from the compromised family MUST fail with 401!
    after_compromise = await client.post(
        "/api/v1/auth/native/refresh",
        json={"refresh_token": rt2, "device_id": _DEVICE_A},
    )
    assert after_compromise.status_code == 401

    events = await _audit_events(factory)
    actions = [e.action for e in events]
    assert actions[:3] == [
        "auth.native_login",
        "auth.native_refresh",
        "auth.native_refresh_replayed",
    ]
    assert events[2].actor_id == seeded.alice_id
    assert events[2].outcome == "denied"
    assert events[2].event_metadata["device_id"] == _DEVICE_A


async def test_native_logout_revokes_desktop_tokens_only(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
) -> None:
    factory, _ = db_env
    # Also establish a web session to prove native logout doesn't disturb web cookies.
    web_login = await client.post(
        "/api/v1/auth/login", json={"email": _ALICE_EMAIL, "password": _PASSWORD}
    )
    assert web_login.status_code == 200

    native_login = await client.post(
        "/api/v1/auth/native/login",
        json={"email": _ALICE_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_A},
    )
    assert native_login.status_code == 200
    access = native_login.json()["access_token"]
    rt = native_login.json()["refresh_token"]

    logout = await client.post(
        "/api/v1/auth/native/logout",
        headers={"Authorization": f"Bearer {access}"},
        json={"refresh_token": rt, "device_id": _DEVICE_A, "client_kind": "desktop"},
    )
    assert logout.status_code == 204
    assert "set-cookie" not in {k.lower() for k in logout.headers}

    # Desktop refresh now fails.
    refresh_after = await client.post(
        "/api/v1/auth/native/refresh",
        json={"refresh_token": rt, "device_id": _DEVICE_A},
    )
    assert refresh_after.status_code == 401

    # Web cookie session is still intact and refreshes cleanly.
    web_refresh = await client.post("/api/v1/auth/refresh")
    assert web_refresh.status_code == 200

    events = await _audit_events(factory)
    logout_events = [e for e in events if e.action == "auth.logout"]
    assert len(logout_events) == 1
    assert logout_events[0].event_metadata["client_surface"] == "desktop"
    assert logout_events[0].event_metadata["device_id"] == _DEVICE_A


# --- AC-N / N-9: Browser Origin rejection & cross-surface / cross-device ----


@pytest.mark.parametrize(
    "origin",
    [
        "https://app.acme.test",
        "http://localhost:5173",
        "https://evil.example.com",
        "null",
    ],
)
async def test_native_routes_reject_browser_origin_headers(
    client: AsyncClient, origin: str
) -> None:
    """AC-N: browser Origin headers are rejected fail-closed (403) on native routes."""
    headers = {"Origin": origin}

    r_login = await client.post(
        "/api/v1/auth/native/login",
        headers=headers,
        json={"email": _ALICE_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_A},
    )
    assert r_login.status_code == 403
    assert r_login.headers.get("cache-control") == "private, no-store"

    r_token = await client.post(
        "/api/v1/auth/native/token",
        headers=headers,
        json={
            "grant_type": "password",
            "email": _ALICE_EMAIL,
            "password": _PASSWORD,
            "device_id": _DEVICE_A,
        },
    )
    assert r_token.status_code == 403

    r_refresh = await client.post(
        "/api/v1/auth/native/refresh",
        headers=headers,
        json={"refresh_token": "some-token", "device_id": _DEVICE_A},
    )
    assert r_refresh.status_code == 403

    # Even with a valid Bearer token, native logout rejects browser Origin headers.
    ok_login = await client.post(
        "/api/v1/auth/native/login",
        json={"email": _ALICE_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_A},
    )
    bearer = ok_login.json()["access_token"]
    r_logout = await client.post(
        "/api/v1/auth/native/logout",
        headers={**headers, "Authorization": f"Bearer {bearer}"},
        json={"device_id": _DEVICE_A},
    )
    assert r_logout.status_code == 403


async def test_cross_surface_token_misuse_is_rejected_and_audited(
    app: FastAPI,
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
) -> None:
    """N-9: web cookie token rejected on native refresh; desktop token rejected on web refresh."""
    factory, _ = db_env
    web_login = await client.post(
        "/api/v1/auth/login", json={"email": _ALICE_EMAIL, "password": _PASSWORD}
    )
    web_cookie = web_login.cookies.get("lumen_refresh_token")
    assert web_cookie is not None

    native_login = await client.post(
        "/api/v1/auth/native/login",
        json={"email": _ALICE_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_A},
    )
    desktop_rt = native_login.json()["refresh_token"]

    # 1) Web cookie token presented to native body-refresh → 401.
    r1 = await client.post(
        "/api/v1/auth/native/refresh",
        json={"refresh_token": web_cookie, "device_id": _DEVICE_A},
    )
    assert r1.status_code == 401

    # 2) Desktop refresh token presented as web cookie → 401.
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="https://test",
        cookies={"lumen_refresh_token": desktop_rt},
    ) as web_client:
        r2 = await web_client.post("/api/v1/auth/refresh")
    assert r2.status_code == 401

    events = await _audit_events(factory)
    failed = [e for e in events if e.action == "auth.login_failed"]
    assert len(failed) == 2
    assert {e.event_metadata.get("reason") for e in failed} == {"cross_surface_token"}


async def test_cross_device_and_expired_native_refresh_fail_closed_and_audit(
    client: AsyncClient,
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
) -> None:
    """AC-N: cross-device or expired desktop refresh token → 401 + auth.login_failed."""
    factory, _ = db_env
    login = await client.post(
        "/api/v1/auth/native/login",
        json={"email": _ALICE_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_A},
    )
    rt = login.json()["refresh_token"]

    # Presenting device A's refresh token from device B → 401 + audit.
    wrong_device = await client.post(
        "/api/v1/auth/native/refresh",
        json={"refresh_token": rt, "device_id": _DEVICE_B},
    )
    assert wrong_device.status_code == 401

    # Force expiry on the stored row and attempt refresh on device A → 401 + audit.
    async with factory() as session:
        rows = (await session.execute(select(models.RefreshToken))).scalars().all()
        for row in rows:
            row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
        await session.commit()

    expired = await client.post(
        "/api/v1/auth/native/refresh",
        json={"refresh_token": rt, "device_id": _DEVICE_A},
    )
    assert expired.status_code == 401

    events = await _audit_events(factory)
    failed = [e for e in events if e.action == "auth.login_failed"]
    assert [e.event_metadata.get("reason") for e in failed] == ["device_mismatch", "token_expired"]


async def test_native_login_rejects_non_desktop_client_kind(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/v1/auth/native/login",
        json={
            "email": _ALICE_EMAIL,
            "password": _PASSWORD,
            "device_id": _DEVICE_A,
            "client_kind": "web",
        },
    )
    assert resp.status_code == 422


# --- AC-2 & N-10: WebSocket Authorization: Bearer header --------------------


def test_ws_accepts_authorization_bearer_header_without_query_token(
    app: FastAPI,
    backplane: InMemoryBackplane,
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
) -> None:
    """AC-2: native desktop clients authenticate WS via Authorization: Bearer header."""
    _, seeded = db_env
    stream_id = "native-ws-stream-1"
    backplane._owners[stream_id] = StreamOwner(owner_id=seeded.alice_id, tenant_id=seeded.tenant_id)
    start_env = {"type": "start", "streamId": stream_id, "seq": 0}
    done_env = {"type": "done", "streamId": stream_id, "seq": 1}

    with TestClient(app) as tc:
        login = tc.post(
            "/api/v1/auth/native/login",
            json={"email": _ALICE_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_A},
        )
        assert login.status_code == 200
        token = login.json()["access_token"]

        # Pre-seed replay list so envelopes are delivered on subscribe.
        backplane._replay[stream_id] = [start_env, done_env]

        with tc.websocket_connect(
            f"/ws/chat/{stream_id}",
            headers={"Authorization": f"Bearer {token}"},
        ) as ws:
            assert ws.receive_json() == start_env
            assert ws.receive_json() == done_env


def test_ws_rejects_conflicting_dual_credentials_pre_accept(
    app: FastAPI,
    backplane: InMemoryBackplane,
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
) -> None:
    """N-10: mismatched Authorization header and ?access_token= rejected pre-accept."""
    _, seeded = db_env
    stream_id = "native-ws-conflict-1"
    backplane._owners[stream_id] = StreamOwner(owner_id=seeded.alice_id, tenant_id=seeded.tenant_id)
    backplane._replay[stream_id] = [
        {"type": "start", "streamId": stream_id, "seq": 0},
        {"type": "done", "streamId": stream_id, "seq": 1},
    ]

    with TestClient(app) as tc:
        alice_token = tc.post(
            "/api/v1/auth/native/login",
            json={"email": _ALICE_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_A},
        ).json()["access_token"]
        bob_token = tc.post(
            "/api/v1/auth/native/login",
            json={"email": _BOB_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_B},
        ).json()["access_token"]

        with pytest.raises(WebSocketDisconnect) as exc:
            with tc.websocket_connect(
                f"/ws/chat/{stream_id}?access_token={bob_token}",
                headers={"Authorization": f"Bearer {alice_token}"},
            ):
                pytest.fail("conflicting dual credentials were accepted")
        assert exc.value.code == 1008


@pytest.mark.parametrize(
    "bad_header",
    [
        "Basic dXNlcjpwYXNz",
        "Bearer",
        "Bearer   ",
        "Bearer not.a.jwt",
        "Bearer a b",
    ],
)
def test_ws_rejects_malformed_or_invalid_bearer_header_pre_accept(
    app: FastAPI,
    backplane: InMemoryBackplane,
    db_env: tuple[async_sessionmaker[AsyncSession], _Seeded],
    bad_header: str,
) -> None:
    """INV-4: malformed/invalid Authorization header fails closed even if query param is valid."""
    _, seeded = db_env
    stream_id = "native-ws-bad-header"
    backplane._owners[stream_id] = StreamOwner(owner_id=seeded.alice_id, tenant_id=seeded.tenant_id)

    with TestClient(app) as tc:
        alice_token = tc.post(
            "/api/v1/auth/native/login",
            json={"email": _ALICE_EMAIL, "password": _PASSWORD, "device_id": _DEVICE_A},
        ).json()["access_token"]

        with pytest.raises(WebSocketDisconnect) as exc:
            with tc.websocket_connect(
                f"/ws/chat/{stream_id}?access_token={alice_token}",
                headers={"Authorization": bad_header},
            ):
                pytest.fail(f"malformed header {bad_header!r} was accepted")
        assert exc.value.code == 1008

"""The internal runner API authenticates every capability endpoint (#508).

The runner is the single holder of the Docker socket, and socket authority is
host-root-equivalent. Before this, an SSRF in the backend or any compromised
container on the compose network could `PUT /sessions/<uuid>` and have it execute
arbitrary code. These pin the two halves: nothing runs without the shared secret,
and the process refuses to start without one configured.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from lumen_sandbox_runner.auth import (
    TOKEN_ENV,
    TOKEN_HEADER,
    RunnerTokenNotConfigured,
    configured_token,
)
from lumen_sandbox_runner.main import app

_TOKEN = "t" * 48

#: One entry per capability endpoint. Parametrised rather than spot-checked because
#: the failure mode being fixed is "a route that forgot its dependency" — a test that
#: covers only the routes someone remembered proves nothing about the next one.
_ENDPOINTS = [
    ("PUT", "/sessions/00000000-0000-0000-0000-000000000001"),
    ("GET", "/sessions/00000000-0000-0000-0000-000000000001"),
    ("POST", "/sessions/00000000-0000-0000-0000-000000000001/executions"),
    ("DELETE", "/sessions/00000000-0000-0000-0000-000000000001"),
    ("POST", "/sessions/00000000-0000-0000-0000-000000000001/cancel"),
]


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_ENV, _TOKEN)


@pytest.mark.parametrize(("method", "path"), _ENDPOINTS)
async def test_no_token_is_401_and_nothing_runs(method: str, path: str) -> None:
    """Deny by default: an unauthenticated caller never reaches the engine.

    Asserted as 401 specifically, not merely "an error": a 422 would mean the request
    body was parsed and the route was entered, which is the engine's doorstep.
    """
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, path, json={})

    assert response.status_code == 401


@pytest.mark.parametrize(("method", "path"), _ENDPOINTS)
async def test_a_wrong_token_is_401(method: str, path: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, path, json={}, headers={TOKEN_HEADER: "w" * 48})

    assert response.status_code == 401


@pytest.mark.parametrize(("method", "path"), _ENDPOINTS)
async def test_the_right_token_gets_past_auth(method: str, path: str) -> None:
    """The control: these tests must fail for the RIGHT reason.

    A correctly-authenticated call gets past the gate and is then judged on its
    merits — here an empty body, so 422 (or 200 for the no-body DELETE). Without
    this, `require_token` could reject everything and the tests above would still
    pass while the runner was simply broken.
    """
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, path, json={}, headers={TOKEN_HEADER: _TOKEN})

    assert response.status_code != 401


async def test_health_stays_open_so_liveness_does_not_depend_on_auth() -> None:
    """A deliberate exception, pinned so it reads as a decision rather than a gap.

    `/health` returns a constant and grants no capability, and a 401 from any other
    route already reveals that the runner exists. Gating it would only make a
    mistyped token look like "the runner is down" instead of "the runner is
    misconfigured".
    """
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_an_unset_token_refuses_to_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail fast, never fall back to no auth — that is the state being fixed."""
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    with pytest.raises(RunnerTokenNotConfigured):
        configured_token()


@pytest.mark.parametrize("value", ["", "   ", "short"])
def test_a_blank_or_weak_token_refuses_to_serve(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """A blank value must not read as "configured", and a guessable one is worse
    than none: it looks like protection while providing little."""
    monkeypatch.setenv(TOKEN_ENV, value)
    with pytest.raises(RunnerTokenNotConfigured):
        configured_token()


@pytest.mark.parametrize("credential", [None, b"", b"wrong", b"\xc3\xa9", b"\xff"])
async def test_malformed_credentials_are_401_without_disclosing_tokens(
    credential: bytes | None,
) -> None:
    from fastapi import Depends, FastAPI

    from lumen_sandbox_runner.auth import require_token

    protected = FastAPI()
    entered = False

    @protected.get("/protected", dependencies=[Depends(require_token)])
    async def endpoint() -> dict[str, str]:
        nonlocal entered
        entered = True
        return {"status": "authenticated"}

    headers = [] if credential is None else [(TOKEN_HEADER.encode(), credential)]
    async with AsyncClient(
        transport=ASGITransport(app=protected, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.get("/protected", headers=headers)
        assert response.status_code == 401
        assert response.json() == {"detail": "sandbox runner token missing or invalid"}
        assert not entered
        assert _TOKEN not in response.text
        valid = await client.get("/protected", headers={TOKEN_HEADER: _TOKEN})
        assert valid.status_code == 200
        assert valid.json() == {"status": "authenticated"}
        assert entered


@pytest.mark.parametrize("path", ["/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"])
async def test_the_api_schema_is_not_served_to_anyone(path: str) -> None:
    """#561: `/openapi.json` sat on the APP, outside the token-gated router.

    Anything on `sandbox-net` — or a GET-only SSRF in the backend/worker — could read
    the exact request format of the Docker-socket holder's session and execution
    endpoints without the shared secret. Nothing consumes the runner's schema, so it
    is not served at all: 404 unauthenticated AND authenticated, so the answer does not
    depend on the gate and a later route reorder cannot quietly re-expose it.
    """
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        anonymous = await client.get(path)
        authenticated = await client.get(path, headers={TOKEN_HEADER: _TOKEN})

    assert anonymous.status_code == 404
    assert authenticated.status_code == 404
    assert "/sessions" not in anonymous.text
    assert app.openapi_url is None


async def test_a_non_ascii_token_is_401_through_the_constant_time_compare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#561: a non-ASCII header must be a clean 401, and still via `compare_digest`.

    `compare_digest(str, str)` raises `TypeError` on non-ASCII, which surfaced as a 500.
    The fix (#812) compares bytes; this pins that the 401 comes FROM the constant-time
    compare rather than from a shortcut (an ASCII pre-check or `==`) that would
    reintroduce a timing side channel on the shared secret.
    """
    import secrets

    seen: list[tuple[object, object]] = []
    real = secrets.compare_digest

    def recording(a: bytes, b: bytes) -> bool:
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(secrets, "compare_digest", recording)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.request(
            "DELETE", _ENDPOINTS[3][1], headers=[(TOKEN_HEADER.encode(), "jeton-café".encode())]
        )

    assert response.status_code == 401
    # Exactly one compare, on bytes (ASGI header text arrives latin-1 decoded, so
    # the presented side is its re-encoding, not the original octets).
    assert len(seen) == 1
    presented, expected = seen[0]
    assert isinstance(presented, bytes)
    assert expected == _TOKEN.encode()

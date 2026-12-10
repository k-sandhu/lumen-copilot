"""SSRF-guard DNS never runs on the event loop — every async egress path (#548).

#524 moved the web fetcher's resolution (``connectors/web/fetch.py``) onto a
thread, but the same blocking ``socket.getaddrinfo`` — reached through the shared
:func:`app.net.egress.resolve_safe_ip` — was still called inline from five other
coroutines:

* the MCP client's SSRF-guard transport (``app/mcp/egress.py``) — every MCP
  connect **and** every redirect hop, inside a live chat turn;
* the authenticated connector transport (``app/connectors/oauth.py``) — every
  credential-bearing connector request;
* the LLM-provider probe (``app/llm/provider_catalog.py``) — discovery and the
  test-connection call;
* the LLM-provider register/update pre-check (``services/llm_providers_service``);
* the MCP-server register/update pre-check (``services/mcp_servers_service``).

Inline, each one parks the serving loop for the whole lookup: every other
request on the worker stalls behind one slow resolver.

Each test drives the REAL guard on that path and stubs only the last blocking
primitive, ``socket.getaddrinfo``, with a **handshake** (as #524's tests do): the
stub refuses to return until the event loop has run a callback it queued. If the
lookup is on the loop's own thread that callback can never run, so the stub
raises instead of passing — no stopwatch, no flake on a loaded machine. The
timeout only bounds the failure case.

The SSRF semantics are pinned by the existing negative suites
(``test_mcp_egress.py``, ``test_connector_oauth.py``, ``test_provider_catalog.py``,
``test_llm_providers_api.py``, ``test_mcp_servers_api.py``); the last test here
re-asserts the one thing a thread hop could plausibly break — the resolved IP is
still the one the connection is pinned to, and a blocked answer is still refused.
"""

from __future__ import annotations

import asyncio
import inspect
import socket
import threading
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.connectors.oauth import EgressNotAllowedError, OAuthSpec, build_authenticated_client
from app.core.errors import ValidationError
from app.llm.provider_catalog import ProviderProbeError, discover_models
from app.mcp.egress import McpEgressBlockedError, build_guarded_client
from app.net.egress import EgressBlockedError, resolve_safe_ip_async
from app.services.llm_providers_service import LlmProviderService
from app.services.mcp_servers_service import McpServersService

_PUBLIC_IP = "93.184.216.34"
_HOST = "dns-probe.example.com"
_HANDSHAKE_TIMEOUT_SECONDS = 3.0


def _addrinfo(ip: str = _PUBLIC_IP) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]


class _LoopHandshakeResolver:
    """A ``getaddrinfo`` stand-in that will not return until the loop runs."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.threads: set[int] = set()
        self.released_by_loop = False

    def __call__(self, *_args: object, **_kwargs: object) -> list[Any]:
        self.threads.add(threading.get_ident())
        released = threading.Event()

        def _release() -> None:
            self.released_by_loop = True
            released.set()

        # Queued on the loop; it can only run if the loop is not sitting inside
        # this very resolution — exactly the property under test.
        self._loop.call_soon_threadsafe(_release)
        if not released.wait(timeout=_HANDSHAKE_TIMEOUT_SECONDS):
            raise AssertionError(
                "the event loop never ran while the SSRF guard was resolving DNS "
                "— resolution is blocking the loop"
            )
        return _addrinfo()


def _install_probe(monkeypatch: pytest.MonkeyPatch) -> _LoopHandshakeResolver:
    """Replace ``getaddrinfo`` with a handshake bound to the RUNNING loop.

    Called from inside each test (not a sync fixture) so it binds the loop the
    test body actually runs on.
    """
    resolver = _LoopHandshakeResolver(asyncio.get_running_loop())
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    return resolver


def _assert_resolved_off_loop(resolver: _LoopHandshakeResolver) -> None:
    assert resolver.released_by_loop is True, "the loop was parked during the lookup"
    assert resolver.threads, "the guard never resolved the host"
    assert threading.get_ident() not in resolver.threads, "resolved on the loop's thread"


async def _maybe_await(value: object) -> object:
    """Await ``value`` if it is awaitable (a sync validator returns ``None``)."""
    if inspect.isawaitable(value):
        return await value
    return value


class _Capturing(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"data": [{"id": "m1"}]})


# --- the shared helper --------------------------------------------------------


async def test_resolve_safe_ip_async_resolves_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _install_probe(monkeypatch)
    assert await resolve_safe_ip_async(_HOST) == _PUBLIC_IP
    _assert_resolved_off_loop(probe)


async def test_resolve_safe_ip_async_still_rejects_any_blocked_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolve-all / reject-any survives the thread hop (one bad record refuses)."""

    def _mixed(*_a: object, **_k: object) -> list[Any]:
        return _addrinfo(_PUBLIC_IP) + _addrinfo("169.254.169.254")

    monkeypatch.setattr(socket, "getaddrinfo", _mixed)
    with pytest.raises(EgressBlockedError):
        await resolve_safe_ip_async(_HOST)


async def test_resolve_safe_ip_async_keeps_the_gaierror_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callers classify ``dns_failed`` off ``__cause__``; the hop must preserve it."""

    def _nx(*_a: object, **_k: object) -> list[Any]:
        raise socket.gaierror("nodename nor servname provided")

    monkeypatch.setattr(socket, "getaddrinfo", _nx)
    with pytest.raises(EgressBlockedError) as excinfo:
        await resolve_safe_ip_async(_HOST)
    assert isinstance(excinfo.value.__cause__, socket.gaierror)


@pytest.mark.parametrize("literal", ["127.0.0.1", "::1", "169.254.169.254", "10.0.0.1"])
async def test_resolve_safe_ip_async_refuses_blocked_literals_without_dns(
    monkeypatch: pytest.MonkeyPatch, literal: str
) -> None:
    def _boom(*_a: object, **_k: object) -> list[Any]:
        raise AssertionError("an IP literal must not trigger a DNS lookup")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    with pytest.raises(EgressBlockedError):
        await resolve_safe_ip_async(literal)


# --- call site 1: the MCP SSRF-guard transport ---------------------------------


async def test_mcp_guard_transport_resolves_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _install_probe(monkeypatch)
    inner = _Capturing()
    async with build_guarded_client(
        headers=None,
        timeout=None,
        auth=None,
        default_timeout_seconds=5.0,
        user_agent="test",
        inner_transport=inner,
    ) as client:
        resp = await client.get(f"https://{_HOST}/mcp")

    assert resp.status_code == 200
    _assert_resolved_off_loop(probe)
    # Resolve-then-pin still holds: the socket URL is the IP the guard validated.
    assert inner.requests[0].url.host == _PUBLIC_IP
    assert inner.requests[0].headers["Host"] == _HOST


async def test_mcp_guard_transport_still_refuses_a_blocked_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: _addrinfo("127.0.0.1"))
    inner = _Capturing()
    async with build_guarded_client(
        headers=None,
        timeout=None,
        auth=None,
        default_timeout_seconds=5.0,
        user_agent="test",
        inner_transport=inner,
    ) as client:
        with pytest.raises(McpEgressBlockedError):
            await client.get(f"https://{_HOST}/mcp")
    assert inner.requests == []  # never dialled


# --- call site 2: the authenticated connector transport ------------------------


def _oauth_spec() -> OAuthSpec:
    return OAuthSpec(
        authorize_url=f"https://{_HOST}/authorize",
        token_url=f"https://{_HOST}/token",
        scopes=("read",),
        client_id="cid",
        client_secret="csecret",
        allowed_hosts=(_HOST,),
    )


async def test_authenticated_connector_transport_resolves_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _install_probe(monkeypatch)
    inner = _Capturing()
    async with build_authenticated_client(
        _oauth_spec(), access_token="tok", timeout=5.0, inner_transport=inner
    ) as client:
        resp = await client.get(f"https://{_HOST}/about")

    assert resp.status_code == 200
    _assert_resolved_off_loop(probe)
    assert inner.requests[0].url.host == _PUBLIC_IP
    assert inner.requests[0].headers["Authorization"] == "Bearer tok"


async def test_authenticated_connector_transport_still_refuses_a_blocked_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: _addrinfo("10.1.2.3"))
    inner = _Capturing()
    async with build_authenticated_client(
        _oauth_spec(), access_token="tok", timeout=5.0, inner_transport=inner
    ) as client:
        with pytest.raises(EgressNotAllowedError):
            await client.get(f"https://{_HOST}/about")
    assert inner.requests == []  # the bearer never left


# --- call site 3: the LLM-provider probe ---------------------------------------


async def test_provider_probe_resolves_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _install_probe(monkeypatch)
    inner = _Capturing()
    models = await discover_models(
        base_url=f"https://{_HOST}/v1",
        api_key=None,
        timeout_seconds=5.0,
        user_agent="test",
        http_client=httpx.AsyncClient(transport=inner),
    )

    assert models == [{"id": "m1", "label": "m1"}]
    _assert_resolved_off_loop(probe)
    assert inner.requests[0].url.host == _PUBLIC_IP


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (lambda *_a, **_k: _addrinfo("169.254.169.254"), "blocked_address"),
        (lambda *_a, **_k: (_ for _ in ()).throw(socket.gaierror("nx")), "dns_failed"),
    ],
)
async def test_provider_probe_keeps_its_failure_classification(
    monkeypatch: pytest.MonkeyPatch, answer: Any, code: str
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", answer)
    inner = _Capturing()
    with pytest.raises(ProviderProbeError) as excinfo:
        await discover_models(
            base_url=f"https://{_HOST}/v1",
            api_key=None,
            timeout_seconds=5.0,
            user_agent="test",
            http_client=httpx.AsyncClient(transport=inner),
        )
    assert excinfo.value.code == code
    assert inner.requests == []


# --- call site 4: the LLM-provider register/update pre-check -------------------


async def test_llm_provider_base_url_precheck_resolves_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _install_probe(monkeypatch)
    service = SimpleNamespace()
    await _maybe_await(LlmProviderService._validate_base_url(service, f"https://{_HOST}/v1"))  # type: ignore[arg-type]
    _assert_resolved_off_loop(probe)


async def test_llm_provider_base_url_precheck_still_refuses_a_blocked_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: _addrinfo("127.0.0.1"))
    with pytest.raises(ValidationError) as excinfo:
        await _maybe_await(
            LlmProviderService._validate_base_url(SimpleNamespace(), f"https://{_HOST}/v1")  # type: ignore[arg-type]
        )
    assert excinfo.value.code == "base_url_blocked"
    assert "127.0.0.1" not in str(excinfo.value)  # spec 0029: never echo the address


# --- call site 5: the MCP-server register/update pre-check ---------------------


async def test_mcp_endpoint_precheck_resolves_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _install_probe(monkeypatch)
    service = SimpleNamespace(_endpoint_allowlist=None)
    await _maybe_await(McpServersService._validate_endpoint(service, f"https://{_HOST}/mcp"))  # type: ignore[arg-type]
    _assert_resolved_off_loop(probe)


async def test_mcp_endpoint_precheck_still_refuses_a_blocked_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: _addrinfo("100.64.0.9"))
    with pytest.raises(ValidationError) as excinfo:
        await _maybe_await(
            McpServersService._validate_endpoint(
                SimpleNamespace(_endpoint_allowlist=None),  # type: ignore[arg-type]
                f"https://{_HOST}/mcp",
            )
        )
    assert excinfo.value.code == "endpoint_blocked"

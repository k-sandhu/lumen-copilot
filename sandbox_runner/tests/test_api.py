from __future__ import annotations

import asyncio
import hashlib
import io
import json
from contextlib import suppress
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from lumen_sandbox_runner import main
from lumen_sandbox_runner.auth import TOKEN_ENV, TOKEN_HEADER
from lumen_sandbox_runner.binary import MEDIA_TYPE, OutputFile, Transfer
from lumen_sandbox_runner.main import app

#: These exercise request VALIDATION, which now sits behind authentication (#508),
#: so they authenticate. The auth gate itself is pinned in `test_auth.py`.
_TOKEN = "t" * 48
_AUTH = {TOKEN_HEADER: _TOKEN}


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_ENV, _TOKEN)


async def test_health_and_security_validation_are_available_without_docker() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/health")).json() == {"status": "ok"}
        response = await client.put(
            "/sessions/00000000-0000-0000-0000-000000000001",
            headers=_AUTH,
            json={
                "generation": 1,
                "image": "python",
                "env": {},
                "container": {"network_mode": "bridge"},
            },
        )
        assert response.status_code == 422


async def test_package_requirement_length_is_rejected_before_engine_access() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/sessions/00000000-0000-0000-0000-000000000001/executions",
            headers=_AUTH,
            json={
                "generation": 1,
                "execution_id": "00000000-0000-0000-0000-000000000002",
                "code": "print('unreachable')",
                "packages": ["a" * 301],
            },
        )

    assert response.status_code == 422


async def test_readiness_is_authenticated_before_touching_the_daemon() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/ready")).status_code == 401


@pytest.mark.parametrize("corruption", ["overflow", "short", "wrong_hash", "trailer"])
async def test_binary_transfer_refuses_bad_bytes_before_execution(monkeypatch, corruption) -> None:
    monkeypatch.setattr(
        "lumen_sandbox_runner.main.get_engine",
        lambda: pytest.fail("invalid transfer reached Docker"),
    )
    raw = b"fixture"
    size = len(raw)
    checksum = hashlib.sha256(raw).hexdigest()
    if corruption == "overflow":
        size = 32 * 1024 * 1024 + 1
    elif corruption == "short":
        size += 1
    elif corruption == "wrong_hash":
        checksum = "0" * 64
    else:
        raw += b"trailer"
    body = json.dumps(
        {
            "run": {"generation": 1, "execution_id": str(uuid4()), "code": "print(1)"},
            "files": [
                {
                    "ref_id": str(uuid4()),
                    "dest_path": "fixture.csv",
                    "size": size,
                    "sha256": checksum,
                }
            ],
        }
    ).encode()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/sessions/{uuid4()}/binary-executions",
            headers={**_AUTH, "Content-Type": "application/vnd.lumen.sandbox-v1"},
            content=len(body).to_bytes(4, "big") + body + raw,
        )
    assert response.status_code == 422


async def test_binary_response_write_deadline_releases_transfer_permit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    permit = asyncio.BoundedSemaphore(2)
    monkeypatch.setattr(main, "_binary_slots", permit)
    monkeypatch.setattr(main, "_MAX_BINARY_RESPONSE_SECONDS", 0.02, raising=False)
    body = io.BytesIO(b"fixture")

    def execute(_session_id, _run, transfer: Transfer) -> dict[str, str]:
        transfer.outputs.append(
            OutputFile("fixture.txt", "text/plain", 7, hashlib.sha256(b"fixture").hexdigest(), body)
        )
        return {"status": "succeeded"}

    monkeypatch.setattr(main, "get_engine", lambda: SimpleNamespace(execute_existing=execute))
    header = json.dumps(
        {"run": {"generation": 1, "execution_id": str(uuid4()), "code": "print(1)"}, "files": []},
    ).encode()
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.4"},
        "headers": [(b"content-type", MEDIA_TYPE.encode())],
    }
    stall = asyncio.Event()
    received = False

    async def receive():
        nonlocal received
        if received:
            await stall.wait()
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": len(header).to_bytes(4, "big") + header}

    async def send(message):
        if message["type"] == "http.response.body":
            await stall.wait()

    response = await main.execute_binary(uuid4(), Request(scope, receive))
    sending = asyncio.create_task(response(scope, receive, send))
    try:
        done, _ = await asyncio.wait((sending,), timeout=0.3)
        assert sending in done, "a blocked ASGI send retained the transfer permit"
        with pytest.raises(TimeoutError):
            await sending
        await asyncio.wait_for(permit.acquire(), 0.1)
        await asyncio.wait_for(permit.acquire(), 0.1)
        assert body.closed
    finally:
        sending.cancel()
        with suppress(asyncio.CancelledError, TimeoutError):
            await sending

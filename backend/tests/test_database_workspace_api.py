"""Database workspace, access boundaries, evidence and cancellation (spec 0044)."""

import asyncio

import pytest
from sqlalchemy import text

from app.api.deps import get_settings_dep
from app.auth import verify_access_token
from app.connectors.postgres import DirectReadFailure, PostgresConnector, RowPage
from app.core.config import get_settings
from tests import test_saved_searches_api as fixture
from tests.test_direct_postgres_service import VIEWER, target
from tests.test_saved_searches_api import _auth, _login

app = fixture.app
client = fixture.client
sessionmaker = fixture.sessionmaker
BASE = "/api/v1/database/"
SCOPE = {"connection": "warehouse", "view": "sales"}
QUERY = {**SCOPE, "statement": "SELECT label FROM sales", "parameters": {}}


async def configure(app, client):
    settings = get_settings()
    token = await _login(client, "alice@acme.test")
    user = verify_access_token(token, settings)
    source = target()
    view = source.views[0]
    grant = view.grants[1]
    assert VIEWER in grant.users
    permitted = grant.model_copy(update={"users": frozenset({user.user_id})})
    approved = source.model_copy(
        update={
            "tenant_id": user.tenant_id,
            "source_principals": {user.user_id: "source-reader"},
            "views": (view.model_copy(update={"grants": (permitted,)}),),
        }
    )
    app.dependency_overrides[get_settings_dep] = lambda: settings.model_copy(
        update={"direct_postgres_targets": (approved,)}
    )
    return _auth(token)


async def test_database_catalog_and_result_isolation(app, client, sessionmaker, monkeypatch):
    calls = []

    async def read(self, **kwargs):
        calls.append(kwargs)
        return RowPage((("Private cell",), (None,)), has_more=True)

    monkeypatch.setattr(PostgresConnector, "rows", read)
    denied = await client.get(BASE + "catalog")
    assert denied.status_code == 401
    assert denied.headers["cache-control"] == "private, no-store"
    headers = await configure(app, client)
    catalog = await client.get(BASE + "catalog", headers=headers)
    assert catalog.status_code == 200
    assert catalog.headers["cache-control"] == "private, no-store"
    columns = catalog.json()["sources"][0]["views"][0]["columns"]
    assert [c["name"] for c in columns] == ["label"]
    for secret in ("pg.fixture.test", "source-reader", "visible_sales", "amount", "fixture_secret"):
        assert secret not in catalog.text
    for email in ("bob@acme.test", "carol@globex.test"):
        other = _auth(await _login(client, email))
        assert (await client.get(BASE + "catalog", headers=other)).json() == {"sources": []}
        assert (await client.post(BASE + "query", headers=other, json=QUERY)).status_code == 404
    query = BASE + "query"
    for change, status in (
        ({"view": "wrong"}, 404),
        ({"connection": "private"}, 404),
        ({"statement": "SELECT amount FROM sales"}, 422),
        ({"statement": "DELETE FROM sales"}, 422),
        ({"parameters": {"sensitive-key": "secret text"}}, 422),
        ({"cursor": None}, 422),
        ({"limit": True}, 422),
    ):
        res = await client.post(query, json={**QUERY, **change}, headers=headers)
        assert res.status_code == status, res.text
        assert res.headers["cache-control"] == "private, no-store"
        assert "sensitive-key" not in res.text and "secret text" not in res.text
    assert not calls
    response = await client.post(query, headers=headers, json=QUERY)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["rows"] == [["Private cell"], [None]]
    assert data["evidence"]["view"] == "sales" and data["evidence"]["id"]
    assert data["truncated"] and data["next_cursor"] and data["elapsed_ms"] >= 0
    assert response.headers["cache-control"] == "private, no-store"
    app.dependency_overrides.pop(get_settings_dep)
    page = {**QUERY, "cursor": data["next_cursor"]}
    assert (await client.post(query, headers=headers, json=page)).status_code == 404
    assert len(calls) == 1
    async with sessionmaker() as session:
        logs = (await session.execute(text("SELECT * FROM audit_events"))).all()
        assert data["evidence"]["id"] in str(logs)
        assert "Private cell" not in str(logs) and "SELECT label" not in str(logs)
        assert "denied" in str(logs)


async def test_agent_draft_never_reads_data_and_validates_view(app, client, monkeypatch):
    headers = await configure(app, client)
    plans = iter(["SELECT label FROM sales", "SELECT label FROM other", "SELECT amount FROM sales"])

    async def plan(**kwargs):
        assert [x.alias for x in kwargs["columns"]] == ["label"]
        return next(plans), {}

    async def unexpected(*args, **kwargs):
        pytest.fail("Planning must never read external rows")

    monkeypatch.setattr(PostgresConnector, "rows", unexpected)
    monkeypatch.setattr("app.services.database_workspace.plan_database_query", plan)
    for status in (200, 422, 422):
        response = await client.post(
            BASE + "plan", headers=headers, json={**SCOPE, "question": "List the labels"}
        )
        assert response.status_code == status, response.text
        if status == 200:
            assert response.json() == QUERY


async def test_outage_and_cancellation(app, client, monkeypatch):
    headers = await configure(app, client)
    started = asyncio.Event()
    ended = asyncio.Event()

    async def unavailable(self, **kwargs):
        raise DirectReadFailure("direct_query_timeout")

    async def read(self, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    monkeypatch.setattr(PostgresConnector, "rows", unavailable)
    response = await client.post(BASE + "query", headers=headers, json=QUERY)
    assert response.status_code == 503
    assert response.headers["cache-control"] == "private, no-store"
    monkeypatch.setattr(PostgresConnector, "rows", read)
    task = asyncio.create_task(client.post(BASE + "query", headers=headers, json=QUERY))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set()


async def test_transport_disconnect_waits_for_cleanup(app, client, monkeypatch):
    """Exercise an ASGI disconnect while source I/O is pending."""
    import json

    headers = await configure(app, client)
    started = asyncio.Event()
    cleaned = asyncio.Event()
    responses = []

    async def read(self, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    monkeypatch.setattr(PostgresConnector, "rows", read)
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": json.dumps(QUERY).encode()}
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        assert cleaned.is_set()
        responses.append(message)

    path = BASE + "query"
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "scheme": "http",
        "query_string": b"",
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"authorization", headers["Authorization"].encode()),
        ],
    }
    await asyncio.wait_for(app(scope, receive, send), 5)
    assert cleaned.is_set()
    assert responses[0]["status"] == 503
    assert b"database_disconnected" in responses[-1]["body"]

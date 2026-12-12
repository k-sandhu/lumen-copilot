"""Spec 0051 HTTP authorization, wire shape and private error responses."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.errors import DependencyError
from tests import test_admin_api as fixture
from tests.test_admin_api import _auth, _login

app = fixture.app
client = fixture.client
sessionmaker = fixture.sessionmaker
store = fixture.store

BASE = "/api/v1/admin/database-catalog"
SOURCE = uuid4()
REFERENCE = uuid4()
PATH = f"{BASE}/sources/{SOURCE}"
PRIVATE = "private-connection-sentinel"
CONNECTION = {
    "host": f"{PRIVATE}.example",
    "port": 5432,
    "database": "warehouse",
    "tls_mode": "verify-full",
}
CREATE = {
    "name": "Orders",
    "policy_alias": "reporting",
    "connection": CONNECTION,
    "secret_ref": str(REFERENCE),
}
DETAIL = {
    "source": {
        "id": str(SOURCE),
        "name": "Orders",
        "policy_alias": "reporting",
        "state": "ready",
        "revision": 1,
        "validated_at": None,
        "query_available": False,
    },
    "views": [],
}


def assert_private(response, expected):
    assert response.status_code == expected, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert PRIVATE not in response.text
    assert str(REFERENCE) not in response.text
    if expected >= 400:
        assert response.headers["content-type"].startswith("application/problem+json")


async def test_all_catalog_paths_require_current_admin(client):
    headers = _auth(await _login(client, "member@acme.test"))
    routes = (
        ("GET", f"{BASE}/policies"),
        ("GET", f"{BASE}/sources"),
        ("POST", f"{BASE}/sources"),
        ("GET", PATH),
        ("PATCH", PATH),
        ("POST", f"{PATH}/validate"),
        ("POST", f"{PATH}/disable"),
        ("PUT", f"{PATH}/views/orders"),
        ("POST", f"{PATH}/views/orders/examples/verify"),
    )
    for method, path in routes:
        assert_private(await client.request(method, path, json={}), 401)
        assert_private(await client.request(method, path, headers=headers, json={}), 403)


async def test_inaccessible_source_has_opaque_not_found(client):
    headers = _auth(await _login(client, "admin@globex.test"))
    assert_private(await client.get(PATH, headers=headers), 404)
    assert_private(await client.post(f"{PATH}/disable", headers=headers, json={"revision": 1}), 404)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    (
        pytest.param(
            "POST", f"{BASE}/sources", {**CREATE, PRIVATE: "postgresql://masked"}, id="extra-field"
        ),
        pytest.param(
            "POST",
            f"{BASE}/sources",
            {**CREATE, "connection": {**CONNECTION, "tls_mode": "require"}},
            id="unverified-tls",
        ),
        pytest.param(
            "POST",
            f"{BASE}/sources",
            {**CREATE, "connection": {**CONNECTION, "port": "5432"}},
            id="noninteger-port",
        ),
        pytest.param(
            "PATCH",
            PATH,
            {"revision": 1, "secret_ref": str(REFERENCE)},
            id="secret-without-connection",
        ),
        pytest.param("PATCH", PATH, {"revision": 1, "name": None}, id="null-name"),
        pytest.param("PATCH", PATH, {"revision": 1}, id="empty-update"),
        pytest.param("POST", f"{PATH}/validate", {"revision": True}, id="boolean-revision"),
        pytest.param(
            "POST",
            f"{PATH}/views/orders/examples/verify",
            {
                "revision": 1,
                "statement": "SELECT id FROM orders",
                "question": "Order IDs",
                "parameters": {PRIVATE: "invalid key"},
            },
            id="invalid-parameter-name",
        ),
    ),
)
async def test_body_rejects_private_invalid_input_without_echo(client, method, path, body):
    headers = _auth(await _login(client, "admin@acme.test"))
    assert_private(await client.request(method, path, headers=headers, json=body), 422)


async def test_write_only_registration_and_opaque_probe_failure(client, monkeypatch):
    from app.api.v1 import admin_database_catalog

    service = AsyncMock()
    service.create_source.return_value = DETAIL
    service.validate_source.side_effect = DependencyError(
        f"Driver rejected {PRIVATE}", code="database_probe_unavailable"
    )
    monkeypatch.setattr(admin_database_catalog, "build_admin_catalog", lambda **_: service)
    headers = _auth(await _login(client, "admin@acme.test"))
    response = await client.post(f"{BASE}/sources", headers=headers, json=CREATE)
    assert_private(response, 201)
    assert response.json() == DETAIL
    service.create_source.assert_awaited_once_with(
        name="Orders", policy_alias="reporting", connection=CONNECTION, secret_ref=REFERENCE
    )
    unavailable = await client.post(f"{PATH}/validate", headers=headers, json={"revision": 1})
    assert_private(unavailable, 503)
    service.validate_source.assert_awaited_once_with(source_id=SOURCE, revision=1)

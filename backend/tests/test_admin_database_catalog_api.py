"""Spec 0051 HTTP authorization, wire shape and private error responses."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_db_session
from app.auth import hash_password
from app.core.errors import DependencyError
from app.db.audit_transactions import DurableAuditTransactions
from app.db.models import DatabaseCatalogSource
from app.db.repositories import AuditEventRepository, TenantRepository, UserRepository
from app.domain.entities import Role
from tests import test_admin_api as fixture
from tests._db_helpers import copy_sqlite_schema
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


async def test_cross_tenant_catalog_denials_commit_once(app, client, tmp_path, monkeypatch):
    url = f"sqlite+aiosqlite:///{tmp_path / 'catalog-denials.db'}"
    request_engine = create_async_engine(url)
    audit_engine = create_async_engine(url)
    request_sessions = async_sessionmaker(request_engine, expire_on_commit=False)

    async def request_session():
        async with request_sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db_session, request_session)
    durable = DurableAuditTransactions(audit_engine, operation_timeout_seconds=5)
    monkeypatch.setattr("app.api.deps.get_durable_audit_transactions", lambda *_: durable)
    try:
        async with request_engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        async with request_sessions.begin() as db:
            tenants = TenantRepository(db)
            owner = await tenants.create(name="Catalog owner")
            caller = await tenants.create(name="Other tenant")
            email = "admin@catalog-denial.test"
            admin = await UserRepository(db, caller.id).create(
                email=email, password_hash=hash_password(fixture._PASSWORD), roles=[Role.ADMIN]
            )
            source = DatabaseCatalogSource(
                tenant_id=owner.id,
                name=PRIVATE,
                policy_alias="reporting",
                policy_generation=1,
                revision=1,
                state="ready",
                catalog={},
            )
            db.add(source)

        headers = _auth(await _login(client, email))
        path = f"{BASE}/sources/{source.id}"
        revision = {"revision": 1}
        field = {
            "alias": "id",
            "description": PRIVATE,
            "unit": None,
            "currency": None,
            "policy": {
                "discoverable": False,
                "selectable": False,
                "filterable": False,
                "groupable": False,
                "sortable": False,
                "model_visible": False,
                "export_policy": "deny",
            },
        }
        routes = (
            ("GET", path, None, "read"),
            ("PATCH", path, {**revision, "name": PRIVATE}, "update"),
            ("POST", f"{path}/validate", revision, "validate"),
            ("POST", f"{path}/disable", revision, "disable"),
            (
                "PUT",
                f"{path}/views/orders",
                {**revision, "description": PRIVATE, "grants": [], "columns": [field]},
                "curate",
            ),
            (
                "POST",
                f"{path}/views/orders/examples/verify",
                {
                    **revision,
                    "question": PRIVATE,
                    "statement": "SELECT id FROM orders",
                    "parameters": {},
                },
                "verify_example",
            ),
        )
        expected = {}
        for method, target, payload, action in routes:
            request_id = f"catalog-denial-{action}"
            response = await client.request(
                method, target, headers={**headers, "x-request-id": request_id}, json=payload
            )
            assert_private(response, 404)
            expected[request_id] = {
                "attempted_action": f"database_catalog.{action}",
                "reason": "not_visible",
            }

        async with request_sessions() as db:
            events = await AuditEventRepository(db, caller.id).list_recent()
            foreign = await AuditEventRepository(db, owner.id).list_recent()
        denials = [event for event in events if event.request_id in expected]
        assert len(denials) == len(routes) and not foreign
        assert {event.request_id: event.metadata for event in denials} == expected
        for event in denials:
            assert event.action == "permission.denied" and event.outcome.value == "denied"
            assert event.actor_id == admin.id and event.tenant_id == caller.id
            assert event.resource_type == "database_catalog" and event.resource_id == str(source.id)
    finally:
        await audit_engine.dispose()
        await request_engine.dispose()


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

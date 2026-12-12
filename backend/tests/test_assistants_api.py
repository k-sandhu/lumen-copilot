"""Assistants API tests — the frozen /assistants contract, end-to-end (issue #211).

End-to-end against the real FastAPI app over an offline in-memory SQLite DB (no
Postgres / Redis / model), mirroring the chat/sources API tests. Covers the frozen
``contracts/openapi.yaml`` ``/assistants*`` surface + the additive ``assistant_id``
on ``POST /chat/sessions``:

* CRUD happy paths + the contract response shapes (camelCase assistant fields);
* publish → 201 + immutable version; versions list; rollback;
* start a chat from an assistant (``POST /chat/sessions`` with ``assistant_id``);
* negatives: unknown tool in the allow-list → 422 (AC-4); publish without a backup
  owner → 422 (AC-1); cross-tenant / other-owner id → 404 (AC-5, INV-1/INV-2);
  no token → 401 (INV-4); a non-published assistant on session create → 422.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from pathlib import Path

import jsonschema
import pytest
import pytest_asyncio
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_backplane_dep, get_db_session
from app.auth import hash_password
from app.db.models import AuditEvent
from app.db.repositories import (
    AssistantRepository,
    CollectionRepository,
    SourceRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import Role
from app.main import create_app
from app.realtime.backplane import InMemoryBackplane
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema
from tests._retrieval_helpers import UUIDDocumentResolver

import app.db.models  # noqa: F401  isort: skip

_PASSWORD = "devpassword"


class _Seeded:
    def __init__(
        self,
        *,
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        alice: uuid.UUID,
        bob: uuid.UUID,
        carol: uuid.UUID,
    ) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice = alice
        self.bob = bob
        self.carol = carol
        self.alice_email = "alice@acme.test"
        self.bob_email = "bob@acme.test"
        self.carol_email = "carol@globex.test"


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
            ta = await TenantRepository(seed).create(name="Acme")
            tb = await TenantRepository(seed).create(name="Globex")
            alice = await UserRepository(seed, ta.id).create(
                email="alice@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            bob = await UserRepository(seed, ta.id).create(
                email="bob@acme.test", password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
            )
            carol = await UserRepository(seed, tb.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            await seed.commit()
            factory.lumen_seeded = _Seeded(  # type: ignore[attr-defined]
                tenant_a=ta.id, tenant_b=tb.id, alice=alice.id, bob=bob.id, carol=carol.id
            )
            yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.lumen_seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture
def app(
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[FastAPI]:
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session
    application.dependency_overrides[get_backplane_dep] = lambda: InMemoryBackplane()

    import app.main as main_module

    class _NoopStore:
        async def ensure_bucket(self) -> None:
            return None

    monkeypatch.setattr(main_module, "get_object_store", lambda: _NoopStore())
    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _login(client: AsyncClient, email: str) -> str:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _assert_session_contract(payload: dict[str, object]) -> None:
    path = Path(__file__).resolve().parents[2] / "contracts" / "openapi.yaml"
    schemas = yaml.safe_load(path.read_text(encoding="utf-8"))["components"]["schemas"]
    jsonschema.validate(payload, {**schemas["ChatSession"], "components": {"schemas": schemas}})


# --- CRUD happy path + contract shape --------------------------------------


async def test_create_get_list_update_delete(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)

    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(token),
        json={"name": "Renewals", "instructions": "Be terse."},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    # Contract shape: camelCase assistant fields + snake_case common fields.
    assert body["name"] == "Renewals"
    assert body["owner"] == str(seeded.alice)
    assert body["status"] == "draft"
    assert body["autonomyLevel"] == "suggest"
    assert body["knowledgeScope"] == {"collectionIds": [], "sourceIds": [], "modes": []}
    assert body["toolAllowlist"] == []
    assert "created_at" in body and "updated_at" in body
    assistant_id = body["id"]

    got = await client.get(f"/api/v1/assistants/{assistant_id}", headers=_auth(token))
    assert got.status_code == 200
    assert got.json()["id"] == assistant_id

    listed = await client.get("/api/v1/assistants", headers=_auth(token))
    assert listed.status_code == 200
    assert [a["id"] for a in listed.json()["items"]] == [assistant_id]

    patched = await client.patch(
        f"/api/v1/assistants/{assistant_id}",
        headers=_auth(token),
        json={"name": "Renewals v2", "autonomyLevel": "draft"},
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "Renewals v2"
    assert patched.json()["autonomyLevel"] == "draft"

    deleted = await client.delete(f"/api/v1/assistants/{assistant_id}", headers=_auth(token))
    assert deleted.status_code == 204
    gone = await client.get(f"/api/v1/assistants/{assistant_id}", headers=_auth(token))
    assert gone.status_code == 404


async def test_stale_patch_keeps_winning_draft_and_audit(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    auth = _auth(await _login(client, seeded.alice_email))
    created = await client.post("/api/v1/assistants", headers=auth, json={"name": "Draft"})
    path = f"/api/v1/assistants/{created.json()['id']}"
    first_tab = await client.get(path, headers=auth)
    second_tab = await client.get(path, headers=auth)

    # Send the loaded revision in both tabs. The fallback makes a missing ETag
    # fail at the stale-write assertion on the original implementation.
    initial_tag = second_tab.headers.get("ETag", '"missing"')
    initial_timestamp = second_tab.json()["updated_at"]
    winner = await client.patch(
        path,
        headers={**auth, "If-Match": first_tab.headers.get("ETag", '"missing"')},
        json={"name": "Winning edit"},
    )
    assert winner.status_code == 200, winner.text
    loser = await client.patch(
        path, headers={**auth, "If-Match": initial_tag}, json={"name": "Stale edit"}
    )
    assert loser.status_code == 409, loser.text
    assert loser.headers["content-type"].startswith("application/problem+json")
    problem = loser.json()
    assert problem["status"] == 409 and problem["code"] == "assistant_head_conflict"
    stale_revision = await client.patch(
        path,
        headers={**auth, "If-Match": winner.headers["ETag"]},
        json={"name": "Stale edit", "expectedUpdatedAt": initial_timestamp},
    )
    assert stale_revision.status_code == 409, stale_revision.text
    schemas = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "contracts" / "openapi.yaml").read_text(
            encoding="utf-8"
        )
    )["components"]["schemas"]
    jsonschema.validate(problem, {**schemas["Problem"], "components": {"schemas": schemas}})
    readback = await client.get(path, headers=auth)
    assert initial_tag == first_tab.headers["ETag"]
    assert initial_tag.startswith('"') and initial_tag.endswith('"')
    assert readback.headers["ETag"] == winner.headers["ETag"] != initial_tag
    assert readback.json()["name"] == "Winning edit"
    assert readback.json().get("version") is None
    async with sessionmaker() as session:
        updates = await session.scalars(
            select(AuditEvent).where(
                AuditEvent.resource_id == created.json()["id"],
                AuditEvent.action == "assistant.updated",
            )
        )
        assert len(updates.all()) == 1


@pytest.mark.parametrize("validator", ["*", 'W/"head"', "", '"one", "two"'])
async def test_nonmatching_if_match_fails_closed(
    client: AsyncClient, seeded: _Seeded, validator: str
) -> None:
    auth = _auth(await _login(client, seeded.alice_email))
    created = await client.post("/api/v1/assistants", headers=auth, json={"name": "Draft"})
    response = await client.patch(
        f"/api/v1/assistants/{created.json()['id']}",
        headers={**auth, "If-Match": validator},
        json={"name": "Should not save"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "assistant_head_conflict"


async def test_publish_republish_and_rollback_advance_head_etag(
    client: AsyncClient, seeded: _Seeded
) -> None:
    auth = _auth(await _login(client, seeded.alice_email))
    created = await client.post(
        "/api/v1/assistants",
        headers=auth,
        json={"name": "Draft", "backupOwner": str(seeded.bob)},
    )
    path = f"/api/v1/assistants/{created.json()['id']}"
    head = await client.get(path, headers=auth)
    for action, body, version in (
        ("publish", {}, 1),
        ("publish", {}, 2),
        ("rollback", {"version": 1}, 3),
    ):
        old_tag = head.headers["ETag"]
        changed = await client.post(f"{path}/{action}", headers=auth, json=body)
        assert changed.status_code == 200, changed.text
        stale = await client.patch(
            path, headers={**auth, "If-Match": old_tag}, json={"name": "Stale edit"}
        )
        assert stale.status_code == 409, stale.text
        latest = await client.get(path, headers=auth)
        assert latest.headers["ETag"] != old_tag
        assert datetime.fromisoformat(latest.json()["updated_at"]) > datetime.fromisoformat(
            head.json()["updated_at"]
        )
        assert latest.json()["version"] == version
        assert latest.json()["name"] == "Draft"
        head = latest


async def test_repository_checks_revision_at_write(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: _Seeded, client: AsyncClient
) -> None:
    auth = _auth(await _login(client, seeded.alice_email))
    created = await client.post("/api/v1/assistants", headers=auth, json={"name": "Draft"})
    assistant_id = uuid.UUID(created.json()["id"])
    path = f"/api/v1/assistants/{assistant_id}"
    async with sessionmaker() as session:
        stale_snapshot = await AssistantRepository(session, seeded.tenant_a).get(assistant_id)
    assert stale_snapshot is not None

    # A writer commits after the snapshot read but before the competing UPDATE.
    winner = await client.patch(path, headers=auth, json={"name": "Winning edit"})
    assert winner.status_code == 200, winner.text
    async with sessionmaker() as session:
        updated = await AssistantRepository(session, seeded.tenant_a).update(
            assistant_id,
            fields={"name": "Stale edit"},
            expected_updated_at=stale_snapshot.updated_at,
        )
        assert updated is None
        await session.commit()
    readback = await client.get(path, headers=auth)
    assert readback.json()["name"] == "Winning edit"
    fresh = await client.patch(
        path,
        headers=auth,
        json={"name": "Fresh edit", "expectedUpdatedAt": readback.json()["updated_at"]},
    )
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["name"] == "Fresh edit"


@pytest.mark.parametrize("revision", [None, "invalid"])
async def test_malformed_expected_revision_is_422(
    client: AsyncClient, seeded: _Seeded, revision: str | None
) -> None:
    auth = _auth(await _login(client, seeded.alice_email))
    created = await client.post("/api/v1/assistants", headers=auth, json={"name": "Draft"})
    response = await client.patch(
        f"/api/v1/assistants/{created.json()['id']}",
        headers=auth,
        json={"name": "Should not save", "expectedUpdatedAt": revision},
    )
    assert response.status_code == 422, response.text


# --- #505: run_python is grantable through the ordinary allow-list ----------


async def test_run_python_is_grantable_in_the_tool_allowlist(
    client: AsyncClient, seeded: _Seeded
) -> None:
    """The T2 code-execution tool round-trips through create AND update (#505).

    Before #505 the only assistant carrying ``run_python`` had been seeded directly
    into the database, which left it ambiguous whether the API would even accept the
    name. It does: ``run_python`` is a real registry entry, so no server-side filter
    drops it — the gap was purely that the builder UI never offered it. This pins
    that, so a later "harden the allow-list" change cannot silently make the tool
    ungrantable again. Governance is unaffected: the tenant tool policy and the
    approval gate still decide whether an allowed tool may actually run.
    """
    token = await _login(client, seeded.alice_email)

    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(token),
        json={"name": "Analyst", "toolAllowlist": ["run_python"]},
    )
    assert created.status_code == 201, created.text
    assert created.json()["toolAllowlist"] == ["run_python"]
    assistant_id = created.json()["id"]

    patched = await client.patch(
        f"/api/v1/assistants/{assistant_id}",
        headers=_auth(token),
        json={"toolAllowlist": ["search_text", "run_python"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["toolAllowlist"] == ["search_text", "run_python"]

    got = await client.get(f"/api/v1/assistants/{assistant_id}", headers=_auth(token))
    assert got.json()["toolAllowlist"] == ["search_text", "run_python"]


# --- AC-4: unknown tool → 422 ----------------------------------------------


async def test_unknown_tool_in_allowlist_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/assistants",
        headers=_auth(token),
        json={"name": "Bad", "toolAllowlist": ["not_a_real_tool"]},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "unknown_tool"


# --- AC-1: publish requires a distinct backup owner → 422 -------------------


async def test_publish_without_backup_owner_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants", headers=_auth(token), json={"name": "No backup"}
    )
    aid = created.json()["id"]
    resp = await client.post(f"/api/v1/assistants/{aid}/publish", headers=_auth(token), json={})
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "backup_owner_required"


async def test_publish_then_versions_then_rollback(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(token),
        json={
            "name": "Pub",
            "instructions": "v1",
            "backupOwner": str(seeded.bob),
        },
    )
    aid = created.json()["id"]

    published = await client.post(
        f"/api/v1/assistants/{aid}/publish", headers=_auth(token), json={"notes": "first"}
    )
    assert published.status_code == 200, published.text
    v1 = published.json()
    assert v1["version"] == 1
    assert v1["assistant_id"] == aid
    assert v1["config"]["instructions"] == "v1"

    # The head now shows status=published + version=1.
    head = await client.get(f"/api/v1/assistants/{aid}", headers=_auth(token))
    assert head.json()["status"] == "published"
    assert head.json()["version"] == 1

    # Edit + publish a second version, then roll back to v1.
    await client.patch(
        f"/api/v1/assistants/{aid}", headers=_auth(token), json={"instructions": "v2"}
    )
    await client.post(f"/api/v1/assistants/{aid}/publish", headers=_auth(token), json={})

    versions = await client.get(f"/api/v1/assistants/{aid}/versions", headers=_auth(token))
    assert versions.status_code == 200
    assert [v["version"] for v in versions.json()["items"]] == [2, 1]

    rolled = await client.post(
        f"/api/v1/assistants/{aid}/rollback", headers=_auth(token), json={"version": 1}
    )
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["version"] == 3
    assert rolled.json()["config"]["instructions"] == "v1"


async def test_rollback_unknown_version_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(token),
        json={"name": "R", "backupOwner": str(seeded.bob)},
    )
    aid = created.json()["id"]
    await client.post(f"/api/v1/assistants/{aid}/publish", headers=_auth(token), json={})
    resp = await client.post(
        f"/api/v1/assistants/{aid}/rollback", headers=_auth(token), json={"version": 99}
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "unknown_version"


# --- AC-5 / INV-1 / INV-2: cross-tenant & non-owner → 404 ------------------


async def test_cross_tenant_get_is_404(client: AsyncClient, seeded: _Seeded) -> None:
    alice_token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants", headers=_auth(alice_token), json={"name": "A-only"}
    )
    aid = created.json()["id"]

    carol_token = await _login(client, seeded.carol_email)
    resp = await client.get(f"/api/v1/assistants/{aid}", headers=_auth(carol_token))
    assert resp.status_code == 404
    patch = await client.patch(
        f"/api/v1/assistants/{aid}",
        headers={**_auth(carol_token), "If-Match": '"stale"'},
        json={"name": "Cross-tenant write"},
    )
    assert patch.status_code == 404, patch.text
    assert "etag" not in patch.headers


async def test_non_owner_same_tenant_is_404(
    client: AsyncClient,
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    alice_token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants", headers=_auth(alice_token), json={"name": "Alice's"}
    )
    aid = created.json()["id"]

    bob_token = await _login(client, seeded.bob_email)
    resp = await client.get(
        f"/api/v1/assistants/{aid}",
        headers={**_auth(bob_token), "x-request-id": "req-assistant-private-get"},
    )
    assert resp.status_code == 404
    patch = await client.patch(
        f"/api/v1/assistants/{aid}",
        headers={
            **_auth(bob_token),
            "If-Match": '"stale"',
            "x-request-id": "req-assistant-private-patch",
        },
        json={"name": "x"},
    )
    assert patch.status_code == 404
    denials = [
        event
        for event in durable_audit_ledger.events
        if event.resource_id == aid and event.action == "permission.denied"
    ]
    assert len(denials) == 2  # service owns the event; the router never duplicates it
    assert {event.request_id for event in denials} == {
        "req-assistant-private-get",
        "req-assistant-private-patch",
    }
    assert all(event.actor_id == seeded.bob for event in denials)
    assert all(event.outcome.value == "denied" for event in denials)


async def test_list_without_token_is_401(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/assistants")
    assert resp.status_code == 401


# --- Start a chat from an assistant (additive ChatSessionCreate) ------------


async def test_start_chat_from_published_assistant(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(token),
        json={
            "name": "Chatty",
            # A valid, non-default registry id so a match proves the assistant's
            # frozen model default seeded the session (not the server default).
            "model": "openrouter/openai/gpt-5.5",
            "backupOwner": str(seeded.bob),
        },
    )
    aid = created.json()["id"]
    await client.post(f"/api/v1/assistants/{aid}/publish", headers=_auth(token), json={})

    resp = await client.post(
        "/api/v1/chat/sessions", headers=_auth(token), json={"assistant_id": aid}
    )
    assert resp.status_code == 201, resp.text
    # The session inherits the assistant's frozen model default.
    assert resp.json()["model"] == "openrouter/openai/gpt-5.5"


async def test_session_carries_pinned_effective_scope(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    """#581: create/read/list show the PINNED version's scope, not the head."""
    token = await _login(client, seeded.alice_email)
    async with sessionmaker() as db:
        collection = await CollectionRepository(db, seeded.tenant_a).create(
            owner_id=seeded.alice, name="Scoped collection"
        )
        source = await SourceRepository(db, seeded.tenant_a).create(
            owner_id=seeded.alice, type="web", config={"url": "https://example.test"}
        )
        await db.commit()
    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(token),
        json={
            "name": "Scoped",
            "backupOwner": str(seeded.bob),
            "knowledgeScope": {
                "modes": ["company", "web", "model"],
                "collectionIds": [str(collection.id)],
                "sourceIds": [str(source.id)],
            },
            "toolAllowlist": ["web_search"],
        },
    )
    assert created.status_code == 201, created.text
    aid = created.json()["id"]
    published = await client.post(
        f"/api/v1/assistants/{aid}/publish", headers=_auth(token), json={}
    )
    assert published.status_code == 200, published.text
    v1_id = published.json()["id"]

    resp = await client.post(
        "/api/v1/chat/sessions", headers=_auth(token), json={"assistant_id": aid}
    )
    assert resp.status_code == 201, resp.text
    session = resp.json()
    _assert_session_contract(session)
    scope = session["effective_scope"]
    assert scope["assistant_id"] == aid
    assert scope["assistant_version_id"] == v1_id
    # Non-empty modes are authoritative; model is never honoured.
    assert scope["modes"] == ["company", "web"]
    assert scope["collection_ids"] == [str(collection.id)]
    assert scope["source_ids"] == [str(source.id)]
    assert scope["adjustable"] == {
        "modes": False,
        "collection_ids": False,
        "source_ids": False,
    }

    # Mutating the head and publishing v2 must not change the pinned scope.
    # Keep v2 valid under server scope enforcement: removing Web also removes its tool.
    head_update = await client.patch(
        f"/api/v1/assistants/{aid}",
        headers=_auth(token),
        json={"knowledgeScope": {"modes": ["uploaded"]}, "toolAllowlist": []},
    )
    assert head_update.status_code == 200, head_update.text
    republished = await client.post(
        f"/api/v1/assistants/{aid}/publish", headers=_auth(token), json={}
    )
    assert republished.status_code == 200, republished.text
    assert republished.json()["id"] != v1_id

    got = await client.get(f"/api/v1/chat/sessions/{session['id']}", headers=_auth(token))
    assert got.status_code == 200, got.text
    assert got.json()["effective_scope"] == scope

    listed = await client.get("/api/v1/chat/sessions", headers=_auth(token))
    items = [i for i in listed.json()["items"] if i["id"] == session["id"]]
    assert items[0]["effective_scope"] == scope

    patched = await client.patch(
        f"/api/v1/chat/sessions/{session['id']}",
        headers=_auth(token),
        json={"title": "Renamed"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["effective_scope"] == scope

    # Both a different owner and a foreign tenant see the same missing-resource
    # response, no scope in the list, and one durable denial per direct read.
    for email, actor in [(seeded.bob_email, seeded.bob), (seeded.carol_email, seeded.carol)]:
        other_token = await _login(client, email)
        headers = {**_auth(other_token), "x-request-id": f"scope-denied-{actor}"}
        denied = await client.get(f"/api/v1/chat/sessions/{session['id']}", headers=headers)
        missing = await client.get(f"/api/v1/chat/sessions/{uuid.uuid4()}", headers=headers)
        assert denied.status_code == missing.status_code == 404
        assert denied.json()["detail"] == missing.json()["detail"]
        assert "effective_scope" not in denied.text
        other_list = await client.get("/api/v1/chat/sessions", headers=_auth(other_token))
        assert other_list.status_code == 200
        assert other_list.json()["items"] == []
        denials = [
            e
            for e in durable_audit_ledger.events
            if e.resource_id == session["id"] and e.action == "permission.denied"
        ]
        assert len([e for e in denials if e.actor_id == actor]) == 1


async def test_adhoc_session_has_null_scope_and_foreign_session_is_404(
    client: AsyncClient, seeded: _Seeded
) -> None:
    """#581: ad-hoc chat carries no scope; a foreign session leaks nothing."""
    token = await _login(client, seeded.alice_email)
    resp = await client.post("/api/v1/chat/sessions", headers=_auth(token), json={})
    assert resp.status_code == 201, resp.text
    _assert_session_contract(resp.json())
    assert resp.json()["effective_scope"] is None
    sid = resp.json()["id"]
    got = await client.get(f"/api/v1/chat/sessions/{sid}", headers=_auth(token))
    assert got.status_code == 200, got.text
    assert got.json()["effective_scope"] is None
    listed = await client.get("/api/v1/chat/sessions", headers=_auth(token))
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["effective_scope"] is None

    carol_token = await _login(client, seeded.carol_email)
    foreign = await client.get(f"/api/v1/chat/sessions/{sid}", headers=_auth(carol_token))
    assert foreign.status_code == 404
    assert "effective_scope" not in foreign.text


async def test_legacy_empty_modes_scope_fallback_includes_web_from_allowlist(
    client: AsyncClient, seeded: _Seeded
) -> None:
    """#581: empty modes (legacy) => company+uploaded, +web via allowlist."""
    token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(token),
        json={
            "name": "Legacy",
            "backupOwner": str(seeded.bob),
            "knowledgeScope": {"modes": []},
            "toolAllowlist": ["web_search"],
        },
    )
    aid = created.json()["id"]
    await client.post(f"/api/v1/assistants/{aid}/publish", headers=_auth(token), json={})
    resp = await client.post(
        "/api/v1/chat/sessions", headers=_auth(token), json={"assistant_id": aid}
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["effective_scope"]["modes"] == ["company", "uploaded", "web"]


async def test_start_chat_from_draft_assistant_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await client.post("/api/v1/assistants", headers=_auth(token), json={"name": "Draft"})
    aid = created.json()["id"]
    resp = await client.post(
        "/api/v1/chat/sessions", headers=_auth(token), json={"assistant_id": aid}
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "assistant_not_published"


async def test_start_chat_from_cross_tenant_assistant_is_404(
    client: AsyncClient,
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    alice_token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(alice_token),
        json={"name": "A", "backupOwner": str(seeded.bob)},
    )
    aid = created.json()["id"]
    await client.post(f"/api/v1/assistants/{aid}/publish", headers=_auth(alice_token), json={})

    carol_token = await _login(client, seeded.carol_email)
    resp = await client.post(
        "/api/v1/chat/sessions",
        headers={**_auth(carol_token), "x-request-id": "req-chat-assistant-denied"},
        json={"assistant_id": aid},
    )
    assert resp.status_code == 404
    denied = [event for event in durable_audit_ledger.events if event.resource_id == aid]
    assert len(denied) == 1
    assert denied[0].tenant_id == seeded.tenant_b
    assert denied[0].actor_id == seeded.carol
    assert denied[0].request_id == "req-chat-assistant-denied"
    assert denied[0].metadata == {
        "attempted_action": "chat.session.create",
        "reason": "not_visible",
    }


# --- Read-only test/preview/debug harness (E6-5, issue #215) ----------------


class _TestHarnessGateway:
    """A scripted gateway that answers directly (no tools) — the preview happy path."""

    async def stream_tools(
        self,
        messages: object,
        *,
        tools: object,
        model: object = None,
        tool_choice: object = None,
        api_key: object = None,
        api_base: object = None,
        tenant_id: object = None,
        user_id: object = None,
        session_id: object = None,
        max_tokens: object = None,
    ):  # noqa: ANN201 — async generator
        from app.domain.llm import StreamEvent

        yield StreamEvent(text="This is a preview answer.")
        yield StreamEvent(finish_reason="stop")


def _wire_test_harness(monkeypatch: pytest.MonkeyPatch, factory: object) -> None:
    """Point the test service's runtime at the offline engine + a scripted gateway.

    The ``/assistants/{id}/test`` endpoint builds a real ``ChatRuntime`` inside the
    service using ``get_sessionmaker()`` and ``get_llm_gateway()``. Offline, we patch
    the sessionmaker to the SQLite factory and swap the runtime's gateway + retrieval
    for fakes (no live model, no pgvector) — the same shape the runs/chat API tests use.
    """
    import app.services.assistant_test_service as svc

    monkeypatch.setattr("app.db.session.get_sessionmaker", lambda settings=None: factory)
    real_cls = svc.ChatRuntime

    class _Retrieval(UUIDDocumentResolver):
        async def search_text(
            self,
            *,
            principal,
            query,
            k,
            collection_ids=None,
            document_ids=None,  # noqa: ANN001
        ):
            return []

        async def search_documents(self, *, principal, name_or_query, k=10):  # noqa: ANN001
            return []

        async def get_document(self, *, principal, document_id):  # noqa: ANN001
            return None

    def _runtime_factory(**kwargs: object) -> object:
        kwargs["gateway"] = _TestHarnessGateway()
        kwargs["retrieval_factory"] = lambda _session: _Retrieval()
        return real_cls(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(svc, "ChatRuntime", _runtime_factory)


async def test_test_draft_assistant_returns_trace(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-1/AC-3: POST /assistants/{id}/test returns a debug trace for a DRAFT (no publish)."""
    _wire_test_harness(monkeypatch, sessionmaker)
    token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(token),
        json={"name": "Preview me", "instructions": "Be helpful."},
    )
    aid = created.json()["id"]

    resp = await client.post(
        f"/api/v1/assistants/{aid}/test", headers=_auth(token), json={"input": "hello?"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # The contract trace shape (camelCase toolCalls/durationMs).
    assert "Be helpful." in body["prompt"]
    assert body["input"] == "hello?"
    assert body["model"]
    assert body["outputs"] == "This is a preview answer."
    assert body["succeeded"] is True
    assert body["toolCalls"] == []
    assert body["durationMs"] >= 0


async def test_test_assistant_no_body_uses_default_input(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test run with no body runs against a stable default input (optional request body)."""
    _wire_test_harness(monkeypatch, sessionmaker)
    token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants", headers=_auth(token), json={"name": "Defaults"}
    )
    aid = created.json()["id"]
    resp = await client.post(f"/api/v1/assistants/{aid}/test", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["input"]  # a non-empty default directive


async def test_test_cross_tenant_assistant_is_404(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    """INV-1/INV-2 (negative): testing a foreign tenant's assistant → 404 (non-disclosure)."""
    _wire_test_harness(monkeypatch, sessionmaker)
    alice_token = await _login(client, seeded.alice_email)
    created = await client.post(
        "/api/v1/assistants", headers=_auth(alice_token), json={"name": "A-only"}
    )
    aid = created.json()["id"]

    carol_token = await _login(client, seeded.carol_email)
    resp = await client.post(
        f"/api/v1/assistants/{aid}/test",
        headers={**_auth(carol_token), "x-request-id": "req-assistant-test-denied"},
        json={"input": "x"},
    )
    assert resp.status_code == 404
    denied = [event for event in durable_audit_ledger.events if event.resource_id == aid]
    assert len(denied) == 1
    assert denied[0].actor_id == seeded.carol
    assert denied[0].tenant_id == seeded.tenant_b
    assert denied[0].metadata == {
        "attempted_action": "assistant.test",
        "reason": "not_visible",
    }


async def test_test_without_token_is_401(client: AsyncClient, seeded: _Seeded) -> None:
    """INV-4: an unauthenticated test request is 401."""
    resp = await client.post(f"/api/v1/assistants/{uuid.uuid4()}/test", json={"input": "x"})
    assert resp.status_code == 401

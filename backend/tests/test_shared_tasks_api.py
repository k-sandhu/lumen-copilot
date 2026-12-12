"""Task assignment, isolation, conflict and audit verification (spec 0042)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.services.audit import AuditSink
from tests import test_saved_searches_api as fixture
from tests.test_saved_searches_api import _auth, _login

app = fixture.app
client = fixture.client
sessionmaker = fixture.sessionmaker

BASE = "/api/v1/task-lists"


async def _setup(client: AsyncClient):
    owner = _auth(await _login(client, "alice@acme.test"))
    peer = _auth(await _login(client, "bob@acme.test"))
    other = _auth(await _login(client, "carol@globex.test"))
    result = await client.post(
        BASE, headers=owner, json={"name": "  Private brief  ", "kind": "team"}
    )
    assert result.status_code == 201, result.text
    assert result.headers["cache-control"] == "private, no-store"
    assert result.json()["name"] == "Private brief"
    return owner, peer, other, BASE + "/" + result.json()["id"]


async def test_team_assignment_revoke_and_audit(client, sessionmaker, durable_audit_ledger):
    owner, peer, other, path = await _setup(client)
    assert (await client.get(BASE)).status_code == 401
    for denied in (peer, other):
        assert (await client.get(path, headers=denied)).status_code == 404
        assert (await client.get(BASE, headers=denied)).json()["items"] == []
        assert (await client.get(path + "/tasks", headers=denied)).status_code == 404
    members = path + "/members"
    invite = {"version": 1, "email": "bob@acme.test"}
    assert (
        await client.post(members, headers=owner, json={**invite, "email": "carol@globex.test"})
    ).status_code == 404
    result = await client.post(members, headers=owner, json=invite)
    assert result.status_code == 200, result.text
    assert result.json()["version"] == 2
    ids = {m["email"]: m["id"] for m in result.json()["members"]}
    bob = ids["bob@acme.test"]
    alice = ids["alice@acme.test"]
    assert (await client.post(members, headers=owner, json=invite)).status_code == 409
    assert (await client.post(members, headers=peer, json=invite)).status_code == 403
    assert (
        await client.delete(members + "/" + alice + "?version=2", headers=owner)
    ).status_code == 409
    assert (await client.get(path, headers=peer)).json() == result.json()
    tasks = path + "/tasks"
    data = {"title": "Payroll forecast", "notes": "Sensitive figures", "due_date": "2026-12-23"}
    assert (
        await client.post(tasks, headers=peer, json={**data, "assignee_id": alice})
    ).status_code == 403
    assert (
        await client.post(tasks, headers=owner, json={**data, "assignee_id": str(uuid4())})
    ).status_code == 404
    t = await client.post(tasks, headers=owner, json={**data, "assignee_id": bob})
    assert t.status_code == 201, t.text
    detail = tasks + "/" + t.json()["id"]
    assert (await client.get(detail, headers=other)).status_code == 404
    assert (await client.get(detail, headers=peer)).json() == t.json()
    assert (await client.get(tasks + "?mine=true", headers=owner)).json()["items"] == []
    assert (
        await client.patch(detail, headers=peer, json={"version": 1, "assignee_id": alice})
    ).status_code == 403
    edit = {"version": 1, "done": True, "due_date": None, "notes": ""}
    updated = await client.patch(detail, headers=peer, json=edit)
    assert updated.status_code == 200, updated.text
    assert updated.json()["completed_at"] and updated.json()["due_date"] is None
    assert updated.json()["notes"] == ""
    assert (await client.patch(detail, headers=owner, json=edit)).status_code == 409
    assert (await client.get(tasks + "?status=open", headers=peer)).json()["items"] == []
    assert (await client.get(tasks + "?status=done&mine=true", headers=peer)).json()["items"] == [
        updated.json()
    ]
    assert (
        await client.delete(members + "/" + bob + "?version=1", headers=owner)
    ).status_code == 409
    revoked = await client.delete(members + "/" + bob + "?version=2", headers=owner)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["members"] == [{"id": alice, "email": "alice@acme.test"}]
    assert (await client.get(path, headers=peer)).status_code == 404
    assert (await client.patch(detail, headers=peer, json=edit)).status_code == 404
    assert (await client.get(detail, headers=peer)).status_code == 404
    current = (await client.get(detail, headers=owner)).json()
    assert current["assignee_id"] == alice and current["version"] == 3
    reopened = await client.patch(detail, headers=owner, json={"version": 3, "done": False})
    assert reopened.json()["completed_at"] is None
    async with sessionmaker() as session:
        rows = (
            (await session.execute(text("SELECT * FROM audit_events WHERE action LIKE 'task%'")))
            .mappings()
            .all()
        )
        assert {
            "task_list.create",
            "task_list.invite",
            "task_list.revoke",
            "task.create",
            "task.update",
        } <= {r["action"] for r in rows}
        for value in ("Payroll forecast", "Sensitive figures", "Private brief", "bob@acme.test"):
            assert value not in str(rows)
    assert durable_audit_ledger.events


async def test_personal_boundaries_paging_and_validation(client):
    owner, peer, _, team = await _setup(client)
    post = {"name": "My work", "kind": "personal"}
    personal = await client.post(BASE, headers=owner, json=post)
    path = BASE + "/" + personal.json()["id"]
    tasks = path + "/tasks"
    assert (
        await client.post(
            path + "/members", headers=owner, json={"version": 1, "email": "bob@acme.test"}
        )
    ).status_code == 409
    assert (await client.get(path, headers=peer)).status_code == 404
    for bad in (
        {"title": " "},
        {"title": "Plan", "source_id": str(uuid4())},
        {"title": "Plan", "due_date": "not-a-date"},
        {"title": "Plan", "due_date": "0000086400"},
        {"title": "Plan", "due_date": "1704067200"},
    ):
        assert (await client.post(tasks, headers=owner, json=bad)).status_code == 422
    ids = set()
    for index in range(4):
        created = await client.post(tasks, headers=owner, json={"title": f"Check {index}"})
        assert created.status_code == 201
        ids.add(created.json()["id"])
    first = (await client.get(tasks + "?limit=2", headers=owner)).json()
    cursor = first["next_cursor"]
    second = (await client.get(tasks, headers=owner, params={"limit": 2, "cursor": cursor})).json()
    assert not second["next_cursor"]
    assert {i["id"] for i in first["items"] + second["items"]} == ids
    for endpoint in (team + "/tasks", tasks + "?mine=true", BASE):
        sep = "&" if "?" in endpoint else "?"
        assert (
            await client.get(endpoint + sep + "cursor=" + cursor, headers=owner)
        ).status_code == 422
    for query in ("?limit=101", "?limit=0", "?cursor=broken"):
        assert (await client.get(tasks + query, headers=owner)).status_code == 422
    task = first["items"][0]["id"]
    assert (await client.get(team + "/tasks/" + task, headers=owner)).status_code == 404
    for edit in (
        {"version": 1},
        {"version": 1, "title": None},
        {"version": 1, "done": "yes"},
        {"done": True},
    ):
        assert (await client.patch(tasks + "/" + task, headers=owner, json=edit)).status_code == 422


async def test_reject_nul_at_the_wire_boundary(client):
    owner, _, _, path = await _setup(client)
    for endpoint, body in (
        (BASE, {"name": "private\x00name", "kind": "personal"}),
        (path + "/members", {"email": "private\x00email@example.test", "version": 1}),
        (path + "/tasks", {"title": "private\x00title"}),
        (path + "/tasks", {"title": "Check", "notes": "private\x00notes"}),
    ):
        response = await client.post(endpoint, headers=owner, json=body)
        assert response.status_code == 422
        assert "private" not in response.text


async def test_failed_audit_rolls_back_mutation(client, monkeypatch):
    owner, _, _, path = await _setup(client)

    async def fail(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(AuditSink, "emit", fail)
        with pytest.raises(RuntimeError, match="audit unavailable"):
            await client.post(path + "/tasks", headers=owner, json={"title": "Must roll back"})
    assert (await client.get(path + "/tasks", headers=owner)).json()["items"] == []

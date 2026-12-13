"""HTTP and policy regressions for the private chat database turn (#1086)."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.api.deps import get_settings_dep
from app.auth import verify_access_token
from app.connectors.postgres import PostgresConnector, RowPage
from app.core.config import get_settings
from app.db.repositories import TenantToolPolicyRepository
from app.domain.tools import RiskTier
from app.domain.ui_blocks import UiBlockCitationRef
from app.services.tools.registry import default_allowlist, get_tool
from tests import test_database_workspace_api as fixture
from tests.test_database_workspace_api import QUERY, SCOPE, configure
from tests.test_saved_searches_api import _auth, _login

app = fixture.app
client = fixture.client
sessionmaker = fixture.sessionmaker
BASE = "/api/v1/database/chat/"
PLAN = {**SCOPE, "question": "show label"}


def run(**changes):
    return {**QUERY, "operation_id": str(uuid4()), **changes}


@pytest.mark.parametrize("name", ["plan_governed_sql", "execute_governed_sql"])
def test_private_tool_posture(name):
    definition = get_tool(name)
    assert definition.risk_tier is RiskTier.T0 and definition.read_only
    assert not definition.requires_approval and name not in default_allowlist()
    assert definition.json_schema["additionalProperties"] is False
    assert not definition.json_schema["properties"]  # scope and reviewed inputs are server-bound


@pytest.fixture
def reads(monkeypatch):
    calls = []

    async def read(self, **kwargs):
        calls.append(kwargs)
        return RowPage((("private-1086",), (None,)), has_more=True)

    monkeypatch.setattr(PostgresConnector, "rows", read)
    return calls


async def test_review_run_reopen_and_durable_audit(app, client, sessionmaker, reads):
    headers = await configure(app, client)
    plan = await client.post(BASE + "plan", json=PLAN, headers=headers)
    assert plan.status_code == 200, plan.text
    assert plan.json() == QUERY and not reads
    response = await client.post(BASE + "run", json=run(), headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    result = response.json()
    page = result["page"]
    assert page["rows"] == [["private-1086"], [None]]
    assert page["next_cursor"] is None and page["truncated"]
    assert "private-1086" not in result["snapshot"]
    assert len(result["citations"]) == 2
    for index, raw in enumerate(result["citations"]):
        ref = UiBlockCitationRef.model_validate(raw)
        assert ref.kind == "dataset_cell" and ref.dataset_ref and ref.field_id
        assert ref.row_index == index and str(ref.ref_id) == page["evidence"]["id"]
        assert ref.handle == f"Q{index + 1}"
        opened = await client.post(
            BASE + "cell", headers=headers, json={"snapshot": result["snapshot"], "citation": raw}
        )
        assert opened.status_code == 200, opened.text
        assert opened.json() == {
            "value": page["rows"][index][0],
            "column": "label",
            "citation": raw,
        }
    assert len(reads) == 1
    async with sessionmaker() as db:
        logs = str((await db.execute(text("SELECT * FROM audit_events"))).all())
        traces = str((await db.execute(text("SELECT * FROM tool_invocations"))).all())
    for expected in (
        "tool.invoked",
        "tool.result",
        "retrieval.query",
        page["evidence"]["id"],
        "dataset_cell",
    ):
        assert expected in logs
    assert "plan_governed_sql" in traces and "execute_governed_sql" in traces
    for secret in (
        "private-1086",
        "show label",
        "SELECT label",
        "source-reader",
        result["snapshot"],
    ):
        assert secret not in logs + traces


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE sales SET label = :v",
        "DROP TABLE sales",
        "DELETE FROM sales",
        "SELECT label FROM sales; SELECT amount FROM sales",
        "SELECT amount FROM sales",
    ],
)
async def test_unsafe_query_rejected(app, client, reads, statement):
    headers = await configure(app, client)
    res = await client.post(BASE + "run", json=run(statement=statement), headers=headers)
    assert res.status_code == 422, res.text
    assert statement not in res.text and not reads


async def test_foreign_owner_revocation_and_forgery(app, client, durable_audit_ledger, reads):
    headers = await configure(app, client)
    res = await client.post(BASE + "run", json=run(), headers=headers)
    assert res.status_code == 200, res.text
    result = res.json()
    ref = result["citations"][0]
    body = {"snapshot": result["snapshot"], "citation": ref}
    for email in ("bob@acme.test", "carol@globex.test"):
        other = _auth(await _login(client, email))
        for path, data in (("plan", PLAN), ("run", run()), ("cell", body)):
            denied = await client.post(BASE + path, json=data, headers=other)
            assert denied.status_code == 404, denied.text
            assert "private-1086" not in denied.text
    for invalid in (
        {"refId": ref["ref_id"]},
        {"document_id": str(uuid4())},
        {"row_index": False},
        {"row_index": "0"},
        {"dataset_ref": {**ref["dataset_ref"], "datasetId": str(uuid4())}},
    ):
        denied = await client.post(
            BASE + "cell", json={**body, "citation": {**ref, **invalid}}, headers=headers
        )
        assert denied.status_code == 422, denied.text
    for change in (
        {"field_id": str(uuid4())},
        {"ref_id": str(uuid4())},
        {"row_index": 1},
        {"handle": "Q8"},
        {"dataset_ref": {**ref["dataset_ref"], "revision_id": str(uuid4())}},
    ):
        denied = await client.post(
            BASE + "cell", json={**body, "citation": {**ref, **change}}, headers=headers
        )
        assert denied.status_code == 404, denied.text
    assert (
        await client.post(
            BASE + "cell", json={**body, "snapshot": body["snapshot"][:-5]}, headers=headers
        )
    ).status_code == 404
    settings = app.dependency_overrides[get_settings_dep]()
    target = settings.direct_postgres_targets[0]
    for change in (
        {"generation": target.generation + 1},
        {"enabled": False},
        {"source_principals": dict.fromkeys(target.source_principals, "new-partition")},
        {"views": ()},
    ):
        app.dependency_overrides[get_settings_dep] = lambda change=change: settings.model_copy(
            update={"direct_postgres_targets": (target.model_copy(update=change),)}
        )
        denied = await client.post(BASE + "cell", json=body, headers=headers)
        assert denied.status_code == 404 and "private-1086" not in denied.text
    assert len(reads) == 1
    actions = [event.metadata["attempted_action"] for event in durable_audit_ledger.events]
    assert actions.count("database.chat.plan") == 2
    assert actions.count("database.chat.run") == 2
    assert actions.count("database.chat.cell") == 12
    assert "private-1086" not in str(durable_audit_ledger.events)


async def test_disabled_and_cancelled(app, client, sessionmaker, monkeypatch):
    headers = await configure(app, client)
    actor = verify_access_token(headers["Authorization"].split()[1], get_settings())
    async with sessionmaker.begin() as db:
        await TenantToolPolicyRepository(db, actor.tenant_id).upsert(
            tool_name="plan_governed_sql",
            enabled=False,
            requires_approval=False,
            updated_by=actor.user_id,
        )
    assert (await client.post(BASE + "plan", headers=headers, json=PLAN)).status_code == 403
    started, ended = asyncio.Event(), asyncio.Event()

    async def read(self, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    monkeypatch.setattr(PostgresConnector, "rows", read)
    task = asyncio.create_task(client.post(BASE + "run", json=run(), headers=headers))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set()


async def test_replay_without_live_authority_withholds_entire_ui_block():
    from app.realtime import envelopes
    from app.realtime.backplane import InMemoryBackplane
    from tests.test_ui_block_contracts import _sample_table_block

    block = _sample_table_block()
    plane = InMemoryBackplane()
    await plane.publish("private", envelopes.ui_block("private", 1, uuid4(), block))
    await plane.publish("private", envelopes.done("private", 2))
    first, terminal = [event async for event in plane.subscribe("private")]
    assert first["data"]["status"] == "redacted"
    assert "rows" not in first["data"] and "citationRefs" not in first["data"]
    assert block.title not in str(first)
    assert terminal["type"] == "done"


async def test_expiry_and_source_loss_at_release(app, client, monkeypatch, reads):
    from app.services import agent_governed_sql
    from app.services.database_workspace import DatabaseWorkspace

    headers = await configure(app, client)
    original = DatabaseWorkspace.evidence_scope
    now = agent_governed_sql.time()
    monkeypatch.setattr(agent_governed_sql, "time", lambda: now)
    res = await client.post(BASE + "run", json=run(), headers=headers)
    data = res.json()
    now += 301
    body = {"snapshot": data["snapshot"], "citation": data["citations"][0]}
    assert (await client.post(BASE + "cell", headers=headers, json=body)).status_code == 404

    async def changed(self, connection, view):
        binding, limit = await original(self, connection, view)
        return ("new-policy" if len(reads) > 1 else binding), limit

    monkeypatch.setattr(DatabaseWorkspace, "evidence_scope", changed)
    withheld = await client.post(BASE + "run", json=run(), headers=headers)
    assert withheld.status_code == 404 and "private-1086" not in withheld.text

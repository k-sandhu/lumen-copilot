"""Opt-in HTTP to source round trip with isolated synthetic rows (spec 0044)."""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.api.deps import get_settings_dep
from app.auth import verify_access_token
from app.core.config import get_settings
from tests import test_direct_postgres_live as pg
from tests import test_saved_searches_api as fixture
from tests.test_saved_searches_api import _auth, _login

app = fixture.app
client = fixture.client
sessionmaker = fixture.sessionmaker
direct_fixture = pg.direct_fixture
pytestmark = pytest.mark.live


async def test_database_api_against_disposable_governed_view(
    app, client, direct_fixture, monkeypatch
):
    settings = get_settings()
    token = await _login(client, "alice@acme.test")
    actor = verify_access_token(token, settings)
    await direct_fixture.execute(
        "UPDATE reporting.raw_sales SET tenant_key=$1 WHERE tenant_key=$2",
        str(actor.tenant_id),
        str(pg.TENANT),
    )
    source = pg._live_target()
    view = source.views[0]
    grant = view.grants[0].model_copy(update={"users": frozenset({actor.user_id})})
    selected = source.model_copy(
        update={
            "tenant_id": actor.tenant_id,
            "source_principals": {actor.user_id: "source-reader"},
            "views": (view.model_copy(update={"grants": (grant,)}),),
        }
    )
    app.dependency_overrides[get_settings_dep] = lambda: settings.model_copy(
        update={"direct_postgres_targets": (selected,)}
    )
    connector = pg.LocalFixtureConnector(settings.database_url)
    monkeypatch.setattr("app.services.database_workspace._connector", lambda _: connector)
    headers = _auth(token)
    root = "/api/v1/database/"
    catalog = await client.get(root + "catalog", headers=headers)
    assert catalog.json()["sources"][0]["views"][0]["view"] == "sales"
    query = {
        "connection": "warehouse",
        "view": "sales",
        "statement": "SELECT amount, label FROM sales",
        "parameters": {},
        "limit": 1,
    }
    first = await client.post(root + "query", headers=headers, json=query)
    assert first.status_code == 200, first.text
    page = first.json()
    assert page["rows"] == [["12.3400", "first"]]
    assert page["truncated"] and page["next_cursor"]
    query["cursor"] = page["next_cursor"]
    second = await client.post(root + "query", headers=headers, json=query)
    assert second.json()["rows"] == [[None, None]]
    assert second.json()["evidence"] == page["evidence"]
    count = {**query, "statement": "SELECT COUNT(*) FROM sales"}
    del count["cursor"]
    result = await client.post(root + "query", headers=headers, json=count)
    assert result.json()["rows"] == [["3"]]
    # A private turn pins one source read. Editing the source cannot rewrite a citation.
    scope = {"connection": "warehouse", "view": "sales"}
    draft = await client.post(
        root + "chat/plan", headers=headers, json={**scope, "question": "show amount"}
    )
    assert draft.status_code == 200, draft.text
    chat = await client.post(
        root + "chat/run", headers=headers, json={**draft.json(), "operation_id": str(uuid4())}
    )
    assert chat.status_code == 200, chat.text
    data = chat.json()
    assert data["page"]["rows"][0] == ["12.3400"]
    locator = {"citation": data["citations"][0], "snapshot": data["snapshot"]}
    await direct_fixture.execute("UPDATE reporting.raw_sales SET amount=21 WHERE row_id=1")
    opened = await client.post(root + "chat/cell", headers=headers, json=locator)
    assert opened.status_code == 200 and opened.json()["value"] == "12.3400"
    app.dependency_overrides.pop(get_settings_dep)
    denied = await client.post(root + "chat/cell", headers=headers, json=locator)
    assert denied.status_code == 404 and "12.3400" not in denied.text
    revoked = await client.post(root + "query", headers=headers, json=query)
    assert revoked.status_code == 404
    assert "first" not in revoked.text
    assert revoked.headers["cache-control"] == "private, no-store"

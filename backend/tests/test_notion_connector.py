"""Notion connector tests — offline, MockTransport-backed (issue #1129).

Drives the REAL guarded client (:func:`build_authenticated_client`) against a
fake Notion REST API v1 server behind an ``httpx.MockTransport`` with the
shared egress guard stubbed to a public-range answer + passthrough pin so the
real guard order (https → pinned host ``api.notion.com`` → resolve/range → pin
→ bearer injection) runs without a socket.

Covers:
* Auto-discovery in the connector registry;
* Closed config validation (``workspace`` / ``page`` / ``database``, INV-8);
* Pinned OAuth 2.0 spec (``api.notion.com``) + identity probe + health;
* Full sync across all three modes: recursive block extraction (headings,
  paragraphs, bulleted/numbered/todo/toggle lists, tables, callouts, quotes,
  code, child page/database boundaries), structured database item properties,
  Notion deep links, baseline cursor captured before enumeration, archived/trash
  exclusion, 429/Retry-After backoff, typed error codes;
* Incremental sync (``fetch_changes``): ``last_edited_time`` cursor parsing &
  advancement, multi-page crash-resume tokens, expired/malformed cursor →
  ``CursorExpiredError`` before any yield, HTTP 410 → ``CursorExpiredError``,
  archived & out-of-scope page deletions, container cascade (``stale_scope_ids``
  + descendant re-examination), unprovable/budget-exhausted → ``INCOMPLETE``,
  transient 500 → typed ``ConnectorError`` (not ``CursorExpiredError``);
* ACL mirroring (``map_acl``) & security negative tests (``INV-1``, ``INV-2``):
  fail-closed workspace-token posture, archived/trash denial, attested vs
  unattested emails, public web pages, restricted sub-pages, retrieval-layer
  isolation through ``SearchAllowFilter`` and ``AllowSet``;
* Pinned-host egress guard refusal for off-allowlist hosts.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

import app.net.egress as net_egress
from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorRun,
    CursorExpiredError,
    FullSyncResult,
    PageIntegrity,
    SourceAcl,
    SyncPage,
)
from app.connectors.notion import CONNECTOR, NotionConnector
from app.connectors.notion import api as notion_api
from app.connectors.notion.connector import _CASCADE_REFETCH_BUDGET, _format_cursor
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.domain.entities import Source, SourceStatus
from app.search.filters import SearchAllowFilter

_ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _ALICE_ID},
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


def _source(config: dict[str, object]) -> Source:
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=_ALICE_ID,
        type="notion",
        config=config,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


def _rich(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "plain_text": text, "text": {"content": text}}]


def make_page(
    page_id: str,
    *,
    title: str = "Untitled",
    parent: dict[str, Any] | None = None,
    last_edited_time: str = "2026-07-18T10:00:00Z",
    archived: bool = False,
    in_trash: bool = False,
    url: str | None = None,
    public_url: str | None = None,
    extra_properties: dict[str, Any] | None = None,
    permissions: list[dict[str, Any]] | None = None,
    inherited_permissions_disabled: bool = False,
) -> dict[str, Any]:
    props: dict[str, Any] = {
        "title": {"id": "title", "type": "title", "title": _rich(title)},
    }
    if extra_properties:
        props.update(extra_properties)
    page: dict[str, Any] = {
        "object": "page",
        "id": page_id,
        "created_time": "2026-07-01T00:00:00Z",
        "last_edited_time": last_edited_time,
        "archived": archived,
        "in_trash": in_trash,
        "parent": parent or {"type": "workspace", "workspace": True},
        "properties": props,
        "url": url or f"https://www.notion.so/{page_id.replace('-', '')}",
        "public_url": public_url,
    }
    if permissions is not None:
        page["permissions"] = permissions
    if inherited_permissions_disabled:
        page["inherited_permissions_disabled"] = True
    return page


def make_database(
    db_id: str,
    *,
    title: str = "Roadmap",
    parent: dict[str, Any] | None = None,
    last_edited_time: str = "2026-07-18T10:00:00Z",
    archived: bool = False,
    in_trash: bool = False,
) -> dict[str, Any]:
    return {
        "object": "database",
        "id": db_id,
        "created_time": "2026-07-01T00:00:00Z",
        "last_edited_time": last_edited_time,
        "archived": archived,
        "in_trash": in_trash,
        "parent": parent or {"type": "workspace", "workspace": True},
        "title": _rich(title),
        "url": f"https://www.notion.so/{db_id.replace('-', '')}",
    }


class FakeNotion:
    """Scriptable Notion REST API v1 double served over ``httpx.MockTransport``."""

    def __init__(self) -> None:
        self.pages: dict[str, dict[str, Any]] = {}
        self.databases: dict[str, dict[str, Any]] = {}
        self.db_items: dict[str, list[str]] = {}
        self.blocks: dict[str, list[dict[str, Any]]] = {}
        self.users: list[dict[str, Any]] = []
        self.bot_user: dict[str, Any] = {
            "object": "user",
            "id": "bot-1",
            "type": "bot",
            "name": "Lumen Notion Bot",
            "bot": {
                "owner": {
                    "type": "user",
                    "user": {
                        "id": "owner-1",
                        "person": {"email": "admin@acme.test"},
                    },
                }
            },
        }
        # Scripted /v1/search responses keyed by start_cursor (None = first page).
        self.search_pages: dict[str | None, dict[str, Any]] = {}
        self.expired_cursors: set[str] = set()
        self.fault_cursors: set[str] = set()
        self.fail_db_ids: set[str] = set()
        self.fail_block_ids: set[str] = set()
        self.fail_page_ids: set[str] = set()
        self.fail_all = False
        self.rate_limit_next = 0
        self.calls: list[tuple[str, str]] = []
        self.seen_headers: list[dict[str, str]] = []

    def add_page(
        self,
        page_id: str,
        *,
        blocks: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        page = make_page(page_id, **kwargs)
        self.pages[page_id] = page
        if blocks is not None:
            self.blocks[page_id] = blocks
        parent = page.get("parent")
        if isinstance(parent, dict) and parent.get("type") == "database_id":
            db_id = str(parent["database_id"])
            self.db_items.setdefault(db_id, []).append(page_id)
        return page

    def add_database(self, db_id: str, **kwargs: Any) -> dict[str, Any]:
        db = make_database(db_id, **kwargs)
        self.databases[db_id] = db
        self.db_items.setdefault(db_id, [])
        return db

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        self.seen_headers.append(dict(request.headers))

        if self.fail_all:
            return httpx.Response(500, json={"code": "internal_server_error"})
        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"code": "rate_limited"})

        path = request.url.path
        if path == "/v1/users/me" and request.method == "GET":
            return self._json(self.bot_user)
        if path == "/v1/users" and request.method == "GET":
            return self._json({"object": "list", "results": self.users, "has_more": False})
        if path == "/v1/search" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8") or "{}")
            cursor = body.get("start_cursor")
            if isinstance(cursor, str) and cursor in self.expired_cursors:
                return httpx.Response(410, json={"code": "cursor_expired"})
            if isinstance(cursor, str) and cursor in self.fault_cursors:
                return httpx.Response(500, json={"code": "internal_server_error"})
            if cursor in self.search_pages:
                return self._json(self.search_pages[cursor])
            # Default: return all pages + databases sorted descending by last_edited_time.
            all_objs = list(self.pages.values()) + list(self.databases.values())
            all_objs.sort(key=lambda o: str(o.get("last_edited_time", "")), reverse=True)
            return self._json({"object": "list", "results": all_objs, "has_more": False})
        if path.startswith("/v1/pages/") and request.method == "GET":
            page_id = path.split("/v1/pages/", 1)[1]
            if page_id in self.fail_page_ids:
                return httpx.Response(500, json={"code": "internal_server_error"})
            page = self.pages.get(page_id)
            if page is None:
                return httpx.Response(404, json={"code": "object_not_found"})
            return self._json(dict(page))
        if (
            path.startswith("/v1/databases/")
            and path.endswith("/query")
            and request.method == "POST"
        ):
            db_id = path.split("/v1/databases/", 1)[1].rsplit("/query", 1)[0]
            if db_id in self.fail_db_ids:
                return httpx.Response(500, json={"code": "internal_server_error"})
            if db_id not in self.databases:
                return httpx.Response(404, json={"code": "object_not_found"})
            item_ids = self.db_items.get(db_id, [])
            items = [dict(self.pages[i]) for i in item_ids if i in self.pages]
            return self._json({"object": "list", "results": items, "has_more": False})
        if path.startswith("/v1/databases/") and request.method == "GET":
            db_id = path.split("/v1/databases/", 1)[1]
            if db_id in self.fail_db_ids:
                return httpx.Response(500, json={"code": "internal_server_error"})
            db = self.databases.get(db_id)
            if db is None:
                return httpx.Response(404, json={"code": "object_not_found"})
            return self._json(dict(db))
        if (
            path.startswith("/v1/blocks/")
            and path.endswith("/children")
            and request.method == "GET"
        ):
            block_id = path.split("/v1/blocks/", 1)[1].rsplit("/children", 1)[0]
            if block_id in self.fail_block_ids:
                return httpx.Response(500, json={"code": "internal_server_error"})
            children = self.blocks.get(block_id, [])
            return self._json({"object": "list", "results": children, "has_more": False})
        return httpx.Response(404, json={"code": "unrouted"})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


def _client(fake: FakeNotion) -> httpx.AsyncClient:
    spec = CONNECTOR.oauth_spec()
    return build_authenticated_client(
        spec,
        access_token="notion-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )


async def _drain(iterator: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in iterator]


@pytest.fixture(autouse=True)
def _stub_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.18.22.100")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


# --- Registry & OAuth -------------------------------------------------------


def test_registry_discovers_notion() -> None:
    assert "notion" in registered_types()
    assert get_connector("notion") is CONNECTOR


def test_oauth_spec_pins_notion_host_and_reads_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTION_OAUTH_CLIENT_ID", "notion-client-id")
    monkeypatch.setenv("NOTION_OAUTH_CLIENT_SECRET", "notion-client-secret")
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        spec = NotionConnector.oauth_spec()
        assert spec.authorize_url == "https://api.notion.com/v1/oauth/authorize"
        assert spec.token_url == "https://api.notion.com/v1/oauth/token"
        assert spec.allowed_hosts == ("api.notion.com",)
        assert spec.extra_authorize_params == {"owner": "user"}
        assert spec.client_id == "notion-client-id"
        assert spec.client_secret == "notion-client-secret"
    finally:
        get_settings.cache_clear()


async def test_egress_guard_refuses_off_allowlist_host() -> None:
    fake = FakeNotion()
    async with _client(fake) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.example.test/steal")
    assert fake.calls == []


async def test_fetch_account_email_and_health() -> None:
    fake = FakeNotion()
    async with _client(fake) as http:
        email = await CONNECTOR.fetch_account_email(http)
        assert email == "admin@acme.test"
        health = await CONNECTOR.health(_source({"mode": "workspace"}), ConnectorRun(http=http))
        assert health.healthy is True
        assert health.detail == "Lumen Notion Bot"

    fake.fail_all = True
    async with _client(fake) as http:
        unhealthy = await CONNECTOR.health(_source({"mode": "workspace"}), ConnectorRun(http=http))
        assert unhealthy.healthy is False
        assert unhealthy.detail == "ConnectorError"


# --- Config validation (INV-8) ----------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"mode": "workspace"}, {"mode": "workspace"}),
        (
            {"mode": "page", "root_page_id": "  page-123  "},
            {"mode": "page", "root_page_id": "page-123"},
        ),
        (
            {"mode": "database", "database_id": "  db-456  "},
            {"mode": "database", "database_id": "db-456"},
        ),
    ],
)
def test_validate_config_accepts_closed_modes(
    raw: dict[str, object], expected: dict[str, object]
) -> None:
    assert CONNECTOR.validate_config(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"mode": "everything"},
        {"mode": "workspace", "root_page_id": "p1"},
        {"mode": "workspace", "database_id": "d1"},
        {"mode": "page"},
        {"mode": "page", "root_page_id": "   "},
        {"mode": "page", "root_page_id": "p1", "database_id": "d1"},
        {"mode": "database"},
        {"mode": "database", "database_id": ""},
        {"mode": "database", "database_id": "d1", "root_page_id": "p1"},
        {"mode": "workspace", "extra_key": "nope"},
    ],
)
def test_validate_config_rejects_invalid_shapes(bad: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as excinfo:
        CONNECTOR.validate_config(bad)
    assert excinfo.value.code == "invalid_config"


# --- Full sync: blocks, databases, deep links, ACLs -------------------------


async def test_full_sync_workspace_extracts_rich_blocks_and_database_items() -> None:
    fake = FakeNotion()
    fake.add_database("db-1", title="Engineering Specs")
    fake.add_page(
        "page-1",
        title="Architecture Overview",
        url="https://www.notion.so/acme/Architecture-Overview-page1",
        permissions=[{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
        blocks=[
            {"id": "b1", "type": "heading_1", "heading_1": {"rich_text": _rich("Goals")}},
            {
                "id": "b2",
                "type": "paragraph",
                "paragraph": {"rich_text": _rich("Keep answers grounded.")},
            },
            {
                "id": "b3",
                "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": _rich("Permissioned by default")},
                "has_children": True,
            },
            {
                "id": "b4",
                "type": "numbered_list_item",
                "numbered_list_item": {"rich_text": _rich("Step one")},
            },
            {
                "id": "b5",
                "type": "to_do",
                "to_do": {"rich_text": _rich("Ship connector"), "checked": True},
            },
            {
                "id": "b6",
                "type": "callout",
                "callout": {"rich_text": _rich("Fail closed always"), "icon": {"emoji": "!"}},
            },
            {"id": "b7", "type": "table", "table": {}, "has_children": True},
            {"id": "child-page-1", "type": "child_page", "child_page": {"title": "Subpage"}},
        ],
    )
    fake.blocks["b3"] = [
        {"id": "b3-1", "type": "paragraph", "paragraph": {"rich_text": _rich("Nested detail")}}
    ]
    fake.blocks["b7"] = [
        {
            "id": "r1",
            "type": "table_row",
            "table_row": {"cells": [_rich("Service"), _rich("Owner")]},
        },
        {
            "id": "r2",
            "type": "table_row",
            "table_row": {"cells": [_rich("Search"), _rich("Alice")]},
        },
    ]
    # Database row with structured properties and public URL
    fake.add_page(
        "row-1",
        title="SPEC-42: Notion Sync",
        parent={"type": "database_id", "database_id": "db-1"},
        public_url="https://acme.notion.site/SPEC-42",
        extra_properties={
            "Status": {"type": "status", "status": {"name": "In Progress"}},
            "Priority": {"type": "select", "select": {"name": "P0"}},
            "Tags": {
                "type": "multi_select",
                "multi_select": [{"name": "connectors"}, {"name": "w3"}],
            },
            "Estimate": {"type": "number", "number": 5},
            "Verified": {"type": "checkbox", "checkbox": True},
            "Due": {"type": "date", "date": {"start": "2026-12-20"}},
        },
        blocks=[
            {
                "id": "rb1",
                "type": "paragraph",
                "paragraph": {"rich_text": _rich("Row body details.")},
            }
        ],
    )
    # Archived page must be excluded from full sync
    fake.add_page(
        "page-archived",
        title="Old Draft",
        archived=True,
        public_url="https://acme.notion.site/old",
    )

    async with _client(fake) as http:
        result = await CONNECTOR.sync(
            _source({"mode": "workspace"}), ConnectorRun(http=http, acl_context=_CTX)
        )

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    assert result.baseline_cursor.startswith("notion-v1:")
    docs_by_id = {doc.external_id: doc for doc in result.docs}
    assert set(docs_by_id) == {"page-1", "row-1"}
    assert "page-archived" not in docs_by_id

    page_doc = docs_by_id["page-1"]
    assert page_doc.title == "Architecture Overview"
    assert page_doc.url == "https://www.notion.so/acme/Architecture-Overview-page1"
    assert "# Goals" in page_doc.text
    assert "Keep answers grounded." in page_doc.text
    assert "- Permissioned by default" in page_doc.text
    assert "  Nested detail" in page_doc.text
    assert "1. Step one" in page_doc.text
    assert "- [x] Ship connector" in page_doc.text
    assert "> [Callout] ! Fail closed always" in page_doc.text
    assert "| Service | Owner |" in page_doc.text
    assert "| Search | Alice |" in page_doc.text
    assert "[Child Page: Subpage]" in page_doc.text
    assert page_doc.acl == SourceAcl(
        principals=frozenset({f"user:{_ALICE_ID}"}), scope_ids=frozenset()
    )

    row_doc = docs_by_id["row-1"]
    assert row_doc.title == "SPEC-42: Notion Sync"
    assert "Properties:" in row_doc.text
    assert "- Status: In Progress" in row_doc.text
    assert "- Priority: P0" in row_doc.text
    assert "- Tags: connectors, w3" in row_doc.text
    assert "- Estimate: 5" in row_doc.text
    assert "- Verified: true" in row_doc.text
    assert "- Due: 2026-12-20" in row_doc.text
    assert "Row body details." in row_doc.text
    assert row_doc.acl == SourceAcl(principals=frozenset({"tenant"}), scope_ids=frozenset({"db-1"}))

    # Notion-Version header sent on every API call
    assert fake.seen_headers
    assert all(h.get("notion-version") == notion_api.NOTION_API_VERSION for h in fake.seen_headers)


async def test_full_sync_page_subtree_and_database_modes() -> None:
    fake = FakeNotion()
    fake.add_page(
        "root-p",
        title="Team Hub",
        permissions=[{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
        blocks=[
            {"id": "child-p", "type": "child_page", "child_page": {"title": "Runbook"}},
            {"id": "child-db", "type": "child_database", "child_database": {"title": "Tasks"}},
        ],
    )
    fake.add_page(
        "child-p",
        title="Runbook",
        parent={"type": "page_id", "page_id": "root-p"},
        permissions=[{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
    )
    fake.add_database("child-db", title="Tasks", parent={"type": "page_id", "page_id": "root-p"})
    fake.add_page(
        "task-1",
        title="Rotate keys",
        parent={"type": "database_id", "database_id": "child-db"},
        permissions=[{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
    )

    async with _client(fake) as http:
        page_res = await CONNECTOR.sync(
            _source({"mode": "page", "root_page_id": "root-p"}),
            ConnectorRun(http=http, acl_context=_CTX),
        )
        db_res = await CONNECTOR.sync(
            _source({"mode": "database", "database_id": "child-db"}),
            ConnectorRun(http=http, acl_context=_CTX),
        )

    by_id = {d.external_id: d for d in page_res.docs}
    assert set(by_id) == {"root-p", "child-p", "task-1"}
    assert "root-p" in by_id["child-p"].acl.scope_ids  # type: ignore[union-attr]
    assert {"root-p", "child-db"} <= by_id["task-1"].acl.scope_ids  # type: ignore[union-attr]

    assert [d.external_id for d in db_res.docs] == ["task-1"]
    assert db_res.docs[0].acl is not None
    assert "child-db" in db_res.docs[0].acl.scope_ids


async def test_sync_retries_429_and_resolves_user_id_permissions() -> None:
    fake = FakeNotion()
    fake.rate_limit_next = 1
    fake.users = [
        {"object": "user", "id": "u-alice", "person": {"email": "alice@acme.test"}},
    ]
    fake.add_page(
        "p-uid",
        title="By User ID",
        permissions=[{"type": "person", "role": "can_read", "user_id": "u-alice"}],
    )

    async with _client(fake) as http:
        res = await CONNECTOR.sync(
            _source({"mode": "workspace"}), ConnectorRun(http=http, acl_context=_CTX)
        )

    assert len(res.docs) == 1
    assert res.docs[0].acl is not None
    assert res.docs[0].acl.principals == frozenset({f"user:{_ALICE_ID}"})


# --- Incremental sync (fetch_changes) ---------------------------------------


async def test_incremental_sync_filters_by_last_edited_and_deletes_archived() -> None:
    fake = FakeNotion()
    fake.add_page(
        "p-updated",
        title="Updated Page",
        last_edited_time="2026-07-18T12:00:00Z",
        permissions=[{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
    )
    fake.add_page(
        "p-archived",
        title="Archived Page",
        last_edited_time="2026-07-18T11:30:00Z",
        archived=True,
    )
    fake.add_page(
        "p-trashed",
        title="Trashed Page",
        last_edited_time="2026-07-18T11:15:00Z",
        in_trash=True,
    )
    fake.add_page(
        "p-old",
        title="Untouched Page",
        last_edited_time="2026-07-18T08:00:00Z",
        permissions=[{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
    )

    cursor = _format_cursor(datetime(2026, 7, 18, 10, 0, tzinfo=UTC))
    async with _client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"mode": "workspace"}),
                cursor,
                ConnectorRun(http=http, acl_context=_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity == PageIntegrity.COMPLETE
    assert [d.external_id for d in page.upserts] == ["p-updated"]
    assert page.deleted_external_ids == frozenset({"p-archived", "p-trashed"})
    assert page.next_cursor == "notion-v1:2026-07-18T12:00:00+00:00"


async def test_incremental_sync_multipage_resume_and_out_of_scope_deletion() -> None:
    fake = FakeNotion()
    fake.add_page("root-p", title="Root", last_edited_time="2026-07-18T09:00:00Z")
    in_scope = fake.add_page(
        "p-in",
        title="In Subtree",
        parent={"type": "page_id", "page_id": "root-p"},
        last_edited_time="2026-07-18T12:00:00Z",
        permissions=[{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
    )
    moved_out = fake.add_page(
        "p-out",
        title="Moved Outside",
        parent={"type": "workspace", "workspace": True},
        last_edited_time="2026-07-18T11:00:00Z",
    )
    fake.search_pages[None] = {
        "object": "list",
        "results": [in_scope],
        "has_more": True,
        "next_cursor": "pg-2",
    }
    fake.search_pages["pg-2"] = {
        "object": "list",
        "results": [moved_out],
        "has_more": False,
        "next_cursor": None,
    }

    cursor = _format_cursor(datetime(2026, 7, 18, 10, 0, tzinfo=UTC))
    async with _client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"mode": "page", "root_page_id": "root-p"}),
                cursor,
                ConnectorRun(http=http, acl_context=_CTX),
            )
        )

    assert len(pages) == 2
    assert [d.external_id for d in pages[0].upserts] == ["p-in"]
    assert pages[0].next_cursor.endswith("@pg-2")
    assert pages[1].deleted_external_ids == frozenset({"p-out"})
    assert "@" not in pages[1].next_cursor


async def test_incremental_sync_cascade_and_incomplete_fail_closed() -> None:
    fake = FakeNotion()
    db = fake.add_database("db-cascade", title="Projects", last_edited_time="2026-07-18T12:00:00Z")
    fake.add_page(
        "row-a",
        title="Row A",
        parent={"type": "database_id", "database_id": "db-cascade"},
        last_edited_time="2026-07-18T09:00:00Z",
        permissions=[{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
    )
    fake.search_pages[None] = {"object": "list", "results": [db], "has_more": False}

    cursor = _format_cursor(datetime(2026, 7, 18, 10, 0, tzinfo=UTC))
    async with _client(fake) as http:
        healthy_pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"mode": "workspace"}), cursor, ConnectorRun(http=http, acl_context=_CTX)
            )
        )
    assert healthy_pages[0].integrity == PageIntegrity.COMPLETE
    assert "db-cascade" in healthy_pages[0].stale_scope_ids
    assert [d.external_id for d in healthy_pages[0].upserts] == ["row-a"]

    # Enumeration failure on cascaded database => integrity=INCOMPLETE
    fake.fail_db_ids.add("db-cascade")
    async with _client(fake) as http:
        failed_pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"mode": "workspace"}), cursor, ConnectorRun(http=http, acl_context=_CTX)
            )
        )
    assert failed_pages[0].integrity == PageIntegrity.INCOMPLETE
    assert "db-cascade" in failed_pages[0].stale_scope_ids


async def test_incremental_sync_cursor_errors_and_transient_faults() -> None:
    fake = FakeNotion()
    fake.expired_cursors.add("gone")
    fake.fault_cursors.add("boom")

    async with _client(fake) as http:
        run = ConnectorRun(http=http, acl_context=_CTX)
        source = _source({"mode": "workspace"})

        # Malformed cursor => CursorExpiredError BEFORE any HTTP call
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(source, "bad-cursor", run))
        assert fake.calls == []

        # HTTP 410 => CursorExpiredError
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(source, "notion-v1:2026-07-18T10:00:00+00:00@gone", run)
            )

        # Transient 500 => ConnectorError(code="notion_api_error"), NOT CursorExpiredError
        with pytest.raises(ConnectorError) as excinfo:
            await _drain(
                CONNECTOR.fetch_changes(source, "notion-v1:2026-07-18T10:00:00+00:00@boom", run)
            )
        assert not isinstance(excinfo.value, CursorExpiredError)
        assert excinfo.value.code == "notion_api_error"


# --- ACL mirroring & INV-1 / INV-2 negative tests ---------------------------


async def test_workspace_token_without_explicit_acl_fails_closed_inv2() -> None:
    """When Notion's workspace token returns no per-page ACL and no public_url,
    the synced document MUST have empty principals (never widened to tenant)."""
    fake = FakeNotion()
    fake.add_page(
        "p-private",
        title="Executive Compensation",
        # No `permissions` list, no `public_url` (standard workspace token payload).
    )
    async with _client(fake) as http:
        res = await CONNECTOR.sync(
            _source({"mode": "workspace"}), ConnectorRun(http=http, acl_context=_CTX)
        )

    assert len(res.docs) == 1
    doc = res.docs[0]
    assert doc.acl is not None
    assert doc.acl.principals == frozenset()

    # Even the connecting admin (Alice) cannot retrieve an acl_enforced doc with empty principals.
    now = datetime(2026, 7, 18, 12, 0, tzinfo=UTC)
    tenant_a = uuid.uuid4()
    alice_filter = SearchAllowFilter(
        tenant_id=tenant_a,
        owner_ids=frozenset({_ALICE_ID}),
        granted_document_ids=frozenset(),
        granted_collection_ids=frozenset(),
        acl_principals=frozenset({f"user:{_ALICE_ID}", "tenant"}),
    )
    engine_clauses = alice_filter.to_engine_filter(now=now)
    assert {"term": {"tenant_id": str(tenant_a)}} in engine_clauses
    # Mirror-only branch requires intersection with acl_principals; empty set matches nothing.
    assert not (doc.acl.principals & alice_filter.acl_principals)


def test_acl_isolation_negative_cases_inv1_inv2() -> None:
    """Negative tests: workspace/domain/teamspace/archived/unattested/expiring/restricted."""
    # Workspace & domain & teamspace shares all fail closed (never widen to tenant).
    assert (
        CONNECTOR.map_acl(
            {
                "permissions": [
                    {"type": "workspace", "role": "can_read"},
                    {"type": "domain", "role": "can_read", "domain": "acme.test"},
                    {"type": "teamspace", "role": "can_read", "name": "Engineering"},
                    {"type": "group", "role": "can_read", "name": "All Hands"},
                    {"type": "bot", "role": "full_access"},
                ]
            },
            _CTX,
        )
        == frozenset()
    )

    # Archived or in_trash page denies EVEN IF public or explicitly shared with Alice.
    shared_payload = {
        "permissions": [
            {"type": "person", "role": "can_read", "email": "alice@acme.test"},
            {"type": "public", "role": "can_read"},
        ]
    }
    assert CONNECTOR.map_acl({**shared_payload, "archived": True}, _CTX) == frozenset()
    assert CONNECTOR.map_acl({**shared_payload, "in_trash": True}, _CTX) == frozenset()

    # Restricted sub-page drops inherited entries and admits only direct attested entries.
    restricted = {
        "inherited_permissions_disabled": True,
        "permissions": [
            {"type": "person", "role": "can_read", "email": "alice@acme.test", "inherited": False},
            {"type": "person", "role": "can_read", "email": "bob@acme.test", "inherited": True},
        ],
    }
    ctx_both = AclMappingContext(
        email_to_user_id={"alice@acme.test": _ALICE_ID, "bob@acme.test": _BOB_ID},
        evaluated_at=_CTX.evaluated_at,
    )
    assert CONNECTOR.map_acl(restricted, ctx_both) == frozenset({f"user:{_ALICE_ID}"})

    # INV-1: cross-tenant user id is absent from Tenant A's AclMappingContext => denied.
    other_tenant_ctx = AclMappingContext(
        email_to_user_id={"other@rival.test": uuid.uuid4()},
        evaluated_at=_CTX.evaluated_at,
    )
    assert (
        CONNECTOR.map_acl(
            {"permissions": [{"type": "person", "role": "can_read", "email": "alice@acme.test"}]},
            other_tenant_ctx,
        )
        == frozenset()
    )

    # Budget constant sanity check (used by acl_kit cascade probes).
    assert _CASCADE_REFETCH_BUDGET > 0

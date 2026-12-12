"""Offline unit & negative tests for the Intercom connector (Issue #1159, ADR-0019).

Covers:
* Auto-discovery registration, OAuth 2.0 spec & host-pinned egress guard;
* Config validation & normalization (INV-8);
* Health & post-exchange identity probe;
* Full sync of conversations (with parts + internal notes), tickets, and
  Help Center articles with Intercom deep links and pagination;
* Incremental sync (``updated_at`` search cursor, closed/deleted/out-of-scope/
  vanished-article reconciliation, team-inbox ACL cascades, enumeration failure,
  budget exhaustion, unprovable items, cursor expiry, 429 retry, typed errors);
* Pure fail-closed ACL mapping & end-to-end INV-1 / INV-2 negative checks.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.net.egress as net_egress
from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorHealth,
    ConnectorRun,
    CursorExpiredError,
    FetchedDoc,
    FullSyncResult,
    PageIntegrity,
    SyncPage,
)
from app.connectors.intercom import CONNECTOR, IntercomConnector
from app.connectors.intercom.acl import (
    build_article_acl_payload,
    build_team_inbox_acl_payload,
    map_acl,
)
from app.connectors.intercom.connector import (
    _CASCADE_REFETCH_BUDGET,
    _acl_hash,
    _decode_cursor,
    _encode_cursor,
    extract_html_text,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.db import models
from app.db.repositories import (
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import DocumentStatus, Role, Source, SourceStatus
from app.retrieval import queries
from app.retrieval.permissions import AllowSet
from app.search.filters import SearchAllowFilter
from app.search.store import IndexedChunk
from tests._db_helpers import copy_sqlite_schema
from tests.acl_kit.engine import FakeEngine
from tests.acl_kit.sync_harness import DIM
from tests.acl_kit.sync_harness import settings as kit_settings

# --- shared fixtures ---------------------------------------------------------

ALICE_ID = uuid.UUID("77777777-7777-4777-8777-777777777771")
BOB_ID = uuid.UUID("77777777-7777-4777-8777-777777777772")
CAROL_ID = uuid.UUID("77777777-7777-4777-8777-777777777773")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
    },
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


def _source(config: dict[str, object] | None = None) -> Source:
    now = datetime.now(UTC)
    stored = CONNECTOR.validate_config(dict(config or {}))
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="intercom",
        config=stored,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


class FakeIntercom:
    """Rich scriptable Intercom REST v2.11 offline test double."""

    def __init__(self) -> None:
        self.me: dict[str, Any] = {
            "id": "admin-alice",
            "email": "alice@acme.test",
            "app": {"id_code": "acme99", "name": "Acme Support"},
        }
        self.admins: list[dict[str, Any]] = [
            {
                "id": "admin-alice",
                "type": "admin",
                "name": "Alice Support",
                "email": "alice@acme.test",
                "has_inbox_seat": True,
            },
            {
                "id": "admin-bob",
                "type": "admin",
                "name": "Bob Billing",
                "email": "bob@acme.test",
                "has_inbox_seat": True,
            },
            {
                "id": "admin-unattested",
                "type": "admin",
                "name": "Mallory Unattested",
                "email": "mallory@acme.test",
                "has_inbox_seat": True,
            },
            {
                "id": "admin-no-seat",
                "type": "admin",
                "name": "Lite User",
                "email": "carol@acme.test",
                "has_inbox_seat": False,
            },
        ]
        self.teams: list[dict[str, Any]] = [
            {
                "id": "team-support",
                "type": "team",
                "name": "Support",
                "admin_ids": ["admin-alice"],
            },
            {
                "id": "team-billing",
                "type": "team",
                "name": "Billing",
                "admin_ids": ["admin-bob"],
            },
        ]
        self.conversations: dict[str, dict[str, Any]] = {}
        self.conversation_pages: list[list[dict[str, Any]]] | None = None
        self.tickets: dict[str, dict[str, Any]] = {}
        self.articles: list[dict[str, Any]] = []
        self.article_pages: list[list[dict[str, Any]]] | None = None

        self.search_conversations_override: dict[int, list[dict[str, Any]]] = {}
        self.search_tickets_override: dict[int, list[dict[str, Any]]] = {}
        self.missing_conv_details: set[str] = set()
        self.fail_team_conv_search: set[str] = set()
        self.fail_team_ticket_search: set[str] = set()
        self.fail_all = False
        self.status_410_on_search = False
        self.rate_limit_remaining = 0
        self.requests: list[tuple[str, str, dict[str, str]]] = []

    def add_conversation(
        self,
        conv_id: str,
        *,
        title: str = "Support conversation",
        body_html: str = "<p>Need help with SSO</p>",
        state: str = "open",
        team_id: str | None = "team-support",
        admin_id: str | None = "admin-alice",
        updated_at: int = 1752834000,
        parts: list[dict[str, Any]] | None = None,
        tags: list[str] | None = None,
        deleted: bool = False,
    ) -> dict[str, Any]:
        conv: dict[str, Any] = {
            "id": conv_id,
            "title": title,
            "state": state,
            "created_at": updated_at - 100,
            "updated_at": updated_at,
            "team_assignee_id": team_id,
            "admin_assignee_id": admin_id,
            "deleted": deleted,
            "tags": {"tags": [{"name": t} for t in (tags or [])]},
            "source": {
                "type": "conversation",
                "subject": title,
                "body": body_html,
                "author": {"type": "user", "name": "Customer"},
            },
            "conversation_parts": {"conversation_parts": parts or []},
        }
        self.conversations[conv_id] = conv
        return conv

    def add_ticket(
        self,
        ticket_id: str,
        *,
        title: str = "Billing inquiry",
        description_html: str = "<p>Invoice PDF missing</p>",
        ticket_state: str = "in_progress",
        open_flag: bool = True,
        team_id: str | None = "team-billing",
        admin_id: str | None = "admin-bob",
        updated_at: int = 1752834100,
        parts: list[dict[str, Any]] | None = None,
        deleted: bool = False,
    ) -> dict[str, Any]:
        ticket: dict[str, Any] = {
            "id": ticket_id,
            "ticket_state": ticket_state,
            "open": open_flag,
            "category": "Customer",
            "created_at": updated_at - 100,
            "updated_at": updated_at,
            "team_assignee_id": team_id,
            "admin_assignee_id": admin_id,
            "deleted": deleted,
            "ticket_attributes": {
                "_default_title_": title,
                "_default_description_": description_html,
                "Priority": "High",
            },
            "ticket_parts": {"ticket_parts": parts or []},
        }
        self.tickets[ticket_id] = ticket
        return ticket

    def add_article(
        self,
        article_id: str,
        *,
        title: str = "Getting Started",
        description: str = "Quickstart guide",
        body_html: str = "<h2>Setup</h2><p>Create your workspace.</p>",
        state: str = "published",
        url: str | None = None,
        parent_id: str | None = "col-1",
        updated_at: int = 1752834200,
        visibility: str | None = None,
        allowed_admin_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        article: dict[str, Any] = {
            "id": article_id,
            "type": "article",
            "title": title,
            "description": description,
            "body": body_html,
            "state": state,
            "parent_id": parent_id,
            "created_at": updated_at - 500,
            "updated_at": updated_at,
        }
        if url is not None:
            article["url"] = url
        if visibility is not None:
            article["visibility"] = visibility
        if allowed_admin_ids is not None:
            article["allowed_admin_ids"] = allowed_admin_ids
        self.articles.append(article)
        return article

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path, dict(request.headers)))
        if self.fail_all:
            return httpx.Response(500, json={"errors": [{"code": "server_error"}]})
        if self.rate_limit_remaining > 0:
            self.rate_limit_remaining -= 1
            return httpx.Response(
                429,
                headers={"Retry-After": "0"},
                json={"errors": [{"code": "rate_limit_exceeded"}]},
            )
        path = request.url.path
        params = request.url.params

        if path == "/me":
            return httpx.Response(200, json=dict(self.me))
        if path == "/admins":
            return httpx.Response(200, json={"type": "admin.list", "admins": self.admins})
        if path == "/teams":
            return httpx.Response(200, json={"type": "team.list", "teams": self.teams})
        if path == "/conversations":
            if self.conversation_pages is not None:
                token = params.get("starting_after")
                idx = 0 if token is None else int(token.split("-")[1])
                batch = self.conversation_pages[idx]
                pages: dict[str, Any] = {}
                if idx + 1 < len(self.conversation_pages):
                    pages = {"next": {"starting_after": f"page-{idx + 1}"}}
                return httpx.Response(200, json={"conversations": batch, "pages": pages})
            return httpx.Response(
                200, json={"conversations": list(self.conversations.values()), "pages": {}}
            )
        if path == "/conversations/search":
            if self.status_410_on_search:
                return httpx.Response(410, json={"errors": [{"code": "cursor_expired"}]})
            body = json.loads(request.content.decode("utf-8"))
            query = body.get("query") or {}
            field = query.get("field")
            value = query.get("value")
            if field == "team_assignee_id":
                if str(value) in self.fail_team_conv_search:
                    return httpx.Response(500, json={"errors": [{"code": "cascade_fail"}]})
                matching = [
                    c for c in self.conversations.values() if c.get("team_assignee_id") == value
                ]
                return httpx.Response(200, json={"conversations": matching, "pages": {}})
            if field == "updated_at":
                if isinstance(value, int) and value in self.search_conversations_override:
                    return httpx.Response(
                        200,
                        json={
                            "conversations": self.search_conversations_override[value],
                            "pages": {},
                        },
                    )
                matching = [
                    c
                    for c in self.conversations.values()
                    if int(c.get("updated_at", 0)) >= int(value or 0)
                ]
                return httpx.Response(200, json={"conversations": matching, "pages": {}})
            return httpx.Response(200, json={"conversations": [], "pages": {}})
        if path.startswith("/conversations/"):
            cid = path.rsplit("/", 1)[1]
            if cid in self.missing_conv_details or cid not in self.conversations:
                return httpx.Response(404, json={"errors": [{"code": "not_found"}]})
            return httpx.Response(200, json=dict(self.conversations[cid]))
        if path == "/tickets/search":
            if self.status_410_on_search:
                return httpx.Response(410, json={"errors": [{"code": "cursor_expired"}]})
            body = json.loads(request.content.decode("utf-8"))
            query = body.get("query") or {}
            field = query.get("field")
            value = query.get("value")
            if field == "created_at":
                return httpx.Response(
                    200, json={"tickets": list(self.tickets.values()), "pages": {}}
                )
            if field == "team_assignee_id":
                if str(value) in self.fail_team_ticket_search:
                    return httpx.Response(500, json={"errors": [{"code": "cascade_fail"}]})
                matching = [t for t in self.tickets.values() if t.get("team_assignee_id") == value]
                return httpx.Response(200, json={"tickets": matching, "pages": {}})
            if field == "updated_at":
                if isinstance(value, int) and value in self.search_tickets_override:
                    return httpx.Response(
                        200,
                        json={"tickets": self.search_tickets_override[value], "pages": {}},
                    )
                matching = [
                    t
                    for t in self.tickets.values()
                    if int(t.get("updated_at", 0)) >= int(value or 0)
                ]
                return httpx.Response(200, json={"tickets": matching, "pages": {}})
            return httpx.Response(200, json={"tickets": [], "pages": {}})
        if path.startswith("/tickets/"):
            tid = path.rsplit("/", 1)[1]
            if tid not in self.tickets:
                return httpx.Response(404, json={"errors": [{"code": "not_found"}]})
            return httpx.Response(200, json=dict(self.tickets[tid]))
        if path == "/articles":
            if self.article_pages is not None:
                page = int(params.get("page", "1"))
                total = len(self.article_pages)
                batch = self.article_pages[page - 1] if 1 <= page <= total else []
                return httpx.Response(
                    200,
                    json={
                        "type": "list",
                        "data": batch,
                        "pages": {
                            "page": page,
                            "total_pages": total,
                            "next": f"/articles?page={page + 1}" if page < total else None,
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "type": "list",
                    "data": self.articles,
                    "pages": {"page": 1, "total_pages": 1},
                },
            )
        return httpx.Response(404, json={"error": f"unrouted:{path}"})


@contextlib.asynccontextmanager
async def _guarded_client(
    fake: FakeIntercom, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "34.197.76.213")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
    client = build_authenticated_client(
        CONNECTOR.oauth_spec(),
        access_token="intercom-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


# --- 1. registration, OAuth spec & egress pinning ----------------------------


def test_intercom_connector_is_auto_discovered() -> None:
    assert "intercom" in registered_types()
    assert get_connector("intercom") is CONNECTOR
    assert CONNECTOR is IntercomConnector


def test_oauth_spec_pins_intercom_hosts_and_reads_deployment_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from app.core import config

    monkeypatch.setattr(
        config,
        "get_settings",
        lambda: SimpleNamespace(
            intercom_oauth_client_id="ic-client-id",
            intercom_oauth_client_secret="ic-client-secret",
        ),
    )
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://app.intercom.com/oauth"
    assert spec.token_url == "https://api.intercom.io/auth/eagle/token"
    assert spec.allowed_hosts == ("app.intercom.com", "api.intercom.io")
    assert spec.client_id == "ic-client-id"
    assert spec.client_secret == "ic-client-secret"
    assert spec.scopes


async def test_egress_guard_refuses_unpinned_host_and_sends_version_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeIntercom()
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.example.test/steal")
        assert fake.requests == []

        email = await CONNECTOR.fetch_account_email(http)
        assert email == "alice@acme.test"
        assert len(fake.requests) == 1
        method, path, headers = fake.requests[0]
        assert method == "GET" and path == "/me"
        assert headers.get("intercom-version") == "2.11"
        assert headers.get("accept") == "application/json"


# --- 2. config validation (INV-8) --------------------------------------------


def test_validate_config_defaults_and_normalization() -> None:
    assert CONNECTOR.validate_config({}) == {
        "include_conversations": True,
        "include_tickets": True,
        "include_articles": True,
        "include_notes": True,
        "include_closed": True,
    }
    normalized = CONNECTOR.validate_config(
        {
            "app_id": " acme_01 ",
            "team_ids": ["team-support", "team-billing", "team-support"],
            "include_notes": False,
            "include_closed": False,
            "collection_id": "col-uuid",
        }
    )
    assert normalized == {
        "app_id": "acme_01",
        "team_ids": ["team-support", "team-billing"],
        "include_conversations": True,
        "include_tickets": True,
        "include_articles": True,
        "include_notes": False,
        "include_closed": False,
        "collection_id": "col-uuid",
    }


@pytest.mark.parametrize(
    "bad_config",
    [
        {"unknown": 1},
        {"app_id": ""},
        {"app_id": "../traversal"},
        {"app_id": 123},
        {"team_ids": []},
        {"team_ids": [""]},
        {"team_ids": ["bad team!"]},
        {"team_ids": "team-support"},
        {"include_conversations": "yes"},
        {"include_tickets": 1},
        {"include_articles": None},
        {"include_notes": "true"},
        {"include_closed": 0},
        {"collection_id": ""},
        {
            "include_conversations": False,
            "include_tickets": False,
            "include_articles": False,
        },
    ],
)
def test_validate_config_rejects_invalid_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


# --- 3. health & HTML extraction ---------------------------------------------


async def test_health_reports_ok_and_fault_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeIntercom()
    async with _guarded_client(fake, monkeypatch) as http:
        res = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert res == ConnectorHealth(healthy=True, detail="alice@acme.test")

    fake.fail_all = True
    async with _guarded_client(fake, monkeypatch) as http:
        res_err = await CONNECTOR.health(
            _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
    assert res_err.healthy is False
    assert res_err.detail == "ConnectorError"


def test_extract_html_text_strips_scripts_and_preserves_structure() -> None:
    html = (
        "<h1>Reset</h1><script>alert(1)</script><style>.x{}</style>"
        "<p>Step one &amp; two</p><ul><li>First</li><li>Second</li></ul>"
    )
    text = extract_html_text(html)
    assert "alert(1)" not in text
    assert ".x{}" not in text
    assert "# Reset" in text
    assert "Step one & two" in text
    assert "- First" in text
    assert "- Second" in text


# --- 4. full sync ------------------------------------------------------------


async def test_full_sync_indexes_conversations_notes_tickets_and_articles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeIntercom()
    fake.add_conversation(
        "conv-100",
        title="SSO SAML outage",
        body_html="<p>Users see 500 on login.</p>",
        team_id="team-support",
        admin_id="admin-alice",
        tags=["sso", "urgent"],
        parts=[
            {
                "id": "p-1",
                "part_type": "comment",
                "body": "<p>Investigating now.</p>",
                "author": {"type": "admin", "id": "admin-alice", "name": "Alice Support"},
            },
            {
                "id": "p-2",
                "part_type": "note",
                "body": "<p>Root cause: expired IdP certificate.</p>",
                "author": {"type": "admin", "id": "admin-alice", "name": "Alice Support"},
            },
        ],
    )
    fake.add_ticket(
        "tick-200",
        title="Enterprise invoice request",
        description_html="<p>Need W-9 and Q3 invoice.</p>",
        team_id="team-billing",
        admin_id="admin-bob",
        parts=[
            {
                "id": "tp-1",
                "part_type": "note",
                "body": "<p>Approved by Finance.</p>",
                "author": {"type": "admin", "id": "admin-bob", "name": "Bob Billing"},
            }
        ],
    )
    fake.add_article(
        "art-300",
        title="SSO Setup Guide",
        body_html="<h2>Configure SAML</h2><p>Upload metadata XML.</p>",
        url="https://help.acme.test/en/articles/art-300-sso-setup",
        state="published",
    )
    fake.add_article(
        "art-301",
        title="Internal Runbook",
        body_html="<p>Escalation contacts only.</p>",
        state="published",
        visibility="internal",
        allowed_admin_ids=["admin-alice"],
    )
    fake.add_article(
        "art-draft",
        title="Unpublished Draft",
        body_html="<p>WIP secret</p>",
        state="draft",
    )

    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert isinstance(result, FullSyncResult)
    assert result.skipped_count == 1  # draft article skipped
    assert result.baseline_cursor is not None
    parsed_cursor = _decode_cursor(result.baseline_cursor)
    assert parsed_cursor.article_ids == frozenset({"art-300", "art-301"})
    assert set(parsed_cursor.team_hashes) == {"team-support", "team-billing"}

    by_ext = {doc.external_id: doc for doc in result.docs}
    assert set(by_ext) == {
        "conversation:conv-100",
        "ticket:tick-200",
        "article:art-300",
        "article:art-301",
    }

    conv_doc = by_ext["conversation:conv-100"]
    assert conv_doc.url == "https://app.intercom.com/a/inbox/acme99/inbox/conversation/conv-100"
    assert "[Internal Note] Alice Support: Root cause: expired IdP certificate." in conv_doc.text
    assert "Tags: sso, urgent" in conv_doc.text
    assert conv_doc.acl is not None
    assert conv_doc.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert conv_doc.acl.scope_ids == frozenset({"team:team-support"})

    tick_doc = by_ext["ticket:tick-200"]
    assert tick_doc.url == "https://app.intercom.com/a/inbox/acme99/inbox/ticket/tick-200"
    assert "[Internal Note] Bob Billing: Approved by Finance." in tick_doc.text
    assert tick_doc.acl is not None
    assert tick_doc.acl.principals == frozenset({f"user:{BOB_ID}"})
    assert tick_doc.acl.scope_ids == frozenset({"team:team-billing"})

    pub_art = by_ext["article:art-300"]
    assert pub_art.url == "https://help.acme.test/en/articles/art-300-sso-setup"
    assert pub_art.acl is not None
    assert pub_art.acl.principals == frozenset({"tenant"})

    int_art = by_ext["article:art-301"]
    assert int_art.url == "https://app.intercom.com/a/apps/acme99/articles/articles/art-301/show"
    assert int_art.acl is not None
    assert int_art.acl.principals == frozenset({f"user:{ALICE_ID}"})


async def test_full_sync_respects_include_notes_false_include_closed_false_and_team_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeIntercom()
    fake.add_conversation(
        "conv-open",
        team_id="team-support",
        admin_id="admin-alice",
        state="open",
        parts=[
            {
                "id": "n-1",
                "part_type": "note",
                "body": "<p>Secret internal note</p>",
                "author": {"type": "admin", "id": "admin-alice"},
            },
            {
                "id": "r-1",
                "part_type": "comment",
                "body": "<p>Public reply</p>",
                "author": {"type": "admin", "id": "admin-alice"},
            },
        ],
    )
    fake.add_conversation("conv-closed", team_id="team-support", state="closed")
    fake.add_conversation("conv-other-team", team_id="team-billing", state="open")

    src = _source(
        {
            "team_ids": ["team-support"],
            "include_notes": False,
            "include_closed": False,
            "include_tickets": False,
            "include_articles": False,
        }
    )
    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert [d.external_id for d in result.docs] == ["conversation:conv-open"]
    assert "Secret internal note" not in result.docs[0].text
    assert "Public reply" in result.docs[0].text


async def test_full_sync_paginates_conversations_and_articles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeIntercom()
    c1 = fake.add_conversation("conv-p1", title="Page 1")
    c2 = fake.add_conversation("conv-p2", title="Page 2")
    fake.conversation_pages = [[c1], [c2]]
    a1 = fake.add_article("art-p1", title="Article 1")
    a2 = fake.add_article("art-p2", title="Article 2")
    fake.article_pages = [[a1], [a2]]

    src = _source({"include_tickets": False})
    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert {d.external_id for d in result.docs} == {
        "conversation:conv-p1",
        "conversation:conv-p2",
        "article:art-p1",
        "article:art-p2",
    }


# --- 5. incremental sync & deletion reconciliation ---------------------------


async def test_incremental_sync_reconciles_updates_closed_deleted_and_vanished_articles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeIntercom()
    c_live = fake.add_conversation("conv-live", title="Updated thread", updated_at=1752836000)
    fake.add_conversation("conv-404", title="Deleted mid-sync", updated_at=1752836100)
    fake.missing_conv_details.add("conv-404")
    c_closed = fake.add_conversation("conv-closed", state="closed", updated_at=1752836200)
    c_deleted = fake.add_conversation("conv-del", state="deleted", updated_at=1752836300)
    c_moved = fake.add_conversation(
        "conv-moved", team_id="team-billing", state="open", updated_at=1752836400
    )

    fake.search_conversations_override[1752835000] = [
        c_live,
        fake.conversations["conv-404"],
        c_closed,
        c_deleted,
        c_moved,
    ]
    fake.add_ticket("tick-closed", team_id="team-support", open_flag=False, updated_at=1752836500)
    fake.add_article("art-keep", title="Updated FAQ", state="published", updated_at=1752836600)
    fake.add_article("art-unpublished", title="Now Draft", state="draft", updated_at=1752836700)

    cursor = _encode_cursor(
        updated_at=1752835000,
        team_hashes={
            "team-support": _acl_hash(frozenset({f"user:{ALICE_ID}"})),
            "team-billing": _acl_hash(frozenset({f"user:{BOB_ID}"})),
        },
        article_ids=("art-keep", "art-unpublished", "art-vanished"),
    )
    src = _source({"team_ids": ["team-support"], "include_closed": False})
    async with _guarded_client(fake, monkeypatch) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )

    all_upserts = {d.external_id for p in pages for d in p.upserts}
    all_deleted = {eid for p in pages for eid in p.deleted_external_ids}
    assert all_upserts == {"conversation:conv-live", "article:art-keep"}
    assert all_deleted == {
        "conversation:conv-404",
        "conversation:conv-closed",
        "conversation:conv-del",
        "conversation:conv-moved",
        "ticket:tick-closed",
        "article:art-unpublished",
        "article:art-vanished",
    }
    assert all(p.integrity is PageIntegrity.COMPLETE for p in pages)
    terminal = _decode_cursor(pages[-1].next_cursor)
    assert terminal.updated_at == 1752836700
    assert terminal.article_ids == frozenset({"art-keep"})


async def test_team_inbox_acl_change_triggers_cascade_and_updates_mirrors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeIntercom()
    fake.add_conversation(
        "conv-sup-1", team_id="team-support", admin_id=None, updated_at=1752830000
    )
    fake.add_ticket("tick-sup-1", team_id="team-support", admin_id=None, updated_at=1752830000)

    # Prior cursor had BOTH Alice and Bob in team-support; live team-support has only Alice.
    stale_hash = _acl_hash(frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"}))
    cursor = _encode_cursor(
        updated_at=1752835000,
        team_hashes={
            "team-support": stale_hash,
            "team-billing": _acl_hash(frozenset({f"user:{BOB_ID}"})),
        },
        article_ids=(),
    )
    async with _guarded_client(fake, monkeypatch) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"include_articles": False}),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert pages
    cascade_page = pages[0]
    assert cascade_page.stale_scope_ids == frozenset({"team:team-support"})
    assert cascade_page.integrity is PageIntegrity.COMPLETE
    by_ext = {d.external_id: d for d in cascade_page.upserts}
    assert set(by_ext) == {"conversation:conv-sup-1", "ticket:tick-sup-1"}
    for doc in by_ext.values():
        assert doc.acl is not None
        assert doc.acl.principals == frozenset({f"user:{ALICE_ID}"})
        assert f"user:{BOB_ID}" not in doc.acl.principals


async def test_team_cascade_enumeration_failure_and_budget_exhaustion_emit_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Enumeration failure
    fake_err = FakeIntercom()
    fake_err.fail_team_conv_search.add("team-support")
    cursor = _encode_cursor(
        updated_at=1752835000,
        team_hashes={"team-support": "outdated-hash"},
        article_ids=(),
    )
    src = _source({"include_tickets": False, "include_articles": False})
    async with _guarded_client(fake_err, monkeypatch) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )
    assert any(p.integrity is PageIntegrity.INCOMPLETE for p in pages)
    assert any("team:team-support" in p.stale_scope_ids for p in pages)

    # 2. Budget exhaustion
    fake_big = FakeIntercom()
    for i in range(_CASCADE_REFETCH_BUDGET + 1):
        fake_big.add_conversation(f"conv-bulk-{i}", team_id="team-support", updated_at=1752830000)
    async with _guarded_client(fake_big, monkeypatch) as http:
        pages_big = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )
    assert any(p.integrity is PageIntegrity.INCOMPLETE for p in pages_big)
    assert any("team:team-support" in p.stale_scope_ids for p in pages_big)


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "",
        "not-intercom",
        "intercom-v1:not-json",
        'intercom-v1:{"v":99,"updated_at":1,"team_hashes":{}}',
        'intercom-v1:{"v":1,"updated_at":-1,"team_hashes":{}}',
        'intercom-v1:{"v":1,"updated_at":true,"team_hashes":{}}',
        'intercom-v1:{"v":1,"updated_at":1,"team_hashes":"bad"}',
        'intercom-v1:{"v":1,"updated_at":1,"team_hashes":{},"article_ids":"bad"}',
    ],
)
async def test_invalid_cursor_raises_cursor_expired_before_yielding(
    bad_cursor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeIntercom()
    yielded: list[SyncPage] = []
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(CursorExpiredError):
            async for page in CONNECTOR.fetch_changes(
                _source(), bad_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            ):
                yielded.append(page)
    assert yielded == []


async def test_http_410_raises_cursor_expired_before_yielding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeIntercom()
    fake.status_410_on_search = True
    cursor = _encode_cursor(
        updated_at=1752835000,
        team_hashes={
            "team-support": _acl_hash(frozenset({f"user:{ALICE_ID}"})),
            "team-billing": _acl_hash(frozenset({f"user:{BOB_ID}"})),
        },
    )
    yielded: list[SyncPage] = []
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(CursorExpiredError):
            async for page in CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            ):
                yielded.append(page)
    assert yielded == []


async def test_rate_limit_429_retries_then_succeeds_or_raises_typed_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    fake = FakeIntercom()
    fake.rate_limit_remaining = 2  # succeeds on 3rd attempt
    async with _guarded_client(fake, monkeypatch) as http:
        email = await CONNECTOR.fetch_account_email(http)
    assert email == "alice@acme.test"

    fake.rate_limit_remaining = 5  # exceeds _MAX_ATTEMPTS
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.fetch_account_email(http)
    assert exc_info.value.code == "intercom_rate_limited"


# --- 6. team-inbox ACL mirroring & INV-1 / INV-2 negative tests --------------


def test_acl_mapping_fail_closed_for_unexpanded_teams_and_teammates() -> None:
    admins_by_id = {
        "admin-alice": {"id": "admin-alice", "email": "alice@acme.test", "has_inbox_seat": True},
        "admin-bob": {"id": "admin-bob", "email": "bob@acme.test", "has_inbox_seat": True},
        "admin-disabled": {
            "id": "admin-disabled",
            "email": "bob@acme.test",
            "has_inbox_seat": False,
        },
    }
    teams_by_id = {
        "team-support": {"id": "team-support", "name": "Support", "admin_ids": ["admin-alice"]},
        "team-malformed": {"id": "team-malformed", "name": "Broken", "admin_ids": "not-a-list"},
    }

    # 1. Unknown/unexpanded team inbox ⇒ fail closed (never widens to workspace/tenant)
    unexpanded_team = build_team_inbox_acl_payload(
        resource_type="conversation",
        team_id="team-ghost",
        admin_assignee_id="admin-alice",
        teams_by_id=teams_by_id,
        admins_by_id=admins_by_id,
    )
    assert map_acl(unexpanded_team, DEFAULT_CTX) == frozenset()

    # 2. Malformed team admin_ids ⇒ fail closed
    malformed_team = build_team_inbox_acl_payload(
        resource_type="ticket",
        team_id="team-malformed",
        admin_assignee_id=None,
        teams_by_id=teams_by_id,
        admins_by_id=admins_by_id,
    )
    assert map_acl(malformed_team, DEFAULT_CTX) == frozenset()

    # 3. Directly assigned to unexpanded teammate ⇒ fail closed
    unexpanded_admin = build_team_inbox_acl_payload(
        resource_type="conversation",
        team_id=None,
        admin_assignee_id="admin-unknown",
        teams_by_id=teams_by_id,
        admins_by_id=admins_by_id,
    )
    assert map_acl(unexpanded_admin, DEFAULT_CTX) == frozenset()

    # 4. Unassigned inbox ⇒ active inbox-seat teammates ONLY (never "tenant", excludes no-seat)
    unassigned = build_team_inbox_acl_payload(
        resource_type="conversation",
        team_id=None,
        admin_assignee_id=None,
        teams_by_id=teams_by_id,
        admins_by_id={
            "admin-alice": admins_by_id["admin-alice"],
            "admin-disabled": admins_by_id["admin-disabled"],
        },
    )
    mapped_unassigned = map_acl(unassigned, DEFAULT_CTX)
    assert mapped_unassigned == frozenset({f"user:{ALICE_ID}"})
    assert "tenant" not in mapped_unassigned
    assert f"user:{BOB_ID}" not in mapped_unassigned

    # 5. Internal note & conversation reject public visibility even if forged
    for resource in ("conversation", "ticket", "note"):
        forged = {
            "visibility": "public",
            "resource_type": resource,
            "grants": [{"type": "public", "role": "viewer", "active": True, "origin": "direct"}],
        }
        assert map_acl(forged, DEFAULT_CTX) == frozenset()

    # 6. Public Help Center article vs draft article
    pub_art = build_article_acl_payload(
        {"id": "a1", "state": "published"}, admins_by_id=admins_by_id
    )
    assert map_acl(pub_art, DEFAULT_CTX) == frozenset({"tenant"})
    draft_art = build_article_acl_payload({"id": "a2", "state": "draft"}, admins_by_id=admins_by_id)
    assert map_acl(draft_art, DEFAULT_CTX) == frozenset()


async def test_intercom_team_inbox_and_help_center_enforce_inv1_and_inv2_in_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end store parity proof (SQL + OpenSearch) for INV-1 and INV-2.

    * Team-inbox conversation & internal note: visible to Support teammate
      Alice, denied to Billing teammate Bob in the same tenant (INV-2) even
      when Bob owns the row AND holds an explicit Lumen grant, and denied
      across tenants (INV-1);
    * Published public Help Center article: visible to same-tenant users Alice
      and Bob, denied across tenants (INV-1);
    * Stale mirrored ACL (> freshness window) denies everyone (INV-2).
    """
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=engine, expire_on_commit=False
        )
        now = datetime.now(UTC)
        search_engine = FakeEngine()

        async with factory() as session:
            tenant_a = await TenantRepository(session).create(name="Acme")
            tenant_b = await TenantRepository(session).create(name="Globex")
            users_a = UserRepository(session, tenant_a.id)
            alice = await users_a.create(
                email="alice@acme.test", password_hash="h", roles=[Role.MEMBER]
            )
            bob = await users_a.create(email="bob@acme.test", password_hash="h", roles=[Role.ADMIN])
            dave = await UserRepository(session, tenant_b.id).create(
                email="dave@globex.test", password_hash="h", roles=[Role.ADMIN]
            )

            ctx = AclMappingContext(
                email_to_user_id={"alice@acme.test": alice.id, "bob@acme.test": bob.id},
                evaluated_at=now,
            )
            fake = FakeIntercom()
            fake.add_conversation(
                "conv-secret-note",
                title="Support internal escalation",
                team_id="team-support",
                admin_id="admin-alice",
                parts=[
                    {
                        "id": "note-1",
                        "part_type": "note",
                        "body": "<p>Sensitive internal support escalation note.</p>",
                        "author": {"type": "admin", "id": "admin-alice"},
                    }
                ],
            )
            fake.add_article(
                "art-public-faq",
                title="Public Password Reset FAQ",
                body_html="<p>Public help center instructions.</p>",
                state="published",
            )
            async with _guarded_client(fake, monkeypatch) as http:
                sync_result = await CONNECTOR.sync(
                    _source({"include_tickets": False}),
                    ConnectorRun(http=http, acl_context=ctx),
                )

            by_ext: dict[str | None, FetchedDoc] = {d.external_id: d for d in sync_result.docs}
            conv_doc = by_ext["conversation:conv-secret-note"]
            art_doc = by_ext["article:art-public-faq"]
            assert conv_doc.acl is not None and art_doc.acl is not None

            col = await CollectionRepository(session, tenant_a.id).create(
                owner_id=bob.id, name="intercom: acme"
            )
            docs_repo = DocumentRepository(session, tenant_a.id)
            chunks_repo = ChunkRepository(session, tenant_a.id)

            # Bob owns the row AND gets an explicit Lumen grant — MUST still be denied!
            conv_row = await docs_repo.create(
                owner_id=bob.id,
                collection_id=col.id,
                filename="conv-secret-note.txt",
                mime_type="text/plain",
                size_bytes=10,
                storage_key="ic-1",
                status=DocumentStatus.READY,
                acl_enforced=True,
                acl_principals=sorted(conv_doc.acl.principals),
                acl_synced_at=now,
                acl_scope_ids=sorted(conv_doc.acl.scope_ids),
            )
            session.add(
                models.Grant(
                    tenant_id=tenant_a.id,
                    resource_type="document",
                    resource_id=conv_row.id,
                    principal_type="user",
                    principal_id=bob.id,
                    role="viewer",
                    granted_by=bob.id,
                )
            )
            art_row = await docs_repo.create(
                owner_id=bob.id,
                collection_id=col.id,
                filename="art-public-faq.txt",
                mime_type="text/plain",
                size_bytes=10,
                storage_key="ic-2",
                status=DocumentStatus.READY,
                acl_enforced=True,
                acl_principals=sorted(art_doc.acl.principals),
                acl_synced_at=now,
                acl_scope_ids=sorted(art_doc.acl.scope_ids),
            )
            stale_row = await docs_repo.create(
                owner_id=bob.id,
                collection_id=col.id,
                filename="conv-stale.txt",
                mime_type="text/plain",
                size_bytes=10,
                storage_key="ic-3",
                status=DocumentStatus.READY,
                acl_enforced=True,
                acl_principals=sorted(conv_doc.acl.principals),
                acl_synced_at=now - timedelta(hours=48),
                acl_scope_ids=sorted(conv_doc.acl.scope_ids),
            )
            doc_names = {
                conv_row.id: conv_row.filename,
                art_row.id: art_row.filename,
                stale_row.id: stale_row.filename,
            }
            indexed_chunks: list[IndexedChunk] = []
            for row, principals, synced_at, scopes in (
                (conv_row, conv_doc.acl.principals, now, tuple(sorted(conv_doc.acl.scope_ids))),
                (art_row, art_doc.acl.principals, now, tuple(sorted(art_doc.acl.scope_ids))),
                (
                    stale_row,
                    conv_doc.acl.principals,
                    now - timedelta(hours=48),
                    tuple(sorted(conv_doc.acl.scope_ids)),
                ),
            ):
                [chunk] = await chunks_repo.replace_for_document(
                    row.id,
                    [
                        ChunkInput(
                            text=f"{row.filename} intercom payload",
                            char_start=0,
                            char_end=24,
                            embedding=[0.1] * DIM,
                            embedding_fingerprint=kit_settings().embedding_space_fingerprint,
                        )
                    ],
                )
                indexed_chunks.append(
                    IndexedChunk(
                        chunk_id=chunk.id,
                        document_id=row.id,
                        tenant_id=tenant_a.id,
                        owner_id=row.owner_id,
                        collection_id=col.id,
                        ord=0,
                        text=chunk.text,
                        char_start=0,
                        char_end=24,
                        embedding=tuple([0.1] * DIM),
                        ingestion_attempt=1,
                        embedding_fingerprint=kit_settings().embedding_space_fingerprint,
                        acl_enforced=True,
                        acl_principals=tuple(sorted(principals)),
                        acl_synced_at=synced_at,
                        acl_scope_ids=scopes,
                    )
                )
            await session.commit()

            store = search_engine.store(kit_settings())
            try:
                await store.upsert_chunks(indexed_chunks)

                async def _visible_in_engine(
                    tid: uuid.UUID, uid: uuid.UUID, granted: frozenset[uuid.UUID]
                ) -> set[str]:
                    allow = AllowSet.for_user(tenant_id=tid, user_id=uid)
                    flt = SearchAllowFilter(
                        tenant_id=allow.tenant_id,
                        owner_ids=allow.owner_ids,
                        granted_document_ids=granted,
                        acl_principals=allow.acl_principals,
                    )
                    hits = await store.hybrid_search(
                        query_text="intercom payload",
                        embedding=[0.1] * DIM,
                        allow=flt,
                        k=50,
                    )
                    return {doc_names[hit.document_id] for hit in hits}

                # Alice (Support teammate): sees conv + public FAQ, NOT stale.
                alice_allow = AllowSet.for_user(tenant_id=tenant_a.id, user_id=alice.id)
                alice_sql = {
                    r.document_name
                    for r in await queries.list_documents(session, allow_set=alice_allow, k=50)
                }
                assert alice_sql == {"conv-secret-note.txt", "art-public-faq.txt"}
                assert await _visible_in_engine(tenant_a.id, alice.id, frozenset()) == {
                    "conv-secret-note.txt",
                    "art-public-faq.txt",
                }

                # Bob (same tenant, Billing team, NOT Support — even as owner + grantee):
                # ZERO hits on conv-secret-note (INV-2), sees public Help Center article.
                bob_allow = AllowSet.for_user(tenant_id=tenant_a.id, user_id=bob.id)
                bob_sql = {
                    r.document_name
                    for r in await queries.list_documents(session, allow_set=bob_allow, k=50)
                }
                assert bob_sql == {"art-public-faq.txt"}
                assert await _visible_in_engine(tenant_a.id, bob.id, frozenset({conv_row.id})) == {
                    "art-public-faq.txt"
                }

                # Dave (cross-tenant, INV-1): ZERO hits in BOTH stores!
                dave_allow = AllowSet.for_user(tenant_id=tenant_b.id, user_id=dave.id)
                dave_sql = {
                    r.document_name
                    for r in await queries.list_documents(session, allow_set=dave_allow, k=50)
                }
                assert dave_sql == set()
                assert await _visible_in_engine(tenant_b.id, dave.id, frozenset()) == set()
            finally:
                await store.aclose()
    finally:
        await engine.dispose()

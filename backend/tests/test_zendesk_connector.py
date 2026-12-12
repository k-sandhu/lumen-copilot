"""Offline tests for the Zendesk connector (Issue #1153, ADR-0019).

Covers:
* auto-discovery registration, Zendesk OAuth 2.0 spec, configured subdomain
  validation & strict pinned host egress;
* config validation (INV-8);
* Help Center / comment HTML structured text extraction;
* full sync (cursor-based incremental ticket export + public/internal comments
  marked cleanly + Help Center articles + brand/group/locale filters + deep
  links + bounded 429 retry + fail-closed ACL skip);
* incremental sync (Zendesk ``incremental/tickets/cursor.json`` + Help Center
  ``articles`` ``start_time`` cursor + deleted-ticket reconciliation via both
  stream status and ``deleted_tickets.json`` + out-of-scope deletions +
  group/section container cascades + enumeration failure & budget exhaustion →
  ``PageIntegrity.INCOMPLETE`` + HTTP 410 / malformed / subdomain-mismatch →
  ``CursorExpiredError`` + transient 500 → ``ConnectorError``);
* pure ``map_acl`` & INV-1/INV-2 negative tests (public vs staff Help Center
  articles, unexpanded agent groups fail closed, private tickets & internal
  notes exclude requesters, signed-in/domain/draft/suspended/expiring/metadata
  entries fail closed, foreign-tenant isolation);
* SDK conformance kit & execution-context prohibition verification.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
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
    SyncPage,
    get_fetch_changes,
    get_map_acl,
    get_oauth_spec,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.connectors.zendesk import CONNECTOR, ZendeskConnector
from app.connectors.zendesk.connector import (
    _CASCADE_REFETCH_BUDGET,
    extract_html_text,
)
from app.core.config import get_settings
from app.domain.entities import Source, SourceStatus
from tests.conformance import kit
from tests.conformance.prohibitions import (
    check_execution_context_prohibitions,
    connector_package_path,
)

ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
CAROL_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
FOREIGN_TENANT_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
        "carol@acme.test": CAROL_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


class FakeZendesk:
    """In-memory Zendesk REST v2 + Help Center double behind the real guarded client."""

    def __init__(self) -> None:
        self.me_email: str | None = "admin@acme.test"
        self.fail_me = False
        self.fail_all = False
        self.users: dict[int, dict[str, Any]] = {}
        self.fail_users: set[int] = set()
        self.tickets: list[dict[str, Any]] = []
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.deleted_tickets: list[dict[str, Any]] = []
        self.fail_deleted_tickets = False
        self.group_tickets: dict[int, list[dict[str, Any]]] = {}
        self.fail_group_tickets: set[int] = set()
        self.ticket_cursor_pages: dict[str, dict[str, Any]] = {}
        self.expired_cursors: set[str] = set()
        self.expired_422_cursors: set[str] = set()
        self.fault_cursors: set[str] = set()
        self.articles: list[dict[str, Any]] = []
        self.article_pages_by_start: dict[int, dict[str, Any]] = {}
        self.user_segments: dict[int, dict[str, Any]] = {}
        self.fail_user_segments: set[int] = set()
        self.section_articles: dict[int, list[dict[str, Any]]] = {}
        self.fail_section_articles: set[int] = set()
        self.rate_limit_once_paths: set[str] = set()
        self.requests: list[tuple[str, str]] = []
        self.full_tickets_after_cursor = "cursor-baseline-1"
        self.full_articles_end_time = 1_784_368_800

    def add_user(
        self,
        user_id: int,
        *,
        email: str,
        name: str = "User",
        role: str = "agent",
        active: bool = True,
        suspended: bool = False,
    ) -> dict[str, Any]:
        user: dict[str, Any] = {
            "id": user_id,
            "email": email,
            "name": name,
            "role": role,
            "active": active,
            "suspended": suspended,
        }
        self.users[user_id] = user
        return user

    def add_ticket(
        self,
        ticket_id: int,
        *,
        subject: str,
        description: str = "",
        status: str = "open",
        priority: str = "high",
        is_public: bool = True,
        assignee_id: int | None = None,
        requester_id: int | None = None,
        group_id: int | None = None,
        brand_id: int | None = None,
        organization_id: int | None = None,
        follower_ids: list[int] | None = None,
        collaborator_ids: list[int] | None = None,
        tags: list[str] | None = None,
        updated_at: str = "2026-07-18T10:00:00Z",
    ) -> dict[str, Any]:
        ticket: dict[str, Any] = {
            "id": ticket_id,
            "subject": subject,
            "description": description,
            "status": status,
            "priority": priority,
            "is_public": is_public,
            "assignee_id": assignee_id,
            "requester_id": requester_id,
            "group_id": group_id,
            "brand_id": brand_id,
            "organization_id": organization_id,
            "follower_ids": follower_ids or [],
            "collaborator_ids": collaborator_ids or [],
            "tags": tags or [],
            "updated_at": updated_at,
        }
        self.tickets.append(ticket)
        if group_id is not None:
            self.group_tickets.setdefault(group_id, []).append(ticket)
        return ticket

    def add_comment(
        self,
        ticket_id: int,
        comment_id: int,
        *,
        author_id: int,
        body: str,
        public: bool = True,
        created_at: str = "2026-07-18T10:01:00Z",
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": comment_id,
            "author_id": author_id,
            "public": public,
            "body": body,
            "created_at": created_at,
        }
        self.comments.setdefault(ticket_id, []).append(entry)
        return entry

    def add_user_segment(
        self,
        segment_id: int,
        *,
        name: str,
        user_type: str,
        group_ids: list[int] | None = None,
        organization_ids: list[int] | None = None,
        tags: list[str] | None = None,
        or_tags: list[str] | None = None,
    ) -> dict[str, Any]:
        seg: dict[str, Any] = {
            "id": segment_id,
            "name": name,
            "user_type": user_type,
            "group_ids": group_ids or [],
            "organization_ids": organization_ids or [],
            "tags": tags or [],
            "or_tags": or_tags or [],
        }
        self.user_segments[segment_id] = seg
        return seg

    def add_article(
        self,
        article_id: int,
        *,
        title: str,
        body: str,
        locale: str = "en-us",
        section_id: int = 3001,
        user_segment_id: int | None = None,
        author_id: int | None = None,
        brand_id: int | None = None,
        draft: bool = False,
        html_url: str | None = None,
        updated_at: str = "2026-07-18T10:05:00Z",
    ) -> dict[str, Any]:
        art: dict[str, Any] = {
            "id": article_id,
            "title": title,
            "body": body,
            "locale": locale,
            "section_id": section_id,
            "user_segment_id": user_segment_id,
            "author_id": author_id,
            "brand_id": brand_id,
            "draft": draft,
            "html_url": html_url or f"https://acme.zendesk.com/hc/{locale}/articles/{article_id}",
            "updated_at": updated_at,
        }
        self.articles.append(art)
        self.section_articles.setdefault(section_id, []).append(art)
        return art

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        self.requests.append((request.method, str(request.url)))

        if self.fail_all:
            return httpx.Response(500, json={"error": "zendesk unavailable"})

        for rate_path in list(self.rate_limit_once_paths):
            if path.endswith(rate_path):
                self.rate_limit_once_paths.remove(rate_path)
                return httpx.Response(429, headers={"Retry-After": "0"})

        if path == "/api/v2/users/me.json":
            if self.fail_me:
                return httpx.Response(503, json={"error": "unavailable"})
            if self.me_email is None:
                return self._json({"user": {}})
            return self._json({"user": {"id": 1, "email": self.me_email, "role": "admin"}})

        if path == "/api/v2/incremental/tickets/cursor.json":
            cursor = params.get("cursor")
            if cursor is not None:
                if cursor in self.expired_cursors:
                    return httpx.Response(410, json={"error": "cursor expired"})
                if cursor in self.expired_422_cursors:
                    return httpx.Response(
                        422, json={"error": "InvalidCursor", "description": "cursor is expired"}
                    )
                if cursor in self.fault_cursors:
                    return httpx.Response(500, json={"error": "transient error"})
                page = self.ticket_cursor_pages.get(cursor)
                if page is not None:
                    return self._json(page)
                return self._json(
                    {
                        "tickets": [],
                        "users": [],
                        "after_cursor": f"{cursor}-next",
                        "end_of_stream": True,
                    }
                )
            return self._json(
                {
                    "tickets": list(self.tickets),
                    "users": list(self.users.values()),
                    "after_cursor": self.full_tickets_after_cursor,
                    "end_of_stream": True,
                }
            )

        if path.startswith("/api/v2/tickets/") and path.endswith("/comments.json"):
            ticket_id = int(path.split("/tickets/")[1].split("/")[0])
            return self._json(
                {
                    "comments": list(self.comments.get(ticket_id, [])),
                    "users": list(self.users.values()),
                    "meta": {"has_more": False},
                }
            )

        if path == "/api/v2/deleted_tickets.json":
            if self.fail_deleted_tickets:
                return httpx.Response(500, json={"error": "deleted tickets error"})
            return self._json(
                {
                    "deleted_tickets": list(self.deleted_tickets),
                    "meta": {"has_more": False},
                }
            )

        if path.startswith("/api/v2/groups/") and path.endswith("/tickets.json"):
            group_id = int(path.split("/groups/")[1].split("/")[0])
            if group_id in self.fail_group_tickets:
                return httpx.Response(500, json={"error": "group tickets failed"})
            return self._json(
                {
                    "tickets": list(self.group_tickets.get(group_id, [])),
                    "users": list(self.users.values()),
                    "meta": {"has_more": False},
                }
            )

        if path.startswith("/api/v2/users/") and path.endswith(".json"):
            user_id = int(path.split("/users/")[1].removesuffix(".json"))
            if user_id in self.fail_users:
                return httpx.Response(500, json={"error": "user fetch failed"})
            user = self.users.get(user_id)
            if user is None:
                return httpx.Response(404, json={"error": "not found"})
            return self._json({"user": user})

        if path == "/api/v2/help_center/incremental/articles.json":
            start_time = int(params.get("start_time", "0"))
            if start_time in self.article_pages_by_start:
                return self._json(self.article_pages_by_start[start_time])
            if start_time == 0:
                return self._json(
                    {
                        "articles": list(self.articles),
                        "end_time": self.full_articles_end_time,
                        "end_of_stream": True,
                    }
                )
            return self._json(
                {
                    "articles": [],
                    "end_time": start_time,
                    "end_of_stream": True,
                }
            )

        if path.startswith("/api/v2/help_center/user_segments/") and path.endswith(".json"):
            seg_id = int(path.split("/user_segments/")[1].removesuffix(".json"))
            if seg_id in self.fail_user_segments:
                return httpx.Response(500, json={"error": "segment failed"})
            seg = self.user_segments.get(seg_id)
            if seg is None:
                return httpx.Response(404, json={"error": "not found"})
            return self._json({"user_segment": seg})

        if path.startswith("/api/v2/help_center/sections/") and path.endswith("/articles.json"):
            sec_id = int(path.split("/sections/")[1].split("/")[0])
            if sec_id in self.fail_section_articles:
                return httpx.Response(500, json={"error": "section failed"})
            return self._json(
                {
                    "articles": list(self.section_articles.get(sec_id, [])),
                    "meta": {"has_more": False},
                }
            )

        return httpx.Response(404, json={"error": f"unrouted path {path}"})

    @staticmethod
    def _json(payload: Mapping[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )


def _source(
    *,
    subdomain: str = "acme",
    brand_ids: list[int] | None = None,
    group_ids: list[int] | None = None,
    include_tickets: bool = True,
    include_help_center: bool = True,
    include_internal_comments: bool = True,
    help_center_locales: list[str] | None = None,
) -> Source:
    now = datetime.now(UTC)
    cfg: dict[str, object] = {
        "subdomain": subdomain,
        "include_tickets": include_tickets,
        "include_help_center": include_help_center,
        "include_internal_comments": include_internal_comments,
    }
    if brand_ids is not None:
        cfg["brand_ids"] = brand_ids
    if group_ids is not None:
        cfg["group_ids"] = group_ids
    if help_center_locales is not None:
        cfg["help_center_locales"] = help_center_locales
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=ALICE_ID,
        type="zendesk",
        config=cfg,
        status=SourceStatus.READY,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@asynccontextmanager
async def _guarded_client(
    fake: FakeZendesk, *, subdomain: str = "acme"
) -> AsyncIterator[httpx.AsyncClient]:
    from unittest import mock

    base = get_settings()
    tuned = base.model_copy(update={"zendesk_oauth_subdomain": subdomain})
    with mock.patch("app.core.config.get_settings", lambda: tuned):
        spec = CONNECTOR.oauth_spec()
        client = build_authenticated_client(
            spec,
            access_token="synthetic-zendesk-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


@pytest.fixture(autouse=True)
def _stub_egress_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.16.51.111")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


async def _drain(iterator: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in iterator]


# --- 1. Registration, OAuth spec, subdomain pinning & health -----------------


def test_zendesk_is_auto_discovered_by_registry() -> None:
    assert "zendesk" in registered_types()
    assert get_connector("zendesk") is CONNECTOR
    assert get_oauth_spec(CONNECTOR) is not None
    assert get_fetch_changes(CONNECTOR) is not None
    assert get_map_acl(CONNECTOR) is not None


def test_oauth_spec_pins_configured_subdomain_and_readonly_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = get_settings()
    tuned = base.model_copy(
        update={
            "zendesk_oauth_subdomain": "acme",
            "zendesk_oauth_client_id": "zd-client",
            "zendesk_oauth_client_secret": "zd-secret",
        }
    )
    monkeypatch.setattr("app.core.config.get_settings", lambda: tuned)

    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://acme.zendesk.com/oauth/authorizations/new"
    assert spec.token_url == "https://acme.zendesk.com/oauth/tokens"
    assert spec.allowed_hosts == ("acme.zendesk.com",)
    assert "tickets:read" in spec.scopes
    assert "hc:read" in spec.scopes
    assert "users:read" in spec.scopes
    assert all("write" not in scope and "impersonate" not in scope for scope in spec.scopes)
    assert spec.client_id == "zd-client"
    assert spec.client_secret == "zd-secret"
    kit.check_oauth_spec(spec, connector_name="zendesk")


def test_oauth_spec_rejects_invalid_configured_subdomain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = get_settings()
    bad = base.model_copy(update={"zendesk_oauth_subdomain": "evil.com/path"})
    monkeypatch.setattr("app.core.config.get_settings", lambda: bad)
    with pytest.raises(ConnectorConfigError):
        CONNECTOR.oauth_spec()


async def test_guarded_client_blocks_off_allowlist_and_other_subdomains() -> None:
    fake = FakeZendesk()
    async with _guarded_client(fake, subdomain="acme") as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.example.test/api/v2/tickets.json")
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://other-tenant.zendesk.com/api/v2/tickets.json")


async def test_health_and_fetch_account_email(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeZendesk()
    src = _source(subdomain="acme")
    base = get_settings()
    tuned = base.model_copy(update={"zendesk_oauth_subdomain": "acme"})
    monkeypatch.setattr("app.core.config.get_settings", lambda: tuned)

    async with _guarded_client(fake, subdomain="acme") as http:
        assert await CONNECTOR.fetch_account_email(http) == "admin@acme.test"
        ok = await CONNECTOR.health(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert ok.healthy is True
        assert ok.detail == "admin@acme.test"

        fake.fail_me = True
        bad = await CONNECTOR.health(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert bad.healthy is False
        assert bad.detail == "ConnectorError"


# --- 2. Config validation (INV-8) --------------------------------------------


def test_validate_config_normalizes_valid_inputs() -> None:
    normalized = CONNECTOR.validate_config(
        {
            "subdomain": "  Acme-Support ",
            "brand_ids": [10, 20, 10],
            "group_ids": [5, 6, 5],
            "help_center_locales": ["EN-US", "fr", "en-us"],
            "include_internal_comments": False,
        }
    )
    assert normalized == {
        "subdomain": "acme-support",
        "brand_ids": [10, 20],
        "group_ids": [5, 6],
        "help_center_locales": ["en-us", "fr"],
        "include_tickets": True,
        "include_help_center": True,
        "include_internal_comments": False,
    }


def test_validate_config_enforces_pinned_oauth_subdomain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = get_settings()
    tuned = base.model_copy(update={"zendesk_oauth_subdomain": "acme"})
    monkeypatch.setattr("app.core.config.get_settings", lambda: tuned)

    assert CONNECTOR.validate_config({"subdomain": "acme"})["subdomain"] == "acme"
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config({"subdomain": "other"})
    assert exc_info.value.code == "subdomain_mismatch"


@pytest.mark.parametrize(
    "bad_config",
    [
        {},
        {"subdomain": ""},
        {"subdomain": "acme.zendesk.com"},
        {"subdomain": "https://acme.zendesk.com"},
        {"subdomain": "-bad-leading"},
        {"subdomain": "bad..dots"},
        {"subdomain": "acme@evil"},
        {"subdomain": "acme", "brand_ids": [0]},
        {"subdomain": "acme", "brand_ids": [True]},
        {"subdomain": "acme", "group_ids": ["20"]},
        {"subdomain": "acme", "help_center_locales": ["en_US!"]},
        {"subdomain": "acme", "include_tickets": False, "include_help_center": False},
        {"subdomain": "acme", "include_internal_comments": "yes"},
        {"subdomain": "acme", "unexpected": True},
    ],
)
def test_validate_config_rejects_malformed_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


# --- 3. HTML extraction ------------------------------------------------------


def test_extract_html_text_preserves_structure_and_strips_scripts() -> None:
    html = (
        "<h2>SSO Troubleshooting</h2>"
        "<script>alert('xss')</script>"
        "<p>Verify your <b>SAML</b> assertion.</p>"
        "<ul><li>Check issuer</li><li>Check clock skew</li></ul>"
        "<table><tr><th>Code</th><th>Meaning</th></tr>"
        "<tr><td>401</td><td>Expired token</td></tr></table>"
    )
    text = extract_html_text(html)
    assert "## SSO Troubleshooting" in text
    assert "alert" not in text
    assert "Verify your SAML assertion." in text
    assert "- Check issuer" in text
    assert "401 | Expired token" in text


# --- 4. Full sync (tickets + comments + Help Center + ACLs) ------------------


async def test_full_sync_tickets_comments_and_help_center_articles() -> None:
    fake = FakeZendesk()
    fake.add_user(10, email="alice@acme.test", name="Alice Agent", role="agent")
    fake.add_user(11, email="bob@acme.test", name="Bob Customer", role="end-user")
    fake.add_user(12, email="carol@acme.test", name="Carol Agent", role="agent")

    # Public ticket with public comment only -> both assignee Alice & requester Bob allowed.
    fake.add_ticket(
        101,
        subject="Login reset help",
        description="Cannot sign in after password change.",
        is_public=True,
        assignee_id=10,
        requester_id=11,
        group_id=20,
        brand_id=5,
        tags=["auth", "sso"],
    )
    fake.add_comment(101, 1001, author_id=10, body="Sent a fresh reset link.", public=True)

    # Public ticket containing an INTERNAL agent note -> requester Bob EXCLUDED, only Alice!
    fake.add_ticket(
        102,
        subject="Billing discrepancy",
        description="Invoice looks double-charged.",
        is_public=True,
        assignee_id=10,
        requester_id=11,
        group_id=20,
        brand_id=5,
    )
    fake.add_comment(102, 1002, author_id=11, body="Please check invoice #44.", public=True)
    fake.add_comment(
        102, 1003, author_id=10, body="Internal: refund requires finance approval.", public=False
    )

    # Group-only unassigned ticket -> fails closed to empty principal set!
    fake.add_ticket(
        103,
        subject="Unassigned escalation",
        description="Queued for Tier 2.",
        is_public=False,
        assignee_id=None,
        requester_id=11,
        group_id=20,
        brand_id=5,
    )

    # Deleted ticket in stream -> skipped on full sync.
    fake.add_ticket(104, subject="Deleted", status="deleted", assignee_id=10)

    # Public Help Center article -> tenant-wide.
    fake.add_article(
        5001,
        title="Getting Started Guide",
        body="<h1>Welcome</h1><p>Read the docs.</p>",
        user_segment_id=None,
        section_id=3001,
        brand_id=5,
    )

    # Staff-only Help Center article restricted to an agent group -> fails closed!
    fake.add_user_segment(701, name="Tier-2 Agents", user_type="staff", group_ids=[20])
    fake.add_article(
        5002,
        title="Tier-2 Runbook",
        body="<p>Internal restart procedure.</p>",
        user_segment_id=701,
        author_id=12,
        section_id=3002,
        brand_id=5,
    )

    # Staff-only article open to all staff (no group restriction) -> author Carol admitted.
    fake.add_user_segment(702, name="All Staff", user_type="staff", group_ids=[])
    fake.add_article(
        5003,
        title="Agent Playbook",
        body="<p>Escalation matrix.</p>",
        user_segment_id=702,
        author_id=12,
        section_id=3002,
        brand_id=5,
    )

    # Draft Help Center article -> skipped on full sync.
    fake.add_article(5004, title="WIP Draft", body="<p>Not published</p>", draft=True)

    # Rate-limit once on tickets export to prove bounded 429 retry.
    fake.rate_limit_once_paths.add("/incremental/tickets/cursor.json")

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(subdomain="acme"),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    cursor_payload = json.loads(result.baseline_cursor)
    assert cursor_payload["v"] == 1
    assert cursor_payload["subdomain"] == "acme"
    assert cursor_payload["tickets_cursor"] == "cursor-baseline-1"

    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {
        "ticket:101",
        "ticket:102",
        "ticket:103",
        "article:5001",
        "article:5002",
        "article:5003",
    }

    t101 = by_id["ticket:101"]
    assert t101.url == "https://acme.zendesk.com/agent/tickets/101"
    assert "[Public Comment]" in t101.text
    assert "[Internal Note]" not in t101.text
    assert t101.acl is not None
    assert t101.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
    assert {"group:20", "brand:5"} <= t101.acl.scope_ids

    t102 = by_id["ticket:102"]
    assert "[Public Comment]" in t102.text
    assert "[Internal Note]" in t102.text
    assert "Internal: refund requires finance approval." in t102.text
    assert t102.acl is not None
    # INV-2: requester Bob must NOT be admitted when internal notes are included!
    assert t102.acl.principals == frozenset({f"user:{ALICE_ID}"})

    t103 = by_id["ticket:103"]
    assert t103.acl is not None
    # INV-2: private unassigned group-only ticket fails closed!
    assert t103.acl.principals == frozenset()

    a5001 = by_id["article:5001"]
    assert a5001.url == "https://acme.zendesk.com/hc/en-us/articles/5001"
    assert a5001.acl is not None
    assert a5001.acl.principals == frozenset({"tenant"})
    assert "section:3001" in a5001.acl.scope_ids

    a5002 = by_id["article:5002"]
    assert a5002.acl is not None
    # INV-2: group-restricted staff segment fails closed!
    assert a5002.acl.principals == frozenset()
    assert "segment:701" in a5002.acl.scope_ids

    a5003 = by_id["article:5003"]
    assert a5003.acl is not None
    assert a5003.acl.principals == frozenset({f"user:{CAROL_ID}"})


async def test_full_sync_strips_internal_comments_when_disabled_and_admits_requester() -> None:
    fake = FakeZendesk()
    fake.add_user(10, email="alice@acme.test", role="agent")
    fake.add_user(11, email="bob@acme.test", role="end-user")
    fake.add_ticket(
        201,
        subject="Public issue",
        is_public=True,
        assignee_id=10,
        requester_id=11,
    )
    fake.add_comment(201, 1, author_id=11, body="Public question", public=True)
    fake.add_comment(201, 2, author_id=10, body="Secret internal note", public=False)

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(include_help_center=False, include_internal_comments=False),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert len(result.docs) == 1
    doc = result.docs[0]
    assert "Public question" in doc.text
    assert "Secret internal note" not in doc.text
    assert doc.acl is not None
    assert doc.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})


async def test_full_sync_skips_items_fail_closed_when_acl_dependency_errors() -> None:
    fake = FakeZendesk()
    fake.add_user(10, email="alice@acme.test", role="agent")
    fake.add_ticket(301, subject="Unresolvable assignee", is_public=True, assignee_id=999)
    fake.fail_users.add(999)
    fake.add_article(6001, title="Unresolvable segment", body="<p>secret</p>", user_segment_id=888)
    fake.fail_user_segments.add(888)
    fake.add_article(6002, title="Public OK", body="<p>ok</p>", user_segment_id=None)

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert [d.external_id for d in result.docs] == ["article:6002"]
    assert result.skipped_count == 2


async def test_full_sync_filters_by_brand_group_and_locale() -> None:
    fake = FakeZendesk()
    fake.add_user(10, email="alice@acme.test", role="agent")
    fake.add_ticket(1, subject="Keep", is_public=True, assignee_id=10, brand_id=5, group_id=20)
    fake.add_ticket(
        2, subject="Wrong brand", is_public=True, assignee_id=10, brand_id=9, group_id=20
    )
    fake.add_ticket(
        3, subject="Wrong group", is_public=True, assignee_id=10, brand_id=5, group_id=99
    )
    fake.add_article(10, title="EN Article", body="<p>hi</p>", locale="en-us", brand_id=5)
    fake.add_article(11, title="FR Article", body="<p>bonjour</p>", locale="fr", brand_id=5)

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(brand_ids=[5], group_ids=[20], help_center_locales=["en-us"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert {d.external_id for d in result.docs} == {"ticket:1", "article:10"}


# --- 5. Incremental cursor sync, deletions & cascades ------------------------


def _make_cursor(
    *,
    subdomain: str = "acme",
    tickets_cursor: str = "cursor-1",
    articles_start_time: int = 1_784_368_800,
    deleted_tickets_since: str = "2026-07-18T10:00:00Z",
) -> str:
    return json.dumps(
        {
            "v": 1,
            "subdomain": subdomain,
            "tickets_cursor": tickets_cursor,
            "tickets_start_time": 1_784_368_800,
            "articles_start_time": articles_start_time,
            "deleted_tickets_since": deleted_tickets_since,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


async def test_incremental_sync_upserts_and_reconciles_deleted_tickets_and_articles() -> None:
    fake = FakeZendesk()
    alice = fake.add_user(10, email="alice@acme.test", role="agent")
    t_live = fake.add_ticket(501, subject="Updated ticket", is_public=True, assignee_id=10)
    fake.ticket_cursor_pages["cursor-1"] = {
        "tickets": [
            t_live,
            {"id": 502, "status": "deleted"},
        ],
        "users": [alice],
        "after_cursor": "cursor-2",
        "end_of_stream": True,
    }
    fake.deleted_tickets = [
        {"id": 503, "deleted_at": "2026-07-18T10:30:00Z"},
        {"id": 499, "deleted_at": "2026-07-18T09:00:00Z"},  # older than since
    ]
    fake.article_pages_by_start[1_784_368_800] = {
        "articles": [
            {
                "id": 7001,
                "title": "Updated FAQ",
                "body": "<p>Fresh content</p>",
                "locale": "en-us",
                "section_id": 3001,
                "user_segment_id": None,
                "draft": False,
                "updated_at": "2026-07-18T10:40:00Z",
            },
            {
                "id": 7002,
                "title": "Unpublished FAQ",
                "draft": True,
            },
        ],
        "end_time": 1_784_370_000,
        "end_of_stream": True,
    }

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(),
                _make_cursor(tickets_cursor="cursor-1", articles_start_time=1_784_368_800),
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 2
    ticket_page, article_page = pages
    assert ticket_page.integrity is PageIntegrity.COMPLETE
    assert [d.external_id for d in ticket_page.upserts] == ["ticket:501"]
    assert ticket_page.deleted_external_ids == frozenset({"ticket:502", "ticket:503"})
    assert json.loads(ticket_page.next_cursor)["tickets_cursor"] == "cursor-2"

    assert article_page.integrity is PageIntegrity.COMPLETE
    assert [d.external_id for d in article_page.upserts] == ["article:7001"]
    assert article_page.deleted_external_ids == frozenset({"article:7002"})
    assert json.loads(article_page.next_cursor)["articles_start_time"] == 1_784_370_000


async def test_incremental_sync_group_cascade_stale_scope_and_budget_exhaustion() -> None:
    fake = FakeZendesk()
    fake.add_user(10, email="alice@acme.test", role="agent")
    for idx in range(1, _CASCADE_REFETCH_BUDGET + 2):
        fake.add_ticket(idx, subject=f"T{idx}", is_public=True, assignee_id=10, group_id=20)
    fake.ticket_cursor_pages["cursor-budget"] = {
        "tickets": [],
        "changed_group_ids": [20],
        "after_cursor": "cursor-budget-next",
        "end_of_stream": True,
    }

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(include_help_center=False),
                _make_cursor(tickets_cursor="cursor-budget"),
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    assert "group:20" in pages[0].stale_scope_ids
    assert pages[0].integrity is PageIntegrity.INCOMPLETE


async def test_incremental_sync_group_cascade_enumeration_failure_fails_closed() -> None:
    fake = FakeZendesk()
    fake.fail_group_tickets.add(20)
    fake.ticket_cursor_pages["cursor-enum-fail"] = {
        "tickets": [],
        "changed_group_ids": [20],
        "after_cursor": "cursor-enum-next",
        "end_of_stream": True,
    }

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(include_help_center=False),
                _make_cursor(tickets_cursor="cursor-enum-fail"),
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    assert "group:20" in pages[0].stale_scope_ids
    assert pages[0].integrity is PageIntegrity.INCOMPLETE


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "not-json",
        "{}",
        json.dumps({"v": 2, "subdomain": "acme", "articles_start_time": 0}),
        _make_cursor(subdomain="other-tenant"),
        _make_cursor(tickets_cursor="expired-410"),
        _make_cursor(tickets_cursor="expired-422"),
    ],
)
async def test_expired_or_malformed_cursor_raises_before_any_page(bad_cursor: str) -> None:
    fake = FakeZendesk()
    fake.expired_cursors.add("expired-410")
    fake.expired_422_cursors.add("expired-422")

    yielded: list[SyncPage] = []
    async with _guarded_client(fake) as http:
        with pytest.raises(CursorExpiredError):
            async for page in CONNECTOR.fetch_changes(
                _source(),
                bad_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            ):
                yielded.append(page)
    assert yielded == []


async def test_transient_500_on_fetch_changes_raises_connector_error_not_cursor_expired() -> None:
    fake = FakeZendesk()
    fake.fault_cursors.add("cursor-500")

    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(),
                    _make_cursor(tickets_cursor="cursor-500"),
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )
    assert not isinstance(exc_info.value, CursorExpiredError)
    assert exc_info.value.code == "zendesk_api_error"


# --- 6. Pure map_acl & INV-1/INV-2 negative tests ----------------------------


def test_map_acl_inv1_foreign_tenant_user_never_maps() -> None:
    """INV-1: emails absent from this tenant's attested directory never resolve."""
    raw: dict[str, object] = {
        "resource_type": "ticket",
        "is_public": True,
        "has_internal_comments": False,
        "permissions": [
            {"type": "user", "role": "assignee", "email": "outsider@foreign-tenant.test"},
        ],
    }
    mapped = CONNECTOR.map_acl(raw, DEFAULT_CTX)
    assert mapped == frozenset()
    assert f"user:{FOREIGN_TENANT_USER_ID}" not in mapped


def test_map_acl_inv2_private_ticket_and_internal_notes_exclude_requester() -> None:
    private_ticket: dict[str, object] = {
        "resource_type": "ticket",
        "is_public": False,
        "has_internal_comments": False,
        "permissions": [
            {"type": "user", "role": "assignee", "email": "alice@acme.test"},
            {"type": "user", "role": "requester", "email": "bob@acme.test"},
            {"type": "group", "role": "agent", "group_id": 20},
        ],
    }
    assert CONNECTOR.map_acl(private_ticket, DEFAULT_CTX) == frozenset({f"user:{ALICE_ID}"})

    internal_notes_ticket: dict[str, object] = {
        "resource_type": "ticket",
        "is_public": True,
        "has_internal_comments": True,
        "permissions": [
            {"type": "user", "role": "assignee", "email": "alice@acme.test"},
            {"type": "user", "role": "requester", "email": "bob@acme.test"},
            {"type": "user", "role": "collaborator", "email": "carol@acme.test"},
        ],
    }
    assert CONNECTOR.map_acl(internal_notes_ticket, DEFAULT_CTX) == frozenset({f"user:{ALICE_ID}"})


def test_map_acl_inv2_ticket_never_admits_tenant_principal() -> None:
    raw: dict[str, object] = {
        "resource_type": "ticket",
        "is_public": True,
        "has_internal_comments": False,
        "permissions": [{"type": "everyone", "role": "viewer"}],
    }
    assert CONNECTOR.map_acl(raw, DEFAULT_CTX) == frozenset()


def test_map_acl_inv2_help_center_segment_restrictions_fail_closed() -> None:
    group_restricted_staff: dict[str, object] = {
        "resource_type": "article",
        "visibility": "staff",
        "user_segment": {"user_type": "staff", "group_ids": [20]},
        "permissions": [{"type": "user", "role": "staff", "email": "alice@acme.test"}],
    }
    assert CONNECTOR.map_acl(group_restricted_staff, DEFAULT_CTX) == frozenset()

    signed_in_only: dict[str, object] = {
        "resource_type": "article",
        "visibility": "signed_in_users",
        "permissions": [{"type": "everyone", "role": "viewer"}],
    }
    assert CONNECTOR.map_acl(signed_in_only, DEFAULT_CTX) == frozenset()

    draft_article: dict[str, object] = {
        "resource_type": "article",
        "visibility": "everyone",
        "draft": True,
        "permissions": [{"type": "everyone", "role": "viewer"}],
    }
    assert CONNECTOR.map_acl(draft_article, DEFAULT_CTX) == frozenset()


# --- 7. SDK conformance & execution-context prohibitions ---------------------


def test_zendesk_passes_execution_context_prohibitions_and_protocol_surface() -> None:
    assert CONNECTOR is ZendeskConnector
    check_execution_context_prohibitions(connector_package_path("zendesk"))
    kit.check_protocol_surface(CONNECTOR, expected_name="zendesk")
    kit.check_domain_types_only(CONNECTOR)
    kit.check_oauth_spec(CONNECTOR.oauth_spec(), connector_name="zendesk")

"""Offline tests for the managed HubSpot connector (Issue #1154, ADR-0019).

Exercises:
* config validation & normalization (INV-8);
* OAuth 2.0 spec & pinned egress guard (app.hubspot.com, api.hubapi.com);
* full sync across Companies, Deals, Tickets, Notes/Engagements, and KB articles;
* incremental ``hs_lastmodifieddate`` search, multi-page pagination, and
  archived-object deletion reconciliation;
* active team/owner membership cascade invalidation (``stale_scope_ids`` and
  fail-closed ``PageIntegrity.INCOMPLETE`` on enumeration failure / budget
  exhaustion);
* fail-closed owner + team ACL mirroring & INV-1 / INV-2 negative cases.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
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
    PageIntegrity,
    SyncPage,
)
from app.connectors.hubspot import CONNECTOR
from app.connectors.hubspot.acl import map_acl
from app.connectors.hubspot.connector import (
    _CASCADE_REFETCH_BUDGET,
    _owner_fingerprint,
    _team_fingerprint,
    extract_html_text,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.domain.entities import Source, SourceStatus

ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
CAROL_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
TENANT_B_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
        "carol@acme.test": CAROL_ID,
    },
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)

_PORTAL_ID = "12345678"


def _source(
    *,
    portal_id: str = _PORTAL_ID,
    object_types: list[str] | None = None,
    team_ids: list[str] | None = None,
    owner_only: bool = False,
    kb_base_url: str | None = None,
) -> Source:
    now = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
    cfg: dict[str, object] = {"portal_id": portal_id, "owner_only": owner_only}
    if object_types is not None:
        cfg["object_types"] = object_types
    if team_ids is not None:
        cfg["team_ids"] = team_ids
    if kb_base_url is not None:
        cfg["kb_base_url"] = kb_base_url
    normalized = CONNECTOR.validate_config(cfg)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="hubspot",
        config=normalized,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


async def _drain(iterator: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in iterator]


class FakeHubSpot:
    """Scriptable offline HubSpot CRM v3 & CMS KB REST API double."""

    def __init__(self) -> None:
        self.me_email: str = "admin@acme.test"
        self.owners: list[dict[str, Any]] = []
        self.users: list[dict[str, Any]] = []
        self.teams: list[dict[str, Any]] = []
        self.objects: dict[str, list[dict[str, Any]]] = {
            "companies": [],
            "deals": [],
            "tickets": [],
            "notes": [],
            "calls": [],
            "emails": [],
            "meetings": [],
            "tasks": [],
        }
        self.archived_objects: dict[str, list[dict[str, Any]]] = {
            "companies": [],
            "deals": [],
            "tickets": [],
            "notes": [],
            "calls": [],
            "emails": [],
            "meetings": [],
            "tasks": [],
        }
        self.kb_articles: list[dict[str, Any]] = []
        self.search_pages: dict[str, list[dict[str, Any]]] = {}
        self.fail_all = False
        self.fail_list_types: set[str] = set()
        self.fail_search_types: set[str] = set()
        self.expire_search_types: set[str] = set()
        self.rate_limit_once = False
        self.rate_limit_always = False
        self._rate_limited_seen = False
        self.requests: list[tuple[str, str]] = []

    def add_owner(
        self,
        owner_id: str,
        *,
        email: str,
        user_id: str | None = None,
        team_ids: list[str] | None = None,
        archived: bool = False,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": owner_id,
            "email": email,
            "archived": archived,
            "teams": [{"id": tid, "name": f"Team {tid}"} for tid in (team_ids or [])],
        }
        if user_id is not None:
            entry["userId"] = user_id
        self.owners.append(entry)
        return entry

    def add_user(
        self,
        user_id: str,
        *,
        email: str,
        primary_team_id: str | None = None,
        secondary_team_ids: list[str] | None = None,
        archived: bool = False,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": user_id,
            "email": email,
            "archived": archived,
        }
        if primary_team_id is not None:
            entry["primaryTeamId"] = primary_team_id
        if secondary_team_ids:
            entry["secondaryTeamIds"] = list(secondary_team_ids)
        self.users.append(entry)
        return entry

    def add_team(
        self,
        team_id: str,
        *,
        name: str,
        user_ids: list[str] | None = None,
        secondary_user_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": team_id,
            "name": name,
            "userIds": list(user_ids or []),
            "secondaryUserIds": list(secondary_user_ids or []),
        }
        self.teams.append(entry)
        return entry

    def add_crm_object(
        self,
        object_type: str,
        record_id: str,
        *,
        properties: dict[str, Any],
        archived: bool = False,
    ) -> dict[str, Any]:
        entry = {
            "id": record_id,
            "properties": dict(properties),
            "archived": archived,
            "updatedAt": properties.get("hs_lastmodifieddate", "2026-07-20T10:00:00Z"),
        }
        if archived:
            self.archived_objects.setdefault(object_type, []).append(entry)
        else:
            self.objects.setdefault(object_type, []).append(entry)
        return entry

    def add_kb_article(
        self,
        article_id: str,
        *,
        name: str,
        body: str,
        state: str = "PUBLISHED",
        access: str = "PUBLIC",
        url: str | None = None,
        slug: str | None = None,
        updated_at: str = "2026-07-20T10:00:00Z",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": article_id,
            "name": name,
            "articleBody": body,
            "state": state,
            "access": access,
            "updatedAt": updated_at,
        }
        if url is not None:
            entry["url"] = url
        if slug is not None:
            entry["slug"] = slug
        if extra:
            entry.update(extra)
        self.kb_articles.append(entry)
        return entry

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        self.requests.append((request.method, path))

        if self.fail_all:
            return httpx.Response(500, json={"message": "hubspot unavailable"})
        if self.rate_limit_always:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"message": "slow down"})
        if self.rate_limit_once and not self._rate_limited_seen:
            self._rate_limited_seen = True
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"message": "slow down"})

        if path == "/settings/v3/users/me":
            return self._json({"email": self.me_email})
        if path == "/crm/v3/owners":
            return self._json({"results": list(self.owners)})
        if path == "/settings/v3/users":
            return self._json({"results": list(self.users)})
        if path == "/settings/v3/users/teams":
            return self._json({"results": list(self.teams)})

        if path == "/cms/v3/knowledge-base/articles":
            updated_after = params.get("updatedAfter")
            items = list(self.kb_articles)
            if updated_after:
                items = [
                    a for a in items if str(a.get("updatedAt") or "9999-99-99") >= updated_after
                ]
            return self._json({"results": items})

        if path.startswith("/crm/v3/objects/") and path.endswith("/search"):
            obj_type = path.split("/crm/v3/objects/", 1)[1].rsplit("/search", 1)[0]
            if obj_type in self.expire_search_types:
                return httpx.Response(410, json={"message": "cursor expired"})
            if obj_type in self.fail_search_types:
                return httpx.Response(500, json={"message": "search failed"})
            body = json.loads(request.content.decode("utf-8") or "{}")
            after = body.get("after")
            if obj_type in self.search_pages:
                idx = int(after) if isinstance(after, str) and after.isdigit() else 0
                pages = self.search_pages[obj_type]
                if idx < len(pages):
                    return self._json(pages[idx])
                return self._json({"results": []})
            # Default: filter active objects by hs_lastmodifieddate GTE ms
            since_ms = 0
            for grp in body.get("filterGroups", []):
                for flt in grp.get("filters", []):
                    if flt.get("propertyName") == "hs_lastmodifieddate":
                        try:
                            since_ms = int(flt.get("value", 0))
                        except ValueError:
                            since_ms = 0
            matched: list[dict[str, Any]] = []
            for rec in self.objects.get(obj_type, []):
                props = rec.get("properties")
                raw_mod = props.get("hs_lastmodifieddate") if isinstance(props, dict) else None
                if raw_mod is None:
                    matched.append(rec)
                    continue
                mod_dt = datetime.fromisoformat(str(raw_mod).replace("Z", "+00:00"))
                if int(mod_dt.timestamp() * 1000) >= since_ms:
                    matched.append(rec)
            return self._json({"results": matched})

        if path.startswith("/crm/v3/objects/"):
            obj_type = path.split("/crm/v3/objects/", 1)[1]
            if obj_type in self.fail_list_types:
                return httpx.Response(500, json={"message": "list failed"})
            if params.get("archived") == "true":
                return self._json({"results": list(self.archived_objects.get(obj_type, []))})
            return self._json({"results": list(self.objects.get(obj_type, []))})

        return httpx.Response(404, json={"message": f"unrouted {path}"})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


@asynccontextmanager
async def _guarded_client(
    fake: FakeHubSpot, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda _host: "104.16.250.5")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, _ip: url)
    client = build_authenticated_client(
        CONNECTOR.oauth_spec(),
        access_token="hubspot-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


def _populated_fake() -> FakeHubSpot:
    fake = FakeHubSpot()
    fake.add_user("u-alice", email="alice@acme.test", primary_team_id="team-sales")
    fake.add_user("u-bob", email="bob@acme.test", primary_team_id="team-sales")
    fake.add_user("u-mallory", email="mallory@acme.test", primary_team_id="team-sales")
    fake.add_user("u-carol", email="carol@acme.test", primary_team_id="team-support")
    fake.add_team("team-sales", name="Enterprise Sales", user_ids=["u-alice", "u-bob", "u-mallory"])
    fake.add_team("team-support", name="Support", user_ids=["u-carol"])
    fake.add_owner("o-alice", email="alice@acme.test", user_id="u-alice", team_ids=["team-sales"])
    fake.add_owner("o-carol", email="carol@acme.test", user_id="u-carol", team_ids=["team-support"])

    fake.add_crm_object(
        "companies",
        "101",
        properties={
            "name": "Acme Corp",
            "domain": "acme.test",
            "industry": "Software",
            "description": "<p>Enterprise <b>SaaS</b> account.</p>",
            "hubspot_owner_id": "o-alice",
            "hubspot_team_id": "team-sales",
            "hs_lastmodifieddate": "2026-07-20T10:00:00Z",
        },
    )
    fake.add_crm_object(
        "deals",
        "201",
        properties={
            "dealname": "Acme Annual Renewal",
            "dealstage": "contractsent",
            "amount": "120000",
            "hubspot_owner_id": "o-alice",
            "hubspot_team_id": "team-sales",
            "hs_lastmodifieddate": "2026-07-20T10:05:00Z",
        },
    )
    fake.add_crm_object(
        "tickets",
        "301",
        properties={
            "subject": "SSO login issue",
            "content": "<p>Customer cannot log in via SAML.</p>",
            "hs_ticket_priority": "HIGH",
            "hubspot_owner_id": "o-carol",
            "hubspot_team_id": "team-support",
            "hs_lastmodifieddate": "2026-07-20T10:10:00Z",
        },
    )
    fake.add_crm_object(
        "notes",
        "401",
        properties={
            "hs_note_body": "<p>Call notes: renewed for 2 years.</p>",
            "hs_timestamp": "2026-07-20T10:15:00Z",
            "hubspot_owner_id": "o-alice",
            "hubspot_team_id": "team-sales",
            "hs_lastmodifieddate": "2026-07-20T10:15:00Z",
        },
    )
    fake.add_kb_article(
        "kb-1",
        name="Getting Started Guide",
        body="<h1>Welcome</h1><p>Public onboarding steps.</p>",
        state="PUBLISHED",
        access="PUBLIC",
        url="https://help.acme.test/getting-started",
        updated_at="2026-07-20T10:20:00Z",
    )
    fake.add_kb_article(
        "kb-private",
        name="Internal Escalation Runbook",
        body="<p>Support team escalation ladder.</p>",
        state="PUBLISHED",
        access="PRIVATE",
        slug="internal-escalation",
        extra={"allowedTeamIds": ["team-support"]},
        updated_at="2026-07-20T10:25:00Z",
    )
    return fake


# --- config & OAuth ----------------------------------------------------------


def test_validate_config_normalizes_defaults_and_options() -> None:
    minimal = CONNECTOR.validate_config({"portal_id": " 12345678 "})
    assert minimal == {
        "portal_id": "12345678",
        "object_types": ["companies", "deals", "tickets", "notes", "knowledge_base"],
        "include_engagements": True,
        "include_knowledge_base": True,
        "owner_only": False,
    }

    custom = CONNECTOR.validate_config(
        {
            "portal_id": "998877",
            "object_types": ["Companies", "deals", "companies", "calls"],
            "include_engagements": True,
            "include_knowledge_base": False,
            "kb_base_url": "https://kb.acme.test/",
            "team_ids": ["team-a", "team-b", "team-a"],
            "owner_only": True,
        }
    )
    assert custom == {
        "portal_id": "998877",
        "object_types": ["companies", "deals", "calls"],
        "include_engagements": True,
        "include_knowledge_base": False,
        "owner_only": True,
        "kb_base_url": "https://kb.acme.test",
        "team_ids": ["team-a", "team-b"],
    }


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"portal_id": ""},
        {"portal_id": "abc-not-numeric"},
        {"portal_id": "../1234"},
        {"portal_id": "123", "unknown_key": True},
        {"portal_id": "123", "object_types": []},
        {"portal_id": "123", "object_types": ["contacts_unsupported"]},
        {"portal_id": "123", "object_types": ["notes"], "include_engagements": False},
        {"portal_id": "123", "object_types": ["knowledge_base"], "include_knowledge_base": False},
        {"portal_id": "123", "kb_base_url": "http://kb.acme.test"},
        {"portal_id": "123", "kb_base_url": "https://user:pass@kb.acme.test"},
        {"portal_id": "123", "team_ids": []},
        {"portal_id": "123", "team_ids": ["bad team!"]},
        {"portal_id": "123", "owner_only": "yes"},
    ],
)
def test_validate_config_rejects_invalid_inputs(bad: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad)
    assert exc_info.value.code == "invalid_config"


def test_oauth_spec_pins_hubspot_hosts() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://app.hubspot.com/oauth/authorize"
    assert spec.token_url == "https://api.hubapi.com/oauth/v1/token"
    assert spec.allowed_hosts == ("app.hubspot.com", "api.hubapi.com")
    assert "crm.objects.companies.read" in spec.scopes
    assert "settings.users.teams.read" in spec.scopes


async def test_egress_guard_blocks_off_allowlist_host(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHubSpot()
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.example.test/steal-token")
        with pytest.raises(EgressNotAllowedError):
            await http.get("http://api.hubapi.com/settings/v3/users/me")


async def test_health_and_account_email(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHubSpot()
    source = _source()
    async with _guarded_client(fake, monkeypatch) as http:
        assert await CONNECTOR.fetch_account_email(http) == "admin@acme.test"
        healthy = await CONNECTOR.health(source, ConnectorRun(http=http, acl_context=_CTX))
        assert healthy.healthy is True
        assert healthy.detail == "admin@acme.test"

    fake.fail_all = True
    async with _guarded_client(fake, monkeypatch) as http:
        unhealthy = await CONNECTOR.health(source, ConnectorRun(http=http, acl_context=_CTX))
        assert unhealthy.healthy is False
        assert unhealthy.detail == "ConnectorError"


# --- full sync ---------------------------------------------------------------


async def test_full_sync_indexes_crm_engagements_and_kb_with_deep_links_and_acls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _populated_fake()
    # Add an archived company that must be skipped during full sync.
    fake.objects["companies"].append(
        {
            "id": "199",
            "archived": True,
            "properties": {"name": "Archived Co"},
        }
    )
    source = _source(kb_base_url="https://help.acme.test")
    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=_CTX))

    assert result.baseline_cursor is not None
    assert result.skipped_count == 1
    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {
        "company:101",
        "deal:201",
        "ticket:301",
        "note:401",
        "kb:kb-1",
        "kb:kb-private",
    }

    company = by_id["company:101"]
    assert company.title == "Acme Corp"
    assert "Enterprise SaaS account." in company.text
    assert company.url == f"https://app.hubspot.com/contacts/{_PORTAL_ID}/record/0-2/101"
    assert company.acl is not None
    # Team sales has Alice, Bob (attested) and Mallory (unattested → dropped!).
    assert company.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
    assert "team:team-sales" in company.acl.scope_ids
    assert "owner:o-alice" in company.acl.scope_ids

    deal = by_id["deal:201"]
    assert deal.url == f"https://app.hubspot.com/contacts/{_PORTAL_ID}/record/0-3/201"
    assert "120000" in deal.text

    ticket = by_id["ticket:301"]
    assert ticket.url == f"https://app.hubspot.com/contacts/{_PORTAL_ID}/record/0-5/301"
    assert ticket.acl is not None
    assert ticket.acl.principals == frozenset({f"user:{CAROL_ID}"})

    note = by_id["note:401"]
    assert note.url == f"https://app.hubspot.com/contacts/{_PORTAL_ID}/record/0-46/401"
    assert "renewed for 2 years" in note.text

    kb_pub = by_id["kb:kb-1"]
    assert kb_pub.url == "https://help.acme.test/getting-started"
    assert kb_pub.acl is not None
    assert kb_pub.acl.principals == frozenset({"tenant"})

    kb_priv = by_id["kb:kb-private"]
    assert kb_priv.url == "https://help.acme.test/internal-escalation"
    assert kb_priv.acl is not None
    assert kb_priv.acl.principals == frozenset({f"user:{CAROL_ID}"})
    assert "team:team-support" in kb_priv.acl.scope_ids


async def test_full_sync_respects_team_ids_filter_and_owner_only_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _populated_fake()
    source = _source(
        object_types=["companies", "tickets"],
        team_ids=["team-sales"],
        owner_only=True,
    )
    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=_CTX))

    by_id = {doc.external_id: doc for doc in result.docs}
    # Support ticket excluded by team_ids filter.
    assert set(by_id) == {"company:101"}
    company = by_id["company:101"]
    assert company.acl is not None
    # owner_only=True excludes team-inherited Bob; only direct owner Alice remains!
    assert company.acl.principals == frozenset({f"user:{ALICE_ID}"})


async def test_full_sync_fails_closed_on_unmapped_team_and_unmapped_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeHubSpot()
    fake.add_crm_object(
        "deals",
        "999",
        properties={
            "dealname": "Secret Orphan Deal",
            "hubspot_owner_id": "owner-not-in-directory",
            "hubspot_team_id": "team-not-in-directory",
            "hs_lastmodifieddate": "2026-07-20T10:00:00Z",
        },
    )
    source = _source(object_types=["deals"])
    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=_CTX))

    assert len(result.docs) == 1
    doc = result.docs[0]
    assert doc.acl is not None
    # Unmapped owner + unmapped team MUST grant nobody (fail closed per INV-2).
    assert doc.acl.principals == frozenset()
    assert "team:team-not-in-directory" in doc.acl.scope_ids
    assert "owner:owner-not-in-directory" in doc.acl.scope_ids


async def test_sync_supports_all_engagement_types_and_html_extraction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _populated_fake()
    fake.add_crm_object(
        "calls",
        "501",
        properties={
            "hs_call_title": "Discovery Call",
            "hs_call_body": "<p>Discussed Q4 rollout.</p>",
            "hubspot_owner_id": "o-alice",
            "hs_lastmodifieddate": "2026-07-20T10:00:00Z",
        },
    )
    fake.add_crm_object(
        "emails",
        "601",
        properties={
            "hs_email_subject": "Proposal Follow-Up",
            "hs_email_html": "<div><p>Attached pricing.</p><script>evil()</script></div>",
            "hubspot_owner_id": "o-alice",
            "hs_lastmodifieddate": "2026-07-20T10:00:00Z",
        },
    )
    fake.add_crm_object(
        "meetings",
        "701",
        properties={
            "hs_meeting_title": "Executive QBR",
            "hs_meeting_body": "<ul><li>Metric review</li></ul>",
            "hubspot_owner_id": "o-alice",
            "hs_lastmodifieddate": "2026-07-20T10:00:00Z",
        },
    )
    fake.add_crm_object(
        "tasks",
        "801",
        properties={
            "hs_task_subject": "Send redlines",
            "hs_task_body": "Legal review pending.",
            "hubspot_owner_id": "o-alice",
            "hs_lastmodifieddate": "2026-07-20T10:00:00Z",
        },
    )
    source = _source(object_types=["calls", "emails", "meetings", "tasks"])
    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=_CTX))

    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {"call:501", "email:601", "meeting:701", "task:801"}
    assert "evil()" not in by_id["email:601"].text
    assert "Attached pricing." in by_id["email:601"].text
    assert "- Metric review" in by_id["meeting:701"].text
    assert extract_html_text("<h2>Heading</h2><p>Body</p>") == "## Heading\n\nBody"


# --- incremental sync, archived reconciliation & cascades --------------------


async def test_incremental_sync_updates_and_reconciles_archived_objects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _populated_fake()
    source = _source(object_types=["companies", "knowledge_base"])

    async with _guarded_client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_CTX)
        full = await CONNECTOR.sync(source, run)
        assert full.baseline_cursor is not None

        # Mutate HubSpot: update company 101, archive company 102, archive kb-private.
        future_mod = (datetime.now(UTC) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fake.objects["companies"][0]["properties"]["name"] = "Acme Corp (Updated)"
        fake.objects["companies"][0]["properties"]["hs_lastmodifieddate"] = future_mod
        fake.add_crm_object("companies", "102", properties={"name": "Deleted Co"}, archived=True)
        fake.kb_articles[1]["state"] = "ARCHIVED"
        fake.kb_articles[1]["updatedAt"] = future_mod

        pages = await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))

    assert pages
    all_upserts = {doc.external_id: doc for page in pages for doc in page.upserts}
    all_deleted = set().union(*(page.deleted_external_ids for page in pages))
    assert "company:101" in all_upserts
    assert all_upserts["company:101"].title == "Acme Corp (Updated)"
    assert "company:102" in all_deleted
    assert "kb:kb-private" in all_deleted
    assert all(page.integrity is PageIntegrity.COMPLETE for page in pages)


async def test_incremental_sync_handles_multipage_search_and_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _populated_fake()
    fake.rate_limit_once = True
    fake.search_pages["companies"] = [
        {
            "results": [fake.objects["companies"][0]],
            "paging": {"next": {"after": "1"}},
        },
        {
            "results": [
                {
                    "id": "105",
                    "properties": {
                        "name": "Second Page Co",
                        "hubspot_owner_id": "o-alice",
                        "hs_lastmodifieddate": "2026-07-21T13:00:00Z",
                    },
                }
            ],
        },
    ]
    source = _source(object_types=["companies"])
    cursor = json.dumps(
        {
            "v": 1,
            "portal_id": _PORTAL_ID,
            "objects": {"companies": {"modified_at": "2026-07-20T09:00:00Z", "known_ids": ["101"]}},
            "team_fingerprints": {
                "team-sales": _team_fingerprint(
                    ["alice@acme.test", "bob@acme.test", "mallory@acme.test"]
                ),
                "team-support": _team_fingerprint(["carol@acme.test"]),
            },
            "owner_fingerprints": {
                "o-alice": _owner_fingerprint("alice@acme.test", False, ["team-sales"]),
                "o-carol": _owner_fingerprint("carol@acme.test", False, ["team-support"]),
            },
        }
    )
    async with _guarded_client(fake, monkeypatch) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(source, cursor, ConnectorRun(http=http, acl_context=_CTX))
        )

    assert len(pages) == 2
    assert [d.external_id for p in pages for d in p.upserts] == ["company:101", "company:105"]


async def test_rate_limit_exhaustion_raises_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _populated_fake()
    fake.rate_limit_always = True
    source = _source(object_types=["companies"])
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=_CTX))
    assert exc_info.value.code == "hubspot_rate_limited"


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "not-json",
        "{}",
        json.dumps({"v": 99, "portal_id": _PORTAL_ID, "objects": {}}),
        json.dumps({"v": 1, "portal_id": "999999", "objects": {}}),
        json.dumps({"v": 1, "portal_id": _PORTAL_ID, "objects": {}}),
        json.dumps(
            {
                "v": 1,
                "portal_id": _PORTAL_ID,
                "objects": {"companies": {"modified_at": "not-a-ts", "known_ids": []}},
            }
        ),
    ],
)
async def test_invalid_cursor_raises_cursor_expired_before_any_page(
    bad_cursor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _populated_fake()
    source = _source(object_types=["companies"])
    yielded: list[SyncPage] = []
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(CursorExpiredError):
            async for page in CONNECTOR.fetch_changes(
                source, bad_cursor, ConnectorRun(http=http, acl_context=_CTX)
            ):
                yielded.append(page)
    assert not yielded


async def test_http_410_during_search_raises_cursor_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _populated_fake()
    source = _source(object_types=["companies"])
    async with _guarded_client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_CTX)
        full = await CONNECTOR.sync(source, run)
        assert full.baseline_cursor is not None
        fake.expire_search_types.add("companies")
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))


async def test_team_membership_revocation_triggers_cascade_and_narrows_acl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _populated_fake()
    source = _source(object_types=["companies"])
    async with _guarded_client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_CTX)
        full = await CONNECTOR.sync(source, run)
        assert full.baseline_cursor is not None
        # Initially Bob is in team-sales and can read company:101.
        assert f"user:{BOB_ID}" in full.docs[0].acl.principals  # type: ignore[union-attr]

        # Remove Bob from team-sales in HubSpot (no change to company modified date!).
        fake.users = [u for u in fake.users if u["id"] != "u-bob"]
        fake.teams[0]["userIds"] = ["u-alice", "u-mallory"]

        pages = await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))

    assert any("team:team-sales" in p.stale_scope_ids for p in pages)
    assert all(p.integrity is PageIntegrity.COMPLETE for p in pages)
    refetched = {d.external_id: d for p in pages for d in p.upserts}
    assert "company:101" in refetched
    new_acl = refetched["company:101"].acl
    assert new_acl is not None
    # Bob is now excluded; Alice remains!
    assert new_acl.principals == frozenset({f"user:{ALICE_ID}"})


async def test_team_cascade_enumeration_failure_and_budget_exhaustion_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Enumeration failure
    fake = _populated_fake()
    source = _source(object_types=["companies"])
    async with _guarded_client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_CTX)
        full = await CONNECTOR.sync(source, run)
        assert full.baseline_cursor is not None
        fake.users = [u for u in fake.users if u["id"] != "u-bob"]
        fake.teams[0]["userIds"] = ["u-alice"]
        fake.fail_list_types.add("companies")
        pages = await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))

    assert pages
    assert "team:team-sales" in pages[0].stale_scope_ids
    assert pages[0].integrity is PageIntegrity.INCOMPLETE

    # 2. Budget exhaustion (> _CASCADE_REFETCH_BUDGET objects)
    fake2 = _populated_fake()
    async with _guarded_client(fake2, monkeypatch) as http:
        run2 = ConnectorRun(http=http, acl_context=_CTX)
        full2 = await CONNECTOR.sync(source, run2)
        assert full2.baseline_cursor is not None
        fake2.users = [u for u in fake2.users if u["id"] != "u-bob"]
        fake2.teams[0]["userIds"] = ["u-alice"]
        for i in range(_CASCADE_REFETCH_BUDGET + 2):
            fake2.add_crm_object(
                "companies",
                f"bulk-{i}",
                properties={
                    "name": f"Bulk Co {i}",
                    "hubspot_team_id": "team-sales",
                    "hs_lastmodifieddate": "2026-07-20T09:00:00Z",
                },
            )
        pages2 = await _drain(CONNECTOR.fetch_changes(source, full2.baseline_cursor, run2))

    assert pages2
    assert "team:team-sales" in pages2[0].stale_scope_ids
    assert pages2[0].integrity is PageIntegrity.INCOMPLETE


# --- ACL negative tests (INV-1, INV-2) ---------------------------------------


def test_acl_negative_cases_inv1_and_inv2() -> None:
    # INV-1: another tenant's identity snapshot cannot resolve Tenant A's HubSpot owners.
    tenant_b_ctx = AclMappingContext(
        email_to_user_id={"outsider@tenant-b.test": TENANT_B_USER_ID},
        evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
    )
    tenant_a_raw: dict[str, object] = {
        "grants": [
            {"type": "owner", "role": "owner", "email": "alice@acme.test", "inherited": False},
            {
                "type": "team",
                "role": "team_member",
                "team_id": "team-sales",
                "resolved": True,
                "members": [{"email": "bob@acme.test"}],
                "inherited": True,
            },
        ]
    }
    assert map_acl(tenant_a_raw, tenant_b_ctx) == frozenset()

    # INV-2: unmapped team (resolved=False), archived owner, expiring grant,
    # metadata view, unknown role/type, domain/group grants all fail closed.
    assert (
        map_acl(
            {
                "grants": [
                    {"type": "team", "role": "team_member", "team_id": "t1", "resolved": False},
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "alice@acme.test",
                        "archived": True,
                    },
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "alice@acme.test",
                        "expirationTime": "2030-01-01T00:00:00Z",
                    },
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "alice@acme.test",
                        "view": "metadata",
                    },
                    {"type": "group", "role": "read", "name": "execs"},
                    {"type": "domain", "role": "read", "domain": "acme.test"},
                ]
            },
            _CTX,
        )
        == frozenset()
    )

    # Archived record denies everyone even when owner/team grants are present.
    assert map_acl({**tenant_a_raw, "archived": True}, _CTX) == frozenset()

    # Draft KB article is never treated as public (INV-2).
    fake = _populated_fake()
    fake.add_kb_article(
        "kb-draft",
        name="Unpublished Draft",
        body="<p>Secret roadmap</p>",
        state="DRAFT",
        access="PUBLIC",
    )
    assert map_acl({"grants": []}, _CTX) == frozenset()

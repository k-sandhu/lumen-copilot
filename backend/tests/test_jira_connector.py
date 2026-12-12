"""Offline tests for the Jira Cloud connector (issue #1128, ADR-0019).

Covers:
* Auto-discovery & protocol registration (``jira`` in ``registered_types()``).
* Config validation (``cloud_id``, ``site_url``, ``project_keys``) and error codes (INV-8).
* Atlassian OAuth 2.0 (3LO) spec & pinned host allowlist (``auth.atlassian.com``,
  ``api.atlassian.com``) + optional deployment config classification.
* Full sync: projects, issues, ADF & plain-text descriptions, comments (incl.
  paginated comments), custom fields, deep-link citations, and project+issue ACLs.
* Incremental sync (``fetch_changes``): per-project JQL ``updated >= ...`` cursor,
  updated issues, deleted issues, vanished projects, container-cascade invalidation
  on permission/security scheme changes, budget exhaustion, enumeration failure,
  expired/corrupt cursor fallback (``CursorExpiredError``), and transient faults
  (``ConnectorError``, never ``CursorExpiredError``).
* Restricted issue-level security scheme negative tests (``INV-1``, ``INV-2``):
  unauthorized users, unmapped groups, unattested emails, deactivated users,
  malformed security levels, and cross-tenant isolation all fail closed.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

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
from app.connectors.jira import CONNECTOR, JiraConnector
from app.connectors.jira.acl import map_acl
from app.connectors.jira.connector import (
    _CASCADE_REFETCH_BUDGET,
    _extract_adf_text,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.domain.entities import Source, SourceStatus

_NOW = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
_CLOUD_ID = "cloud-acme-123"
_SITE_URL = "https://acme.atlassian.net"

_ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_CAROL_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
_OTHER_TENANT_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _ALICE_ID,
        "bob@acme.test": _BOB_ID,
    },
    evaluated_at=_NOW,
)


class FakeJira:
    """Scriptable offline Jira Cloud REST v3 + Atlassian /me test double."""

    def __init__(self, *, cloud_id: str = _CLOUD_ID) -> None:
        self.cloud_id = cloud_id
        self.account_email = "admin@acme.test"
        self.myself_profile: dict[str, Any] = {
            "accountId": "acc-admin",
            "displayName": "Admin User",
            "emailAddress": "admin@acme.test",
            "active": True,
        }
        self.projects: dict[str, dict[str, Any]] = {}
        self.permission_schemes: dict[str, dict[str, Any]] = {}
        self.project_roles: dict[tuple[str, str], dict[str, Any]] = {}
        self.security_schemes: dict[str, dict[str, Any]] = {}
        self.security_members: dict[str, list[dict[str, Any]]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.issues: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}

        # Fault-injection hooks for negative/resilience/cascade tests.
        self.fail_all = False
        self.fail_search_projects: set[str] = set()
        self.fail_permission_projects: set[str] = set()
        self.fail_security_projects: set[str] = set()
        self.return_410_on_search = False
        self.rate_limit_once = False
        self._rate_limited_done = False
        self.seen_jqls: list[str] = []

    def add_project(
        self,
        key: str,
        *,
        project_id: str = "10000",
        name: str | None = None,
        lead: dict[str, Any] | None = None,
        permissions: list[dict[str, Any]] | None = None,
    ) -> None:
        self.projects[key] = {
            "id": project_id,
            "key": key,
            "name": name or f"Project {key}",
            **({"lead": lead} if lead is not None else {}),
        }
        self.permission_schemes[key] = {
            "id": 100,
            "name": f"{key} Scheme",
            "permissions": permissions if permissions is not None else [],
        }

    def add_issue(
        self,
        issue_id: str,
        key: str,
        project_key: str,
        *,
        summary: str = "Sample Issue",
        description: Any = None,
        status: str = "In Progress",
        priority: str = "High",
        issue_type: str = "Story",
        assignee: dict[str, Any] | None = None,
        reporter: dict[str, Any] | None = None,
        labels: list[str] | None = None,
        parent: dict[str, Any] | None = None,
        security: dict[str, Any] | None = None,
        updated: str = "2026-07-20T10:00:00.000+0000",
        comments: list[dict[str, Any]] | None = None,
        inline_comments_truncated: bool = False,
        custom_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        all_comments = comments or []
        self.comments[key] = list(all_comments)
        inline = all_comments[:1] if inline_comments_truncated and all_comments else all_comments
        fields: dict[str, Any] = {
            "project": {"key": project_key},
            "summary": summary,
            "description": description,
            "status": {"name": status},
            "priority": {"name": priority},
            "issuetype": {"name": issue_type},
            "labels": labels or [],
            "updated": updated,
            "security": security,
            "comment": {"total": len(all_comments), "comments": inline},
        }
        if assignee is not None:
            fields["assignee"] = assignee
        if reporter is not None:
            fields["reporter"] = reporter
        if parent is not None:
            fields["parent"] = parent
        if custom_fields:
            fields.update(custom_fields)
        entry = {"id": issue_id, "key": key, "fields": fields}
        self.issues[issue_id] = entry
        return entry

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"errorMessages": ["jira unavailable"]})
        if self.rate_limit_once and not self._rate_limited_done:
            self._rate_limited_done = True
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "throttled"})

        path = request.url.path
        params = request.url.params

        if path == "/me":
            return self._json({"account_id": "acc-admin", "email": self.account_email})

        prefix = f"/ex/jira/{self.cloud_id}/rest/api/3"
        if not path.startswith(prefix):
            return httpx.Response(404, json={"errorMessages": ["unknown cloud"]})
        rel = path[len(prefix) :]

        if rel == "/myself":
            return self._json(self.myself_profile)

        if rel == "/project/search":
            return self._json(
                {
                    "values": list(self.projects.values()),
                    "isLast": True,
                    "startAt": 0,
                    "maxResults": 50,
                    "total": len(self.projects),
                }
            )

        if rel.startswith("/project/") and rel.endswith("/permissionscheme"):
            project_key = unquote(rel.split("/")[2])
            if project_key in self.fail_permission_projects:
                return httpx.Response(500, json={"errorMessages": ["scheme error"]})
            scheme = self.permission_schemes.get(project_key)
            if scheme is None:
                return httpx.Response(404, json={"errorMessages": ["not found"]})
            return self._json(scheme)

        if rel.startswith("/project/") and "/role/" in rel:
            parts = rel.split("/")
            project_key = unquote(parts[2])
            role_id = unquote(parts[4])
            role = self.project_roles.get((project_key, role_id))
            if role is None:
                return httpx.Response(404, json={"errorMessages": ["role not found"]})
            return self._json(role)

        if rel.startswith("/project/") and rel.endswith("/issuesecuritylevelscheme"):
            project_key = unquote(rel.split("/")[2])
            if project_key in self.fail_security_projects:
                return httpx.Response(500, json={"errorMessages": ["sec scheme error"]})
            scheme = self.security_schemes.get(project_key)
            if scheme is None:
                return httpx.Response(404, json={"errorMessages": ["no security scheme"]})
            return self._json(scheme)

        if rel.startswith("/issuesecurityschemes/") and rel.endswith("/members"):
            scheme_id = unquote(rel.split("/")[2])
            members = self.security_members.get(scheme_id, [])
            return self._json(
                {
                    "values": members,
                    "isLast": True,
                    "startAt": 0,
                    "maxResults": 50,
                    "total": len(members),
                }
            )

        if rel == "/user":
            account_id = params.get("accountId", "")
            user = self.users.get(account_id)
            if user is None:
                return httpx.Response(404, json={"errorMessages": ["user not found"]})
            return self._json(user)

        if rel == "/search/jql":
            if self.return_410_on_search:
                return httpx.Response(410, json={"errorMessages": ["cursor expired"]})
            jql = params.get("jql", "")
            self.seen_jqls.append(jql)
            project_key = _extract_jql_project(jql)
            if project_key and project_key in self.fail_search_projects:
                return httpx.Response(500, json={"errorMessages": ["search error"]})
            since_str = _extract_jql_updated(jql)
            matched = self._filter_issues(project_key, since_str)
            # Paginate in pages of 50 using nextPageToken.
            page_size = int(params.get("maxResults", "50"))
            offset = int(params.get("nextPageToken", "0"))
            chunk = matched[offset : offset + page_size]
            next_offset = offset + len(chunk)
            has_more = next_offset < len(matched)
            fields_param = params.get("fields", "")
            if fields_param == "id":
                chunk = [{"id": item["id"]} for item in chunk]
            payload: dict[str, Any] = {
                "issues": chunk,
                "isLast": not has_more,
            }
            if has_more:
                payload["nextPageToken"] = str(next_offset)
            return self._json(payload)

        if rel.startswith("/issue/") and rel.endswith("/comment"):
            issue_key = unquote(rel.split("/")[2])
            all_comments = self.comments.get(issue_key, [])
            start_at = int(params.get("startAt", "0"))
            max_results = int(params.get("maxResults", "50"))
            batch = all_comments[start_at : start_at + max_results]
            return self._json(
                {
                    "comments": batch,
                    "startAt": start_at,
                    "maxResults": max_results,
                    "total": len(all_comments),
                }
            )

        return httpx.Response(404, json={"errorMessages": [f"unrouted: {path}"]})

    def _filter_issues(self, project_key: str | None, since: str | None) -> list[dict[str, Any]]:
        since_dt: datetime | None = None
        if since is not None:
            since_dt = datetime.strptime(since, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
        results: list[dict[str, Any]] = []
        for entry in self.issues.values():
            fields = entry.get("fields", {})
            proj = fields.get("project", {}).get("key")
            if project_key is not None and proj != project_key:
                continue
            if since_dt is not None:
                updated_raw = fields.get("updated", "")
                updated_dt = datetime.fromisoformat(updated_raw.replace("Z", "+00:00")).astimezone(
                    UTC
                )
                if updated_dt < since_dt:
                    continue
            results.append(entry)
        return results

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )


def _extract_jql_project(jql: str) -> str | None:
    marker = 'project = "'
    if marker not in jql:
        return None
    rest = jql.split(marker, 1)[1]
    return rest.split('"', 1)[0]


def _extract_jql_updated(jql: str) -> str | None:
    marker = 'updated >= "'
    if marker not in jql:
        return None
    rest = jql.split(marker, 1)[1]
    return rest.split('"', 1)[0]


def _source(
    *,
    cloud_id: str = _CLOUD_ID,
    site_url: str | None = _SITE_URL,
    project_keys: list[str] | None = None,
    tenant_id: uuid.UUID | None = None,
) -> Source:
    config: dict[str, object] = {"cloud_id": cloud_id}
    if site_url is not None:
        config["site_url"] = site_url
    if project_keys is not None:
        config["project_keys"] = project_keys
    return Source(
        id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        owner_id=_ALICE_ID,
        type="jira",
        config=config,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


@asynccontextmanager
async def _guarded_run(
    fake: FakeJira,
    monkeypatch: pytest.MonkeyPatch,
    *,
    acl_context: AclMappingContext | None = _CTX,
) -> AsyncIterator[ConnectorRun]:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda _host: "104.192.141.1")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, _ip: url)
    spec = CONNECTOR.oauth_spec()
    http = build_authenticated_client(
        spec,
        access_token="jira-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield ConnectorRun(http=http, acl_context=acl_context)
    finally:
        await http.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


# --- registration, config & OAuth -------------------------------------------


def test_registry_discovers_jira_connector() -> None:
    assert "jira" in registered_types()
    connector = get_connector("jira")
    assert connector is CONNECTOR
    assert connector is JiraConnector
    assert get_oauth_spec(connector) is not None
    assert get_fetch_changes(connector) is not None
    assert get_map_acl(connector) is not None


def test_oauth_spec_pins_atlassian_hosts() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://auth.atlassian.com/authorize"
    assert spec.token_url == "https://auth.atlassian.com/oauth/token"
    assert spec.allowed_hosts == ("auth.atlassian.com", "api.atlassian.com")
    assert "read:jira-work" in spec.scopes
    assert "offline_access" in spec.scopes
    assert spec.extra_authorize_params.get("audience") == "api.atlassian.com"


async def test_guarded_client_blocks_off_allowlist_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeJira()
    async with _guarded_run(fake, monkeypatch) as run:
        with pytest.raises(EgressNotAllowedError):
            await run.http.get("https://evil.example.com/steal")


def test_validate_config_normalizes_valid_inputs() -> None:
    out = CONNECTOR.validate_config(
        {
            "cloud_id": "  cloud-123  ",
            "site_url": " https://acme.atlassian.net/ ",
            "project_keys": ["eng", "SUP", "eng"],
        }
    )
    assert out == {
        "cloud_id": "cloud-123",
        "site_url": "https://acme.atlassian.net",
        "project_keys": ["ENG", "SUP"],
    }
    assert CONNECTOR.validate_config({"cloud_id": "cloud-123"}) == {"cloud_id": "cloud-123"}


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"cloud_id": ""},
        {"cloud_id": "../escape"},
        {"cloud_id": "bad/path"},
        {"cloud_id": "cloud-1", "site_url": "http://acme.atlassian.net"},
        {"cloud_id": "cloud-1", "site_url": "https://user@acme.atlassian.net"},
        {"cloud_id": "cloud-1", "site_url": "https://acme.atlassian.net?foo=1"},
        {"cloud_id": "cloud-1", "project_keys": []},
        {"cloud_id": "cloud-1", "project_keys": "ENG"},
        {"cloud_id": "cloud-1", "project_keys": ["123BAD"]},
    ],
)
def test_validate_config_rejects_invalid_inputs(bad: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc:
        CONNECTOR.validate_config(bad)
    assert exc.value.code == "invalid_config"


async def test_health_and_fetch_account_email(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeJira()
    async with _guarded_run(fake, monkeypatch) as run:
        assert await CONNECTOR.fetch_account_email(run.http) == "admin@acme.test"
        healthy = await CONNECTOR.health(_source(), run)
        assert healthy.healthy is True
        assert healthy.detail == "admin@acme.test"

    fake.fail_all = True
    async with _guarded_run(fake, monkeypatch) as run:
        unhealthy = await CONNECTOR.health(_source(), run)
        assert unhealthy.healthy is False


# --- ADF extraction ----------------------------------------------------------


def test_adf_extraction_renders_paragraphs_mentions_and_tables() -> None:
    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "Fix latency with "},
                    {"type": "mention", "attrs": {"text": "@Alice"}},
                ],
            },
            {
                "type": "table",
                "content": [
                    {
                        "type": "tableRow",
                        "content": [
                            {
                                "type": "tableCell",
                                "content": [
                                    {
                                        "type": "paragraph",
                                        "content": [{"type": "text", "text": "p95"}],
                                    }
                                ],
                            },
                            {
                                "type": "tableCell",
                                "content": [
                                    {
                                        "type": "paragraph",
                                        "content": [{"type": "text", "text": "120ms"}],
                                    }
                                ],
                            },
                        ],
                    }
                ],
            },
        ],
    }
    rendered = _extract_adf_text(adf)
    assert "Fix latency with @Alice" in rendered
    assert "p95 | 120ms" in rendered


# --- Full sync ---------------------------------------------------------------


async def test_full_sync_indexes_issues_comments_custom_fields_and_acls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeJira()
    fake.rate_limit_once = True  # exercises 429 retry path
    fake.add_project(
        "ENG",
        project_id="10010",
        lead={"accountId": "acc-alice", "emailAddress": "alice@acme.test", "active": True},
        permissions=[
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "projectRole", "projectRole": {"id": 10002}},
            }
        ],
    )
    fake.project_roles[("ENG", "10002")] = {
        "id": 10002,
        "name": "Developers",
        "actors": [
            {
                "type": "atlassian-user-role-actor",
                "actorUser": {"accountId": "acc-alice"},
            },
            {
                "type": "atlassian-user-role-actor",
                "actorUser": {"accountId": "acc-bob"},
            },
            {
                "type": "atlassian-group-role-actor",
                "name": "jira-developers",
            },
        ],
    }
    fake.users["acc-alice"] = {
        "accountId": "acc-alice",
        "emailAddress": "alice@acme.test",
        "active": True,
    }
    fake.users["acc-bob"] = {
        "accountId": "acc-bob",
        "emailAddress": "bob@acme.test",
        "active": True,
    }
    fake.add_issue(
        "20001",
        "ENG-42",
        "ENG",
        summary="Migrate search pipeline",
        description={
            "type": "doc",
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "Cut over to v2."}]}
            ],
        },
        assignee={"displayName": "Alice", "emailAddress": "alice@acme.test"},
        reporter={"displayName": "Bob", "emailAddress": "bob@acme.test"},
        labels=["backend", "search"],
        parent={"key": "ENG-1", "fields": {"summary": "Q3 Reliability"}},
        comments=[
            {
                "author": {"displayName": "Bob"},
                "created": "2026-07-20T09:00:00Z",
                "body": {
                    "type": "doc",
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "First comment"}],
                        }
                    ],
                },
            },
            {
                "author": {"displayName": "Alice"},
                "created": "2026-07-20T09:30:00Z",
                "body": "Second comment plain text",
            },
        ],
        inline_comments_truncated=True,
        custom_fields={"customfield_10016": 5, "customfield_10020": {"name": "Sprint 14"}},
    )

    async with _guarded_run(fake, monkeypatch) as run:
        result = await CONNECTOR.sync(_source(project_keys=["ENG"]), run)

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    assert result.skipped_count == 0
    assert len(result.docs) == 1

    doc = result.docs[0]
    assert doc.external_id == "20001"
    assert doc.title == "[ENG-42] Migrate search pipeline"
    assert doc.url == f"{_SITE_URL}/browse/ENG-42"
    assert "Status: In Progress" in doc.text
    assert "Priority: High" in doc.text
    assert "Epic/Parent: ENG-1 (Q3 Reliability)" in doc.text
    assert "Labels: backend, search" in doc.text
    assert "customfield_10016: 5" in doc.text
    assert "customfield_10020: Sprint 14" in doc.text
    assert "Cut over to v2." in doc.text
    assert "First comment" in doc.text
    assert "Second comment plain text" in doc.text

    assert doc.acl is not None
    assert doc.acl.principals == frozenset({f"user:{_ALICE_ID}", f"user:{_BOB_ID}"})
    assert "project:ENG" in doc.acl.scope_ids


# --- Incremental sync, deletions, and cascades ------------------------------


async def test_incremental_sync_updates_and_deletions(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeJira()
    fake.add_project(
        "ENG",
        permissions=[
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "user", "user": {"emailAddress": "alice@acme.test"}},
            }
        ],
    )
    fake.add_issue("101", "ENG-1", "ENG", summary="Initial 1", updated="2026-07-20T08:00:00Z")
    fake.add_issue("102", "ENG-2", "ENG", summary="To Be Deleted", updated="2026-07-20T08:30:00Z")

    source = _source(project_keys=["ENG"])
    async with _guarded_run(fake, monkeypatch) as run:
        full = await CONNECTOR.sync(source, run)
        assert full.baseline_cursor is not None
        assert {d.external_id for d in full.docs} == {"101", "102"}

        # Modify ENG-1, delete ENG-2, and create ENG-3 after baseline.
        fake.add_issue("101", "ENG-1", "ENG", summary="Updated 1", updated="2026-07-20T12:05:00Z")
        del fake.issues["102"]
        fake.add_issue("103", "ENG-3", "ENG", summary="New Ticket", updated="2026-07-20T12:10:00Z")

        pages = await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert page.stale_scope_ids == frozenset()
    assert page.deleted_external_ids == frozenset({"102"})
    assert {d.external_id for d in page.upserts} == {"101", "103"}
    assert any("updated >=" in jql for jql in fake.seen_jqls)

    # Feeding next_cursor back in with no further changes yields a clean empty page.
    async with _guarded_run(fake, monkeypatch) as run:
        resumed = await _drain(CONNECTOR.fetch_changes(source, page.next_cursor, run))
    assert len(resumed) == 1
    assert resumed[0].deleted_external_ids == frozenset()
    assert resumed[0].integrity is PageIntegrity.COMPLETE


async def test_incremental_sync_emits_cascade_on_permission_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeJira()
    fake.add_project(
        "ENG",
        permissions=[
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "user", "user": {"emailAddress": "alice@acme.test"}},
            },
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "user", "user": {"emailAddress": "bob@acme.test"}},
            },
        ],
    )
    fake.add_issue("101", "ENG-1", "ENG", summary="Core Ticket", updated="2026-07-20T08:00:00Z")
    source = _source(project_keys=["ENG"])

    async with _guarded_run(fake, monkeypatch) as run:
        full = await CONNECTOR.sync(source, run)
        assert full.baseline_cursor is not None

        # Revoke Bob from the project permission scheme (ticket itself unchanged).
        fake.permission_schemes["ENG"]["permissions"] = [
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "user", "user": {"emailAddress": "alice@acme.test"}},
            }
        ]
        pages = await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))

    assert len(pages) == 1
    page = pages[0]
    assert page.stale_scope_ids == frozenset({"project:ENG"})
    assert page.integrity is PageIntegrity.COMPLETE
    assert len(page.upserts) == 1
    assert page.upserts[0].acl is not None
    assert page.upserts[0].acl.principals == frozenset({f"user:{_ALICE_ID}"})


async def test_incremental_sync_marks_incomplete_on_cascade_budget_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeJira()
    fake.add_project(
        "ENG",
        permissions=[{"permission": "BROWSE_PROJECTS", "holder": {"type": "anyone"}}],
    )
    source = _source(project_keys=["ENG"])
    async with _guarded_run(fake, monkeypatch) as run:
        full = await CONNECTOR.sync(source, run)
        assert full.baseline_cursor is not None

        # Change ACL and add more issues than _CASCADE_REFETCH_BUDGET.
        fake.permission_schemes["ENG"]["permissions"] = [
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "user", "user": {"emailAddress": "alice@acme.test"}},
            }
        ]
        for idx in range(_CASCADE_REFETCH_BUDGET + 1):
            fake.add_issue(f"bulk-{idx}", f"ENG-{idx}", "ENG", summary=f"Bulk {idx}")

        pages = await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))

    assert len(pages) == 1
    assert pages[0].stale_scope_ids == frozenset({"project:ENG"})
    assert pages[0].integrity is PageIntegrity.INCOMPLETE


async def test_expired_cursor_raises_cursor_expired_error_before_yield(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeJira()
    async with _guarded_run(fake, monkeypatch) as run:
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(_source(), "corrupt-cursor", run))

        fake.return_410_on_search = True
        fake.add_project(
            "ENG",
            permissions=[{"permission": "BROWSE_PROJECTS", "holder": {"type": "anyone"}}],
        )
        valid_cursor = json.dumps(
            {
                "v": 1,
                "projects": {
                    "ENG": {
                        "updated_at": "2026-07-20T08:00:00Z",
                        "issue_ids": [],
                        "acl_fingerprint": None,
                    }
                },
            }
        )
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(_source(project_keys=["ENG"]), valid_cursor, run))


async def test_transient_fault_raises_connector_error_not_cursor_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeJira()
    fake.fail_all = True
    valid_cursor = json.dumps(
        {
            "v": 1,
            "projects": {
                "ENG": {
                    "updated_at": "2026-07-20T08:00:00Z",
                    "issue_ids": [],
                    "acl_fingerprint": None,
                }
            },
        }
    )
    async with _guarded_run(fake, monkeypatch) as run:
        with pytest.raises(ConnectorError) as exc:
            await _drain(CONNECTOR.fetch_changes(_source(project_keys=["ENG"]), valid_cursor, run))
        assert not isinstance(exc.value, CursorExpiredError)
        assert exc.value.code == "jira_api_error"


# --- Restricted issue-security-level & INV-1 / INV-2 negative tests ---------


async def test_restricted_issue_security_level_intersects_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-2: issue security level strictly narrows project browse permissions
    and fails closed for unauthorized users, unmapped groups, and unknown levels."""
    fake = FakeJira()
    fake.add_project(
        "SEC",
        permissions=[
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "user", "user": {"emailAddress": "alice@acme.test"}},
            },
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "user", "user": {"emailAddress": "bob@acme.test"}},
            },
        ],
    )
    fake.security_schemes["SEC"] = {"id": "sec-scheme-1", "name": "Sec Scheme"}
    fake.security_members["sec-scheme-1"] = [
        # Level 1: reporter-only (Alice reported SEC-1, Bob did not)
        {"issueSecurityLevelId": "lvl-1", "holder": {"type": "reporter"}},
        # Level 2: unexpanded group only -> must fail closed to empty set!
        {"issueSecurityLevelId": "lvl-2", "holder": {"type": "group", "parameter": "secops"}},
        # Level 3: explicit user who is NOT in the project browse scheme (Carol/unattested)
        {
            "issueSecurityLevelId": "lvl-3",
            "holder": {"type": "user", "user": {"emailAddress": "carol@acme.test"}},
        },
    ]

    # SEC-1: restricted to reporter (Alice) -> Bob excluded even though Bob can browse SEC.
    fake.add_issue(
        "301",
        "SEC-1",
        "SEC",
        summary="Incident Postmortem",
        reporter={"emailAddress": "alice@acme.test", "active": True},
        security={"id": "lvl-1", "name": "Reporter Only"},
    )
    # SEC-2: group-only security level -> nobody admitted (fail closed).
    fake.add_issue(
        "302",
        "SEC-2",
        "SEC",
        summary="Zero-Day Disclosure",
        security={"id": "lvl-2", "name": "SecOps Group"},
    )
    # SEC-3: user-only security level for unattested/outside user -> nobody admitted.
    fake.add_issue(
        "303",
        "SEC-3",
        "SEC",
        summary="Executive Escalation",
        security={"id": "lvl-3", "name": "Exec Only"},
    )
    # SEC-4: references a security level ID absent from the scheme -> fail closed.
    fake.add_issue(
        "304",
        "SEC-4",
        "SEC",
        summary="Unknown Security Level",
        security={"id": "lvl-missing", "name": "Mystery"},
    )
    # SEC-5: no security level -> inherits full project browse set (Alice + Bob).
    fake.add_issue(
        "305",
        "SEC-5",
        "SEC",
        summary="General Security Hygiene",
        security=None,
    )

    async with _guarded_run(fake, monkeypatch) as run:
        result = await CONNECTOR.sync(_source(project_keys=["SEC"]), run)

    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {"301", "302", "303", "304", "305"}

    # SEC-1: Alice only (Bob is denied despite project browse permission)
    assert by_id["301"].acl is not None
    assert by_id["301"].acl.principals == frozenset({f"user:{_ALICE_ID}"})
    assert f"user:{_BOB_ID}" not in by_id["301"].acl.principals

    # SEC-2, SEC-3, SEC-4: all fail closed to empty set
    for restricted_id in ("302", "303", "304"):
        acl = by_id[restricted_id].acl
        assert acl is not None
        assert acl.principals == frozenset()

    # SEC-5: both Alice and Bob
    assert by_id["305"].acl is not None
    assert by_id["305"].acl.principals == frozenset({f"user:{_ALICE_ID}", f"user:{_BOB_ID}"})


async def test_failed_security_scheme_fetch_skips_restricted_issues_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-2: if a project's security scheme fails to load, an issue with a security
    level is skipped (never ingested without its restriction)."""
    fake = FakeJira()
    fake.add_project(
        "SEC",
        permissions=[{"permission": "BROWSE_PROJECTS", "holder": {"type": "anyone"}}],
    )
    fake.fail_security_projects.add("SEC")
    fake.add_issue(
        "401",
        "SEC-10",
        "SEC",
        summary="Restricted While Scheme Down",
        security={"id": "lvl-1", "name": "Confidential"},
    )

    async with _guarded_run(fake, monkeypatch) as run:
        result = await CONNECTOR.sync(_source(project_keys=["SEC"]), run)

    assert result.docs == ()
    assert result.skipped_count == 1


def test_cross_tenant_user_cannot_resolve_in_map_acl() -> None:
    """INV-1: a user from another tenant is absent from the tenant's AclMappingContext
    snapshot and maps to nothing even when named in both project and security ACLs."""
    other_tenant_ctx = AclMappingContext(
        email_to_user_id={"outsider@other-tenant.test": _OTHER_TENANT_ID},
        evaluated_at=_NOW,
    )
    raw: dict[str, object] = {
        "grants": [
            {
                "permission": "BROWSE_PROJECTS",
                "type": "user",
                "emailAddress": "alice@acme.test",
            }
        ],
        "issue_security": {
            "level_id": "lvl-1",
            "members": [{"type": "user", "emailAddress": "alice@acme.test"}],
        },
    }
    assert map_acl(raw, other_tenant_ctx) == frozenset()
    assert map_acl(raw, _CTX) == frozenset({f"user:{_ALICE_ID}"})


def test_map_acl_fail_closed_edge_cases() -> None:
    # Deactivated Jira user denied
    assert (
        map_acl(
            {
                "grants": [
                    {
                        "permission": "BROWSE_PROJECTS",
                        "type": "user",
                        "emailAddress": "alice@acme.test",
                        "active": False,
                    }
                ]
            },
            _CTX,
        )
        == frozenset()
    )
    # Non-browse permission denied
    assert (
        map_acl(
            {
                "grants": [
                    {
                        "permission": "EDIT_ISSUES",
                        "type": "user",
                        "emailAddress": "alice@acme.test",
                    }
                ]
            },
            _CTX,
        )
        == frozenset()
    )
    # Public project narrowed by issue security to Alice only
    assert map_acl(
        {
            "grants": [{"permission": "BROWSE_PROJECTS", "type": "anyone"}],
            "issue_security": {
                "level_id": "lvl-1",
                "members": [{"type": "user", "emailAddress": "alice@acme.test"}],
            },
        },
        _CTX,
    ) == frozenset({f"user:{_ALICE_ID}"})
    # Malformed issue_security fails closed even on public project
    assert (
        map_acl(
            {
                "grants": [{"permission": "BROWSE_PROJECTS", "type": "anyone"}],
                "issue_security": "unparsed-string",
            },
            _CTX,
        )
        == frozenset()
    )

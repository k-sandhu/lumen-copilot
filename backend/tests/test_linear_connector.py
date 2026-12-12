"""Linear connector tests — offline, MockTransport-backed (issue #1150).

Drives the REAL guarded client (``build_authenticated_client``) against a fake
Linear GraphQL server behind an ``httpx.MockTransport``: the shared egress
primitive is stubbed with a public-range answer + passthrough pin so every test
exercises the guard order (https → pinned hosts → resolve/range → pin) without
a socket.

Covers issue #1150 acceptance criteria and ADR-0019 §2/§3/§4:

* registration & conformance (drop-in discovery, AST prohibitions, protocol);
* OAuth 2.0 spec (pinned hosts ``linear.app`` + ``api.linear.app``, optional
  deployment config, foreign-host egress refusal);
* config validation (closed schema, normalization, INV-8 ``invalid_config``);
* full sync: teams, projects, cycles, issues, comments, Linear deep links,
  baseline cursor before enumeration, pagination (members, issues, comments),
  ``team_keys`` scoping, ``include_*`` flags, 429 retry backoff, error mapping;
* incremental sync: ``updatedAt`` cursor replay, multi-page commits,
  trashed/archived deletions (issues, comments, projects, cycles, teams),
  out-of-scope moves, team cascade ``stale_scope_ids`` + re-examination,
  enumeration-failure & budget-exhaustion ⇒ ``PageIntegrity.INCOMPLETE``,
  malformed/expired cursor ⇒ ``CursorExpiredError`` before any page;
* ACL mirroring & negative tests (``INV-1``, ``INV-2``): public vs private team
  isolation, non-member/unattested/inactive denials, multi-team project ACL
  intersection, and store-level Postgres + OpenSearch enforcement parity.
"""

from __future__ import annotations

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
    ConnectorRun,
    CursorExpiredError,
    FullSyncResult,
    PageIntegrity,
    SyncPage,
)
from app.connectors.linear import CONNECTOR, LinearConnector
from app.connectors.linear.acl import build_team_acl_payload, intersect_team_acls, map_acl
from app.connectors.linear.connector import _CASCADE_REFETCH_BUDGET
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
from app.domain.entities import (
    DocumentStatus,
    Role,
    Source,
    SourceStatus,
)
from app.retrieval import queries
from app.retrieval.permissions import AllowSet
from app.search.filters import SearchAllowFilter
from app.search.store import IndexedChunk
from tests._db_helpers import copy_sqlite_schema
from tests.acl_kit.engine import FakeEngine
from tests.acl_kit.sync_harness import DIM
from tests.acl_kit.sync_harness import settings as kit_settings
from tests.conformance import kit
from tests.conformance.prohibitions import (
    check_execution_context_prohibitions,
    connector_package_path,
)

import app.db.models  # noqa: F401  isort: skip

_ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_CAROL_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")

_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _ALICE_ID,
        "bob@acme.test": _BOB_ID,
        "carol@acme.test": _CAROL_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


def _source(config: dict[str, object] | None = None) -> Source:
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="linear",
        config=dict(config) if config is not None else {},
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


class FakeLinear:
    """Scriptable Linear GraphQL double served behind MockTransport."""

    def __init__(self) -> None:
        self.viewer_email: str | None = "alice@acme.test"
        self.teams: list[dict[str, Any]] = []
        self.team_extra_members: dict[str, list[dict[str, Any]]] = {}
        self.projects: list[dict[str, Any]] = []
        self.cycles: list[dict[str, Any]] = []
        self.issues: list[dict[str, Any]] = []
        self.issue_extra_comments: dict[str, list[dict[str, Any]]] = {}
        self.standalone_comments: list[dict[str, Any]] = []
        self.issue_page_size: int = 50
        self.rate_limit_next: int = 0
        self.http_error_status: int | None = None
        self.graphql_error: list[dict[str, Any]] | None = None
        self.fail_team_issues: set[str] = set()
        self.calls: list[str] = []

    def add_team(
        self,
        team_id: str,
        *,
        key: str,
        name: str,
        private: bool = False,
        members: list[dict[str, Any]] | None = None,
        extra_members: list[dict[str, Any]] | None = None,
        archived_at: str | None = None,
        updated_at: str = "2026-07-18T08:00:00Z",
        description: str = "",
    ) -> dict[str, Any]:
        has_extra = bool(extra_members)
        node: dict[str, Any] = {
            "id": team_id,
            "key": key,
            "name": name,
            "description": description,
            "private": private,
            "archivedAt": archived_at,
            "updatedAt": updated_at,
            "members": {
                "nodes": list(members or []),
                "pageInfo": {
                    "hasNextPage": has_extra,
                    "endCursor": f"mem-p2-{team_id}" if has_extra else None,
                },
            },
        }
        self.teams.append(node)
        if extra_members:
            self.team_extra_members[team_id] = list(extra_members)
        return node

    def add_project(
        self,
        project_id: str,
        *,
        name: str,
        teams: list[dict[str, Any]],
        url: str | None = None,
        description: str = "Project details",
        state: str = "started",
        updated_at: str = "2026-07-18T09:00:00Z",
        archived_at: str | None = None,
        trashed: bool = False,
    ) -> dict[str, Any]:
        node: dict[str, Any] = {
            "id": project_id,
            "name": name,
            "slugId": project_id,
            "description": description,
            "state": state,
            "url": url if url is not None else f"https://linear.app/acme/project/{project_id}",
            "startDate": "2026-07-01",
            "targetDate": "2026-09-01",
            "updatedAt": updated_at,
            "archivedAt": archived_at,
            "trashed": trashed,
            "teams": {
                "nodes": [
                    {"id": t["id"], "key": t["key"], "name": t["name"], "private": t["private"]}
                    for t in teams
                ]
            },
        }
        self.projects.append(node)
        return node

    def add_cycle(
        self,
        cycle_id: str,
        *,
        number: int,
        team: dict[str, Any],
        name: str = "Sprint",
        updated_at: str = "2026-07-18T09:00:00Z",
        archived_at: str | None = None,
    ) -> dict[str, Any]:
        node: dict[str, Any] = {
            "id": cycle_id,
            "number": number,
            "name": name,
            "description": f"Cycle {number} goals",
            "startsAt": "2026-07-14T00:00:00Z",
            "endsAt": "2026-07-28T00:00:00Z",
            "completedAt": None,
            "updatedAt": updated_at,
            "archivedAt": archived_at,
            "team": {
                "id": team["id"],
                "key": team["key"],
                "name": team["name"],
                "private": team["private"],
            },
        }
        self.cycles.append(node)
        return node

    def add_issue(
        self,
        issue_id: str,
        *,
        identifier: str,
        title: str,
        team: dict[str, Any] | None,
        description: str = "Issue body",
        url: str | None = None,
        updated_at: str = "2026-07-18T10:00:00Z",
        archived_at: str | None = None,
        trashed: bool = False,
        comments: list[dict[str, Any]] | None = None,
        extra_comments: list[dict[str, Any]] | None = None,
        project: dict[str, Any] | None = None,
        cycle: dict[str, Any] | None = None,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        has_extra = bool(extra_comments)
        node: dict[str, Any] = {
            "id": issue_id,
            "identifier": identifier,
            "title": title,
            "description": description,
            "url": url if url is not None else f"https://linear.app/acme/issue/{identifier}/slug",
            "priority": 2,
            "priorityLabel": "High",
            "createdAt": "2026-07-18T08:00:00Z",
            "updatedAt": updated_at,
            "archivedAt": archived_at,
            "trashed": trashed,
            "state": {"name": "In Progress", "type": "started"},
            "assignee": {"id": "u-alice", "name": "Alice", "email": "alice@acme.test"},
            "creator": {"id": "u-alice", "name": "Alice", "email": "alice@acme.test"},
            "team": (
                {
                    "id": team["id"],
                    "key": team["key"],
                    "name": team["name"],
                    "private": team["private"],
                }
                if team is not None
                else None
            ),
            "project": {"id": project["id"], "name": project["name"], "url": project["url"]}
            if project
            else None,
            "cycle": {"id": cycle["id"], "number": cycle["number"], "name": cycle["name"]}
            if cycle
            else None,
            "labels": {"nodes": [{"name": lb} for lb in (labels or [])]},
            "comments": {
                "nodes": list(comments or []),
                "pageInfo": {
                    "hasNextPage": has_extra,
                    "endCursor": f"cmt-p2-{issue_id}" if has_extra else None,
                },
            },
        }
        self.issues.append(node)
        if extra_comments:
            self.issue_extra_comments[issue_id] = list(extra_comments)
        return node

    @staticmethod
    def _filter_since(items: list[dict[str, Any]], since: str | None) -> list[dict[str, Any]]:
        if since is None:
            return list(items)
        return [item for item in items if str(item.get("updatedAt", "")) >= since]

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.linear.app"
        assert request.url.path == "/graphql"
        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            return httpx.Response(429, headers={"Retry-After": "0"})
        if self.http_error_status is not None:
            return httpx.Response(self.http_error_status, json={"error": "secret vendor detail"})
        if self.graphql_error is not None:
            return httpx.Response(200, json={"errors": self.graphql_error})

        body = json.loads(request.content.decode("utf-8"))
        query = str(body.get("query", ""))
        variables = body.get("variables") if isinstance(body.get("variables"), dict) else {}
        flt = variables.get("filter") if isinstance(variables.get("filter"), dict) else {}
        since = (
            flt.get("updatedAt", {}).get("gte") if isinstance(flt.get("updatedAt"), dict) else None
        )

        if "query Viewer" in query:
            self.calls.append("Viewer")
            return httpx.Response(
                200,
                json={
                    "data": {"viewer": {"id": "u1", "email": self.viewer_email, "name": "Alice"}}
                },
            )
        if "query Teams" in query:
            self.calls.append("Teams")
            return httpx.Response(
                200,
                json={
                    "data": {
                        "teams": {
                            "nodes": self.teams,
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                },
            )
        if "query TeamMembers" in query:
            tid = str(variables.get("teamId", ""))
            self.calls.append(f"TeamMembers:{tid}")
            return httpx.Response(
                200,
                json={
                    "data": {
                        "team": {
                            "id": tid,
                            "members": {
                                "nodes": self.team_extra_members.get(tid, []),
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            },
                        }
                    }
                },
            )
        if "query Projects" in query:
            self.calls.append(f"Projects:since={since}")
            items = self._filter_since(self.projects, since)
            if isinstance(flt.get("accessibleTeams"), dict):
                tid = flt["accessibleTeams"].get("some", {}).get("id", {}).get("eq")
                items = [
                    p
                    for p in items
                    if any(t.get("id") == tid for t in (p.get("teams") or {}).get("nodes", []))
                ]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "projects": {
                            "nodes": items,
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                },
            )
        if "query Cycles" in query:
            self.calls.append(f"Cycles:since={since}")
            items = self._filter_since(self.cycles, since)
            if isinstance(flt.get("team"), dict):
                tid = flt["team"].get("id", {}).get("eq")
                items = [c for c in items if (c.get("team") or {}).get("id") == tid]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "cycles": {
                            "nodes": items,
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                },
            )
        if "query Issues" in query:
            team_flt = flt.get("team")
            if isinstance(team_flt, dict):
                tid = team_flt.get("id", {}).get("eq")
                self.calls.append(f"Issues:team={tid}")
                if tid in self.fail_team_issues:
                    return httpx.Response(500, json={"error": "team listing failed"})
                items = [i for i in self.issues if (i.get("team") or {}).get("id") == tid]
            else:
                self.calls.append(f"Issues:since={since}:after={variables.get('after')}")
                items = self._filter_since(self.issues, since)
            start = int(variables.get("after") or 0)
            end = start + self.issue_page_size
            chunk = items[start:end]
            has_next = end < len(items)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "issues": {
                            "nodes": chunk,
                            "pageInfo": {
                                "hasNextPage": has_next,
                                "endCursor": str(end) if has_next else None,
                            },
                        }
                    }
                },
            )
        if "query IssueComments" in query:
            iid = str(variables.get("issueId", ""))
            self.calls.append(f"IssueComments:{iid}")
            return httpx.Response(
                200,
                json={
                    "data": {
                        "issue": {
                            "id": iid,
                            "comments": {
                                "nodes": self.issue_extra_comments.get(iid, []),
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            },
                        }
                    }
                },
            )
        if "query Comments" in query:
            self.calls.append(f"Comments:since={since}")
            items = self._filter_since(self.standalone_comments, since)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "comments": {
                            "nodes": items,
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                },
            )
        raise AssertionError(f"unexpected Linear query: {query}")


@pytest.fixture
def guard_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.18.32.7")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


def _client(fake: FakeLinear) -> httpx.AsyncClient:
    return build_authenticated_client(
        LinearConnector.oauth_spec(),
        access_token="lin-access-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


# --- registration, conformance & OAuth spec ----------------------------------


def test_linear_connector_is_auto_discovered_and_conformant() -> None:
    assert "linear" in registered_types()
    assert get_connector("linear") is CONNECTOR
    kit.check_protocol_surface(CONNECTOR, expected_name="linear")
    kit.check_domain_types_only(CONNECTOR)
    check_execution_context_prohibitions(connector_package_path("linear"))


def test_oauth_spec_pins_linear_hosts_and_reads_optional_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import config as core_config

    monkeypatch.setenv("LINEAR_OAUTH_CLIENT_ID", "lin-client-123")
    monkeypatch.setenv("LINEAR_OAUTH_CLIENT_SECRET", "lin-secret-456")
    core_config.get_settings.cache_clear()
    try:
        spec = LinearConnector.oauth_spec()
        kit.check_oauth_spec(spec, connector_name="linear")
        assert spec.authorize_url == "https://linear.app/oauth/authorize"
        assert spec.token_url == "https://api.linear.app/oauth/token"
        assert spec.scopes == ("read",)
        assert spec.allowed_hosts == ("linear.app", "api.linear.app")
        assert spec.client_id == "lin-client-123"
        assert spec.client_secret == "lin-secret-456"
    finally:
        core_config.get_settings.cache_clear()


async def test_pinned_host_guard_refuses_foreign_host(guard_stub: None) -> None:
    dialed: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        dialed.append(str(request.url))
        return httpx.Response(200)

    client = build_authenticated_client(
        LinearConnector.oauth_spec(),
        access_token="secret-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(_handler),
    )
    async with client:
        with pytest.raises(EgressNotAllowedError):
            await client.post(
                "https://evil.example.test/graphql", json={"query": "{ viewer { id } }"}
            )
    assert dialed == []


# --- config validation -------------------------------------------------------


def test_validate_config_normalizes_valid_inputs() -> None:
    assert LinearConnector.validate_config({}) == {
        "include_projects": True,
        "include_cycles": True,
        "include_comments": True,
    }
    normalized = LinearConnector.validate_config(
        {
            "team_keys": ["sec", "ENG", "eng"],
            "workspace_slug": "Acme-Corp",
            "include_cycles": False,
        }
    )
    assert normalized == {
        "team_keys": ["ENG", "SEC"],
        "workspace_slug": "acme-corp",
        "include_projects": True,
        "include_cycles": False,
        "include_comments": True,
    }


@pytest.mark.parametrize(
    "bad_config",
    [
        {"unknown": "x"},
        {"team_keys": []},
        {"team_keys": [""]},
        {"team_keys": "ENG"},
        {"team_keys": ["bad key!"]},
        {"workspace_slug": ""},
        {"workspace_slug": "has space"},
        {"include_projects": "true"},
        {"include_cycles": 1},
        {"include_comments": None},
    ],
)
def test_validate_config_rejects_invalid_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        LinearConnector.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


# --- health & identity probe -------------------------------------------------


async def test_health_and_account_email_probe(guard_stub: None) -> None:
    fake = FakeLinear()
    async with _client(fake) as http:
        email = await LinearConnector.fetch_account_email(http)
        assert email == "alice@acme.test"
        health = await LinearConnector.health(_source(), ConnectorRun(http=http, acl_context=_CTX))
        assert health.healthy is True
        assert health.detail == "alice@acme.test"

    fake.http_error_status = 503
    async with _client(fake) as http:
        health = await LinearConnector.health(_source(), ConnectorRun(http=http, acl_context=_CTX))
        assert health.healthy is False
        assert health.detail == "ConnectorError"


# --- full sync ---------------------------------------------------------------


async def test_full_sync_indexes_teams_projects_cycles_issues_comments_and_deep_links(
    guard_stub: None,
) -> None:
    fake = FakeLinear()
    eng = fake.add_team(
        "t-eng",
        key="ENG",
        name="Engineering",
        private=False,
        description="Core product engineering",
        members=[{"id": "u1", "email": "alice@acme.test", "active": True, "admin": True}],
    )
    sec = fake.add_team(
        "t-sec",
        key="SEC",
        name="Security",
        private=True,
        members=[{"id": "u1", "email": "alice@acme.test", "active": True, "admin": False}],
        extra_members=[
            {"id": "u2", "email": "bob@acme.test", "active": True, "admin": False},
            {"id": "u3", "email": "inactive@acme.test", "active": False, "admin": False},
        ],
    )
    proj = fake.add_project("p-1", name="Zero Trust", teams=[eng, sec])
    cyc = fake.add_cycle("cyc-1", number=12, team=eng, name="Q3 Hardening")
    fake.add_issue(
        "iss-1",
        identifier="ENG-42",
        title="Rotate OAuth refresh tokens",
        team=eng,
        description="Ensure refresh tokens rotate on every use.",
        project=proj,
        cycle=cyc,
        labels=["security", "auth"],
        comments=[
            {
                "id": "c-1",
                "body": "Initial audit complete",
                "url": "https://linear.app/acme/issue/ENG-42#comment-c-1",
                "createdAt": "2026-07-18T10:05:00Z",
                "updatedAt": "2026-07-18T10:05:00Z",
                "archivedAt": None,
                "user": {"id": "u1", "name": "Alice", "email": "alice@acme.test"},
            }
        ],
        extra_comments=[
            {
                "id": "c-2",
                "body": "Second page comment",
                "url": None,  # exercises fallback deep link
                "createdAt": "2026-07-18T10:06:00Z",
                "updatedAt": "2026-07-18T10:06:00Z",
                "archivedAt": None,
                "user": {"id": "u2", "name": "Bob", "email": "bob@acme.test"},
            },
            {
                "id": "c-archived",
                "body": "Archived comment",
                "url": "https://linear.app/acme/issue/ENG-42#comment-c-archived",
                "createdAt": "2026-07-18T10:07:00Z",
                "updatedAt": "2026-07-18T10:07:00Z",
                "archivedAt": "2026-07-18T10:08:00Z",
                "user": {"id": "u1", "name": "Alice", "email": "alice@acme.test"},
            },
        ],
    )
    fake.add_issue(
        "iss-sec",
        identifier="SEC-7",
        title="Incident runbook",
        team=sec,
        description="Private security incident details.",
    )
    fake.add_issue(
        "iss-trashed",
        identifier="ENG-99",
        title="Trashed draft",
        team=eng,
        trashed=True,
    )

    async with _client(fake) as http:
        result = await LinearConnector.sync(
            _source({"workspace_slug": "acme"}),
            ConnectorRun(http=http, acl_context=_CTX),
        )

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    assert result.baseline_cursor.startswith("linear-v1:")
    assert result.skipped_count == 1  # trashed issue skipped

    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {
        "team:t-eng",
        "team:t-sec",
        "project:p-1",
        "cycle:cyc-1",
        "issue:iss-1",
        "comment:c-1",
        "comment:c-2",
        "issue:iss-sec",
    }

    # Deep links verified.
    assert by_id["team:t-eng"].url == "https://linear.app/acme/team/ENG"
    assert by_id["project:p-1"].url == "https://linear.app/acme/project/p-1"
    assert by_id["cycle:cyc-1"].url == "https://linear.app/acme/team/ENG/cycle/12"
    assert by_id["issue:iss-1"].url == "https://linear.app/acme/issue/ENG-42/slug"
    assert by_id["comment:c-1"].url == "https://linear.app/acme/issue/ENG-42#comment-c-1"
    assert by_id["comment:c-2"].url == "https://linear.app/acme/issue/ENG-42/slug#comment-c-2"

    # Public team → tenant; private team (with paginated members!) → Alice & Bob only.
    assert by_id["team:t-eng"].acl is not None
    assert by_id["team:t-eng"].acl.principals == frozenset({"tenant"})
    assert by_id["team:t-sec"].acl is not None
    assert by_id["team:t-sec"].acl.principals == frozenset({f"user:{_ALICE_ID}", f"user:{_BOB_ID}"})
    assert by_id["issue:iss-sec"].acl is not None
    assert by_id["issue:iss-sec"].acl.principals == frozenset(
        {f"user:{_ALICE_ID}", f"user:{_BOB_ID}"}
    )
    assert by_id["issue:iss-sec"].acl.scope_ids == frozenset({"team:t-sec"})

    # Multi-team project (public ENG ∩ private SEC) narrows to SEC members!
    assert by_id["project:p-1"].acl is not None
    assert by_id["project:p-1"].acl.principals == frozenset(
        {f"user:{_ALICE_ID}", f"user:{_BOB_ID}"}
    )
    assert by_id["project:p-1"].acl.scope_ids == frozenset({"team:t-eng", "team:t-sec"})

    # Pagination follow-ups actually ran.
    assert "TeamMembers:t-sec" in fake.calls
    assert "IssueComments:iss-1" in fake.calls


async def test_full_sync_respects_team_keys_and_include_flags(guard_stub: None) -> None:
    fake = FakeLinear()
    eng = fake.add_team("t-eng", key="ENG", name="Engineering", private=False)
    mkt = fake.add_team("t-mkt", key="MKT", name="Marketing", private=False)
    fake.add_project("p-eng", name="Eng Proj", teams=[eng])
    fake.add_cycle("c-eng", number=1, team=eng)
    fake.add_issue(
        "i-eng",
        identifier="ENG-1",
        title="In scope",
        team=eng,
        comments=[{"id": "cm-1", "body": "Note", "archivedAt": None}],
    )
    fake.add_issue("i-mkt", identifier="MKT-1", title="Out of scope", team=mkt)

    async with _client(fake) as http:
        res = await LinearConnector.sync(
            _source(
                {
                    "team_keys": ["ENG"],
                    "include_projects": False,
                    "include_cycles": False,
                    "include_comments": False,
                }
            ),
            ConnectorRun(http=http, acl_context=_CTX),
        )
    assert {d.external_id for d in res.docs} == {"team:t-eng", "issue:i-eng"}


async def test_429_rate_limit_retries_and_errors_are_typed(guard_stub: None) -> None:
    fake = FakeLinear()
    fake.add_team("t-eng", key="ENG", name="Engineering", private=False)
    fake.rate_limit_next = 2

    async with _client(fake) as http:
        res = await LinearConnector.sync(_source(), ConnectorRun(http=http, acl_context=_CTX))
    assert len(res.docs) == 1

    # Exhausted 429 → linear_rate_limited.
    fake.rate_limit_next = 5
    async with _client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await LinearConnector.sync(_source(), ConnectorRun(http=http, acl_context=_CTX))
    assert exc_info.value.code == "linear_rate_limited"

    # GraphQL error → linear_api_error (no vendor leakage).
    fake.rate_limit_next = 0
    fake.graphql_error = [{"message": "internal vendor stacktrace"}]
    async with _client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await LinearConnector.sync(_source(), ConnectorRun(http=http, acl_context=_CTX))
    assert exc_info.value.code == "linear_api_error"
    assert "stacktrace" not in exc_info.value.detail


# --- incremental sync, deletions & team cascade ------------------------------


async def test_incremental_sync_handles_upserts_deletions_pagination_and_standalone_comments(
    guard_stub: None,
) -> None:
    fake = FakeLinear()
    fake.issue_page_size = 1
    eng = fake.add_team(
        "t-eng", key="ENG", name="Engineering", private=False, updated_at="2026-07-18T08:00:00Z"
    )
    other = fake.add_team(
        "t-mkt", key="MKT", name="Marketing", private=False, updated_at="2026-07-18T08:00:00Z"
    )

    fake.add_issue(
        "iss-live",
        identifier="ENG-10",
        title="Updated issue",
        team=eng,
        updated_at="2026-07-18T11:00:00Z",
        comments=[
            {
                "id": "c-live",
                "body": "Fresh reply",
                "url": "https://linear.app/acme/issue/ENG-10#comment-c-live",
                "updatedAt": "2026-07-18T11:00:00Z",
                "archivedAt": None,
            },
            {
                "id": "c-del",
                "body": "Deleted reply",
                "updatedAt": "2026-07-18T11:01:00Z",
                "archivedAt": "2026-07-18T11:01:00Z",
            },
        ],
    )
    fake.add_issue(
        "iss-trashed",
        identifier="ENG-11",
        title="Trashed issue",
        team=eng,
        trashed=True,
        updated_at="2026-07-18T11:02:00Z",
        comments=[{"id": "c-of-trashed", "body": "Gone too", "archivedAt": None}],
    )
    fake.add_issue(
        "iss-archived",
        identifier="ENG-12",
        title="Archived issue",
        team=eng,
        archived_at="2026-07-18T11:03:00Z",
        updated_at="2026-07-18T11:03:00Z",
    )
    fake.add_issue(
        "iss-moved-out",
        identifier="MKT-5",
        title="Moved to MKT",
        team=other,
        updated_at="2026-07-18T11:04:00Z",
    )
    fake.add_project(
        "p-del",
        name="Old Project",
        teams=[eng],
        archived_at="2026-07-18T11:05:00Z",
        updated_at="2026-07-18T11:05:00Z",
    )
    fake.add_cycle(
        "cyc-del",
        number=3,
        team=eng,
        archived_at="2026-07-18T11:06:00Z",
        updated_at="2026-07-18T11:06:00Z",
    )
    fake.standalone_comments.append(
        {
            "id": "c-standalone-del",
            "body": "Deleted independently",
            "updatedAt": "2026-07-18T11:07:00Z",
            "archivedAt": "2026-07-18T11:07:00Z",
            "issue": {"id": "iss-old", "identifier": "ENG-1", "title": "Old", "team": eng},
        }
    )

    async with _client(fake) as http:
        pages = await _drain(
            LinearConnector.fetch_changes(
                _source({"team_keys": ["ENG"]}),
                "linear-v1:2026-07-18T10:30:00Z",
                ConnectorRun(http=http, acl_context=_CTX),
            )
        )

    assert len(pages) == 4  # 4 updated issues at page_size=1
    all_upserts = {d.external_id for p in pages for d in p.upserts}
    all_deleted = set().union(*(p.deleted_external_ids for p in pages))
    assert all_upserts == {"issue:iss-live", "comment:c-live"}
    assert all_deleted == {
        "comment:c-del",
        "issue:iss-trashed",
        "comment:c-of-trashed",
        "issue:iss-archived",
        "issue:iss-moved-out",
        "project:p-del",
        "cycle:cyc-del",
        "comment:c-standalone-del",
    }
    assert all(p.integrity is PageIntegrity.COMPLETE for p in pages)
    assert pages[-1].next_cursor == "linear-v1:2026-07-18T11:07:00Z"


async def test_incremental_sync_team_cascade_and_fail_closed_signals(guard_stub: None) -> None:
    fake = FakeLinear()
    sec = fake.add_team(
        "t-sec",
        key="SEC",
        name="Security",
        private=True,
        updated_at="2026-07-18T11:30:00Z",
        members=[{"id": "u1", "email": "alice@acme.test", "active": True, "admin": False}],
    )
    fake.add_issue(
        "iss-sec-old",
        identifier="SEC-1",
        title="Older issue under changed team",
        team=sec,
        updated_at="2026-07-18T09:00:00Z",  # older than cursor, refreshed by cascade!
    )

    # 1. Healthy cascade emits stale_scope_ids AND refreshes descendant ACL.
    async with _client(fake) as http:
        pages = await _drain(
            LinearConnector.fetch_changes(
                _source(),
                "linear-v1:2026-07-18T11:00:00Z",
                ConnectorRun(http=http, acl_context=_CTX),
            )
        )
    assert len(pages) == 1
    assert pages[0].stale_scope_ids == frozenset({"team:t-sec"})
    assert pages[0].integrity is PageIntegrity.COMPLETE
    upserted = {d.external_id: d for d in pages[0].upserts}
    assert "issue:iss-sec-old" in upserted
    assert upserted["issue:iss-sec-old"].acl is not None
    assert upserted["issue:iss-sec-old"].acl.principals == frozenset({f"user:{_ALICE_ID}"})

    # 2. Enumeration failure during cascade ⇒ PageIntegrity.INCOMPLETE.
    fake.fail_team_issues.add("t-sec")
    async with _client(fake) as http:
        pages_err = await _drain(
            LinearConnector.fetch_changes(
                _source(),
                "linear-v1:2026-07-18T11:00:00Z",
                ConnectorRun(http=http, acl_context=_CTX),
            )
        )
    assert pages_err[0].stale_scope_ids == frozenset({"team:t-sec"})
    assert pages_err[0].integrity is PageIntegrity.INCOMPLETE

    # 3. Budget exhaustion during cascade ⇒ PageIntegrity.INCOMPLETE.
    fake.fail_team_issues.clear()
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_issue(
            f"bulk-{idx}",
            identifier=f"SEC-{idx + 10}",
            title=f"Bulk {idx}",
            team=sec,
            updated_at="2026-07-18T09:00:00Z",
        )
    async with _client(fake) as http:
        pages_budget = await _drain(
            LinearConnector.fetch_changes(
                _source(),
                "linear-v1:2026-07-18T11:00:00Z",
                ConnectorRun(http=http, acl_context=_CTX),
            )
        )
    assert pages_budget[0].integrity is PageIntegrity.INCOMPLETE


async def test_archived_team_emits_deletion_and_stale_scope(guard_stub: None) -> None:
    fake = FakeLinear()
    fake.add_team(
        "t-old",
        key="OLD",
        name="Deprecated",
        private=True,
        archived_at="2026-07-18T11:15:00Z",
        updated_at="2026-07-18T11:15:00Z",
    )
    async with _client(fake) as http:
        pages = await _drain(
            LinearConnector.fetch_changes(
                _source(),
                "linear-v1:2026-07-18T11:00:00Z",
                ConnectorRun(http=http, acl_context=_CTX),
            )
        )
    assert "team:t-old" in pages[0].deleted_external_ids
    assert "team:t-old" in pages[0].stale_scope_ids


async def test_expired_or_malformed_cursor_raises_cursor_expired_before_any_page(
    guard_stub: None,
) -> None:
    fake = FakeLinear()
    for bad_cursor in ("", "garbage", "linear-v1:not-a-date", "linear-v1:2026-07-18T10:00:00"):
        async with _client(fake) as http:
            yielded: list[SyncPage] = []
            with pytest.raises(CursorExpiredError):
                async for page in LinearConnector.fetch_changes(
                    _source(), bad_cursor, ConnectorRun(http=http, acl_context=_CTX)
                ):
                    yielded.append(page)
            assert yielded == []

    # Provider GraphQL CURSOR_EXPIRED error also maps to CursorExpiredError.
    fake.graphql_error = [{"message": "expired", "extensions": {"code": "CURSOR_EXPIRED"}}]
    async with _client(fake) as http:
        with pytest.raises(CursorExpiredError):
            await _drain(
                LinearConnector.fetch_changes(
                    _source(),
                    "linear-v1:2026-07-18T10:00:00Z",
                    ConnectorRun(http=http, acl_context=_CTX),
                )
            )


async def test_transient_replay_fault_is_connector_error_not_cursor_expired(
    guard_stub: None,
) -> None:
    fake = FakeLinear()
    fake.http_error_status = 502
    async with _client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                LinearConnector.fetch_changes(
                    _source(),
                    "linear-v1:2026-07-18T10:00:00Z",
                    ConnectorRun(http=http, acl_context=_CTX),
                )
            )
    assert not isinstance(exc_info.value, CursorExpiredError)
    assert exc_info.value.code == "linear_api_error"


# --- ACL mirroring & INV-1 / INV-2 negative tests ----------------------------


def test_acl_mapping_and_multi_team_intersection_fail_closed() -> None:
    pub_raw = build_team_acl_payload({"id": "t1", "private": False, "archivedAt": None}, [])
    priv_ab_raw = build_team_acl_payload(
        {"id": "t2", "private": True, "archivedAt": None},
        [
            {"email": "alice@acme.test", "active": True, "admin": True},
            {"email": "bob@acme.test", "active": True, "admin": False},
            {"email": "unattested@acme.test", "active": True, "admin": False},
            {"email": "carol@acme.test", "active": False, "admin": False},
        ],
    )
    priv_bc_raw = build_team_acl_payload(
        {"id": "t3", "private": True, "archivedAt": None},
        [
            {"email": "bob@acme.test", "active": True, "admin": False},
            {"email": "carol@acme.test", "active": True, "admin": False},
        ],
    )
    missing_private_raw = build_team_acl_payload({"id": "t4"}, [])

    pub = map_acl(pub_raw, _CTX)
    priv_ab = map_acl(priv_ab_raw, _CTX)
    priv_bc = map_acl(priv_bc_raw, _CTX)

    assert pub == frozenset({"tenant"})
    assert priv_ab == frozenset({f"user:{_ALICE_ID}", f"user:{_BOB_ID}"})
    assert f"user:{_CAROL_ID}" not in priv_ab  # inactive member denied
    assert map_acl(missing_private_raw, _CTX) == frozenset()  # fail closed

    # Multi-team project intersection:
    assert intersect_team_acls([pub, pub]) == frozenset({"tenant"})
    assert intersect_team_acls([pub, priv_ab]) == priv_ab
    assert intersect_team_acls([priv_ab, pub]) == priv_ab
    assert intersect_team_acls([priv_ab, priv_bc]) == frozenset({f"user:{_BOB_ID}"})
    assert intersect_team_acls([]) == frozenset()


async def test_private_team_acl_isolation_in_sql_and_opensearch_inv1_inv2() -> None:
    """INV-1 & INV-2 negative proof across both retrieval chokepoints.

    Seeds real Postgres-equivalent SQL rows and OpenSearch chunks from
    ``LinearConnector.map_acl`` output and proves:
    * Private-team member (Alice) sees the private issue in SQL and OpenSearch.
    * Same-tenant non-member (Carol) sees ZERO hits in SQL and OpenSearch, even
      if she owns the source or holds an explicit Lumen grant on the document.
    * Cross-tenant user (Dave in Tenant B) sees ZERO hits in both stores (INV-1).
    * Stale ACL (beyond freshness window) denies even the private-team member.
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
            carol = await users_a.create(
                email="carol@acme.test", password_hash="h", roles=[Role.ADMIN]
            )
            dave = await UserRepository(session, tenant_b.id).create(
                email="dave@globex.test", password_hash="h", roles=[Role.ADMIN]
            )
            ctx = AclMappingContext(
                email_to_user_id={"alice@acme.test": alice.id, "carol@acme.test": carol.id},
                evaluated_at=now,
            )
            priv_principals = LinearConnector.map_acl(
                build_team_acl_payload(
                    {"id": "t-sec", "private": True, "archivedAt": None},
                    [{"email": "alice@acme.test", "active": True, "admin": False}],
                ),
                ctx,
            )
            pub_principals = LinearConnector.map_acl(
                build_team_acl_payload({"id": "t-eng", "private": False, "archivedAt": None}, []),
                ctx,
            )

            col = await CollectionRepository(session, tenant_a.id).create(
                owner_id=carol.id, name="linear: acme"
            )
            docs_repo = DocumentRepository(session, tenant_a.id)
            chunks_repo = ChunkRepository(session, tenant_a.id)
            priv_doc = await docs_repo.create(
                owner_id=carol.id,  # Carol owns the row, yet MUST be denied (acl_enforced!)
                collection_id=col.id,
                filename="SEC-1.txt",
                mime_type="text/plain",
                size_bytes=10,
                storage_key="k1",
                status=DocumentStatus.READY,
                acl_enforced=True,
                acl_principals=sorted(priv_principals),
                acl_synced_at=now,
                acl_scope_ids=["team:t-sec"],
            )
            # Even an explicit Lumen grant to Carol must NOT widen an enforced Linear doc.
            session.add(
                models.Grant(
                    tenant_id=tenant_a.id,
                    resource_type="document",
                    resource_id=priv_doc.id,
                    principal_type="user",
                    principal_id=carol.id,
                    role="viewer",
                    granted_by=carol.id,
                )
            )
            pub_doc = await docs_repo.create(
                owner_id=carol.id,
                collection_id=col.id,
                filename="ENG-1.txt",
                mime_type="text/plain",
                size_bytes=10,
                storage_key="k2",
                status=DocumentStatus.READY,
                acl_enforced=True,
                acl_principals=sorted(pub_principals),
                acl_synced_at=now,
                acl_scope_ids=["team:t-eng"],
            )
            stale_doc = await docs_repo.create(
                owner_id=carol.id,
                collection_id=col.id,
                filename="SEC-STALE.txt",
                mime_type="text/plain",
                size_bytes=10,
                storage_key="k3",
                status=DocumentStatus.READY,
                acl_enforced=True,
                acl_principals=sorted(priv_principals),
                acl_synced_at=now - timedelta(hours=48),
                acl_scope_ids=["team:t-sec"],
            )
            doc_names = {
                priv_doc.id: priv_doc.filename,
                pub_doc.id: pub_doc.filename,
                stale_doc.id: stale_doc.filename,
            }
            indexed_chunks: list[IndexedChunk] = []
            for doc, principals, synced_at, scopes in (
                (priv_doc, priv_principals, now, ("team:t-sec",)),
                (pub_doc, pub_principals, now, ("team:t-eng",)),
                (stale_doc, priv_principals, now - timedelta(hours=48), ("team:t-sec",)),
            ):
                [chunk] = await chunks_repo.replace_for_document(
                    doc.id,
                    [
                        ChunkInput(
                            text=f"{doc.filename} secret payload",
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
                        document_id=doc.id,
                        tenant_id=tenant_a.id,
                        owner_id=doc.owner_id,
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
                        query_text="secret payload",
                        embedding=[0.1] * DIM,
                        allow=flt,
                        k=50,
                    )
                    return {doc_names[hit.document_id] for hit in hits}

                # Alice (private team member): sees SEC-1 & ENG-1, NOT SEC-STALE.
                alice_allow = AllowSet.for_user(tenant_id=tenant_a.id, user_id=alice.id)
                alice_sql = {
                    r.document_name
                    for r in await queries.list_documents(session, allow_set=alice_allow, k=50)
                }
                assert alice_sql == {"SEC-1.txt", "ENG-1.txt"}
                assert await _visible_in_engine(tenant_a.id, alice.id, frozenset()) == {
                    "SEC-1.txt",
                    "ENG-1.txt",
                }

                # Carol (non-member, even as row owner + explicit grantee): ZERO hits on SEC-1!
                carol_allow = AllowSet.for_user(tenant_id=tenant_a.id, user_id=carol.id)
                carol_sql = {
                    r.document_name
                    for r in await queries.list_documents(session, allow_set=carol_allow, k=50)
                }
                assert carol_sql == {"ENG-1.txt"}
                assert await _visible_in_engine(
                    tenant_a.id, carol.id, frozenset({priv_doc.id})
                ) == {"ENG-1.txt"}

                # Dave (cross-tenant, INV-1): ZERO hits in both stores!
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

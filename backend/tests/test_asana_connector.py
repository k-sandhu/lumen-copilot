"""Offline tests for the Asana connector (Issue #1157, ADR-0019).

Exercises the real Asana connector against an in-memory Asana REST v1.0 double
behind the framework's real guarded client
(:func:`app.connectors.oauth.build_authenticated_client`), covering:

* registry auto-discovery, OAuth spec, config validation, and health probe;
* full sync (workspaces, projects, tasks, stories/comments, attachments,
  deep links, pagination, 429 retry, baseline `/events` handshake);
* incremental sync via `/events` sync tokens (upserts, story/attachment events,
  deleted tasks, multi-page `has_more`, HTTP 412 `CursorExpiredError`, 500
  typed fault, project ACL cascades, enumeration failure & budget exhaustion);
* `modified_since` fallback & deleted-task reconciliation;
* pure fail-closed `map_acl` (public vs private project membership, task
  follower intersection, INV-1/INV-2 negative tests);
* conformance & execution-context prohibitions.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

import app.net.egress as net_egress
from app.connectors.asana import CONNECTOR, AsanaConnector
from app.connectors.asana.acl import map_acl
from app.connectors.asana.connector import (
    _CASCADE_REFETCH_BUDGET,
    _build_project_acl_raw,
    _encode_cursor,
    _hash_acl,
    extract_html_notes,
)
from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorRun,
    CursorExpiredError,
    PageIntegrity,
    SyncPage,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.core.config import get_settings
from app.domain.entities import Source, SourceStatus
from tests.conformance import kit
from tests.conformance.prohibitions import (
    check_execution_context_prohibitions,
    connector_package_path,
)

_ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_CHARLIE_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _ALICE_ID,
        "bob@acme.test": _BOB_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


class FakeAsana:
    """Scriptable in-memory Asana REST API v1.0 double for offline tests."""

    def __init__(self) -> None:
        self.me_email: str | None = "admin@acme.test"
        self.workspaces: dict[str, dict[str, Any]] = {
            "ws-1": {"gid": "ws-1", "name": "Acme Workspace", "is_organization": True}
        }
        self.projects: dict[str, dict[str, Any]] = {}
        self.memberships: dict[str, list[dict[str, Any]]] = {}
        self.tasks_by_project: dict[str, list[str]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.stories: dict[str, list[dict[str, Any]]] = {}
        self.attachments: dict[str, list[dict[str, Any]]] = {}
        self.downloads: dict[str, bytes] = {}
        self.initial_sync_tokens: dict[str, str] = {}
        self.events_by_token: dict[tuple[str, str], dict[str, Any]] = {}
        self.expired_tokens: set[str] = set()
        self.fault_tokens: set[str] = set()
        self.fail_memberships_for: set[str] = set()
        self.fail_tasks_for: set[str] = set()
        self.fail_all = False
        self.rate_limit_once_paths: set[str] = set()
        self.page_size: int | None = None
        self.requests: list[tuple[str, dict[str, str]]] = []

    def add_project(
        self,
        gid: str,
        *,
        name: str = "Engineering",
        notes: str = "Project roadmap and tracking.",
        privacy_setting: str = "private_to_members",
        public: bool = False,
        archived: bool = False,
        workspace_gid: str = "ws-1",
        memberships: list[dict[str, Any]] | None = None,
        sync_token: str | None = None,
    ) -> dict[str, Any]:
        project: dict[str, Any] = {
            "gid": gid,
            "name": name,
            "notes": notes,
            "privacy_setting": privacy_setting,
            "public": public,
            "archived": archived,
            "permalink_url": f"https://app.asana.com/0/{gid}/list",
            "modified_at": "2026-07-18T10:00:00Z",
            "workspace": self.workspaces[workspace_gid],
            "team": {"gid": "team-1", "name": "Core"},
            "owner": {"gid": "u-alice", "name": "Alice", "email": "alice@acme.test"},
        }
        self.projects[gid] = project
        self.memberships[gid] = (
            list(memberships)
            if memberships is not None
            else [
                {
                    "gid": f"mem-{gid}-alice",
                    "member": {
                        "gid": "u-alice",
                        "name": "Alice",
                        "email": "alice@acme.test",
                        "resource_type": "user",
                    },
                    "access_level": "editor",
                }
            ]
        )
        self.tasks_by_project.setdefault(gid, [])
        self.initial_sync_tokens[gid] = sync_token or f"init-tok-{gid}"
        return project

    def add_task(
        self,
        project_gid: str,
        task_gid: str,
        *,
        name: str = "Ship Asana connector",
        notes: str = "Implement incremental sync and ACL mirroring.",
        html_notes: str = "",
        completed: bool = False,
        modified_at: str = "2026-07-18T10:05:00Z",
        section: str = "In Progress",
        assignee_email: str = "alice@acme.test",
        followers: list[dict[str, Any]] | None = None,
        restrict_to_followers: bool = False,
        stories: list[dict[str, Any]] | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        task: dict[str, Any] = {
            "gid": task_gid,
            "name": name,
            "notes": notes,
            "html_notes": html_notes,
            "completed": completed,
            "due_on": "2026-08-01",
            "modified_at": modified_at,
            "permalink_url": f"https://app.asana.com/0/{project_gid}/{task_gid}/f",
            "assignee": {"gid": "u-1", "name": "Alice", "email": assignee_email},
            "followers": followers if followers is not None else [],
            "projects": [{"gid": project_gid, "name": self.projects[project_gid]["name"]}],
            "memberships": [
                {
                    "project": {"gid": project_gid},
                    "section": {"name": section},
                }
            ],
            "tags": [{"name": "connectors"}],
            "custom_fields": [{"name": "Priority", "display_value": "P1"}],
        }
        if restrict_to_followers:
            task["restrict_to_followers"] = True
        self.tasks[task_gid] = task
        if task_gid not in self.tasks_by_project.setdefault(project_gid, []):
            self.tasks_by_project[project_gid].append(task_gid)
        self.stories[task_gid] = list(stories) if stories is not None else []
        self.attachments[task_gid] = list(attachments) if attachments is not None else []
        return task

    def _paginate(self, items: list[dict[str, Any]], offset: str | None) -> dict[str, Any]:
        if self.page_size is None:
            return {"data": items, "next_page": None}
        start = int(offset) if offset is not None else 0
        chunk = items[start : start + self.page_size]
        next_start = start + self.page_size
        next_page = (
            {"offset": str(next_start), "path": "/paginated"} if next_start < len(items) else None
        )
        return {"data": chunk, "next_page": next_page}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        self.requests.append((path, params))

        if self.fail_all:
            return httpx.Response(500, json={"errors": [{"message": "asana unavailable"}]})

        if path in self.rate_limit_once_paths:
            self.rate_limit_once_paths.remove(path)
            return httpx.Response(
                429,
                headers={"Retry-After": "0"},
                json={"errors": [{"message": "rate limited"}]},
            )

        if path == "/api/1.0/users/me":
            return self._json({"data": {"gid": "me-1", "name": "Admin", "email": self.me_email}})

        if path.startswith("/api/1.0/workspaces/") and path.endswith("/projects"):
            ws_gid = path.split("/workspaces/")[1].split("/projects")[0]
            projs = [
                dict(p)
                for p in self.projects.values()
                if p.get("workspace", {}).get("gid") == ws_gid and not p.get("archived")
            ]
            return self._json(self._paginate(projs, params.get("offset")))

        if path.startswith("/api/1.0/workspaces/"):
            ws_gid = path.rsplit("/", 1)[1]
            ws = self.workspaces.get(ws_gid)
            if ws is None:
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return self._json({"data": dict(ws)})

        if path.endswith("/project_memberships"):
            proj_gid = path.split("/projects/")[1].split("/project_memberships")[0]
            if proj_gid in self.fail_memberships_for:
                return httpx.Response(500, json={"errors": [{"message": "acl error"}]})
            return self._json(
                self._paginate(list(self.memberships.get(proj_gid, [])), params.get("offset"))
            )

        if "/projects/" in path and path.endswith("/tasks"):
            proj_gid = path.split("/projects/")[1].split("/tasks")[0]
            if proj_gid in self.fail_tasks_for:
                return httpx.Response(500, json={"errors": [{"message": "tasks error"}]})
            task_gids = self.tasks_by_project.get(proj_gid, [])
            tasks = [dict(self.tasks[gid]) for gid in task_gids if gid in self.tasks]
            mod_since = params.get("modified_since")
            if mod_since:
                tasks = [t for t in tasks if str(t.get("modified_at", "")) >= mod_since]
            return self._json(self._paginate(tasks, params.get("offset")))

        if "/projects/" in path:
            proj_gid = path.rsplit("/", 1)[1]
            proj = self.projects.get(proj_gid)
            if proj is None:
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return self._json({"data": dict(proj)})

        if "/tasks/" in path and path.endswith("/stories"):
            task_gid = path.split("/tasks/")[1].split("/stories")[0]
            return self._json(
                self._paginate(list(self.stories.get(task_gid, [])), params.get("offset"))
            )

        if "/tasks/" in path and path.endswith("/attachments"):
            task_gid = path.split("/tasks/")[1].split("/attachments")[0]
            return self._json(
                self._paginate(list(self.attachments.get(task_gid, [])), params.get("offset"))
            )

        if "/tasks/" in path:
            task_gid = path.rsplit("/", 1)[1]
            task = self.tasks.get(task_gid)
            if task is None:
                return httpx.Response(404, json={"errors": [{"message": "not found"}]})
            return self._json({"data": dict(task)})

        if path == "/api/1.0/events":
            resource = params.get("resource", "")
            sync_tok = params.get("sync")
            if sync_tok is None:
                # Standard Asana HTTP 412 handshake returning a fresh sync token.
                tok = self.initial_sync_tokens.get(resource, f"init-tok-{resource}")
                return httpx.Response(
                    412,
                    content=json.dumps(
                        {"errors": [{"message": "Sync token invalid"}], "sync": tok}
                    ),
                    headers={"content-type": "application/json"},
                )
            if sync_tok in self.expired_tokens:
                return httpx.Response(
                    412,
                    json={"errors": [{"message": "Sync token expired"}], "sync": "fresh-ignored"},
                )
            if sync_tok in self.fault_tokens:
                return httpx.Response(500, json={"errors": [{"message": "transient fault"}]})
            page = self.events_by_token.get((resource, sync_tok))
            if page is None:
                page = {"data": [], "sync": f"{sync_tok}-next", "has_more": False}
            return self._json(page)

        if path in self.downloads:
            content = self.downloads[path]
            return httpx.Response(
                200,
                content=content,
                headers={"Content-Length": str(len(content))},
            )

        return httpx.Response(404, json={"errors": [{"message": f"unrouted {path}"}]})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )


def _source(config: dict[str, object] | None = None) -> Source:
    now = datetime.now(UTC)
    cfg = config if config is not None else {"workspace_gid": "ws-1", "project_gids": ["proj-1"]}
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=_ALICE_ID,
        type="asana",
        config=CONNECTOR.validate_config(cfg),
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@asynccontextmanager
async def _guarded_client(fake: FakeAsana) -> AsyncIterator[httpx.AsyncClient]:
    spec = CONNECTOR.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token="asana-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(iterator: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in iterator]


@pytest.fixture
def stub_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "52.22.14.1")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


# --- discovery, oauth, config, health ----------------------------------------


def test_asana_is_auto_discovered_by_registry() -> None:
    assert "asana" in registered_types()
    assert get_connector("asana") is CONNECTOR


def test_asana_oauth_spec() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://app.asana.com/-/oauth_authorize"
    assert spec.token_url == "https://app.asana.com/-/oauth_token"
    assert spec.allowed_hosts == ("app.asana.com",)
    assert "tasks:read" in spec.scopes
    assert "projects:read" in spec.scopes
    assert spec.client_id == get_settings().asana_oauth_client_id
    assert spec.client_secret == get_settings().asana_oauth_client_secret


def test_validate_config_normalizes_and_deduplicates() -> None:
    normalized = CONNECTOR.validate_config(
        {
            "workspace_gid": "ws-1",
            "project_gids": [" proj-1 ", "proj-2", "proj-1"],
            "include_comments": False,
            "include_attachments": False,
            "include_completed": False,
        }
    )
    assert normalized == {
        "workspace_gid": "ws-1",
        "project_gids": ["proj-1", "proj-2"],
        "include_comments": False,
        "include_attachments": False,
        "include_completed": False,
    }


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"workspace_gid": ""},
        {"workspace_gid": "../evil"},
        {"workspace_gid": "ws-1", "project_gids": []},
        {"workspace_gid": "ws-1", "project_gids": ["proj/evil"]},
        {"workspace_gid": "ws-1", "include_comments": "yes"},
        {"workspace_gid": "ws-1", "include_attachments": 1},
        {"workspace_gid": "ws-1", "include_completed": "no"},
        {"workspace_gid": "ws-1", "unexpected_key": True},
    ],
)
def test_validate_config_rejects_invalid_inputs(bad: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad)
    assert exc_info.value.code == "invalid_config"


async def test_health_and_account_email(stub_egress: None) -> None:
    fake = FakeAsana()
    src = _source()
    async with _guarded_client(fake) as http:
        assert await CONNECTOR.fetch_account_email(http) == "admin@acme.test"
        healthy = await CONNECTOR.health(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert healthy.healthy is True
        assert healthy.detail == "admin@acme.test"

    fake.fail_all = True
    async with _guarded_client(fake) as http:
        unhealthy = await CONNECTOR.health(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert unhealthy.healthy is False
        assert unhealthy.detail == "ConnectorError"


def test_extract_html_notes_strips_tags_and_preserves_lists() -> None:
    html = (
        "<body><p>Summary <strong>item</strong></p>"
        "<ul><li>First</li><li>Second</li></ul>"
        "<script>alert(1)</script></body>"
    )
    text = extract_html_notes(html)
    assert "Summary item" in text
    assert "- First" in text
    assert "- Second" in text
    assert "alert" not in text


# --- full sync ---------------------------------------------------------------


async def test_full_sync_indexes_projects_tasks_stories_attachments_and_deep_links(
    stub_egress: None,
) -> None:
    fake = FakeAsana()
    fake.add_project(
        "proj-1",
        name="Security Launch",
        privacy_setting="private_to_members",
        public=False,
        sync_token="tok-baseline-1",
    )
    fake.add_task(
        "proj-1",
        "task-1",
        name="Audit ACLs",
        notes="",
        html_notes="<body><p>Verify private project enforcement.</p></body>",
        stories=[
            {
                "gid": "s-1",
                "resource_subtype": "comment_added",
                "text": "Confirmed fail-closed mapping.",
                "created_at": "2026-07-18T10:10:00Z",
                "created_by": {"name": "Alice", "email": "alice@acme.test"},
            },
            {
                "gid": "s-2",
                "resource_subtype": "assigned",
                "text": "assigned to Alice",
            },
        ],
        attachments=[
            {
                "gid": "att-1",
                "name": "spec.pdf",
                "download_url": "https://app.asana.com/api/1.0/attachments/att-1/download",
                "view_url": "https://app.asana.com/0/proj-1/task-1/att-1",
                "size": 12,
                "created_at": "2026-07-18T10:12:00Z",
            },
            {
                "gid": "att-ext",
                "name": "External Deck.pdf",
                "download_url": "https://drive.google.com/file/d/external",
                "view_url": "https://drive.google.com/file/d/external",
            },
        ],
    )
    fake.downloads["/api/1.0/attachments/att-1/download"] = b"%PDF-1.7-ok!"

    src = _source({"workspace_gid": "ws-1"})  # workspace-wide project discovery
    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert result.baseline_cursor is not None
    cursor_data = json.loads(result.baseline_cursor)
    assert cursor_data["projects"]["proj-1"]["sync_token"] == "tok-baseline-1"
    assert cursor_data["projects"]["proj-1"]["task_gids"] == ["task-1"]

    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {"project:proj-1", "task:task-1", "attachment:att-1"}
    # External attachment was skipped for binary download (pinned host guard) & counted.
    assert result.skipped_count == 1

    proj_doc = by_id["project:proj-1"]
    assert proj_doc.url == "https://app.asana.com/0/proj-1/list"
    assert proj_doc.acl is not None
    assert proj_doc.acl.principals == frozenset({f"user:{_ALICE_ID}"})
    assert proj_doc.acl.scope_ids == frozenset({"workspace:ws-1", "project:proj-1"})

    task_doc = by_id["task:task-1"]
    assert task_doc.url == "https://app.asana.com/0/proj-1/task-1/f"
    assert "Verify private project enforcement." in task_doc.text
    assert "## Comments" in task_doc.text
    assert "Confirmed fail-closed mapping." in task_doc.text
    assert "assigned to Alice" not in task_doc.text
    assert "External Deck.pdf" in task_doc.text
    assert task_doc.acl is not None
    assert task_doc.acl.principals == frozenset({f"user:{_ALICE_ID}"})
    assert task_doc.acl.scope_ids == frozenset({"workspace:ws-1", "project:proj-1", "task:task-1"})

    att_doc = by_id["attachment:att-1"]
    assert att_doc.data == b"%PDF-1.7-ok!"
    assert att_doc.mime_type == "application/pdf"
    assert att_doc.url == "https://app.asana.com/0/proj-1/task-1/att-1"
    assert att_doc.acl == task_doc.acl

    # Verify /events handshake happened BEFORE task enumeration.
    paths = [p for p, _ in fake.requests]
    assert paths.index("/api/1.0/events") < paths.index("/api/1.0/projects/proj-1/tasks")


async def test_full_sync_skips_oversized_attachment_and_respects_pagination_and_429(
    stub_egress: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASANA_FETCH_MAX_BYTES", "8")
    get_settings.cache_clear()
    try:
        fake = FakeAsana()
        fake.page_size = 1
        fake.rate_limit_once_paths.add("/api/1.0/projects/proj-1/tasks")
        fake.add_project("proj-1", privacy_setting="public_to_workspace", public=True)
        fake.add_task(
            "proj-1",
            "t-1",
            name="Task 1",
            attachments=[
                {
                    "gid": "att-big",
                    "name": "huge.pdf",
                    "download_url": "https://app.asana.com/api/1.0/attachments/att-big/download",
                }
            ],
        )
        fake.add_task("proj-1", "t-2", name="Task 2", completed=True)
        fake.downloads["/api/1.0/attachments/att-big/download"] = b"0123456789-too-big"

        src = _source(
            {
                "workspace_gid": "ws-1",
                "project_gids": ["proj-1"],
                "include_completed": False,
            }
        )
        async with _guarded_client(fake) as http:
            result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

        by_id = {d.external_id: d for d in result.docs}
        assert set(by_id) == {"project:proj-1", "task:t-1"}
        assert by_id["task:t-1"].acl is not None
        assert by_id["task:t-1"].acl.principals == frozenset({"tenant", f"user:{_ALICE_ID}"})
        assert result.skipped_count == 1
    finally:
        get_settings.cache_clear()


async def test_full_sync_fails_closed_when_project_memberships_fail(stub_egress: None) -> None:
    fake = FakeAsana()
    fake.add_project("proj-1")
    fake.add_task("proj-1", "task-1")
    fake.fail_memberships_for.add("proj-1")

    src = _source()
    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert result.docs == ()
    assert result.skipped_count == 1


# --- incremental sync via /events sync token ---------------------------------


async def test_incremental_events_upserts_story_refresh_and_deletions(stub_egress: None) -> None:
    fake = FakeAsana()
    proj = fake.add_project("proj-1", privacy_setting="private_to_members", public=False)
    fake.add_task("proj-1", "task-1", name="Updated Task")
    fake.add_task(
        "proj-1",
        "task-2",
        name="Commented Task",
        stories=[
            {
                "gid": "st-9",
                "resource_subtype": "comment_added",
                "text": "New review comment",
                "created_by": {"name": "Alice"},
            }
        ],
    )
    acl_hash = _hash_acl(_build_project_acl_raw(proj, fake.memberships["proj-1"]))

    fake.events_by_token[("proj-1", "tok-1")] = {
        "data": [
            {"action": "changed", "resource": {"gid": "task-1", "resource_type": "task"}},
            {"action": "deleted", "resource": {"gid": "task-gone", "resource_type": "task"}},
            {
                "action": "added",
                "resource": {"gid": "st-9", "resource_type": "story"},
                "parent": {"gid": "task-2", "resource_type": "task"},
            },
            {
                "action": "deleted",
                "resource": {"gid": "att-old", "resource_type": "attachment"},
            },
        ],
        "sync": "tok-2",
        "has_more": True,
    }
    fake.events_by_token[("proj-1", "tok-2")] = {
        "data": [
            # Task disappears between event & GET /tasks/task-vanished → 404 → deleted.
            {"action": "changed", "resource": {"gid": "task-vanished", "resource_type": "task"}},
        ],
        "sync": "tok-3",
        "has_more": False,
    }

    cursor = _encode_cursor(
        workspace_gid="ws-1",
        since="2026-07-18T10:00:00Z",
        projects={
            "proj-1": {
                "sync_token": "tok-1",
                "acl_hash": acl_hash,
                "task_gids": ["task-1", "task-2", "task-gone", "task-vanished"],
            }
        },
    )

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 2
    assert pages[0].integrity is PageIntegrity.COMPLETE
    assert {d.external_id for d in pages[0].upserts} == {"task:task-1", "task:task-2"}
    assert "New review comment" in next(
        d.text for d in pages[0].upserts if d.external_id == "task:task-2"
    )
    assert pages[0].deleted_external_ids == frozenset({"task:task-gone", "attachment:att-old"})
    assert json.loads(pages[0].next_cursor)["projects"]["proj-1"]["sync_token"] == "tok-2"

    assert pages[1].integrity is PageIntegrity.COMPLETE
    assert pages[1].deleted_external_ids == frozenset({"task:task-vanished"})
    final_cursor = json.loads(pages[1].next_cursor)
    assert final_cursor["projects"]["proj-1"]["sync_token"] == "tok-3"
    assert final_cursor["projects"]["proj-1"]["task_gids"] == ["task-1", "task-2"]


async def test_incremental_http_412_raises_cursor_expired_before_yielding(
    stub_egress: None,
) -> None:
    fake = FakeAsana()
    fake.add_project("proj-1")
    fake.expired_tokens.add("tok-stale")
    cursor = _encode_cursor(
        workspace_gid="ws-1",
        since="2026-07-18T10:00:00Z",
        projects={"proj-1": {"sync_token": "tok-stale", "acl_hash": "x", "task_gids": []}},
    )

    yielded: list[SyncPage] = []
    async with _guarded_client(fake) as http:
        with pytest.raises(CursorExpiredError):
            async for page in CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            ):
                yielded.append(page)
    assert yielded == []


async def test_incremental_http_500_raises_typed_connector_error_not_cursor_expired(
    stub_egress: None,
) -> None:
    fake = FakeAsana()
    fake.add_project("proj-1")
    fake.fault_tokens.add("tok-fault")
    cursor = _encode_cursor(
        workspace_gid="ws-1",
        since="2026-07-18T10:00:00Z",
        projects={"proj-1": {"sync_token": "tok-fault", "acl_hash": "x", "task_gids": []}},
    )

    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                )
            )
    assert not isinstance(exc_info.value, CursorExpiredError)
    assert exc_info.value.code == "asana_api_error"


async def test_incremental_project_acl_cascade_stamps_scope_and_reexamines_tasks(
    stub_egress: None,
) -> None:
    fake = FakeAsana()
    fake.add_project(
        "proj-1",
        privacy_setting="private_to_members",
        public=False,
        memberships=[
            {
                "gid": "m-alice",
                "member": {"gid": "u-alice", "email": "alice@acme.test", "resource_type": "user"},
                "access_level": "editor",
            }
        ],
    )
    fake.add_task("proj-1", "task-1", name="Secret Roadmap")

    # Cursor carries a prior acl_hash (e.g. when Bob also had access or project was public).
    cursor = _encode_cursor(
        workspace_gid="ws-1",
        since="2026-07-18T10:00:00Z",
        projects={
            "proj-1": {
                "sync_token": "tok-cascade",
                "acl_hash": "old-public-acl-hash",
                "task_gids": ["task-1", "task-removed"],
            }
        },
    )

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert "project:proj-1" in page.stale_scope_ids
    assert page.deleted_external_ids == frozenset({"task:task-removed"})
    by_id = {d.external_id: d for d in page.upserts}
    assert set(by_id) == {"project:proj-1", "task:task-1"}
    assert by_id["task:task-1"].acl is not None
    assert by_id["task:task-1"].acl.principals == frozenset({f"user:{_ALICE_ID}"})


async def test_incremental_cascade_enumeration_failure_and_budget_exhaustion_fail_closed(
    stub_egress: None,
) -> None:
    # 1. Enumeration failure
    fake_err = FakeAsana()
    fake_err.add_project("proj-1")
    fake_err.add_task("proj-1", "task-1")
    fake_err.fail_tasks_for.add("proj-1")
    cursor = _encode_cursor(
        workspace_gid="ws-1",
        since="2026-07-18T10:00:00Z",
        projects={
            "proj-1": {
                "sync_token": "tok-c",
                "acl_hash": "stale-hash",
                "task_gids": ["task-1"],
            }
        },
    )
    async with _guarded_client(fake_err) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert pages and pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "project:proj-1" in pages[0].stale_scope_ids

    # 2. Budget exhaustion
    fake_big = FakeAsana()
    fake_big.add_project("proj-1")
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake_big.add_task("proj-1", f"task-{idx}", name=f"Task {idx}")
    async with _guarded_client(fake_big) as http:
        pages_big = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert pages_big and pages_big[0].integrity is PageIntegrity.INCOMPLETE


# --- modified_since fallback & deleted-task reconciliation -------------------


async def test_modified_since_fallback_updates_changed_and_reconciles_deleted_tasks(
    stub_egress: None,
) -> None:
    fake = FakeAsana()
    proj = fake.add_project("proj-1", privacy_setting="private_to_members", public=False)
    fake.add_task("proj-1", "task-old", name="Old", modified_at="2026-07-18T09:00:00Z")
    fake.add_task("proj-1", "task-new", name="New", modified_at="2026-07-18T11:30:00Z")
    acl_hash = _hash_acl(_build_project_acl_raw(proj, fake.memberships["proj-1"]))

    cursor = _encode_cursor(
        workspace_gid="ws-1",
        since="2026-07-18T10:00:00Z",
        mode="modified_since",
        projects={
            "proj-1": {
                "sync_token": None,
                "acl_hash": acl_hash,
                "task_gids": ["task-old", "task-deleted"],
                "modified_since": "2026-07-18T10:00:00Z",
            }
        },
    )

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert {d.external_id for d in page.upserts} == {"task:task-new"}
    assert page.deleted_external_ids == frozenset({"task:task-deleted"})
    assert "task:task-deleted" in page.stale_scope_ids
    next_state = json.loads(page.next_cursor)["projects"]["proj-1"]
    assert next_state["modified_since"] == "2026-07-18T11:30:00Z"
    assert next_state["task_gids"] == ["task-new", "task-old"]


# --- INV-1 / INV-2 ACL & egress negative tests -------------------------------


def test_private_project_acl_strictly_restricts_to_attested_members() -> None:
    # Private project with Alice (attested), Charlie (unattested), an unexpanded team,
    # and a contradictory anyone entry must admit ONLY Alice.
    raw: dict[str, object] = {
        "privacy_setting": "private_to_members",
        "public": False,
        "permissions": [
            {"type": "user", "role": "editor", "email": "alice@acme.test"},
            {"type": "user", "role": "editor", "email": "charlie@acme.test"},
            {"type": "team", "role": "editor", "name": "engineering"},
            {"type": "anyone", "role": "viewer"},
        ],
    }
    principals = map_acl(raw, DEFAULT_CTX)
    assert principals == frozenset({f"user:{_ALICE_ID}"})
    assert "tenant" not in principals
    assert f"user:{_BOB_ID}" not in principals


def test_contradictory_private_and_public_flag_fails_closed() -> None:
    raw: dict[str, object] = {
        "privacy_setting": "private",
        "public": True,
        "permissions": [{"type": "anyone", "role": "viewer"}],
    }
    assert map_acl(raw, DEFAULT_CTX) == frozenset()


def test_task_follower_intersection_never_escalates_outside_private_project() -> None:
    # Private project has Alice as member; task restricts to followers [Alice, Bob].
    # Bob is attested in tenant AND a task follower, but NOT a project member ⇒ denied!
    raw: dict[str, object] = {
        "privacy_setting": "private_to_members",
        "public": False,
        "permissions": [{"type": "user", "role": "editor", "email": "alice@acme.test"}],
        "restrict_to_followers": True,
        "task_followers": [
            {"type": "user", "role": "viewer", "email": "alice@acme.test"},
            {"type": "user", "role": "viewer", "email": "bob@acme.test"},
        ],
    }
    assert map_acl(raw, DEFAULT_CTX) == frozenset({f"user:{_ALICE_ID}"})

    # Public project narrowed to follower Alice drops tenant and admits only Alice.
    public_narrowed: dict[str, object] = {
        "privacy_setting": "public_to_workspace",
        "public": True,
        "permissions": [{"type": "anyone", "role": "viewer"}],
        "restrict_to_followers": True,
        "task_followers": [{"type": "user", "role": "viewer", "email": "alice@acme.test"}],
    }
    assert map_acl(public_narrowed, DEFAULT_CTX) == frozenset({f"user:{_ALICE_ID}"})


async def test_egress_guard_blocks_off_allowlist_host(stub_egress: None) -> None:
    fake = FakeAsana()
    async with _guarded_client(fake) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.example.test/steal")


def test_asana_passes_conformance_rules_and_prohibitions() -> None:
    kit.check_protocol_surface(CONNECTOR, expected_name="asana")
    kit.check_domain_types_only(CONNECTOR)
    kit.check_oauth_spec(CONNECTOR.oauth_spec(), connector_name="asana")
    kit.check_map_acl_fail_closed(CONNECTOR.map_acl, DEFAULT_CTX, connector_name="asana")
    check_execution_context_prohibitions(connector_package_path("asana"))
    assert isinstance(CONNECTOR, type) and issubclass(CONNECTOR, AsanaConnector)

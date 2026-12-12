"""Offline tests for the read-only GitLab connector (Issue #1151, ADR-0019).

Exercises the real :class:`GitLabConnector` over the real framework guarded
client (:func:`app.connectors.oauth.build_authenticated_client`) backed by an
in-memory ``httpx.MockTransport`` — zero network sockets, zero vendor SDK.

Covers:
* auto-discovery, ``oauth_spec()``, and deployment config validation;
* full ``sync()`` across explicit projects, group-discovered projects,
  repository Markdown/docs/text files (with size cap + binary filtering),
  issues + notes, merge requests + notes, and wiki pages with deep links;
* incremental ``fetch_changes()`` with per-project ``updated_after`` cursors,
  deleted/archived projects, removed items, member/visibility ACL cascades,
  enumeration failure, budget exhaustion, HTTP 410 cursor expiry, and 429
  backoff;
* private project ACL negative tests (``INV-1``, ``INV-2``): non-members,
  unattested users, Guest-vs-Reporter thresholds, Minimal Access, confidential
  issues, internal visibility, blocked/expiring/bot members, and fail-closed
  member fetch failures;
* SDK conformance rules and ADR-0019 §4 AST prohibitions.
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
    SourceAcl,
    SyncPage,
)
from app.connectors.gitlab import CONNECTOR, GitLabConnector
from app.connectors.gitlab.connector import (
    _CASCADE_REFETCH_BUDGET,
    is_indexable_repo_file,
)
from app.connectors.oauth import build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.core.config import get_settings
from app.domain.entities import Source, SourceStatus
from tests.conformance import kit
from tests.conformance.prohibitions import (
    check_execution_context_prohibitions,
    connector_package_path,
)

ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
OTHER_TENANT_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


class FakeGitLab:
    """In-memory scriptable GitLab REST v4 double for offline connector tests."""

    def __init__(self) -> None:
        self.user_payload: dict[str, Any] = {
            "id": 1,
            "username": "admin",
            "email": "admin@acme.test",
        }
        self.projects_by_id: dict[int, dict[str, Any]] = {}
        self.project_id_by_ref: dict[str, int] = {}
        self.group_projects: dict[str, list[dict[str, Any]]] = {}
        self.members: dict[int, list[dict[str, Any]]] = {}
        self.repo_tree: dict[int, list[dict[str, Any]]] = {}
        self.repo_files: dict[tuple[int, str], bytes] = {}
        self.commits: dict[int, list[dict[str, Any]]] = {}
        self.issues: dict[int, list[dict[str, Any]]] = {}
        self.issue_notes: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.mrs: dict[int, list[dict[str, Any]]] = {}
        self.mr_notes: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.wikis: dict[int, list[dict[str, Any]]] = {}

        # Fault-injection hooks
        self.fail_all = False
        self.fail_members_for: set[int] = set()
        self.fail_issues_for: set[int] = set()
        self.expired_updated_after: set[str] = set()
        self.fault_updated_after: set[str] = set()
        self.rate_limit_remaining: int = 0
        self.requests: list[httpx.Request] = []
        self.issue_page_size: int | None = None

    def add_project(
        self,
        project_id: int,
        *,
        path_with_namespace: str,
        visibility: str = "private",
        archived: bool = False,
        marked_for_deletion_on: str | None = None,
        group_id: int | None = 50,
        default_branch: str = "main",
        last_activity_at: str = "2026-07-18T10:05:00Z",
        members: list[dict[str, Any]] | None = None,
        repository_access_level: str = "enabled",
        issues_access_level: str = "enabled",
        merge_requests_access_level: str = "enabled",
        wiki_access_level: str = "enabled",
        wiki_enabled: bool = True,
    ) -> dict[str, Any]:
        namespace: dict[str, Any] = (
            {"id": group_id, "kind": "group", "full_path": path_with_namespace.split("/")[0]}
            if group_id is not None
            else {"id": 999, "kind": "user", "full_path": path_with_namespace.split("/")[0]}
        )
        project: dict[str, Any] = {
            "id": project_id,
            "name": path_with_namespace.rsplit("/", 1)[-1],
            "path_with_namespace": path_with_namespace,
            "visibility": visibility,
            "archived": archived,
            "marked_for_deletion_on": marked_for_deletion_on,
            "default_branch": default_branch,
            "web_url": f"https://gitlab.com/{path_with_namespace}",
            "last_activity_at": last_activity_at,
            "namespace": namespace,
            "repository_access_level": repository_access_level,
            "issues_access_level": issues_access_level,
            "merge_requests_access_level": merge_requests_access_level,
            "wiki_access_level": wiki_access_level,
            "wiki_enabled": wiki_enabled,
        }
        self.projects_by_id[project_id] = project
        self.project_id_by_ref[path_with_namespace] = project_id
        self.project_id_by_ref[str(project_id)] = project_id
        self.members.setdefault(project_id, [])
        if members is not None:
            self.members[project_id] = list(members)
        self.repo_tree.setdefault(project_id, [])
        self.commits.setdefault(project_id, [])
        self.issues.setdefault(project_id, [])
        self.mrs.setdefault(project_id, [])
        self.wikis.setdefault(project_id, [])
        return project

    def add_repo_file(self, project_id: int, path: str, content: bytes) -> None:
        self.repo_tree.setdefault(project_id, []).append(
            {
                "id": f"blob-{path}",
                "name": path.rsplit("/", 1)[-1],
                "type": "blob",
                "path": path,
            }
        )
        self.repo_files[(project_id, path)] = content

    def add_issue(
        self,
        project_id: int,
        *,
        iid: int,
        title: str,
        description: str = "",
        state: str = "opened",
        confidential: bool = False,
        labels: list[str] | None = None,
        updated_at: str = "2026-07-18T10:05:00Z",
        notes: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        project = self.projects_by_id[project_id]
        issue: dict[str, Any] = {
            "id": project_id * 1000 + iid,
            "iid": iid,
            "title": title,
            "description": description,
            "state": state,
            "confidential": confidential,
            "labels": labels or [],
            "updated_at": updated_at,
            "web_url": f"{project['web_url']}/-/issues/{iid}",
        }
        self.issues.setdefault(project_id, []).append(issue)
        if notes is not None:
            self.issue_notes[(project_id, iid)] = list(notes)
        return issue

    def add_mr(
        self,
        project_id: int,
        *,
        iid: int,
        title: str,
        description: str = "",
        state: str = "opened",
        source_branch: str = "feat/demo",
        target_branch: str = "main",
        updated_at: str = "2026-07-18T10:06:00Z",
        notes: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        project = self.projects_by_id[project_id]
        mr: dict[str, Any] = {
            "id": project_id * 2000 + iid,
            "iid": iid,
            "title": title,
            "description": description,
            "state": state,
            "source_branch": source_branch,
            "target_branch": target_branch,
            "updated_at": updated_at,
            "web_url": f"{project['web_url']}/-/merge_requests/{iid}",
        }
        self.mrs.setdefault(project_id, []).append(mr)
        if notes is not None:
            self.mr_notes[(project_id, iid)] = list(notes)
        return mr

    def add_wiki(
        self,
        project_id: int,
        *,
        slug: str,
        title: str,
        content: str,
        updated_at: str = "2026-07-18T10:04:00Z",
    ) -> dict[str, Any]:
        wiki: dict[str, Any] = {
            "slug": slug,
            "title": title,
            "content": content,
            "updated_at": updated_at,
        }
        self.wikis.setdefault(project_id, []).append(wiki)
        return wiki

    def _resolve_project_id(self, encoded_ref: str) -> int | None:
        decoded = unquote(encoded_ref)
        return self.project_id_by_ref.get(decoded)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_all:
            return httpx.Response(500, json={"message": "gitlab server error"})
        if self.rate_limit_remaining > 0:
            self.rate_limit_remaining -= 1
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"message": "rate limit"})

        path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        params = request.url.params

        if path == "/api/v4/user":
            return self._json(self.user_payload)

        if path.startswith("/api/v4/groups/") and path.endswith("/projects"):
            encoded_group = path[len("/api/v4/groups/") : -len("/projects")]
            group_ref = unquote(encoded_group)
            projects = self.group_projects.get(group_ref)
            if projects is None:
                return httpx.Response(404, json={"message": "group not found"})
            return self._json(projects)

        if not path.startswith("/api/v4/projects/"):
            return httpx.Response(404, json={"message": "unrouted"})

        rest = path[len("/api/v4/projects/") :]
        parts = rest.split("/")
        pid = self._resolve_project_id(parts[0])
        if pid is None or pid not in self.projects_by_id:
            return httpx.Response(404, json={"message": "project not found"})

        if len(parts) == 1:
            return self._json(self.projects_by_id[pid])

        tail = "/".join(parts[1:])
        if tail == "members/all":
            if pid in self.fail_members_for:
                return httpx.Response(500, json={"message": "members unavailable"})
            return self._json(self.members.get(pid, []))

        if tail == "repository/tree":
            return self._json(self.repo_tree.get(pid, []))

        if tail.startswith("repository/files/") and tail.endswith("/raw"):
            encoded_file = tail[len("repository/files/") : -len("/raw")]
            file_path = unquote(encoded_file)
            payload = self.repo_files.get((pid, file_path))
            if payload is None:
                return httpx.Response(404, json={"message": "file not found"})
            return httpx.Response(
                200, content=payload, headers={"Content-Length": str(len(payload))}
            )

        if tail == "repository/commits":
            since = params.get("since", "")
            commits = self.commits.get(pid, [])
            if since:
                commits = [
                    c
                    for c in commits
                    if str(c.get("committed_date") or c.get("created_at") or "") >= since
                ]
            return self._json(commits)

        if tail == "issues":
            if pid in self.fail_issues_for:
                return httpx.Response(500, json={"message": "issues unavailable"})
            updated_after = params.get("updated_after", "")
            if updated_after in self.expired_updated_after:
                return httpx.Response(410, json={"message": "cursor expired"})
            if updated_after in self.fault_updated_after:
                return httpx.Response(500, json={"message": "transient issues error"})
            items = self.issues.get(pid, [])
            if updated_after:
                items = [
                    i
                    for i in items
                    if not i.get("updated_at") or str(i.get("updated_at")) >= updated_after
                ]
            return self._paginated_json(items, page=int(params.get("page", "1")))

        if len(parts) == 4 and parts[1] == "issues" and parts[3] == "notes":
            iid = int(parts[2])
            return self._json(self.issue_notes.get((pid, iid), []))

        if tail == "merge_requests":
            updated_after = params.get("updated_after", "")
            if updated_after in self.expired_updated_after:
                return httpx.Response(410, json={"message": "cursor expired"})
            if updated_after in self.fault_updated_after:
                return httpx.Response(500, json={"message": "transient mr error"})
            items = self.mrs.get(pid, [])
            if updated_after:
                items = [
                    m
                    for m in items
                    if not m.get("updated_at") or str(m.get("updated_at")) >= updated_after
                ]
            return self._json(items)

        if len(parts) == 4 and parts[1] == "merge_requests" and parts[3] == "notes":
            iid = int(parts[2])
            return self._json(self.mr_notes.get((pid, iid), []))

        if tail == "wikis":
            return self._json(self.wikis.get(pid, []))

        return httpx.Response(404, json={"message": f"unrouted: {tail}"})

    def _paginated_json(self, items: list[dict[str, Any]], *, page: int) -> httpx.Response:
        if self.issue_page_size is None:
            return self._json(items)
        start = (page - 1) * self.issue_page_size
        end = start + self.issue_page_size
        batch = items[start:end]
        headers = {"content-type": "application/json"}
        if end < len(items):
            headers["x-next-page"] = str(page + 1)
        else:
            headers["x-next-page"] = ""
        return httpx.Response(200, content=json.dumps(batch), headers=headers)

    @staticmethod
    def _json(payload: object) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


def _source(
    *,
    projects: list[str] | None = None,
    groups: list[str] | None = None,
    include_repo_files: bool = True,
    include_issues: bool = True,
    include_merge_requests: bool = True,
    include_wiki: bool = True,
    include_notes: bool = True,
) -> Source:
    now = datetime.now(UTC)
    raw_cfg: dict[str, object] = {
        "include_repo_files": include_repo_files,
        "include_issues": include_issues,
        "include_merge_requests": include_merge_requests,
        "include_wiki": include_wiki,
        "include_notes": include_notes,
    }
    if projects is not None:
        raw_cfg["projects"] = projects
    if groups is not None:
        raw_cfg["groups"] = groups
    normalized = CONNECTOR.validate_config(raw_cfg)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="gitlab",
        config=normalized,
        status=SourceStatus.READY,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@asynccontextmanager
async def _guarded_client(fake: FakeGitLab) -> AsyncIterator[httpx.AsyncClient]:
    spec = CONNECTOR.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token="gitlab-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(iterator: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in iterator]


@pytest.fixture(autouse=True)
def _stub_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "172.65.251.78")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


# --- discovery, OAuth spec, config validation --------------------------------


def test_gitlab_is_auto_discovered_by_registry() -> None:
    assert "gitlab" in registered_types()
    assert get_connector("gitlab") is CONNECTOR
    assert CONNECTOR is GitLabConnector


def test_gitlab_oauth_spec_pins_gitlab_com_and_read_api() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://gitlab.com/oauth/authorize"
    assert spec.token_url == "https://gitlab.com/oauth/token"
    assert spec.scopes == ("read_api",)
    assert spec.allowed_hosts == ("gitlab.com",)
    assert spec.client_id == get_settings().gitlab_oauth_client_id
    assert spec.client_secret == get_settings().gitlab_oauth_client_secret


def test_validate_config_normalizes_projects_and_groups() -> None:
    cfg = CONNECTOR.validate_config(
        {
            "projects": ["  acme/platform/ ", "acme/platform", "12345"],
            "groups": ["acme/sub-group"],
            "include_wiki": False,
            "collection_id": "ignored-by-connector",
        }
    )
    assert cfg == {
        "projects": ["acme/platform", "12345"],
        "groups": ["acme/sub-group"],
        "include_repo_files": True,
        "include_issues": True,
        "include_merge_requests": True,
        "include_wiki": False,
        "include_notes": True,
    }


@pytest.mark.parametrize(
    "bad_config",
    [
        {},
        {"projects": [], "groups": []},
        {"projects": ["../etc/passwd"]},
        {"projects": ["acme/./platform"]},
        {"projects": ["acme/platform?private_token=x"]},
        {"projects": ["acme/platform#frag"]},
        {"projects": [123]},
        {"groups": ["bad group"]},
        {"projects": ["acme/platform"], "include_repo_files": "true"},
        {"projects": ["acme/platform"], "include_notes": 1},
        {"projects": ["acme/platform"], "extra_field": "nope"},
    ],
)
def test_validate_config_rejects_invalid_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


def test_repo_file_filter_selects_docs_and_rejects_binaries_and_vendor() -> None:
    assert is_indexable_repo_file("README.md")
    assert is_indexable_repo_file("docs/architecture/overview.rst")
    assert is_indexable_repo_file("LICENSE")
    assert is_indexable_repo_file("CHANGELOG.txt")
    assert is_indexable_repo_file("guide/design.adoc")
    assert not is_indexable_repo_file("node_modules/pkg/README.md")
    assert not is_indexable_repo_file(".git/config")
    assert not is_indexable_repo_file("src/main.py")
    assert not is_indexable_repo_file("assets/logo.png")
    assert not is_indexable_repo_file("../secret.md")


# --- health & account email --------------------------------------------------


async def test_health_and_account_email_probes() -> None:
    fake = FakeGitLab()
    async with _guarded_client(fake) as http:
        email = await CONNECTOR.fetch_account_email(http)
        health = await CONNECTOR.health(
            _source(projects=["acme/platform"]), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
    assert email == "admin@acme.test"
    assert health.healthy is True
    assert health.detail == "admin@acme.test"

    fake.fail_all = True
    async with _guarded_client(fake) as http:
        unhealthy = await CONNECTOR.health(
            _source(projects=["acme/platform"]), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
    assert unhealthy.healthy is False
    assert unhealthy.detail == "ConnectorError"


# --- full sync ---------------------------------------------------------------


async def test_full_sync_indexes_repo_docs_issues_mrs_notes_and_wikis_with_deep_links() -> None:
    fake = FakeGitLab()
    fake.add_project(
        101,
        path_with_namespace="acme/platform",
        visibility="private",
        group_id=50,
        members=[
            {
                "id": 1,
                "username": "alice",
                "email": "alice@acme.test",
                "access_level": 30,
                "state": "active",
                "expires_at": None,
            },
            {
                "id": 2,
                "username": "bob",
                "email": "bob@acme.test",
                "access_level": 10,  # Guest: issues & wiki ONLY, NOT repo/MR!
                "state": "active",
                "expires_at": None,
            },
        ],
    )
    fake.add_repo_file(101, "README.md", b"# Platform\n\nCore architecture documentation.")
    fake.add_repo_file(101, "src/app.py", b"print('ignored code file')")
    fake.add_repo_file(101, "docs/binary.txt", b"\x00\x01\x02not-utf8-text")
    fake.add_issue(
        101,
        iid=12,
        title="Add circuit breaker",
        description="Prevent cascading failures on upstream 5xx.",
        labels=["reliability", "backend"],
        notes=[
            {"id": 1, "body": "assigned to @alice", "system": True, "author": {"name": "GitLab"}},
            {
                "id": 2,
                "body": "Let's cap retries at 3.",
                "system": False,
                "author": {"name": "Alice"},
            },
        ],
    )
    fake.add_issue(
        101,
        iid=13,
        title="Rotate webhook secret",
        description="Confidential security rotation.",
        confidential=True,
    )
    fake.add_mr(
        101,
        iid=44,
        title="Implement GitLab connector",
        description="Adds read-only GitLab sync.",
        source_branch="feat/1151-gitlab",
        target_branch="main",
        notes=[
            {
                "id": 3,
                "body": "Looks good, ACLs verified.",
                "system": False,
                "author": {"name": "Alice"},
            },
        ],
    )
    fake.add_wiki(
        101,
        slug="runbooks/incident-response",
        title="Incident Response",
        content="Page on-call and capture timeline.",
    )

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(projects=["acme/platform"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    cursor_data = json.loads(result.baseline_cursor)
    assert cursor_data["v"] == 1
    assert cursor_data["projects"]["acme/platform"]["project_id"] == "101"
    assert cursor_data["projects"]["acme/platform"]["acl_fingerprint"]
    assert result.skipped_count == 1  # docs/binary.txt skipped (NUL byte)

    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {
        "project:101:file:README.md",
        "project:101:issue:12",
        "project:101:issue:13",
        "project:101:mr:44",
        "project:101:wiki:runbooks/incident-response",
    }

    # Deep links & content checks
    readme = by_id["project:101:file:README.md"]
    assert readme.url == "https://gitlab.com/acme/platform/-/blob/main/README.md"
    assert "Core architecture documentation." in readme.text
    assert readme.acl == SourceAcl(
        principals=frozenset({f"user:{ALICE_ID}"}),  # Bob (Guest=10) excluded from private repo!
        scope_ids=frozenset({"project:101", "group:50"}),
    )

    issue = by_id["project:101:issue:12"]
    assert issue.url == "https://gitlab.com/acme/platform/-/issues/12"
    assert "Let's cap retries at 3." in issue.text
    assert "assigned to @alice" not in issue.text  # system note excluded
    assert issue.acl is not None
    assert issue.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

    conf_issue = by_id["project:101:issue:13"]
    assert conf_issue.acl is not None
    # Confidential issue requires Reporter (20+): Alice admitted, Bob (Guest=10) denied!
    assert conf_issue.acl.principals == frozenset({f"user:{ALICE_ID}"})

    mr = by_id["project:101:mr:44"]
    assert mr.url == "https://gitlab.com/acme/platform/-/merge_requests/44"
    assert "Looks good, ACLs verified." in mr.text
    assert mr.acl is not None
    assert mr.acl.principals == frozenset({f"user:{ALICE_ID}"})  # Guest excluded from private MR

    wiki = by_id["project:101:wiki:runbooks/incident-response"]
    assert wiki.url == "https://gitlab.com/acme/platform/-/wikis/runbooks/incident-response"
    assert "Page on-call" in wiki.text
    assert wiki.acl is not None
    assert wiki.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})


async def test_full_sync_discovers_group_projects_and_skips_archived() -> None:
    fake = FakeGitLab()
    active_proj = fake.add_project(
        201,
        path_with_namespace="eng/active-svc",
        visibility="public",
        group_id=77,
    )
    archived_proj = fake.add_project(
        202,
        path_with_namespace="eng/legacy-svc",
        visibility="public",
        archived=True,
        group_id=77,
    )
    fake.group_projects["eng"] = [active_proj, archived_proj]
    fake.add_issue(201, iid=1, title="Active issue", description="Should be indexed.")
    fake.add_issue(202, iid=1, title="Archived issue", description="Must not be indexed.")

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(groups=["eng"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    ext_ids = {doc.external_id for doc in result.docs}
    assert ext_ids == {"project:201:issue:1"}
    assert result.docs[0].acl == SourceAcl(
        principals=frozenset({"tenant"}),
        scope_ids=frozenset({"project:201", "group:77"}),
    )


async def test_full_sync_enforces_repo_file_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitLab()
    fake.add_project(101, path_with_namespace="acme/platform", visibility="public")
    fake.add_repo_file(101, "small.md", b"# Small\n\nFits under cap.")
    fake.add_repo_file(101, "huge.md", b"x" * 2048)
    monkeypatch.setattr(get_settings(), "gitlab_fetch_max_bytes", 128)

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(
                projects=["acme/platform"],
                include_issues=False,
                include_merge_requests=False,
                include_wiki=False,
            ),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert [doc.external_id for doc in result.docs] == ["project:101:file:small.md"]
    assert result.skipped_count == 1


async def test_full_sync_fails_closed_when_project_members_unavailable() -> None:
    fake = FakeGitLab()
    fake.add_project(101, path_with_namespace="acme/secret", visibility="private")
    fake.add_issue(101, iid=1, title="Secret issue", description="Must never leak.")
    fake.fail_members_for.add(101)

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(projects=["acme/secret"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert result.docs == ()
    assert result.skipped_count == 1


async def test_pagination_and_429_retry_backoff() -> None:
    fake = FakeGitLab()
    fake.add_project(101, path_with_namespace="acme/platform", visibility="public")
    fake.issue_page_size = 2
    fake.rate_limit_remaining = 1
    for i in range(1, 6):
        fake.add_issue(101, iid=i, title=f"Issue {i}", description=f"Body {i}")

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(
                projects=["acme/platform"],
                include_repo_files=False,
                include_merge_requests=False,
                include_wiki=False,
            ),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert len(result.docs) == 5


# --- incremental sync, deletions, archived projects, ACL cascades ------------


async def test_incremental_sync_uses_updated_after_and_reconciles_deletions() -> None:
    fake = FakeGitLab()
    fake.add_project(
        101,
        path_with_namespace="acme/platform",
        visibility="private",
        last_activity_at="2026-07-18T10:00:00Z",
        members=[
            {
                "id": 1,
                "username": "alice",
                "email": "alice@acme.test",
                "access_level": 30,
                "state": "active",
                "expires_at": None,
            }
        ],
    )
    fake.add_issue(101, iid=1, title="Old issue", updated_at="2026-07-18T09:00:00Z")
    fake.add_repo_file(101, "README.md", b"# Initial")

    async with _guarded_client(fake) as http:
        full = await CONNECTOR.sync(
            _source(projects=["acme/platform"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )
    assert full.baseline_cursor is not None

    # Mutate cursor timestamp to 10:00Z while keeping the exact acl_fingerprint.
    cursor_obj = json.loads(full.baseline_cursor)
    cursor_obj["projects"]["acme/platform"]["updated_after"] = "2026-07-18T10:00:00Z"
    cursor_1 = json.dumps(cursor_obj)

    # Add an updated issue, a deleted issue, a new commit, and an updated wiki.
    fake.add_issue(101, iid=2, title="New issue", updated_at="2026-07-18T11:15:00Z")
    fake.add_issue(101, iid=3, title="Deleted", state="deleted", updated_at="2026-07-18T11:20:00Z")
    fake.commits[101] = [{"id": "c1", "committed_date": "2026-07-18T11:10:00Z"}]
    fake.repo_files[(101, "README.md")] = b"# Updated README"
    fake.projects_by_id[101]["last_activity_at"] = "2026-07-18T11:20:00Z"
    fake.add_wiki(101, slug="home", title="Home", content="Updated wiki.")

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(projects=["acme/platform"]),
                cursor_1,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert page.stale_scope_ids == frozenset()
    assert page.deleted_external_ids == frozenset({"project:101:issue:3"})
    upsert_ids = {d.external_id for d in page.upserts}
    assert upsert_ids == {
        "project:101:issue:2",
        "project:101:file:README.md",
        "project:101:wiki:home",
    }
    assert "Updated README" in next(
        d.text for d in page.upserts if d.external_id == "project:101:file:README.md"
    )
    next_cursor_obj = json.loads(page.next_cursor)
    assert next_cursor_obj["projects"]["acme/platform"]["updated_after"] == "2026-07-18T11:20:00Z"


async def test_incremental_sync_handles_deleted_and_archived_projects() -> None:
    fake = FakeGitLab()
    fake.add_project(
        101,
        path_with_namespace="acme/archived-repo",
        visibility="private",
        archived=True,
    )
    # Project 102 ("acme/deleted-repo") does not exist in FakeGitLab (returns 404).
    cursor = json.dumps(
        {
            "v": 1,
            "projects": {
                "acme/archived-repo": {
                    "updated_after": "2026-07-18T10:00:00Z",
                    "project_id": "101",
                },
                "acme/deleted-repo": {
                    "updated_after": "2026-07-18T10:00:00Z",
                    "project_id": "102",
                },
            },
        }
    )

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(projects=["acme/archived-repo", "acme/deleted-repo"]),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 2
    assert pages[0].upserts == ()
    assert pages[0].stale_scope_ids == frozenset({"project:101"})
    assert pages[0].integrity is PageIntegrity.COMPLETE

    assert pages[1].upserts == ()
    assert pages[1].stale_scope_ids == frozenset({"project:102"})
    assert pages[1].integrity is PageIntegrity.COMPLETE


async def test_deleted_project_without_known_project_id_fails_closed_incomplete() -> None:
    fake = FakeGitLab()
    cursor = json.dumps(
        {
            "v": 1,
            "projects": {
                "acme/vanished": {"updated_after": "2026-07-18T10:00:00Z"},
            },
        }
    )
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(projects=["acme/vanished"]),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.INCOMPLETE


async def test_member_revocation_triggers_acl_cascade_and_updates_principals() -> None:
    fake = FakeGitLab()
    fake.add_project(
        101,
        path_with_namespace="acme/platform",
        visibility="private",
        group_id=50,
        members=[
            {
                "id": 1,
                "username": "alice",
                "email": "alice@acme.test",
                "access_level": 30,
                "state": "active",
                "expires_at": None,
            },
            {
                "id": 2,
                "username": "bob",
                "email": "bob@acme.test",
                "access_level": 30,
                "state": "active",
                "expires_at": None,
            },
        ],
    )
    fake.add_issue(101, iid=1, title="Internal roadmap", updated_at="2026-07-18T09:00:00Z")

    async with _guarded_client(fake) as http:
        full = await CONNECTOR.sync(
            _source(projects=["acme/platform"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )
    assert full.baseline_cursor is not None
    assert full.docs[0].acl is not None
    assert full.docs[0].acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

    # Revoke Bob from the project (issue updated_at does NOT change!).
    fake.members[101] = [fake.members[101][0]]

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(projects=["acme/platform"]),
                full.baseline_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert "project:101" in page.stale_scope_ids
    assert "group:50" in page.stale_scope_ids
    assert len(page.upserts) == 1
    assert page.upserts[0].acl is not None
    assert page.upserts[0].acl.principals == frozenset({f"user:{ALICE_ID}"})


async def test_cascade_budget_exhaustion_and_enumeration_failure_report_incomplete() -> None:
    fake = FakeGitLab()
    fake.add_project(
        101,
        path_with_namespace="acme/big-repo",
        visibility="private",
        members=[
            {
                "id": 1,
                "username": "alice",
                "email": "alice@acme.test",
                "access_level": 30,
                "state": "active",
                "expires_at": None,
            }
        ],
    )
    for idx in range(1, _CASCADE_REFETCH_BUDGET + 2):
        fake.add_issue(101, iid=idx, title=f"Issue {idx}")

    stale_cursor = json.dumps(
        {
            "v": 1,
            "projects": {
                "acme/big-repo": {
                    "updated_after": "2026-07-18T10:00:00Z",
                    "acl_fingerprint": "previous-fingerprint",
                    "project_id": "101",
                }
            },
        }
    )

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(projects=["acme/big-repo"]),
                stale_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "project:101" in pages[0].stale_scope_ids

    # Member fetch failure also fails closed with INCOMPLETE + stale_scope_ids.
    fake.fail_members_for.add(101)
    async with _guarded_client(fake) as http:
        pages_member_fail = await _drain(
            CONNECTOR.fetch_changes(
                _source(projects=["acme/big-repo"]),
                stale_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert len(pages_member_fail) == 1
    assert pages_member_fail[0].integrity is PageIntegrity.INCOMPLETE
    assert "project:101" in pages_member_fail[0].stale_scope_ids


async def test_cursor_expiry_and_transient_fault_distinction() -> None:
    fake = FakeGitLab()
    fake.add_project(101, path_with_namespace="acme/platform", visibility="public")
    fake.expired_updated_after.add("2020-01-01T00:00:00Z")
    fake.fault_updated_after.add("2021-01-01T00:00:00Z")

    for bad_cursor in (
        "not-json",
        '{"v":99,"projects":{}}',
        '{"v":1,"projects":{}}',
        '{"v":1,"projects":{"acme/platform":{"updated_after":"2020-01-01T00:00:00Z"}}}',
    ):
        async with _guarded_client(fake) as http:
            with pytest.raises(CursorExpiredError):
                await _drain(
                    CONNECTOR.fetch_changes(
                        _source(projects=["acme/platform"]),
                        bad_cursor,
                        ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                    )
                )

    fault_cursor = '{"v":1,"projects":{"acme/platform":{"updated_after":"2021-01-01T00:00:00Z"}}}'
    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(projects=["acme/platform"]),
                    fault_cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )
    assert not isinstance(exc_info.value, CursorExpiredError)
    assert exc_info.value.code == "gitlab_api_error"


# --- INV-1 / INV-2 ACL negative tests ----------------------------------------


def test_private_project_acl_negative_cases_inv1_inv2() -> None:
    # Private project with Alice only: Bob (same-tenant non-member) & cross-tenant user denied.
    private_raw: dict[str, object] = {
        "visibility": "private",
        "members": [
            {
                "type": "user",
                "email": "alice@acme.test",
                "access_level": 30,
                "state": "active",
                "expires_at": None,
            }
        ],
    }
    principals = CONNECTOR.map_acl(private_raw, DEFAULT_CTX)
    assert principals == frozenset({f"user:{ALICE_ID}"})
    assert f"user:{BOB_ID}" not in principals
    assert f"user:{OTHER_TENANT_USER_ID}" not in principals
    assert "tenant" not in principals

    # Unattested / cross-tenant email maps to nothing (INV-1 / INV-2).
    cross_tenant_raw: dict[str, object] = {
        "visibility": "private",
        "members": [
            {
                "type": "user",
                "email": "outsider@other-tenant.test",
                "access_level": 50,
                "state": "active",
                "expires_at": None,
            }
        ],
    }
    assert CONNECTOR.map_acl(cross_tenant_raw, DEFAULT_CTX) == frozenset()

    # Bot, blocked, deleted, expiring, Minimal Access (5), and boolean level all fail closed.
    disqualified_entries: list[dict[str, object]] = [
        {"type": "user", "email": "alice@acme.test", "access_level": 30, "bot": True},
        {"type": "user", "email": "alice@acme.test", "access_level": 30, "state": "blocked"},
        {"type": "user", "email": "alice@acme.test", "access_level": 30, "deleted": True},
        {
            "type": "user",
            "email": "alice@acme.test",
            "access_level": 30,
            "state": "active",
            "expires_at": "2030-01-01",
        },
        {"type": "user", "email": "alice@acme.test", "access_level": 5, "state": "active"},
        {"type": "user", "email": "alice@acme.test", "access_level": True, "state": "active"},
        {"type": "group", "group_id": 10, "access_level": 40},
        {"type": "domain", "domain": "acme.test", "access_level": 40},
    ]
    for bad_member in disqualified_entries:
        assert (
            CONNECTOR.map_acl({"visibility": "private", "members": [bad_member]}, DEFAULT_CTX)
            == frozenset()
        )

    # Internal visibility never maps to tenant wildcard.
    assert CONNECTOR.map_acl({"visibility": "internal", "members": []}, DEFAULT_CTX) == frozenset()

    # Public project with private feature or confidential issue never maps to tenant wildcard.
    assert (
        CONNECTOR.map_acl(
            {
                "visibility": "public",
                "feature_access_level": "private",
                "members": [],
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )
    assert (
        CONNECTOR.map_acl(
            {
                "visibility": "public",
                "confidential": True,
                "resource_type": "confidential_issue",
                "members": [],
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )


# --- SDK conformance + execution-context prohibitions ------------------------


def test_gitlab_passes_conformance_rules_and_prohibitions() -> None:
    kit.check_protocol_surface(CONNECTOR, expected_name="gitlab")
    kit.check_domain_types_only(CONNECTOR)
    kit.check_oauth_spec(CONNECTOR.oauth_spec(), connector_name="gitlab")
    kit.check_map_acl_fail_closed(CONNECTOR.map_acl, DEFAULT_CTX, connector_name="gitlab")
    check_execution_context_prohibitions(connector_package_path("gitlab"))

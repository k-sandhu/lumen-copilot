"""GitHub connector tests — offline, MockTransport-backed (issue #1126).

Exercises the REAL framework guarded client (``build_authenticated_client``)
against a scriptable GitHub REST v3 fake behind ``httpx.MockTransport``, with
``app.net.egress`` stubbed to a public-range IP + passthrough pin so the full
guard order (https -> pinned host -> resolve/range -> pin -> bearer inject)
runs offline with zero sockets.

Covers:
* Registry auto-discovery, OAuth spec & pinned-host egress guard;
* Config validation & JSON round-trip (INV-8);
* Health probe (healthy + unhealthy reports domain value, never raises);
* Full sync: baseline-before-enumeration order, README/code/issues/PRs with
  comments & GitHub deep links, binary/oversized/symlink-bomb skips, org scope;
* Incremental sync: commit-SHA compare (add/modify/rename/remove), updated
  issues/PRs, deleted/revoked repos, repo ACL cascade (stale_scope_ids +
  re-examination), enumeration failure & budget exhaustion (INCOMPLETE),
  force-push/corrupt cursor (CursorExpiredError before yield), transient 500
  (ConnectorError), 429/Retry-After backoff, cursor round-trip;
* Private repo ACL mirroring & INV-1/INV-2 negative tests (collaborators,
  org teams, direct_only, non-collaborator/cross-tenant retrieval exclusion
  and 404 on direct document fetch);
* Conformance kit verification for ``github``.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.db.session as db_session
import app.net.egress as net_egress
from app.api.deps import get_object_store_dep
from app.auth import Principal, hash_password, mint_access_token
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
from app.connectors.github import CONNECTOR
from app.connectors.github.acl import map_acl
from app.connectors.github.connector import (
    _CASCADE_REFETCH_BUDGET,
    _encode_cursor,
    _hash_acl,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.core.config import get_settings
from app.db.repositories import (
    CollectionRepository,
    DocumentRepository,
    GrantRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import (
    DocumentStatus,
    GrantPrincipalType,
    GrantResourceType,
    GrantRole,
    Role,
    Source,
    SourceStatus,
)
from app.main import create_app
from app.retrieval import queries
from app.retrieval.permissions import AllowSet
from app.retrieval.service import RetrievalService
from tests._db_helpers import copy_sqlite_schema
from tests.conformance import kit
from tests.conformance.prohibitions import (
    check_execution_context_prohibitions,
    connector_package_path,
)

_ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_CHARLIE_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")

_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _ALICE_ID,
        "bob@acme.test": _BOB_ID,
    },
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


def _source(config: dict[str, object]) -> Source:
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="github",
        config=config,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


class FakeGitHub:
    """Scriptable GitHub REST v3 double behind ``httpx.MockTransport``."""

    def __init__(self) -> None:
        self.viewer_email: str | None = "admin@acme.test"
        self.viewer_emails_list: list[dict[str, Any]] = []
        self.repos: dict[str, dict[str, Any]] = {}
        self.org_repos: dict[str, list[str]] = {}
        self.branches: dict[tuple[str, str], dict[str, Any]] = {}
        self.trees: dict[tuple[str, str], dict[str, Any]] = {}
        self.blobs: dict[tuple[str, str], bytes] = {}
        self.json_blobs: dict[tuple[str, str], dict[str, Any]] = {}
        self.stream_blobs: dict[tuple[str, str], list[bytes]] = {}
        self.stream_content_lengths: dict[tuple[str, str], str] = {}
        self.served_chunks: list[str] = []
        self.compares: dict[tuple[str, str, str], dict[str, Any] | int] = {}
        self.issues: dict[str, list[dict[str, Any]]] = {}
        self.pulls: dict[str, list[dict[str, Any]]] = {}
        self.issue_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pr_review_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.collaborators: dict[str, list[dict[str, Any]]] = {}
        self.teams: dict[str, list[dict[str, Any]]] = {}
        self.team_members: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.fail_all: bool = False
        self.fail_trees_for: set[str] = set()
        self.fail_collaborators_for: set[str] = set()
        self.fail_team_members_for: set[tuple[str, str]] = set()
        self.rate_limit_next: int = 0
        self.rate_limit_status: int = 429
        self.calls: list[str] = []

    def add_repo(
        self,
        full_name: str,
        *,
        private: bool = False,
        default_branch: str = "main",
        commit_sha: str = "sha-1",
        tree_sha: str | None = None,
        owner_type: str = "Organization",
    ) -> None:
        owner, name = full_name.split("/", 1)
        t_sha = tree_sha or f"tree-{commit_sha}"
        self.repos[full_name] = {
            "full_name": full_name,
            "name": name,
            "private": private,
            "visibility": "private" if private else "public",
            "default_branch": default_branch,
            "owner": {"login": owner, "type": owner_type},
        }
        if owner_type == "Organization":
            self.org_repos.setdefault(owner, [])
            if full_name not in self.org_repos[owner]:
                self.org_repos[owner].append(full_name)
        self.branches[(full_name, default_branch)] = {
            "name": default_branch,
            "commit": {
                "sha": commit_sha,
                "commit": {
                    "tree": {"sha": t_sha},
                    "committer": {"date": "2026-07-20T10:00:00Z"},
                },
            },
        }
        self.trees.setdefault((full_name, t_sha), {"tree": [], "truncated": False})
        self.issues.setdefault(full_name, [])
        self.pulls.setdefault(full_name, [])
        self.collaborators.setdefault(full_name, [])
        self.teams.setdefault(full_name, [])

    def add_file(
        self,
        full_name: str,
        path: str,
        content: bytes,
        *,
        tree_sha: str = "tree-sha-1",
        blob_sha: str | None = None,
        mode: str = "100644",
        entry_type: str = "blob",
        size: int | None = None,
    ) -> str:
        b_sha = blob_sha or f"blob-{path.replace('/', '_')}-{tree_sha}"
        tree = self.trees.setdefault((full_name, tree_sha), {"tree": [], "truncated": False})
        tree["tree"].append(
            {
                "path": path,
                "mode": mode,
                "type": entry_type,
                "sha": b_sha,
                "size": len(content) if size is None else size,
            }
        )
        self.blobs[(full_name, b_sha)] = content
        return b_sha

    def _streamed_blob(self, full_name: str, blob_sha: str) -> httpx.Response:
        chunks = self.stream_blobs[(full_name, blob_sha)]
        served = self.served_chunks

        async def _body() -> AsyncIterator[bytes]:
            for chunk in chunks:
                served.append(blob_sha)
                yield chunk

        headers: dict[str, str] = {"Content-Type": "application/octet-stream"}
        declared = self.stream_content_lengths.get((full_name, blob_sha))
        if declared is not None:
            headers["Content-Length"] = declared
        return httpx.Response(200, content=_body(), headers=headers)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        self.calls.append(f"{request.method} {path}")

        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            headers = {"Retry-After": "0"}
            if self.rate_limit_status == 403:
                headers["X-RateLimit-Remaining"] = "0"
            return httpx.Response(
                self.rate_limit_status,
                headers=headers,
                json={"message": "rate limit exceeded"},
            )

        if self.fail_all:
            return httpx.Response(500, json={"message": "internal server error"})

        if path == "/user":
            return httpx.Response(200, json={"login": "admin", "email": self.viewer_email})
        if path == "/user/emails":
            return httpx.Response(200, json=self.viewer_emails_list)

        if path.startswith("/users/"):
            login = path.split("/users/", 1)[1]
            user = self.users.get(login)
            if user is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=user)

        if path.startswith("/orgs/") and path.endswith("/repos"):
            org = path.split("/")[2]
            names = self.org_repos.get(org, [])
            return httpx.Response(200, json=[self.repos[n] for n in names if n in self.repos])

        if path.startswith("/orgs/") and "/teams/" in path and path.endswith("/members"):
            parts = path.split("/")
            org, slug = parts[2], parts[4]
            if (org, slug) in self.fail_team_members_for:
                return httpx.Response(403, json={"message": "forbidden"})
            return httpx.Response(200, json=self.team_members.get((org, slug), []))

        if path.startswith("/repos/"):
            parts = path.split("/")
            # /repos/{owner}/{repo}/...
            full_name = f"{parts[2]}/{parts[3]}"
            rest = parts[4:]

            if not rest:
                meta = self.repos.get(full_name)
                if meta is None:
                    return httpx.Response(404, json={"message": "Not Found"})
                return httpx.Response(200, json=meta)

            if rest[0] == "branches" and len(rest) == 2:
                branch = self.branches.get((full_name, rest[1]))
                if branch is None:
                    return httpx.Response(404, json={"message": "Branch not found"})
                return httpx.Response(200, json=branch)

            if rest[0] == "git" and rest[1] == "trees" and len(rest) == 3:
                if full_name in self.fail_trees_for:
                    return httpx.Response(500, json={"message": "tree failed"})
                tree = self.trees.get((full_name, rest[2]))
                if tree is None:
                    return httpx.Response(404, json={"message": "Tree not found"})
                return httpx.Response(200, json=tree)

            if rest[0] == "git" and rest[1] == "blobs" and len(rest) == 3:
                blob_sha = rest[2]
                if (full_name, blob_sha) in self.stream_blobs:
                    return self._streamed_blob(full_name, blob_sha)
                if (full_name, blob_sha) in self.json_blobs:
                    return httpx.Response(200, json=self.json_blobs[(full_name, blob_sha)])
                data = self.blobs.get((full_name, blob_sha))
                if data is None:
                    return httpx.Response(404, json={"message": "Blob not found"})
                return httpx.Response(
                    200,
                    content=data,
                    headers={"Content-Type": "application/vnd.github.raw+json"},
                )

            if rest[0] == "compare" and len(rest) == 2:
                base_sha, head_sha = rest[1].split("...", 1)
                result = self.compares.get((full_name, base_sha, head_sha))
                if isinstance(result, int):
                    return httpx.Response(result, json={"message": "compare error"})
                if result is None:
                    return httpx.Response(404, json={"message": "Not Found"})
                return httpx.Response(200, json=result)

            if rest[0] == "collaborators":
                if full_name in self.fail_collaborators_for:
                    return httpx.Response(500, json={"message": "collaborators error"})
                return httpx.Response(200, json=self.collaborators.get(full_name, []))

            if rest[0] == "teams":
                repo_meta = self.repos.get(full_name, {})
                if repo_meta.get("owner", {}).get("type") != "Organization":
                    return httpx.Response(404, json={"message": "Not Found"})
                return httpx.Response(200, json=self.teams.get(full_name, []))

            if rest[0] == "issues":
                if len(rest) == 1:
                    since = request.url.params.get("since")
                    items = self.issues.get(full_name, [])
                    if since:
                        items = [i for i in items if str(i.get("updated_at", "")) >= since]
                    return httpx.Response(200, json=items)
                if len(rest) == 3 and rest[2] == "comments":
                    return httpx.Response(
                        200, json=self.issue_comments.get((full_name, int(rest[1])), [])
                    )

            if rest[0] == "pulls":
                if len(rest) == 1:
                    return httpx.Response(200, json=self.pulls.get(full_name, []))
                if len(rest) == 3 and rest[2] == "comments":
                    return httpx.Response(
                        200, json=self.pr_review_comments.get((full_name, int(rest[1])), [])
                    )

        return httpx.Response(404, json={"message": f"unrouted: {path}"})


@asynccontextmanager
async def _client(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "140.82.113.4")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
    spec = CONNECTOR.oauth_spec()
    http = build_authenticated_client(
        spec,
        access_token="gho_test_token_never_leaked",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield http
    finally:
        await http.aclose()


async def _drain(it: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in it]


# --- 1. Registry, OAuth spec & egress pinning --------------------------------


def test_registry_discovers_github_connector() -> None:
    assert "github" in registered_types()
    assert get_connector("github") is CONNECTOR
    assert CONNECTOR.name == "github"


def test_oauth_spec_pins_github_hosts_and_reads_optional_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "gh-client-123")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "gh-secret-456")
    get_settings.cache_clear()
    try:
        spec = CONNECTOR.oauth_spec()
        kit.check_oauth_spec(spec, connector_name="github")
        assert spec.authorize_url == "https://github.com/login/oauth/authorize"
        assert spec.token_url == "https://github.com/login/oauth/access_token"
        assert spec.allowed_hosts == (
            "github.com",
            "api.github.com",
            "raw.githubusercontent.com",
        )
        assert spec.client_id == "gh-client-123"
        assert spec.client_secret == "gh-secret-456"
        assert "repo" in spec.scopes
        assert "read:org" in spec.scopes
    finally:
        get_settings.cache_clear()


async def test_guarded_client_blocks_unpinned_hosts_and_cleartext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    async with _client(fake, monkeypatch) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.example.test/steal")
        with pytest.raises(EgressNotAllowedError):
            await http.get("http://api.github.com/user")
        assert fake.calls == []


async def test_fetch_account_email_falls_back_to_verified_primary_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.viewer_email = None
    fake.viewer_emails_list = [
        {"email": "unverified@acme.test", "primary": True, "verified": False},
        {"email": "secondary@acme.test", "primary": False, "verified": True},
        {"email": "alice@acme.test", "primary": True, "verified": True},
    ]
    async with _client(fake, monkeypatch) as http:
        assert await CONNECTOR.fetch_account_email(http) == "alice@acme.test"


# --- 2. Config validation ----------------------------------------------------


def test_validate_config_normalizes_and_deduplicates_repos() -> None:
    out = CONNECTOR.validate_config(
        {
            "repos": [" acme/zeta ", "acme/Alpha", "ACME/alpha"],
            "org": " acme ",
            "branch": " main ",
            "include_prs": False,
        }
    )
    assert out == {
        "org": "acme",
        "repos": ["acme/Alpha", "acme/zeta"],
        "branch": "main",
        "include_code": True,
        "include_issues": True,
        "include_prs": False,
        "direct_only": False,
    }
    kit.check_valid_config_round_trip(CONNECTOR, out, connector_name="github")


@pytest.mark.parametrize(
    "bad_config",
    [
        {},
        {"repos": []},
        {"repos": "acme/app"},
        {"repos": ["missing-slash"]},
        {"repos": ["https://github.com/acme/app"]},
        {"repos": ["acme/../secret"]},
        {"repos": ["acme/a/b"]},
        {"org": ""},
        {"org": "bad org"},
        {"repos": ["acme/app"], "branch": "main..evil"},
        {"repos": ["acme/app"], "include_code": "yes"},
        {
            "repos": ["acme/app"],
            "include_code": False,
            "include_issues": False,
            "include_prs": False,
        },
        {"repos": ["acme/app"], "unknown_key": 1},
    ],
)
def test_validate_config_rejects_invalid_configs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


# --- 3. Health probe ---------------------------------------------------------


async def test_health_reports_healthy_and_fault_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    src = _source({"repos": ["acme/app"]})
    async with _client(fake, monkeypatch) as http:
        ok = await CONNECTOR.health(src, ConnectorRun(http=http, acl_context=_CTX))
        assert ok.healthy is True
        assert ok.detail == "admin@acme.test"

    fake.fail_all = True
    async with _client(fake, monkeypatch) as http:
        bad = await CONNECTOR.health(src, ConnectorRun(http=http, acl_context=_CTX))
        assert bad.healthy is False
        assert bad.detail is not None


# --- 4. Full sync (files, issues, PRs, skips, ACLs) --------------------------


async def test_full_sync_indexes_code_docs_issues_prs_with_deep_links_and_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_FETCH_MAX_BYTES", "128")
    get_settings.cache_clear()
    try:
        fake = FakeGitHub()
        fake.add_repo("acme/app", private=False, commit_sha="deadbeef1")
        fake.add_file(
            "acme/app",
            "README.md",
            b"# Acme App\nLine two\n",
            tree_sha="tree-deadbeef1",
        )
        fake.add_file(
            "acme/app",
            "src/service.py",
            b"def greet() -> str:\n    return 'hi'\n",
            tree_sha="tree-deadbeef1",
        )
        # Skipped: binary extension
        fake.add_file(
            "acme/app",
            "assets/logo.png",
            b"\x89PNG\r\n\x1a\n",
            tree_sha="tree-deadbeef1",
        )
        # Skipped: binary content (NUL bytes) disguised with .txt extension
        fake.add_file(
            "acme/app",
            "docs/disguised.txt",
            b"hello\x00world\x00binary",
            tree_sha="tree-deadbeef1",
        )
        # Skipped: symlink bomb (mode 120000)
        fake.add_file(
            "acme/app",
            "docs/evil_link.md",
            b"/etc/passwd",
            tree_sha="tree-deadbeef1",
            mode="120000",
        )
        # Skipped: submodule (type commit, mode 160000)
        fake.add_file(
            "acme/app",
            "sub/mod",
            b"",
            tree_sha="tree-deadbeef1",
            mode="160000",
            entry_type="commit",
        )
        # Skipped: declared size > cap (must NEVER request blob)
        declared_big_sha = fake.add_file(
            "acme/app",
            "docs/huge_declared.md",
            b"x" * 200,
            tree_sha="tree-deadbeef1",
            size=999999,
        )
        # Skipped: lying metadata size, caught by streamed byte cap!
        stream_sha = fake.add_file(
            "acme/app",
            "docs/huge_streamed.md",
            b"",
            tree_sha="tree-deadbeef1",
            size=10,
        )
        fake.stream_blobs[("acme/app", stream_sha)] = [
            b"a" * 64,
            b"b" * 64,
            b"c" * 64,
            b"d" * 64,
        ]
        # JSON base64 blob response works cleanly under cap
        json_sha = fake.add_file(
            "acme/app",
            "docs/notes.md",
            b"",
            tree_sha="tree-deadbeef1",
            size=12,
        )
        fake.json_blobs[("acme/app", json_sha)] = {
            "encoding": "base64",
            "size": 12,
            "content": base64.b64encode(b"json-decoded").decode("ascii"),
        }

        fake.issues["acme/app"] = [
            {
                "number": 42,
                "title": "Fix login timeout",
                "state": "open",
                "body": "Users see 504 on SSO.",
                "html_url": "https://github.com/acme/app/issues/42",
                "updated_at": "2026-07-20T09:00:00Z",
                "user": {"login": "alice"},
                "labels": [{"name": "bug"}],
                "comments": 1,
            },
            # PR entry inside /issues must be ignored (handled by /pulls)
            {
                "number": 7,
                "title": "PR duplicate",
                "pull_request": {"url": "https://api.github.com/repos/acme/app/pulls/7"},
            },
        ]
        fake.issue_comments[("acme/app", 42)] = [
            {
                "user": {"login": "bob"},
                "created_at": "2026-07-20T09:30:00Z",
                "html_url": "https://github.com/acme/app/issues/42#issuecomment-100",
                "body": "Reproduced on staging.",
            }
        ]
        fake.pulls["acme/app"] = [
            {
                "number": 7,
                "title": "Add token refresh retry",
                "state": "closed",
                "merged_at": "2026-07-20T11:00:00Z",
                "updated_at": "2026-07-20T11:00:00Z",
                "body": "Retries transient 502 once.",
                "html_url": "https://github.com/acme/app/pull/7",
                "user": {"login": "alice"},
                "head": {"ref": "fix/retry"},
                "base": {"ref": "main"},
            }
        ]
        fake.issue_comments[("acme/app", 7)] = [
            {
                "user": {"login": "bob"},
                "html_url": "https://github.com/acme/app/pull/7#issuecomment-200",
                "body": "LGTM!",
            }
        ]
        fake.pr_review_comments[("acme/app", 7)] = [
            {
                "user": {"login": "bob"},
                "path": "src/service.py",
                "line": 2,
                "html_url": "https://github.com/acme/app/pull/7#discussion_r300",
                "body": "Check backoff ceiling here.",
            }
        ]

        src = _source({"repos": ["acme/app"]})
        async with _client(fake, monkeypatch) as http:
            result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=_CTX))

        assert isinstance(result, FullSyncResult)
        assert result.baseline_cursor is not None
        assert result.baseline_cursor.startswith("gh-v1:")
        # 5 skipped blobs: logo.png, disguised.txt, evil_link.md, huge_declared, huge_streamed
        assert result.skipped_count == 5
        # Declared oversized file was NEVER downloaded
        assert not any(declared_big_sha in call for call in fake.calls)
        # Streamed oversized file stopped before consuming all 4 chunks
        assert fake.served_chunks.count(stream_sha) < 4
        # Branch head was fetched BEFORE tree enumeration
        branch_idx = next(i for i, c in enumerate(fake.calls) if "/branches/main" in c)
        tree_idx = next(i for i, c in enumerate(fake.calls) if "/git/trees/" in c)
        assert branch_idx < tree_idx

        by_id = {doc.external_id: doc for doc in result.docs}
        assert set(by_id) == {
            "github:file:acme/app:README.md",
            "github:file:acme/app:src/service.py",
            "github:file:acme/app:docs/notes.md",
            "github:issue:acme/app#42",
            "github:pr:acme/app#7",
        }
        # Deep links pinned to commit SHA + line ranges
        readme = by_id["github:file:acme/app:README.md"]
        assert readme.url == "https://github.com/acme/app/blob/deadbeef1/README.md#L1-L2"
        assert readme.acl is not None
        assert readme.acl.principals == frozenset({"tenant"})
        assert "repo:acme/app" in readme.acl.scope_ids

        notes = by_id["github:file:acme/app:docs/notes.md"]
        assert notes.text == "json-decoded"

        issue_doc = by_id["github:issue:acme/app#42"]
        assert issue_doc.url == "https://github.com/acme/app/issues/42"
        assert "Reproduced on staging." in issue_doc.text
        assert "#issuecomment-100" in issue_doc.text

        pr_doc = by_id["github:pr:acme/app#7"]
        assert pr_doc.url == "https://github.com/acme/app/pull/7"
        assert "LGTM!" in pr_doc.text
        assert "Check backoff ceiling here." in pr_doc.text
        assert "#discussion_r300" in pr_doc.text
    finally:
        get_settings.cache_clear()


async def test_private_repo_mirrors_collaborators_and_org_teams_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo("acme/secret", private=True, commit_sha="sha-sec")
    fake.add_file("acme/secret", "README.md", b"top secret", tree_sha="tree-sha-sec")
    fake.collaborators["acme/secret"] = [
        # Attested direct collaborator (email resolved via /users/alice)
        {"login": "alice", "permissions": {"pull": True, "push": True}},
        # Unattested collaborator -> must NOT map
        {"login": "mallory", "email": "mallory@acme.test", "permissions": {"pull": True}},
        # No pull permission -> must NOT map
        {"login": "nopull", "email": "bob@acme.test", "permissions": {"pull": False}},
    ]
    fake.users["alice"] = {"login": "alice", "email": "alice@acme.test"}
    fake.users["bob"] = {"login": "bob", "email": "bob@acme.test"}
    fake.teams["acme/secret"] = [
        {"slug": "eng", "permission": "pull"},
        {"slug": "restricted-team", "permission": "pull"},
    ]
    fake.team_members[("acme", "eng")] = [{"login": "bob"}]
    # Team member fetch forbidden -> fails closed (team grants nobody)
    fake.fail_team_members_for.add(("acme", "restricted-team"))

    src = _source({"repos": ["acme/secret"], "include_issues": False, "include_prs": False})
    async with _client(fake, monkeypatch) as http:
        res = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=_CTX))

    assert len(res.docs) == 1
    acl = res.docs[0].acl
    assert acl is not None
    # Alice (direct) + Bob (via expanded eng team), NEVER tenant, NEVER unattested mallory
    assert acl.principals == frozenset({f"user:{_ALICE_ID}", f"user:{_BOB_ID}"})

    # direct_only=True excludes inherited team member Bob; keeps direct collaborator Alice
    src_direct = _source(
        {
            "repos": ["acme/secret"],
            "include_issues": False,
            "include_prs": False,
            "direct_only": True,
        }
    )
    async with _client(fake, monkeypatch) as http:
        res_direct = await CONNECTOR.sync(src_direct, ConnectorRun(http=http, acl_context=_CTX))
    assert res_direct.docs[0].acl is not None
    assert res_direct.docs[0].acl.principals == frozenset({f"user:{_ALICE_ID}"})


async def test_private_repo_skipped_when_collaborator_acl_fetch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo("acme/secret", private=True, commit_sha="sha-1")
    fake.add_file("acme/secret", "README.md", b"secret", tree_sha="tree-sha-1")
    fake.fail_collaborators_for.add("acme/secret")

    src = _source({"repos": ["acme/secret"], "include_issues": False, "include_prs": False})
    async with _client(fake, monkeypatch) as http:
        res = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=_CTX))
    assert res.docs == ()
    assert res.skipped_count == 1


# --- 5. Incremental sync (commits, deletions, cascade, errors, backoff) ------


async def test_incremental_sync_handles_add_modify_rename_remove_and_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo("acme/app", private=False, commit_sha="sha-1")
    fake.add_file("acme/app", "README.md", b"v1", tree_sha="tree-sha-1")
    fake.add_file("acme/app", "old.py", b"x = 1", tree_sha="tree-sha-1")
    fake.add_file("acme/app", "remove_me.md", b"bye", tree_sha="tree-sha-1")

    src = _source({"repos": ["acme/app"]})
    async with _client(fake, monkeypatch) as http:
        full = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=_CTX))
        assert full.baseline_cursor is not None

        # Advance branch to sha-2 with add, modify, rename, remove, and a file becoming binary
        fake.branches[("acme/app", "main")]["commit"]["sha"] = "sha-2"
        fake.branches[("acme/app", "main")]["commit"]["commit"]["tree"]["sha"] = "tree-sha-2"
        fake.add_file("acme/app", "README.md", b"v2 updated", tree_sha="tree-sha-2")
        fake.add_file("acme/app", "new_name.py", b"x = 2", tree_sha="tree-sha-2")
        fake.add_file("acme/app", "added.md", b"brand new", tree_sha="tree-sha-2")
        fake.compares[("acme/app", "sha-1", "sha-2")] = {
            "status": "ahead",
            "files": [
                {"filename": "README.md", "status": "modified"},
                {"filename": "new_name.py", "previous_filename": "old.py", "status": "renamed"},
                {"filename": "added.md", "status": "added"},
                {"filename": "remove_me.md", "status": "removed"},
            ],
        }
        fake.issues["acme/app"] = [
            {
                "number": 99,
                "title": "New issue",
                "state": "open",
                "body": "Fresh",
                "html_url": "https://github.com/acme/app/issues/99",
                "updated_at": "2099-01-01T00:00:00Z",
                "user": {"login": "alice"},
                "comments": 0,
            }
        ]

        pages = await _drain(
            CONNECTOR.fetch_changes(
                src, full.baseline_cursor, ConnectorRun(http=http, acl_context=_CTX)
            )
        )
        assert len(pages) == 1
        page = pages[0]
        assert page.integrity is PageIntegrity.COMPLETE
        assert {d.external_id for d in page.upserts} == {
            "github:file:acme/app:README.md",
            "github:file:acme/app:new_name.py",
            "github:file:acme/app:added.md",
            "github:issue:acme/app#99",
        }
        assert page.deleted_external_ids == frozenset(
            {
                "github:file:acme/app:old.py",
                "github:file:acme/app:remove_me.md",
            }
        )

        # Cursor round-trip: replaying terminal cursor yields a clean no-op page
        fake.issues["acme/app"] = []
        pages2 = await _drain(
            CONNECTOR.fetch_changes(
                src, page.next_cursor, ConnectorRun(http=http, acl_context=_CTX)
            )
        )
        assert len(pages2) == 1
        assert pages2[0].upserts == ()
        assert pages2[0].deleted_external_ids == frozenset()
        assert pages2[0].integrity is PageIntegrity.COMPLETE


async def test_incremental_sync_reconciles_deleted_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo("acme/gone", private=False, commit_sha="sha-1")
    fake.add_file("acme/gone", "README.md", b"hello", tree_sha="tree-sha-1")

    src = _source({"repos": ["acme/gone"]})
    async with _client(fake, monkeypatch) as http:
        full = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=_CTX))
        assert full.baseline_cursor is not None

        # Repo is deleted / access revoked (returns 404)
        del fake.repos["acme/gone"]
        pages = await _drain(
            CONNECTOR.fetch_changes(
                src, full.baseline_cursor, ConnectorRun(http=http, acl_context=_CTX)
            )
        )
        assert len(pages) == 1
        assert "github:file:acme/gone:README.md" in pages[0].deleted_external_ids
        assert "repo:acme/gone" in pages[0].stale_scope_ids


async def test_incremental_acl_change_triggers_cascade_and_incomplete_on_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo("acme/app", private=True, commit_sha="sha-1")
    fake.add_file("acme/app", "README.md", b"hello", tree_sha="tree-sha-1")
    fake.collaborators["acme/app"] = [
        {"login": "alice", "email": "alice@acme.test", "permissions": {"pull": True}},
        {"login": "bob", "email": "bob@acme.test", "permissions": {"pull": True}},
    ]
    src = _source({"repos": ["acme/app"], "include_issues": False, "include_prs": False})

    async with _client(fake, monkeypatch) as http:
        full = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=_CTX))
        assert full.baseline_cursor is not None

        # Revoke Bob from the private repo -> ACL hash changes -> cascade fires!
        fake.collaborators["acme/app"] = [
            {"login": "alice", "email": "alice@acme.test", "permissions": {"pull": True}},
        ]
        pages = await _drain(
            CONNECTOR.fetch_changes(
                src, full.baseline_cursor, ConnectorRun(http=http, acl_context=_CTX)
            )
        )
        assert len(pages) == 1
        assert "repo:acme/app" in pages[0].stale_scope_ids
        assert pages[0].integrity is PageIntegrity.COMPLETE
        assert len(pages[0].upserts) == 1
        assert pages[0].upserts[0].acl is not None
        assert pages[0].upserts[0].acl.principals == frozenset({f"user:{_ALICE_ID}"})

        # Now induce enumeration failure during cascade -> integrity=INCOMPLETE
        fake.fail_trees_for.add("acme/app")
        inc_pages = await _drain(
            CONNECTOR.fetch_changes(
                src, full.baseline_cursor, ConnectorRun(http=http, acl_context=_CTX)
            )
        )
        assert inc_pages[0].integrity is PageIntegrity.INCOMPLETE
        assert "repo:acme/app" in inc_pages[0].stale_scope_ids


async def test_incremental_cascade_budget_exhaustion_emits_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo("acme/bulk", private=True, commit_sha="sha-1")
    fake.collaborators["acme/bulk"] = [
        {"login": "alice", "email": "alice@acme.test", "permissions": {"pull": True}},
    ]
    for i in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_file("acme/bulk", f"f{i}.md", b"x", tree_sha="tree-sha-1")

    stale_cursor = _encode_cursor(
        since="2026-07-20T00:00:00Z",
        repos={
            "acme/bulk": {
                "branch": "main",
                "sha": "sha-1",
                "acl_hash": "old-acl-hash",
                "files": [],
                "issues": [],
                "prs": [],
            }
        },
    )
    src = _source({"repos": ["acme/bulk"], "include_issues": False, "include_prs": False})
    async with _client(fake, monkeypatch) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(src, stale_cursor, ConnectorRun(http=http, acl_context=_CTX))
        )
    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "repo:acme/bulk" in pages[0].stale_scope_ids


async def test_expired_and_faulting_cursors_distinguished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo("acme/app", private=False, commit_sha="sha-2")
    fake.compares[("acme/app", "sha-force-pushed", "sha-2")] = 404
    fake.compares[("acme/app", "sha-500", "sha-2")] = 500
    acl_hash = _hash_acl(
        {
            "private": False,
            "direct_only": False,
            "permissions": [{"type": "anyone", "role": "pull"}],
        }
    )
    src = _source({"repos": ["acme/app"]})

    async with _client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_CTX)

        # Malformed cursor -> CursorExpiredError before yield
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(src, "not-a-valid-cursor", run))

        # Force-pushed base SHA (404 compare) -> CursorExpiredError before yield
        force_cursor = _encode_cursor(
            since="2026-07-20T00:00:00Z",
            repos={"acme/app": {"branch": "main", "sha": "sha-force-pushed", "acl_hash": acl_hash}},
        )
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(src, force_cursor, run))

        # Transient 500 on compare -> ConnectorError (NOT CursorExpiredError!)
        fault_cursor = _encode_cursor(
            since="2026-07-20T00:00:00Z",
            repos={"acme/app": {"branch": "main", "sha": "sha-500", "acl_hash": acl_hash}},
        )
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(CONNECTOR.fetch_changes(src, fault_cursor, run))
        assert not isinstance(exc_info.value, CursorExpiredError)
        assert exc_info.value.code == "github_api_error"


async def test_rate_limit_backoff_retries_and_exhausts_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo("acme/app", private=False, commit_sha="sha-1")
    fake.add_file("acme/app", "README.md", b"ok", tree_sha="tree-sha-1")
    fake.rate_limit_next = 1
    src = _source({"repos": ["acme/app"], "include_issues": False, "include_prs": False})

    async with _client(fake, monkeypatch) as http:
        res = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=_CTX))
        assert len(res.docs) == 1

    fake.rate_limit_next = 10
    async with _client(fake, monkeypatch) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=_CTX))
        assert exc_info.value.code == "github_rate_limited"


# --- 6. Private repo ACL negative tests (INV-1 & INV-2) ----------------------


def test_map_acl_private_repo_fails_closed_on_contradictory_and_unexpanded_entries() -> None:
    # Private repo NEVER admits `anyone` even if payload is contradictory
    assert (
        map_acl(
            {"private": True, "permissions": [{"type": "anyone", "role": "pull"}]},
            _CTX,
        )
        == frozenset()
    )
    # Unexpanded org team fails closed
    assert (
        map_acl(
            {"private": True, "permissions": [{"type": "team", "role": "pull", "slug": "eng"}]},
            _CTX,
        )
        == frozenset()
    )
    # Domain-restricted entry fails closed
    assert (
        map_acl(
            {
                "private": True,
                "permissions": [{"type": "domain", "role": "pull", "domain": "acme.test"}],
            },
            _CTX,
        )
        == frozenset()
    )
    # Expiring / revoked / metadata-only / pull=False / unknown role/type all fail closed
    for entry in (
        {"type": "user", "role": "pull", "email": "alice@acme.test", "revoked": True},
        {"type": "user", "role": "pull", "email": "alice@acme.test", "expires_at": "2099-01-01Z"},
        {"type": "user", "role": "pull", "email": "alice@acme.test", "view": "metadata"},
        {"type": "user", "role": "pull", "email": "alice@acme.test", "pull": False},
        {"type": "user", "role": "unknown_role", "email": "alice@acme.test"},
        {"type": "bot", "role": "pull", "email": "alice@acme.test"},
    ):
        assert map_acl({"private": True, "permissions": [entry]}, _CTX) == frozenset()


async def test_private_repo_docs_excluded_from_retrieval_and_404_on_direct_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-1 & INV-2 end-to-end negative test on private GitHub repo docs.

    Verifies that a private GitHub repo file/PR persisted with
    ``acl_enforced=True`` and Alice-only principals is:
    * visible to collaborator Alice in retrieval and 200 on direct fetch;
    * excluded from retrieval AND 404 on direct fetch for non-collaborator Bob
      (same tenant, even when Bob owns the row AND holds a Lumen grant!);
    * excluded from retrieval AND 404 on direct fetch for cross-tenant Eve.
    """
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(copy_sqlite_schema)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(db_session, "_engine", engine)
    monkeypatch.setattr(db_session, "_sessionmaker", factory)

    try:
        async with db_session.session_scope() as session:
            t_acme = await TenantRepository(session).create(name="Acme")
            t_other = await TenantRepository(session).create(name="Other")
            pw = hash_password("devpassword")
            u_repo = UserRepository(session, t_acme.id)
            alice = await u_repo.create(
                email="alice@acme.test", password_hash=pw, roles=[Role.ADMIN]
            )
            bob = await u_repo.create(email="bob@acme.test", password_hash=pw, roles=[Role.MEMBER])
            await u_repo.attest_email(alice.id, attested_by=alice.id)
            await u_repo.attest_email(bob.id, attested_by=alice.id)

            eve = await UserRepository(session, t_other.id).create(
                email="eve@other.test", password_hash=pw, roles=[Role.ADMIN]
            )
            col = await CollectionRepository(session, t_acme.id).create(
                owner_id=bob.id, name="GitHub Private"
            )
            # Compute principals through the REAL GitHub map_acl
            ctx = AclMappingContext(
                email_to_user_id={
                    "alice@acme.test": alice.id,
                    "bob@acme.test": bob.id,
                },
                evaluated_at=datetime.now(UTC),
            )
            principals = sorted(
                CONNECTOR.map_acl(
                    {
                        "private": True,
                        "permissions": [
                            {
                                "type": "user",
                                "role": "pull",
                                "email": "alice@acme.test",
                                "inherited": False,
                            },
                            {"type": "team", "role": "pull", "slug": "unexpanded-team"},
                        ],
                    },
                    ctx,
                )
            )
            assert principals == [f"user:{alice.id}"]

            # Persist private GitHub repo file & PR owned by Bob (non-collaborator!)
            # with an explicit Lumen grant to Bob — acl_enforced MUST still deny Bob!
            docs_repo = DocumentRepository(session, t_acme.id)
            now = datetime.now(UTC)
            file_doc = await docs_repo.create(
                owner_id=bob.id,
                collection_id=col.id,
                filename="acme/secret/src/keys.py",
                mime_type="text/plain",
                size_bytes=20,
                storage_key=f"{t_acme.id}/gh-file",
                acl_enforced=True,
                acl_principals=principals,
                acl_synced_at=now,
                acl_scope_ids=["repo:acme/secret"],
                status=DocumentStatus.READY,
                external_id="github:file:acme/secret:src/keys.py",
            )
            pr_doc = await docs_repo.create(
                owner_id=bob.id,
                collection_id=col.id,
                filename="[acme/secret PR #7] Rotate secrets",
                mime_type="text/plain",
                size_bytes=30,
                storage_key=f"{t_acme.id}/gh-pr",
                acl_enforced=True,
                acl_principals=principals,
                acl_synced_at=now,
                acl_scope_ids=["repo:acme/secret"],
                status=DocumentStatus.READY,
                external_id="github:pr:acme/secret#7",
            )
            await GrantRepository(session, t_acme.id).create(
                resource_type=GrantResourceType.DOCUMENT,
                resource_id=file_doc.id,
                principal_type=GrantPrincipalType.USER,
                principal_id=bob.id,
                role=GrantRole.VIEWER,
                granted_by=alice.id,
            )
            await session.commit()

        # Retrieval checks (INV-1 + INV-2)
        async with db_session.session_scope() as session:
            alice_allow = AllowSet.for_user(tenant_id=t_acme.id, user_id=alice.id)
            bob_allow = AllowSet.for_user(tenant_id=t_acme.id, user_id=bob.id)
            eve_allow = AllowSet.for_user(tenant_id=t_other.id, user_id=eve.id)

            alice_docs = await queries.list_documents(session, allow_set=alice_allow, k=10)
            bob_docs = await queries.list_documents(session, allow_set=bob_allow, k=10)
            eve_docs = await queries.list_documents(session, allow_set=eve_allow, k=10)

            assert {d.document_id for d in alice_docs} == {file_doc.id, pr_doc.id}
            assert bob_docs == []
            assert eve_docs == []

            retrieval = RetrievalService(session, gateway=None)  # type: ignore[arg-type]
            p_alice = Principal(alice.id, t_acme.id, (Role.ADMIN,))
            p_bob = Principal(bob.id, t_acme.id, (Role.MEMBER,))
            p_eve = Principal(eve.id, t_other.id, (Role.ADMIN,))
            alice_doc = await retrieval.get_document(principal=p_alice, document_id=file_doc.id)
            assert alice_doc is not None
            assert await retrieval.get_document(principal=p_bob, document_id=file_doc.id) is None
            assert await retrieval.get_document(principal=p_bob, document_id=pr_doc.id) is None
            assert await retrieval.get_document(principal=p_eve, document_id=file_doc.id) is None

        # Direct HTTP fetch checks: 200 for collaborator Alice, 404 for Bob & Eve
        settings = get_settings()
        app = create_app(settings)
        app.dependency_overrides[get_object_store_dep] = lambda: object()

        def bearer(p: Principal) -> dict[str, str]:
            return {"Authorization": f"Bearer {mint_access_token(p, settings).token}"}

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as api_client:
            for doc_id in (file_doc.id, pr_doc.id):
                ok = await api_client.get(f"/api/v1/documents/{doc_id}", headers=bearer(p_alice))
                assert ok.status_code == 200

                for unauthorized in (p_bob, p_eve):
                    for path in (f"/api/v1/documents/{doc_id}", f"/api/v1/documents/{doc_id}/text"):
                        denied = await api_client.get(path, headers=bearer(unauthorized))
                        assert denied.status_code == 404
                        assert "acme/secret" not in denied.text
    finally:
        await engine.dispose()


# --- 7. Direct conformance verification for github ---------------------------


def test_github_package_passes_execution_context_prohibitions_and_protocol() -> None:
    check_execution_context_prohibitions(connector_package_path("github"))
    kit.check_protocol_surface(CONNECTOR, expected_name="github")
    kit.check_domain_types_only(CONNECTOR)
    kit.check_map_acl_fail_closed(CONNECTOR.map_acl, _CTX, connector_name="github")

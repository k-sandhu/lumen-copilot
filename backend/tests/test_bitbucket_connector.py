"""Bitbucket Cloud connector tests — offline, MockTransport-backed (issue #1160).

Exercises the REAL framework guarded client (``build_authenticated_client``)
against a scriptable Bitbucket Cloud REST v2.0 fake behind ``httpx.MockTransport``,
with ``app.net.egress`` stubbed to a public-range IP + passthrough pin so the
full guard order (https -> pinned host -> resolve/range -> pin -> bearer inject)
runs offline with zero sockets.

Covers:
* Registry auto-discovery, OAuth spec, pinned-host egress guard & off-origin pagination guard;
* Config validation & portable JSON round-trip (INV-8);
* Health probe (healthy + confirmed email fallback + unhealthy never raises);
* Full sync: baseline-before-enumeration, workspace & explicit repos, README/docs/code,
  PRs & issues with comments and Bitbucket deep links, binary/oversized/symlink/submodule skips;
* Incremental sync: commit diffstat (add/modify/rename/remove), updated PRs/issues,
  deleted/revoked repos, repo ACL cascade (stale_scope_ids + re-examination),
  enumeration failure & budget exhaustion (INCOMPLETE), force-push/corrupt cursor
  (CursorExpiredError before yield), transient 500 (ConnectorError), 429/Retry-After backoff,
  cursor round-trip;
* Private repo ACL mirroring & INV-1/INV-2 negative tests (repo user/group permissions,
  direct_only, non-member/cross-tenant retrieval exclusion and 404 on direct document fetch);
* Conformance kit verification for ``bitbucket``.
"""

from __future__ import annotations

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
from app.connectors.bitbucket import CONNECTOR
from app.connectors.bitbucket.acl import map_acl
from app.connectors.bitbucket.connector import (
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
        type="bitbucket",
        config=config,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


class FakeBitbucket:
    """Scriptable Bitbucket Cloud REST v2.0 double behind ``httpx.MockTransport``."""

    def __init__(self) -> None:
        self.viewer_email: str | None = "admin@acme.test"
        self.viewer_emails_list: list[dict[str, Any]] = []
        self.repos: dict[str, dict[str, Any]] = {}
        self.workspace_repos: dict[str, list[str]] = {}
        self.branches: dict[tuple[str, str], dict[str, Any]] = {}
        self.trees: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.tree_next: dict[tuple[str, str], str] = {}
        self.files: dict[tuple[str, str, str], bytes] = {}
        self.stream_files: dict[tuple[str, str, str], list[bytes]] = {}
        self.stream_content_lengths: dict[tuple[str, str, str], str] = {}
        self.served_chunks: list[str] = []
        self.diffstats: dict[tuple[str, str, str], dict[str, Any] | int] = {}
        self.pulls: dict[str, list[dict[str, Any]]] = {}
        self.pr_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.issues: dict[str, list[dict[str, Any]] | int] = {}
        self.issue_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.user_permissions: dict[str, list[dict[str, Any]]] = {}
        self.group_permissions: dict[str, list[dict[str, Any]]] = {}
        self.group_members: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.fail_all: bool = False
        self.fail_trees_for: set[str] = set()
        self.fail_user_perms_for: set[str] = set()
        self.fail_group_perms_for: set[str] = set()
        self.fail_group_members_for: set[tuple[str, str]] = set()
        self.rate_limit_next: int = 0
        self.calls: list[str] = []

    def add_repo(
        self,
        full_name: str,
        *,
        is_private: bool = False,
        default_branch: str = "main",
        commit_hash: str = "hash-1",
        committed_at: str = "2026-07-20T10:00:00Z",
        project_key: str | None = None,
        add_to_workspace: bool = True,
    ) -> None:
        workspace, slug = full_name.split("/", 1)
        meta: dict[str, Any] = {
            "full_name": full_name,
            "slug": slug,
            "is_private": is_private,
            "mainbranch": {"type": "branch", "name": default_branch},
            "workspace": {"slug": workspace},
            "links": {"html": {"href": f"https://bitbucket.org/{full_name}"}},
        }
        if project_key is not None:
            meta["project"] = {"key": project_key}
        self.repos[full_name] = meta
        if add_to_workspace:
            self.workspace_repos.setdefault(workspace, [])
            if full_name not in self.workspace_repos[workspace]:
                self.workspace_repos[workspace].append(full_name)
        self.branches[(full_name, default_branch)] = {
            "name": default_branch,
            "target": {"hash": commit_hash, "date": committed_at},
        }
        self.trees.setdefault((full_name, commit_hash), [])
        self.pulls.setdefault(full_name, [])
        self.issues.setdefault(full_name, [])
        self.user_permissions.setdefault(full_name, [])
        self.group_permissions.setdefault(full_name, [])

    def add_file(
        self,
        full_name: str,
        path: str,
        content: bytes,
        *,
        commit_hash: str = "hash-1",
        entry_type: str = "commit_file",
        attributes: list[str] | None = None,
        declared_size: int | None = None,
    ) -> None:
        self.trees.setdefault((full_name, commit_hash), []).append(
            {
                "path": path,
                "type": entry_type,
                "size": declared_size if declared_size is not None else len(content),
                "attributes": list(attributes or []),
            }
        )
        self.files[(full_name, commit_hash, path)] = content

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")

        if self.fail_all:
            return httpx.Response(500, json={"error": {"message": "bitbucket is down"}})

        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            return httpx.Response(
                429,
                headers={"Retry-After": "0"},
                json={"error": {"message": "rate limited"}},
            )

        if path == "/2.0/user":
            body: dict[str, Any] = {"account_id": "acc-admin", "nickname": "admin"}
            if self.viewer_email is not None:
                body["email"] = self.viewer_email
            return httpx.Response(200, json=body)

        if path == "/2.0/user/emails":
            return httpx.Response(200, json={"values": self.viewer_emails_list})

        if path.startswith("/2.0/users/"):
            account_id = unquote(path.removeprefix("/2.0/users/"))
            user = self.users.get(account_id)
            if user is None:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            return httpx.Response(200, json=user)

        if path.startswith("/2.0/workspaces/"):
            rest = path.removeprefix("/2.0/workspaces/")
            parts = rest.split("/")
            if len(parts) == 4 and parts[1] == "groups" and parts[3] == "members":
                ws, group_slug = unquote(parts[0]), unquote(parts[2])
                if (ws, group_slug) in self.fail_group_members_for:
                    return httpx.Response(500, json={"error": {"message": "group err"}})
                members = self.group_members.get((ws, group_slug))
                if members is None:
                    return httpx.Response(404, json={"error": {"message": "not found"}})
                return httpx.Response(200, json={"values": members})

        if path.startswith("/2.0/repositories/"):
            rest = path.removeprefix("/2.0/repositories/")
            parts = rest.split("/")
            if len(parts) == 1:
                ws = unquote(parts[0])
                names = self.workspace_repos.get(ws, [])
                return httpx.Response(
                    200,
                    json={"values": [self.repos[n] for n in names if n in self.repos]},
                )

            ws, slug = unquote(parts[0]), unquote(parts[1])
            full_name = f"{ws}/{slug}"
            sub = parts[2:]

            if not sub:
                meta = self.repos.get(full_name)
                if meta is None:
                    return httpx.Response(404, json={"error": {"message": "not found"}})
                return httpx.Response(200, json=meta)

            if len(sub) == 3 and sub[0] == "refs" and sub[1] == "branches":
                branch_name = unquote(sub[2])
                branch = self.branches.get((full_name, branch_name))
                if branch is None:
                    return httpx.Response(404, json={"error": {"message": "branch not found"}})
                return httpx.Response(200, json=branch)

            if len(sub) >= 2 and sub[0] == "src":
                commit_hash = unquote(sub[1])
                file_parts = sub[2:]
                if not file_parts or file_parts == [""]:
                    if full_name in self.fail_trees_for:
                        return httpx.Response(500, json={"error": {"message": "tree failed"}})
                    entries = self.trees.get((full_name, commit_hash))
                    if entries is None:
                        return httpx.Response(404, json={"error": {"message": "tree not found"}})
                    resp_body: dict[str, Any] = {"values": entries}
                    nxt = self.tree_next.get((full_name, commit_hash))
                    if nxt is not None:
                        resp_body["next"] = nxt
                    return httpx.Response(200, json=resp_body)
                file_path = "/".join(unquote(p) for p in file_parts)
                key = (full_name, commit_hash, file_path)
                if key in self.stream_files:
                    chunks = self.stream_files[key]
                    served = self.served_chunks

                    class _ChunkStream(httpx.AsyncByteStream):
                        async def __aiter__(self) -> AsyncIterator[bytes]:
                            for idx, chunk in enumerate(chunks):
                                served.append(f"{file_path}:{idx}")
                                yield chunk

                    headers: dict[str, str] = {}
                    if key in self.stream_content_lengths:
                        headers["Content-Length"] = self.stream_content_lengths[key]
                    return httpx.Response(200, headers=headers, stream=_ChunkStream())
                if key in self.files:
                    return httpx.Response(200, content=self.files[key])
                return httpx.Response(404, json={"error": {"message": "file not found"}})

            if len(sub) == 2 and sub[0] == "diffstat":
                spec = unquote(sub[1])
                if ".." in spec:
                    base_hash, head_hash = spec.split("..", 1)
                    outcome = self.diffstats.get((full_name, base_hash, head_hash))
                    if isinstance(outcome, int):
                        return httpx.Response(outcome, json={"error": {"message": "diffstat err"}})
                    if isinstance(outcome, dict):
                        return httpx.Response(200, json=outcome)
                return httpx.Response(404, json={"error": {"message": "diffstat not found"}})

            if sub == ["pullrequests"]:
                return httpx.Response(200, json={"values": self.pulls.get(full_name, [])})

            if len(sub) == 3 and sub[0] == "pullrequests" and sub[2] == "comments":
                pr_id = int(sub[1])
                return httpx.Response(
                    200, json={"values": self.pr_comments.get((full_name, pr_id), [])}
                )

            if sub == ["issues"]:
                iss = self.issues.get(full_name, [])
                if isinstance(iss, int):
                    return httpx.Response(iss, json={"error": {"message": "issues disabled"}})
                return httpx.Response(200, json={"values": iss})

            if len(sub) == 3 and sub[0] == "issues" and sub[2] == "comments":
                issue_id = int(sub[1])
                return httpx.Response(
                    200, json={"values": self.issue_comments.get((full_name, issue_id), [])}
                )

            if sub == ["permissions-config", "users"]:
                if full_name in self.fail_user_perms_for:
                    return httpx.Response(500, json={"error": {"message": "perms error"}})
                return httpx.Response(
                    200, json={"values": self.user_permissions.get(full_name, [])}
                )

            if sub == ["permissions-config", "groups"]:
                if full_name in self.fail_group_perms_for:
                    return httpx.Response(500, json={"error": {"message": "group perms error"}})
                return httpx.Response(
                    200, json={"values": self.group_permissions.get(full_name, [])}
                )

        return httpx.Response(404, json={"error": {"message": f"unrouted: {path}"}})


@asynccontextmanager
async def _guarded_run(
    fake: FakeBitbucket,
    monkeypatch: pytest.MonkeyPatch,
    *,
    acl_context: AclMappingContext | None = _CTX,
) -> AsyncIterator[ConnectorRun]:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.192.141.1")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
    client = build_authenticated_client(
        CONNECTOR.oauth_spec(),
        access_token="bb-test-access-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield ConnectorRun(http=client, acl_context=acl_context)
    finally:
        await client.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


# --- 1. Discovery, OAuth spec & egress guard ---------------------------------


def test_bitbucket_auto_discovered_in_registry() -> None:
    assert "bitbucket" in registered_types()
    assert get_connector("bitbucket") is CONNECTOR
    assert CONNECTOR.name == "bitbucket"


def test_oauth_spec_pins_bitbucket_hosts_and_endpoints() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://bitbucket.org/site/oauth2/authorize"
    assert spec.token_url == "https://bitbucket.org/site/oauth2/access_token"
    assert spec.allowed_hosts == ("bitbucket.org", "api.bitbucket.org")
    assert set(spec.scopes) == {"account", "email", "repository", "pullrequest", "issue"}
    kit.check_oauth_spec(spec, connector_name="bitbucket")


async def test_guarded_client_blocks_off_allowlist_host_and_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    async with _guarded_run(fake, monkeypatch) as run:
        with pytest.raises(EgressNotAllowedError):
            await run.http.get("https://evil.example/steal")
        with pytest.raises(EgressNotAllowedError):
            await run.http.get("http://api.bitbucket.org/2.0/user")


async def test_off_origin_pagination_next_url_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/app", is_private=False, commit_hash="hash-1")
    fake.add_file("acme/app", "README.md", b"# Hello\n", commit_hash="hash-1")
    fake.tree_next[("acme/app", "hash-1")] = "https://evil.example/2.0/exfil"

    async with _guarded_run(fake, monkeypatch) as run:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(
                _source({"repos": ["acme/app"], "include_prs": False, "include_issues": False}),
                run,
            )
    assert exc_info.value.code == "bitbucket_api_error"


# --- 2. Config validation (INV-8) --------------------------------------------


def test_validate_config_normalizes_and_round_trips() -> None:
    out = CONNECTOR.validate_config(
        {
            "workspace": " acme ",
            "repos": ["acme/Beta", "acme/alpha", "ACME/alpha"],
            "branch": "develop",
            "direct_only": True,
        }
    )
    assert out == {
        "workspace": "acme",
        "repos": ["acme/alpha", "acme/Beta"],
        "branch": "develop",
        "include_code": True,
        "include_prs": True,
        "include_issues": True,
        "direct_only": True,
    }
    kit.check_valid_config_round_trip(CONNECTOR, out, connector_name="bitbucket")


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"unknown_key": 1, "workspace": "acme"},
        {"workspace": ""},
        {"workspace": "bad/ws"},
        {"repos": []},
        {"repos": "acme/app"},
        {"repos": ["missing-slash"]},
        {"repos": ["acme/.."]},
        {"repos": ["acme/a..b"]},
        {"repos": [123]},
        {"workspace": "acme", "branch": "bad..branch"},
        {"workspace": "acme", "include_code": "yes"},
        {
            "workspace": "acme",
            "include_code": False,
            "include_prs": False,
            "include_issues": False,
        },
    ],
)
def test_validate_config_rejects_invalid(bad: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad)
    assert exc_info.value.code == "invalid_config"


# --- 3. Health & identity probe ----------------------------------------------


async def test_health_and_email_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeBitbucket()
    fake.viewer_email = None
    fake.viewer_emails_list = [
        {"email": "unconfirmed@acme.test", "is_primary": True, "is_confirmed": False},
        {"email": "secondary@acme.test", "is_primary": False, "is_confirmed": True},
        {"email": "primary@acme.test", "is_primary": True, "is_confirmed": True},
    ]
    async with _guarded_run(fake, monkeypatch) as run:
        health = await CONNECTOR.health(_source({"workspace": "acme"}), run)
        assert health.healthy is True
        assert health.detail == "primary@acme.test"
        assert await CONNECTOR.fetch_account_email(run.http) == "primary@acme.test"


async def test_health_reports_unhealthy_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.fail_all = True
    async with _guarded_run(fake, monkeypatch) as run:
        health = await CONNECTOR.health(_source({"workspace": "acme"}), run)
    assert health.healthy is False
    assert health.detail


# --- 4. Full sync ------------------------------------------------------------


async def test_full_sync_indexes_files_prs_issues_and_skips_unsafe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo(
        "acme/service",
        is_private=False,
        commit_hash="abc1234",
        project_key="CORE",
    )
    fake.add_file("acme/service", "README.md", b"# Service\nLine 2\n", commit_hash="abc1234")
    fake.add_file("acme/service", "docs/arch.md", b"Architecture notes", commit_hash="abc1234")
    # Skipped entries: directory, symlink, submodule, binary ext, NUL bytes, ignored dir, traversal
    fake.add_file("acme/service", "docs", b"", commit_hash="abc1234", entry_type="commit_directory")
    fake.add_file(
        "acme/service",
        "docs/link.md",
        b"target",
        commit_hash="abc1234",
        attributes=["link"],
    )
    fake.add_file(
        "acme/service",
        "vendor/sub",
        b"sub",
        commit_hash="abc1234",
        attributes=["subrepository"],
    )
    fake.add_file("acme/service", "assets/logo.png", b"\x89PNG", commit_hash="abc1234")
    fake.add_file("acme/service", "src/blob.txt", b"hello\x00world", commit_hash="abc1234")
    fake.add_file("acme/service", "node_modules/pkg/index.js", b"x=1", commit_hash="abc1234")
    fake.add_file("acme/service", "../escape.md", b"nope", commit_hash="abc1234")

    fake.pulls["acme/service"] = [
        {
            "id": 12,
            "title": "Add rate limiter",
            "state": "MERGED",
            "author": {"nickname": "alice"},
            "source": {"branch": {"name": "feat/rate-limit"}},
            "destination": {"branch": {"name": "main"}},
            "description": "Adds token bucket limiting.",
            "updated_on": "2026-07-20T11:00:00Z",
            "links": {"html": {"href": "https://bitbucket.org/acme/service/pull-requests/12"}},
        }
    ]
    fake.pr_comments[("acme/service", 12)] = [
        {
            "user": {"nickname": "bob"},
            "content": {"raw": "Looks good!"},
            "inline": {"path": "src/limit.py", "to": 42},
            "links": {
                "html": {"href": "https://bitbucket.org/acme/service/pull-requests/12#comment-1"}
            },
        }
    ]
    fake.issues["acme/service"] = [
        {
            "id": 5,
            "title": "Latency spike",
            "state": "open",
            "kind": "bug",
            "priority": "major",
            "reporter": {"display_name": "Alice"},
            "content": {"raw": "Seen under burst traffic."},
            "updated_on": "2026-07-20T11:30:00Z",
            "links": {"html": {"href": "https://bitbucket.org/acme/service/issues/5"}},
        }
    ]
    fake.issue_comments[("acme/service", 5)] = [
        {
            "user": {"nickname": "bob"},
            "content": {"raw": "Reproduced locally."},
            "created_on": "2026-07-20T11:35:00Z",
        }
    ]

    async with _guarded_run(fake, monkeypatch) as run:
        result = await CONNECTOR.sync(_source({"workspace": "acme"}), run)

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    assert result.baseline_cursor.startswith("bb-v1:")
    assert result.skipped_count >= 5

    by_id = {d.external_id: d for d in result.docs}
    assert set(by_id) == {
        "bitbucket:file:acme/service:README.md",
        "bitbucket:file:acme/service:docs/arch.md",
        "bitbucket:pr:acme/service#12",
        "bitbucket:issue:acme/service#5",
    }

    readme = by_id["bitbucket:file:acme/service:README.md"]
    assert readme.url == "https://bitbucket.org/acme/service/src/abc1234/README.md#lines-1:2"
    assert readme.acl is not None
    assert readme.acl.principals == frozenset({"tenant"})
    assert readme.acl.scope_ids == frozenset(
        {"repo:acme/service", "workspace:acme", "project:acme/CORE"}
    )

    pr_doc = by_id["bitbucket:pr:acme/service#12"]
    assert pr_doc.url == "https://bitbucket.org/acme/service/pull-requests/12"
    assert "feat/rate-limit -> main" in pr_doc.text
    assert "src/limit.py:42" in pr_doc.text
    assert "Looks good!" in pr_doc.text

    issue_doc = by_id["bitbucket:issue:acme/service#5"]
    assert issue_doc.url == "https://bitbucket.org/acme/service/issues/5"
    assert "Latency spike" in issue_doc.text
    assert "Reproduced locally." in issue_doc.text


async def test_full_sync_handles_disabled_issue_tracker_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/no-issues", is_private=False, commit_hash="h1")
    fake.add_file("acme/no-issues", "README.md", b"# Hi\n", commit_hash="h1")
    fake.issues["acme/no-issues"] = 404

    async with _guarded_run(fake, monkeypatch) as run:
        result = await CONNECTOR.sync(_source({"repos": ["acme/no-issues"]}), run)

    assert [d.external_id for d in result.docs] == ["bitbucket:file:acme/no-issues:README.md"]


async def test_full_sync_streams_under_byte_cap_and_skips_oversize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import config as config_mod

    monkeypatch.setattr(config_mod.get_settings(), "bitbucket_fetch_max_bytes", 10)
    fake = FakeBitbucket()
    fake.add_repo("acme/app", is_private=False, commit_hash="h1")
    fake.add_file("acme/app", "small.md", b"1234567890", commit_hash="h1")
    fake.add_file("acme/app", "declared_big.md", b"x", commit_hash="h1", declared_size=50)
    fake.add_file("acme/app", "stream_big.md", b"", commit_hash="h1", declared_size=5)
    fake.stream_files[("acme/app", "h1", "stream_big.md")] = [
        b"123456",
        b"789012",
        b"should-not-read",
    ]
    fake.add_file("acme/app", "cl_big.md", b"", commit_hash="h1", declared_size=5)
    fake.stream_files[("acme/app", "h1", "cl_big.md")] = [b"should-not-read"]
    fake.stream_content_lengths[("acme/app", "h1", "cl_big.md")] = "999"

    async with _guarded_run(fake, monkeypatch) as run:
        result = await CONNECTOR.sync(
            _source({"repos": ["acme/app"], "include_prs": False, "include_issues": False}),
            run,
        )

    assert [d.external_id for d in result.docs] == ["bitbucket:file:acme/app:small.md"]
    assert result.skipped_count == 3
    assert "stream_big.md:2" not in fake.served_chunks
    assert "cl_big.md:0" not in fake.served_chunks


async def test_full_sync_skips_private_repo_on_acl_fetch_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/secret", is_private=True, commit_hash="h1")
    fake.add_file("acme/secret", "README.md", b"top secret", commit_hash="h1")
    fake.fail_user_perms_for.add("acme/secret")

    async with _guarded_run(fake, monkeypatch) as run:
        result = await CONNECTOR.sync(_source({"repos": ["acme/secret"]}), run)

    assert result.docs == ()
    assert result.skipped_count == 1


# --- 5. Incremental sync, deletions, cascades & error handling ---------------


async def test_incremental_sync_handles_add_modify_rename_remove_and_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/app", is_private=True, commit_hash="hash-1")
    fake.user_permissions["acme/app"] = [
        {"permission": "write", "user": {"account_id": "acc-alice", "email": "alice@acme.test"}}
    ]
    fake.add_file("acme/app", "README.md", b"v1", commit_hash="hash-1")
    fake.add_file("acme/app", "old.md", b"obsolete", commit_hash="hash-1")
    fake.add_file("acme/app", "before.md", b"rename me", commit_hash="hash-1")
    fake.add_file("acme/app", "turn_bin.txt", b"plain text", commit_hash="hash-1")

    src = _source({"repos": ["acme/app"]})
    async with _guarded_run(fake, monkeypatch) as run:
        initial = await CONNECTOR.sync(src, run)
        assert initial.baseline_cursor is not None

        # Advance commit to hash-2
        fake.branches[("acme/app", "main")] = {
            "name": "main",
            "target": {"hash": "hash-2", "date": "2026-07-20T12:00:00Z"},
        }
        fake.add_file("acme/app", "README.md", b"v2 updated", commit_hash="hash-2")
        fake.add_file("acme/app", "added.md", b"brand new", commit_hash="hash-2")
        fake.add_file("acme/app", "after.md", b"renamed content", commit_hash="hash-2")
        fake.add_file("acme/app", "turn_bin.txt", b"\x00\x01\x02", commit_hash="hash-2")
        fake.diffstats[("acme/app", "hash-1", "hash-2")] = {
            "values": [
                {"status": "modified", "old": {"path": "README.md"}, "new": {"path": "README.md"}},
                {"status": "added", "old": None, "new": {"path": "added.md"}},
                {"status": "removed", "old": {"path": "old.md"}, "new": None},
                {"status": "renamed", "old": {"path": "before.md"}, "new": {"path": "after.md"}},
                {
                    "status": "modified",
                    "old": {"path": "turn_bin.txt"},
                    "new": {"path": "turn_bin.txt"},
                },
            ]
        }
        fake.pulls["acme/app"] = [
            {
                "id": 99,
                "title": "New PR",
                "state": "OPEN",
                "updated_on": "2099-01-01T00:00:00Z",
            },
            {
                "id": 1,
                "title": "Ancient PR",
                "state": "MERGED",
                "updated_on": "2020-01-01T00:00:00Z",
            },
        ]
        fake.issues["acme/app"] = [
            {
                "id": 77,
                "title": "New Issue",
                "state": "new",
                "updated_on": "2099-01-01T00:00:00Z",
            }
        ]

        pages = await _drain(CONNECTOR.fetch_changes(src, initial.baseline_cursor, run))
        assert len(pages) == 1
        page = pages[0]
        assert page.integrity is PageIntegrity.COMPLETE
        assert page.stale_scope_ids == frozenset()
        assert {d.external_id for d in page.upserts} == {
            "bitbucket:file:acme/app:README.md",
            "bitbucket:file:acme/app:added.md",
            "bitbucket:file:acme/app:after.md",
            "bitbucket:pr:acme/app#99",
            "bitbucket:issue:acme/app#77",
        }
        assert page.deleted_external_ids == frozenset(
            {
                "bitbucket:file:acme/app:old.md",
                "bitbucket:file:acme/app:before.md",
                "bitbucket:file:acme/app:turn_bin.txt",
            }
        )

        # Round-trip: feeding next_cursor back with no further changes is a clean no-op
        fake.pulls["acme/app"] = []
        fake.issues["acme/app"] = []
        pages2 = await _drain(CONNECTOR.fetch_changes(src, page.next_cursor, run))
        assert len(pages2) == 1
        assert pages2[0].upserts == ()
        assert pages2[0].deleted_external_ids == frozenset()
        assert pages2[0].integrity is PageIntegrity.COMPLETE


async def test_incremental_sync_reconciles_deleted_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/gone", is_private=False, commit_hash="h1")
    fake.add_file("acme/gone", "README.md", b"bye", commit_hash="h1")
    fake.pulls["acme/gone"] = [{"id": 3, "title": "PR 3", "updated_on": "2026-07-20T10:00:00Z"}]
    fake.issues["acme/gone"] = [{"id": 4, "title": "Issue 4", "updated_on": "2026-07-20T10:00:00Z"}]

    src = _source({"repos": ["acme/gone"]})
    async with _guarded_run(fake, monkeypatch) as run:
        initial = await CONNECTOR.sync(src, run)
        assert initial.baseline_cursor is not None
        # Repo deleted / revoked (404)
        fake.repos.pop("acme/gone")
        pages = await _drain(CONNECTOR.fetch_changes(src, initial.baseline_cursor, run))

    assert len(pages) == 1
    assert pages[0].upserts == ()
    assert pages[0].stale_scope_ids == frozenset({"repo:acme/gone"})
    assert pages[0].deleted_external_ids == frozenset(
        {
            "bitbucket:file:acme/gone:README.md",
            "bitbucket:pr:acme/gone#3",
            "bitbucket:issue:acme/gone#4",
        }
    )


async def test_incremental_sync_acl_change_triggers_cascade_and_re_examines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/priv", is_private=True, commit_hash="h1")
    fake.user_permissions["acme/priv"] = [
        {"permission": "read", "user": {"account_id": "acc-alice", "email": "alice@acme.test"}},
        {"permission": "read", "user": {"account_id": "acc-bob", "email": "bob@acme.test"}},
    ]
    fake.add_file("acme/priv", "README.md", b"secret", commit_hash="h1")

    src = _source({"repos": ["acme/priv"], "include_prs": False, "include_issues": False})
    async with _guarded_run(fake, monkeypatch) as run:
        initial = await CONNECTOR.sync(src, run)
        assert initial.baseline_cursor is not None
        assert initial.docs[0].acl is not None
        assert initial.docs[0].acl.principals == frozenset({f"user:{_ALICE_ID}", f"user:{_BOB_ID}"})

        # Revoke Bob at Bitbucket
        fake.user_permissions["acme/priv"] = [
            {"permission": "read", "user": {"account_id": "acc-alice", "email": "alice@acme.test"}}
        ]
        pages = await _drain(CONNECTOR.fetch_changes(src, initial.baseline_cursor, run))

    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.COMPLETE
    assert "repo:acme/priv" in pages[0].stale_scope_ids
    assert len(pages[0].upserts) == 1
    assert pages[0].upserts[0].acl is not None
    assert pages[0].upserts[0].acl.principals == frozenset({f"user:{_ALICE_ID}"})


async def test_incremental_sync_acl_fetch_failure_and_budget_exhaustion_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/priv", is_private=True, commit_hash="h1")
    fake.user_permissions["acme/priv"] = [
        {"permission": "read", "user": {"account_id": "acc-alice", "email": "alice@acme.test"}}
    ]
    for idx in range(_CASCADE_REFETCH_BUDGET + 2):
        fake.add_file("acme/priv", f"doc{idx}.md", b"text", commit_hash="h1")

    stale_cursor = _encode_cursor(
        since="2026-07-20T00:00:00Z",
        repos={
            "acme/priv": {
                "branch": "main",
                "hash": "h1",
                "acl_hash": "different-hash",
                "files": ["doc0.md"],
                "prs": [],
                "issues": [],
            }
        },
    )
    src = _source({"repos": ["acme/priv"], "include_prs": False, "include_issues": False})
    async with _guarded_run(fake, monkeypatch) as run:
        # Budget exhausted -> INCOMPLETE
        pages_budget = await _drain(CONNECTOR.fetch_changes(src, stale_cursor, run))
        assert pages_budget[0].integrity is PageIntegrity.INCOMPLETE
        assert "repo:acme/priv" in pages_budget[0].stale_scope_ids

        # ACL fetch failure -> INCOMPLETE with stale scope
        fake.fail_user_perms_for.add("acme/priv")
        pages_acl_err = await _drain(CONNECTOR.fetch_changes(src, stale_cursor, run))
        assert pages_acl_err[0].integrity is PageIntegrity.INCOMPLETE
        assert pages_acl_err[0].upserts == ()
        assert "repo:acme/priv" in pages_acl_err[0].stale_scope_ids


async def test_force_push_and_corrupt_cursor_raise_cursor_expired_before_yield(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/app", is_private=False, commit_hash="h2")
    fake.diffstats[("acme/app", "h1-gone", "h2")] = 404

    src = _source({"repos": ["acme/app"]})
    bad_base_cursor = _encode_cursor(
        since="2026-07-20T00:00:00Z",
        repos={
            "acme/app": {
                "branch": "main",
                "hash": "h1-gone",
                "acl_hash": _hash_acl(
                    {
                        "is_private": False,
                        "direct_only": False,
                        "permissions": [{"type": "anyone", "role": "read"}],
                    }
                ),
                "files": [],
                "prs": [],
                "issues": [],
            }
        },
    )
    async with _guarded_run(fake, monkeypatch) as run:
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(src, "not-a-valid-cursor", run))
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(src, "bb-v1:{bad json", run))
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(src, bad_base_cursor, run))


async def test_transient_500_raises_connector_error_and_429_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/app", is_private=False, commit_hash="h1")
    fake.add_file("acme/app", "README.md", b"# Retried\n", commit_hash="h1")
    fake.rate_limit_next = 2  # Succeeds on 3rd attempt

    src = _source({"repos": ["acme/app"], "include_prs": False, "include_issues": False})
    async with _guarded_run(fake, monkeypatch) as run:
        result = await CONNECTOR.sync(src, run)
        assert len(result.docs) == 1

        fake.rate_limit_next = 5  # Exhausts all attempts
        with pytest.raises(ConnectorError) as exc_rl:
            await CONNECTOR.sync(src, run)
        assert exc_rl.value.code == "bitbucket_rate_limited"

        fake.rate_limit_next = 0
        fake.fail_all = True
        with pytest.raises(ConnectorError) as exc_500:
            await CONNECTOR.sync(src, run)
        assert exc_500.value.code == "bitbucket_api_error"
        assert not isinstance(exc_500.value, CursorExpiredError)


# --- 6. ACL mirroring & INV-1/INV-2 negative tests ---------------------------


async def test_private_repo_group_expansion_and_direct_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeBitbucket()
    fake.add_repo("acme/priv", is_private=True, commit_hash="h1")
    fake.add_file("acme/priv", "README.md", b"internal", commit_hash="h1")
    fake.user_permissions["acme/priv"] = [
        {"permission": "admin", "user": {"account_id": "acc-alice"}}
    ]
    fake.users["acc-alice"] = {"account_id": "acc-alice", "email": "alice@acme.test"}
    fake.group_permissions["acme/priv"] = [{"permission": "read", "group": {"slug": "devs"}}]
    fake.group_members[("acme", "devs")] = [{"account_id": "acc-bob", "email": "bob@acme.test"}]

    async with _guarded_run(fake, monkeypatch) as run:
        # Default: direct user + expanded group member
        res_all = await CONNECTOR.sync(
            _source({"repos": ["acme/priv"], "include_prs": False, "include_issues": False}),
            run,
        )
        assert res_all.docs[0].acl is not None
        assert res_all.docs[0].acl.principals == frozenset({f"user:{_ALICE_ID}", f"user:{_BOB_ID}"})

        # direct_only=True: drops inherited group member Bob
        res_direct = await CONNECTOR.sync(
            _source(
                {
                    "repos": ["acme/priv"],
                    "include_prs": False,
                    "include_issues": False,
                    "direct_only": True,
                }
            ),
            run,
        )
        assert res_direct.docs[0].acl is not None
        assert res_direct.docs[0].acl.principals == frozenset({f"user:{_ALICE_ID}"})

        # Group member lookup error fails closed for that group (Alice still admitted)
        fake.fail_group_members_for.add(("acme", "devs"))
        res_group_err = await CONNECTOR.sync(
            _source({"repos": ["acme/priv"], "include_prs": False, "include_issues": False}),
            run,
        )
        assert res_group_err.docs[0].acl is not None
        assert res_group_err.docs[0].acl.principals == frozenset({f"user:{_ALICE_ID}"})


def test_map_acl_fail_closed_edge_cases() -> None:
    assert map_acl({}, _CTX) == frozenset()
    assert map_acl({"permissions": "bad"}, _CTX) == frozenset()
    # Missing or True is_private blocks anyone wildcard
    assert map_acl({"permissions": [{"type": "anyone", "role": "read"}]}, _CTX) == frozenset()
    assert (
        map_acl(
            {"is_private": True, "permissions": [{"type": "anyone", "role": "read"}]},
            _CTX,
        )
        == frozenset()
    )
    # Public repo admits tenant
    assert map_acl(
        {"is_private": False, "permissions": [{"type": "anyone", "role": "read"}]},
        _CTX,
    ) == frozenset({"tenant"})
    # Revoked / deleted / expiring / metadata-only / read=False / unknown role or type
    for entry in (
        {"type": "user", "role": "read", "email": "alice@acme.test", "revoked": True},
        {"type": "user", "role": "read", "email": "alice@acme.test", "deleted": True},
        {"type": "user", "role": "read", "email": "alice@acme.test", "expires_at": "2099-01-01Z"},
        {"type": "user", "role": "read", "email": "alice@acme.test", "view": "metadata"},
        {"type": "user", "role": "read", "email": "alice@acme.test", "read": False},
        {"type": "user", "role": "unknown_role", "email": "alice@acme.test"},
        {"type": "group", "role": "read", "slug": "devs"},
        {"type": "domain", "role": "read", "domain": "acme.test"},
        {"type": "access_key", "role": "read"},
    ):
        assert map_acl({"is_private": True, "permissions": [entry]}, _CTX) == frozenset()


async def test_private_repo_docs_excluded_from_retrieval_and_404_on_direct_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-1 & INV-2 end-to-end negative test on private Bitbucket repo docs.

    Verifies that a private Bitbucket repo file/PR persisted with
    ``acl_enforced=True`` and Alice-only principals is:
    * visible to repo member Alice in retrieval and 200 on direct fetch;
    * excluded from retrieval AND 404 on direct fetch for non-member Bob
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
                owner_id=bob.id, name="Bitbucket Private"
            )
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
                        "is_private": True,
                        "permissions": [
                            {
                                "type": "user",
                                "role": "read",
                                "email": "alice@acme.test",
                                "inherited": False,
                            },
                            {"type": "group", "role": "read", "slug": "unexpanded-group"},
                        ],
                    },
                    ctx,
                )
            )
            assert principals == [f"user:{alice.id}"]

            docs_repo = DocumentRepository(session, t_acme.id)
            now = datetime.now(UTC)
            file_doc = await docs_repo.create(
                owner_id=bob.id,
                collection_id=col.id,
                filename="acme/secret/src/keys.py",
                mime_type="text/plain",
                size_bytes=20,
                storage_key=f"{t_acme.id}/bb-file",
                acl_enforced=True,
                acl_principals=principals,
                acl_synced_at=now,
                acl_scope_ids=["repo:acme/secret", "workspace:acme"],
                status=DocumentStatus.READY,
                external_id="bitbucket:file:acme/secret:src/keys.py",
            )
            pr_doc = await docs_repo.create(
                owner_id=bob.id,
                collection_id=col.id,
                filename="[acme/secret PR #7] Rotate secrets",
                mime_type="text/plain",
                size_bytes=30,
                storage_key=f"{t_acme.id}/bb-pr",
                acl_enforced=True,
                acl_principals=principals,
                acl_synced_at=now,
                acl_scope_ids=["repo:acme/secret", "workspace:acme"],
                status=DocumentStatus.READY,
                external_id="bitbucket:pr:acme/secret#7",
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
            assert await retrieval.get_document(principal=p_alice, document_id=file_doc.id)
            assert await retrieval.get_document(principal=p_bob, document_id=file_doc.id) is None
            assert await retrieval.get_document(principal=p_bob, document_id=pr_doc.id) is None
            assert await retrieval.get_document(principal=p_eve, document_id=file_doc.id) is None

        # Direct HTTP fetch checks: 200 for Alice, 404 for Bob & Eve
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
                    for path in (
                        f"/api/v1/documents/{doc_id}",
                        f"/api/v1/documents/{doc_id}/text",
                    ):
                        denied = await api_client.get(path, headers=bearer(unauthorized))
                        assert denied.status_code == 404
                        assert "acme/secret" not in denied.text
    finally:
        await engine.dispose()


# --- 7. Direct conformance verification for bitbucket ------------------------


def test_bitbucket_package_passes_execution_context_prohibitions_and_protocol() -> None:
    check_execution_context_prohibitions(connector_package_path("bitbucket"))
    kit.check_protocol_surface(CONNECTOR, expected_name="bitbucket")
    kit.check_domain_types_only(CONNECTOR)
    kit.check_map_acl_fail_closed(CONNECTOR.map_acl, _CTX, connector_name="bitbucket")

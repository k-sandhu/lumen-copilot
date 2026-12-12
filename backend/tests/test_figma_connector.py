"""Offline unit + negative-security tests for the Figma connector (Issue #1162).

Covers:
* Auto-discovery & OAuth 2.0 spec (read-only Figma scopes, pinned hosts
  ``www.figma.com`` / ``api.figma.com``).
* Config validation (``team_id``, optional ``project_ids``, ``include_comments``,
  ``include_branch_data``, closed key set, INV-8).
* Full ``sync()`` (baseline cursor before enumeration, team projects, files,
  structured page/frame names, text nodes, component/componentSet descriptions,
  design comments, optional branch syncing, canonical Figma deep links
  ``https://www.figma.com/file/<key>``).
* Incremental ``fetch_changes()`` (``last_modified`` / version delta detection,
  removed files and removed projects → ``deleted_external_ids``, HTTP 304
  unchanged fast-path, team/project ACL hash drift → ``stale_scope_ids`` +
  descendant re-examination, enumeration failure & cascade budget exhaustion →
  ``PageIntegrity.INCOMPLETE``, HTTP 410 / corrupt / mismatched cursor →
  ``CursorExpiredError``, transient 500 → ``ConnectorError`` preserving cursor,
  bounded 429 retry-after backoff).
* Team/project/file ACL mirroring & negative security tests (INV-1, INV-2):
  attested member mapping, unattested email fail-closed, invite-only /
  ``direct_only`` inheritance reduction, file-level reduction inside a shared
  project, unexpanded team/group fail-closed, org-wide / domain-only fail-closed,
  revoked/inactive/expiring/metadata-only/unknown-role entries denied, link-public
  ``anyone`` → ``tenant``, and cross-tenant isolation via ``acl_enforced``.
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
)
from app.connectors.figma import CONNECTOR, FigmaConnector
from app.connectors.figma.acl import CONTENT_READ_ROLES, build_file_acl_payload, map_acl
from app.connectors.figma.connector import (
    _CASCADE_REFETCH_BUDGET,
    _encode_cursor,
    _FileCursorEntry,
    _hash_permissions,
    _ProjectCursorEntry,
    extract_file_text,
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
CAROL_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
OTHER_TENANT_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
        "carol@acme.test": CAROL_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


def make_figma_document(
    *,
    page_name: str = "Product Screens",
    frame_name: str = "Checkout Flow",
    texts: list[str] | None = None,
) -> dict[str, Any]:
    text_nodes = [
        {
            "id": f"text:{idx}",
            "name": f"Label {idx}",
            "type": "TEXT",
            "characters": text,
        }
        for idx, text in enumerate(texts or ["Complete your order", "Total due today"])
    ]
    return {
        "id": "0:0",
        "name": "Document",
        "type": "DOCUMENT",
        "children": [
            {
                "id": "1:1",
                "name": page_name,
                "type": "CANVAS",
                "children": [
                    {
                        "id": "2:1",
                        "name": frame_name,
                        "type": "FRAME",
                        "children": text_nodes,
                    }
                ],
            }
        ],
    }


class FakeFigma:
    """In-memory scriptable Figma REST v1 server double."""

    def __init__(
        self,
        *,
        me_email: str = "admin@acme.test",
        team_id: str = "team-1",
        team_name: str = "Acme Design",
    ) -> None:
        self.me_email = me_email
        self.team_id = team_id
        self.team_name = team_name
        self.team_permissions: dict[str, Any] = {
            "members": [
                {"type": "user", "role": "editor", "email": "alice@acme.test"},
            ]
        }
        self.projects: dict[str, dict[str, Any]] = {}
        self.project_permissions: dict[str, dict[str, Any]] = {}
        self.project_files: dict[str, list[dict[str, Any]]] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.fail_all = False
        self.fail_project_files: set[str] = set()
        self.fail_project_permissions: set[str] = set()
        self.fail_files: set[str] = set()
        self.not_modified_since: set[str] = set()
        self.expired_since: set[str] = set()
        self.fault_since: set[str] = set()
        self.rate_limit_once_paths: set[str] = set()
        self._rate_limited_seen: set[str] = set()
        self.requests: list[tuple[str, dict[str, str]]] = []

    def add_project(
        self,
        project_id: str,
        *,
        name: str = "Core App",
        permissions: dict[str, Any] | None = None,
    ) -> None:
        self.projects[project_id] = {"id": project_id, "name": name}
        self.project_permissions[project_id] = (
            permissions
            if permissions is not None
            else {"members": [{"type": "user", "role": "viewer", "email": "bob@acme.test"}]}
        )
        self.project_files.setdefault(project_id, [])

    def add_file(
        self,
        project_id: str,
        file_key: str,
        *,
        name: str = "Checkout Spec",
        last_modified: str = "2026-07-18T10:00:00Z",
        version: str = "101",
        document: dict[str, Any] | None = None,
        components: dict[str, Any] | None = None,
        component_sets: dict[str, Any] | None = None,
        comments: list[dict[str, Any]] | None = None,
        branches: list[dict[str, Any]] | None = None,
        file_permissions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        listing: dict[str, Any] = {
            "key": file_key,
            "name": name,
            "last_modified": last_modified,
            "version": version,
        }
        if branches is not None:
            listing["branches"] = branches
        existing = self.project_files.setdefault(project_id, [])
        self.project_files[project_id] = [e for e in existing if e.get("key") != file_key] + [
            listing
        ]
        payload: dict[str, Any] = {
            "name": name,
            "lastModified": last_modified,
            "version": version,
            "document": document if document is not None else make_figma_document(),
            "components": components if components is not None else {},
            "componentSets": component_sets if component_sets is not None else {},
        }
        if file_permissions is not None:
            payload.update(file_permissions)
        self.files[file_key] = payload
        if comments is not None:
            self.comments[file_key] = comments
        return payload

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((path, dict(request.url.params)))
        if self.fail_all:
            return httpx.Response(500, json={"err": "figma unavailable"})
        if path in self.rate_limit_once_paths and path not in self._rate_limited_seen:
            self._rate_limited_seen.add(path)
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"err": "rate limited"})

        if path == "/v1/me":
            return httpx.Response(200, json={"id": "u-admin", "email": self.me_email})

        if path == f"/v1/teams/{self.team_id}/projects":
            return httpx.Response(
                200,
                json={"name": self.team_name, "projects": list(self.projects.values())},
            )

        if path == f"/v1/teams/{self.team_id}/permissions":
            return httpx.Response(200, json=self.team_permissions)

        if path.startswith("/v1/projects/") and path.endswith("/permissions"):
            pid = path.split("/v1/projects/", 1)[1].rsplit("/permissions", 1)[0]
            if pid in self.fail_project_permissions:
                return httpx.Response(500, json={"err": "project permissions fault"})
            perms = self.project_permissions.get(pid)
            if perms is None:
                return httpx.Response(404, json={"err": "project not found"})
            return httpx.Response(200, json=perms)

        if path.startswith("/v1/projects/") and path.endswith("/files"):
            pid = path.split("/v1/projects/", 1)[1].rsplit("/files", 1)[0]
            ims = request.headers.get("If-Modified-Since")
            if ims in self.expired_since:
                return httpx.Response(410, json={"err": "cursor expired"})
            if ims in self.fault_since:
                return httpx.Response(500, json={"err": "transient fault"})
            if ims in self.not_modified_since:
                return httpx.Response(304)
            if pid in self.fail_project_files:
                return httpx.Response(500, json={"err": "files listing fault"})
            if pid not in self.projects:
                return httpx.Response(404, json={"err": "project not found"})
            return httpx.Response(
                200,
                json={"name": self.projects[pid]["name"], "files": self.project_files.get(pid, [])},
            )

        if path.startswith("/v1/files/") and path.endswith("/comments"):
            fkey = path.split("/v1/files/", 1)[1].rsplit("/comments", 1)[0]
            return httpx.Response(200, json={"comments": self.comments.get(fkey, [])})

        if path.startswith("/v1/files/"):
            fkey = path.split("/v1/files/", 1)[1]
            if fkey in self.fail_files:
                return httpx.Response(500, json={"err": "file fetch fault"})
            payload = self.files.get(fkey)
            if payload is None:
                return httpx.Response(404, json={"err": "file not found"})
            return httpx.Response(200, json=payload)

        return httpx.Response(404, json={"err": f"unrouted: {path}"})


def _source(config: Mapping[str, object] | None = None) -> Source:
    now = datetime.now(UTC)
    cfg = dict(config) if config is not None else {"team_id": "team-1"}
    stored = CONNECTOR.validate_config(cfg)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="figma",
        config=stored,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@asynccontextmanager
async def _guarded_client(fake: FakeFigma) -> AsyncIterator[httpx.AsyncClient]:
    spec = CONNECTOR.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token="figma-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


@pytest.fixture(autouse=True)
def _stub_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda _host: "104.18.32.7")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, _ip: url)


# --- registration, OAuth spec, prohibitions ----------------------------------


def test_figma_auto_discovered_and_oauth_spec_pinned() -> None:
    assert "figma" in registered_types()
    assert get_connector("figma") is CONNECTOR
    assert CONNECTOR is FigmaConnector

    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://www.figma.com/oauth"
    assert spec.token_url == "https://api.figma.com/v1/oauth/token"
    assert spec.allowed_hosts == ("www.figma.com", "api.figma.com")
    assert "file_content:read" in spec.scopes
    assert "file_comments:read" in spec.scopes
    assert "projects:read" in spec.scopes
    assert all("write" not in scope for scope in spec.scopes)
    kit.check_oauth_spec(spec, connector_name="figma")


def test_figma_settings_registered_with_blank_defaults() -> None:
    settings = get_settings()
    assert isinstance(settings.figma_oauth_client_id, str)
    assert isinstance(settings.figma_oauth_client_secret, str)


def test_figma_package_passes_execution_context_prohibitions() -> None:
    check_execution_context_prohibitions(connector_package_path("figma"))


# --- config validation (INV-8) -----------------------------------------------


def test_validate_config_normalizes_valid_inputs() -> None:
    normalized = CONNECTOR.validate_config(
        {
            "team_id": " team-42 ",
            "project_ids": ["proj-b", "proj-a", "proj-b"],
            "include_comments": False,
            "include_branch_data": True,
        }
    )
    assert normalized == {
        "team_id": "team-42",
        "project_ids": ["proj-a", "proj-b"],
        "include_comments": False,
        "include_branch_data": True,
    }


@pytest.mark.parametrize(
    "bad_config",
    [
        {},
        {"team_id": ""},
        {"team_id": "../evil"},
        {"team_id": 123},
        {"team_id": "team-1", "project_ids": []},
        {"team_id": "team-1", "project_ids": "proj-1"},
        {"team_id": "team-1", "project_ids": ["../bad"]},
        {"team_id": "team-1", "include_comments": "yes"},
        {"team_id": "team-1", "include_branch_data": 1},
        {"team_id": "team-1", "unknown_flag": True},
    ],
)
def test_validate_config_rejects_malformed_configs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


# --- health & identity probe -------------------------------------------------


@pytest.mark.asyncio
async def test_health_and_fetch_account_email() -> None:
    fake = FakeFigma(me_email="designer@acme.test")
    async with _guarded_client(fake) as http:
        email = await CONNECTOR.fetch_account_email(http)
        assert email == "designer@acme.test"
        health = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert health.healthy is True
        assert health.detail == "designer@acme.test"

    fake.fail_all = True
    async with _guarded_client(fake) as http:
        health = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert health.healthy is False
        assert health.detail


# --- full sync & content extraction ------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_extracts_pages_frames_text_components_comments_and_deep_links() -> None:
    fake = FakeFigma(team_id="team-1", team_name="Core Design")
    fake.add_project("proj-1", name="Mobile App")
    fake.add_project("proj-2", name="Marketing")
    fake.add_file(
        "proj-1",
        "fileKeyABC",
        name="Onboarding Flows",
        last_modified="2026-07-18T10:30:00Z",
        version="420",
        document=make_figma_document(
            page_name="Sign Up",
            frame_name="Welcome Card",
            texts=["Welcome to Lumen", "Sign in with SSO"],
        ),
        components={
            "10:1": {
                "name": "Button / Primary",
                "description": "High-emphasis CTA button with 2px focus outline.",
            }
        },
        component_sets={
            "20:1": {
                "name": "InputField",
                "description": "Accessible form input with validation states.",
            }
        },
        comments=[
            {
                "id": "c-1",
                "message": "Increase contrast on the SSO CTA.",
                "created_at": "2026-07-18T10:25:00Z",
                "user": {"handle": "Alice", "email": "alice@acme.test"},
            },
            {
                "id": "c-2",
                "parent_id": "c-1",
                "message": "Updated to Indigo-700.",
                "created_at": "2026-07-18T10:28:00Z",
                "resolved_at": "2026-07-18T10:29:00Z",
                "user": {"handle": "Bob"},
            },
            {
                "id": "c-deleted",
                "message": "Should be omitted.",
                "deleted_at": "2026-07-18T10:26:00Z",
                "user": {"handle": "Carol"},
            },
        ],
    )
    fake.add_file("proj-2", "fileExcluded", name="Landing Page")

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source({"team_id": "team-1", "project_ids": ["proj-1"]}),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    assert len(result.docs) == 1
    doc = result.docs[0]
    assert doc.title == "Onboarding Flows"
    assert doc.external_id == "file:fileKeyABC"
    assert doc.url == "https://www.figma.com/file/fileKeyABC"
    assert doc.modified_at == datetime(2026, 7, 18, 10, 30, tzinfo=UTC)
    assert "## Page: Sign Up" in doc.text
    assert "### Frame: Welcome Card" in doc.text
    assert "Welcome to Lumen" in doc.text
    assert "Sign in with SSO" in doc.text
    assert "## Components" in doc.text
    assert "Button / Primary: High-emphasis CTA button with 2px focus outline." in doc.text
    assert "InputField: Accessible form input with validation states." in doc.text
    assert "## Comments" in doc.text
    assert "Increase contrast on the SSO CTA." in doc.text
    assert "[resolved]" in doc.text
    assert "Should be omitted." not in doc.text
    assert doc.acl is not None
    assert doc.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
    assert doc.acl.scope_ids == frozenset({"team:team-1", "project:proj-1", "file:fileKeyABC"})


@pytest.mark.asyncio
async def test_full_sync_includes_branches_when_configured_and_respects_429_retry() -> None:
    fake = FakeFigma(team_id="team-1")
    fake.rate_limit_once_paths.add("/v1/teams/team-1/projects")
    fake.add_project("proj-1", name="Design System")
    fake.add_file(
        "proj-1",
        "mainKey",
        name="System Main",
        branches=[
            {"key": "branchKey1", "name": "Dark Mode", "last_modified": "2026-07-18T11:00:00Z"}
        ],
    )
    fake.files["branchKey1"] = {
        "name": "System Main — Dark Mode",
        "lastModified": "2026-07-18T11:00:00Z",
        "version": "501",
        "document": make_figma_document(page_name="Dark Tokens", texts=["Surface 900"]),
    }

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source({"team_id": "team-1", "include_branch_data": True, "include_comments": False}),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    ids = {doc.external_id for doc in result.docs}
    assert ids == {"file:mainKey", "file:branchKey1"}
    branch_doc = next(d for d in result.docs if d.external_id == "file:branchKey1")
    assert branch_doc.url == "https://www.figma.com/file/branchKey1"
    assert "Surface 900" in branch_doc.text


def test_extract_file_text_handles_empty_document_gracefully() -> None:
    text = extract_file_text(
        {"name": "Blank File"},
        team_id="team-1",
        team_name=None,
        project_id="proj-1",
        project_name="Scratch",
    )
    assert "Figma File: Blank File" in text
    assert "Team: team-1" in text
    assert "Project: Scratch (proj-1)" in text


# --- incremental sync, deletions, cascades, errors ---------------------------


@pytest.mark.asyncio
async def test_incremental_sync_upserts_modified_skips_unchanged_and_deletes_removed() -> None:
    fake = FakeFigma(team_id="team-1")
    fake.add_project("proj-1", name="Core")
    fake.add_file(
        "proj-1", "f-keep", name="Unchanged", last_modified="2026-07-18T09:00:00Z", version="1"
    )
    fake.add_file(
        "proj-1", "f-edit", name="Edited v1", last_modified="2026-07-18T09:00:00Z", version="1"
    )
    fake.add_file(
        "proj-1", "f-gone", name="To Delete", last_modified="2026-07-18T09:00:00Z", version="1"
    )

    source = _source({"team_id": "team-1"})
    async with _guarded_client(fake) as http:
        initial = await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert initial.baseline_cursor is not None

        # Modify f-edit, remove f-gone, leave f-keep untouched.
        fake.add_file(
            "proj-1",
            "f-edit",
            name="Edited v2",
            last_modified="2026-07-18T10:15:00Z",
            version="2",
            document=make_figma_document(texts=["Updated copy"]),
        )
        fake.project_files["proj-1"] = [
            e for e in fake.project_files["proj-1"] if e["key"] != "f-gone"
        ]
        fake.files.pop("f-gone", None)
        fake.requests.clear()

        pages = await _drain(
            CONNECTOR.fetch_changes(
                source, initial.baseline_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert [doc.external_id for doc in page.upserts] == ["file:f-edit"]
    assert "Updated copy" in page.upserts[0].text
    assert page.deleted_external_ids == frozenset({"file:f-gone"})
    assert page.stale_scope_ids == frozenset()
    # Unchanged file f-keep was NOT re-fetched.
    fetched_paths = [p for p, _ in fake.requests]
    assert "/v1/files/f-keep" not in fetched_paths
    assert "/v1/files/f-edit" in fetched_paths

    # Round-trip the new cursor -> zero upserts, zero deletes.
    async with _guarded_client(fake) as http:
        replay2 = await _drain(
            CONNECTOR.fetch_changes(
                source, page.next_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert len(replay2) == 1
    assert replay2[0].upserts == ()
    assert replay2[0].deleted_external_ids == frozenset()
    assert replay2[0].integrity is PageIntegrity.COMPLETE


@pytest.mark.asyncio
async def test_incremental_sync_handles_removed_project_and_http_304() -> None:
    fake = FakeFigma(team_id="team-1")
    fake.add_project("proj-1", name="Kept")
    fake.add_project("proj-2", name="Deleted Project")
    fake.add_file("proj-1", "f-1", last_modified="2026-07-18T09:00:00Z", version="1")
    fake.add_file("proj-2", "f-2", last_modified="2026-07-18T09:00:00Z", version="1")

    source = _source({"team_id": "team-1"})
    async with _guarded_client(fake) as http:
        initial = await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert initial.baseline_cursor is not None
        parsed = json.loads(initial.baseline_cursor)
        fake.not_modified_since.add(parsed["since"])

        # Remove proj-2 from team.
        fake.projects.pop("proj-2")
        fake.project_permissions.pop("proj-2")
        fake.project_files.pop("proj-2")

        pages = await _drain(
            CONNECTOR.fetch_changes(
                source, initial.baseline_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 1
    assert pages[0].deleted_external_ids == frozenset({"file:f-2"})
    assert "project:proj-2" in pages[0].stale_scope_ids
    assert pages[0].upserts == ()
    assert pages[0].integrity is PageIntegrity.COMPLETE


@pytest.mark.asyncio
async def test_incremental_sync_project_acl_cascade_and_revocation() -> None:
    fake = FakeFigma(team_id="team-1")
    fake.team_permissions = {"members": []}
    fake.add_project(
        "proj-1",
        name="Secret",
        permissions={
            "team_access": "invite_only",
            "members": [
                {"type": "user", "role": "editor", "email": "alice@acme.test"},
                {"type": "user", "role": "viewer", "email": "bob@acme.test"},
            ],
        },
    )
    fake.add_file(
        "proj-1", "f-sec", name="Roadmap", last_modified="2026-07-18T09:00:00Z", version="1"
    )

    source = _source({"team_id": "team-1"})
    async with _guarded_client(fake) as http:
        initial = await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert initial.baseline_cursor is not None
        assert initial.docs[0].acl is not None
        assert initial.docs[0].acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

        # Revoke Bob from proj-1 WITHOUT touching f-sec's last_modified.
        fake.project_permissions["proj-1"] = {
            "team_access": "invite_only",
            "members": [{"type": "user", "role": "editor", "email": "alice@acme.test"}],
        }

        pages = await _drain(
            CONNECTOR.fetch_changes(
                source, initial.baseline_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert "project:proj-1" in page.stale_scope_ids
    assert len(page.upserts) == 1
    assert page.upserts[0].acl is not None
    assert page.upserts[0].acl.principals == frozenset({f"user:{ALICE_ID}"})


@pytest.mark.asyncio
async def test_incremental_sync_cascade_enumeration_failure_and_budget_exhaustion() -> None:
    # 1. Enumeration failure during project ACL cascade -> INCOMPLETE + stale_scope_ids.
    fake = FakeFigma(team_id="team-1")
    fake.add_project("proj-1")
    fake.add_file("proj-1", "f-1")
    fake.fail_project_files.add("proj-1")
    stale_cursor = _encode_cursor(
        team_id="team-1",
        since="2026-07-18T09:00:00Z",
        team_acl_hash=_hash_permissions(fake.team_permissions),
        projects={
            "proj-1": _ProjectCursorEntry(
                acl_hash="old-project-hash",
                files={
                    "f-1": _FileCursorEntry(last_modified="2026-07-18T10:00:00Z", version="101")
                },
            )
        },
    )
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"team_id": "team-1"}),
                stale_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "project:proj-1" in pages[0].stale_scope_ids

    # 2. Budget exhaustion during cascade -> INCOMPLETE + stale_scope_ids.
    big_fake = FakeFigma(team_id="team-1")
    big_fake.add_project("proj-1")
    prev_files: dict[str, _FileCursorEntry] = {}
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fkey = f"f-{idx}"
        big_fake.add_file("proj-1", fkey, last_modified="2026-07-18T10:00:00Z", version="1")
        prev_files[fkey] = _FileCursorEntry(last_modified="2026-07-18T10:00:00Z", version="1")
    budget_cursor = _encode_cursor(
        team_id="team-1",
        since="2026-07-18T10:00:00Z",
        team_acl_hash=_hash_permissions(big_fake.team_permissions),
        projects={"proj-1": _ProjectCursorEntry(acl_hash="old-project-hash", files=prev_files)},
    )
    async with _guarded_client(big_fake) as http:
        budget_pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"team_id": "team-1"}),
                budget_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert len(budget_pages) == 1
    assert budget_pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "project:proj-1" in budget_pages[0].stale_scope_ids
    assert len(budget_pages[0].upserts) == _CASCADE_REFETCH_BUDGET


@pytest.mark.asyncio
async def test_cursor_expired_and_transient_fault_distinction() -> None:
    fake = FakeFigma(team_id="team-1")
    fake.add_project("proj-1")
    fake.expired_since.add("2020-01-01T00:00:00Z")
    fake.fault_since.add("2021-01-01T00:00:00Z")
    team_hash = _hash_permissions(fake.team_permissions)
    proj_hash = _hash_permissions(fake.project_permissions["proj-1"])

    source = _source({"team_id": "team-1"})
    async with _guarded_client(fake) as http:
        run = ConnectorRun(http=http, acl_context=DEFAULT_CTX)

        # Malformed cursor -> CursorExpiredError before yielding.
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(source, "not-json", run))

        # Wrong team_id in cursor -> CursorExpiredError.
        wrong_team_cursor = _encode_cursor(
            team_id="team-other",
            since="2026-07-18T09:00:00Z",
            team_acl_hash=team_hash,
            projects={},
        )
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(source, wrong_team_cursor, run))

        # HTTP 410 -> CursorExpiredError.
        expired_cursor = _encode_cursor(
            team_id="team-1",
            since="2020-01-01T00:00:00Z",
            team_acl_hash=team_hash,
            projects={"proj-1": _ProjectCursorEntry(acl_hash=proj_hash, files={})},
        )
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(source, expired_cursor, run))

        # Transient HTTP 500 -> ConnectorError(code="figma_api_error"), NOT CursorExpiredError.
        fault_cursor = _encode_cursor(
            team_id="team-1",
            since="2021-01-01T00:00:00Z",
            team_acl_hash=team_hash,
            projects={"proj-1": _ProjectCursorEntry(acl_hash=proj_hash, files={})},
        )
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(CONNECTOR.fetch_changes(source, fault_cursor, run))
        assert not isinstance(exc_info.value, CursorExpiredError)
        assert exc_info.value.code == "figma_api_error"


# --- team/project/file ACL negative tests (INV-1, INV-2) ---------------------


def test_acl_negative_unexpanded_team_org_domain_and_unattested_fail_closed() -> None:
    # Unexpanded Figma team -> fail closed.
    raw_unexpanded_team = build_file_acl_payload(
        team_permissions={"unexpanded": True},
        project_permissions={"members": []},
    )
    assert map_acl(raw_unexpanded_team, DEFAULT_CTX) == frozenset()

    # Org-wide and org_view link grants -> fail closed (tenant may have guests).
    raw_org = build_file_acl_payload(
        team_permissions={"org_access": "view"},
        project_permissions={"link_access": "org_view", "members": []},
    )
    assert map_acl(raw_org, DEFAULT_CTX) == frozenset()

    # Domain share -> fail closed in v1.
    assert (
        map_acl(
            {"permissions": [{"type": "domain", "role": "viewer", "domain": "acme.test"}]},
            DEFAULT_CTX,
        )
        == frozenset()
    )

    # Unattested / foreign-tenant email -> fail closed (INV-1 / INV-2).
    assert (
        map_acl(
            {
                "permissions": [
                    {"type": "user", "role": "editor", "email": "outsider@other-tenant.test"}
                ]
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )

    # Missing project_permissions -> fail closed.
    assert (
        map_acl(
            build_file_acl_payload(
                {"members": [{"email": "alice@acme.test", "role": "editor"}]}, None
            ),
            DEFAULT_CTX,
        )
        == frozenset()
    )


def test_acl_invite_only_project_and_file_direct_only_block_inherited_and_public() -> None:
    # Invite-only project drops inherited team member Alice, admits direct project member Bob.
    raw_invite_only = build_file_acl_payload(
        team_permissions={"members": [{"email": "alice@acme.test", "role": "editor"}]},
        project_permissions={
            "team_access": "invite_only",
            "link_access": "view",
            "members": [{"email": "bob@acme.test", "role": "viewer"}],
        },
    )
    assert map_acl(raw_invite_only, DEFAULT_CTX) == frozenset({f"user:{BOB_ID}"})

    # File with direct_only=True inside a shared project admits ONLY file-direct Carol.
    raw_file_restricted = build_file_acl_payload(
        team_permissions={"members": [{"email": "alice@acme.test", "role": "editor"}]},
        project_permissions={"members": [{"email": "bob@acme.test", "role": "editor"}]},
        file_metadata={
            "direct_only": True,
            "members": [{"email": "carol@acme.test", "role": "viewer"}],
        },
    )
    assert map_acl(raw_file_restricted, DEFAULT_CTX) == frozenset({f"user:{CAROL_ID}"})


def test_acl_cross_tenant_principal_never_leaks_and_disqualified_entries_denied() -> None:
    other_tenant_ctx = AclMappingContext(
        email_to_user_id={"stranger@other.test": OTHER_TENANT_USER_ID},
        evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
    )
    raw = {
        "permissions": [
            {"type": "user", "role": "editor", "email": "alice@acme.test"},
            {"type": "user", "role": "editor", "email": "stranger@other.test", "deleted": True},
            {"type": "user", "role": "editor", "email": "stranger@other.test", "revoked": True},
            {"type": "user", "role": "editor", "email": "stranger@other.test", "active": False},
            {
                "type": "user",
                "role": "editor",
                "email": "stranger@other.test",
                "expirationTime": "2099-01-01T00:00:00Z",
            },
            {
                "type": "user",
                "role": "editor",
                "email": "stranger@other.test",
                "view": "metadata",
            },
            {"type": "user", "role": "billing", "email": "stranger@other.test"},
        ]
    }
    # INV-1: tenant-A user alice does not map in tenant-B's context; all
    # disqualified tenant-B entries fail closed.
    assert map_acl(raw, other_tenant_ctx) == frozenset()

    # All content-read roles admit when valid and attested.
    for role in sorted(CONTENT_READ_ROLES):
        assert map_acl(
            {"permissions": [{"type": "user", "role": role, "email": "ALICE@Acme.TEST"}]},
            DEFAULT_CTX,
        ) == frozenset({f"user:{ALICE_ID}"})

    # Public link_access without direct_only maps to tenant.
    raw_public = build_file_acl_payload(
        team_permissions={"members": []},
        project_permissions={"link_access": "view", "members": []},
    )
    assert map_acl(raw_public, DEFAULT_CTX) == frozenset({"tenant"})

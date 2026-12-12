"""Offline tests for the Confluence Cloud connector (Issue #1127, ADR-0019).

Covers:
* auto-discovery registration, Atlassian OAuth 2.0 (3LO) spec & pinned egress;
* config validation (INV-8);
* Confluence storage-format XHTML structured text extraction;
* full sync (multi-space allowlist, baseline cursor before enumeration, pages,
  ancestors, deep links, comments, supported/unsupported/oversize attachments,
  bounded 429 retry, fail-closed ACL skip);
* incremental sync via per-space CQL ``lastModified`` cursors (monotonic cursor
  advancement, archived/trashed/deleted pages, parent-page & space-level
  restriction cascades, enumeration failure & budget exhaustion →
  ``PageIntegrity.INCOMPLETE``, HTTP 410 / malformed / added-space →
  ``CursorExpiredError``, transient 500 → ``ConnectorError``);
* pure ``map_acl`` & INV-1/INV-2 negative tests (restricted child page never
  leaks via parent space or anonymous grants, ancestor ∩ child intersection,
  group-only restriction fail-closed, unmapped/unattested Atlassian accounts,
  missing/malformed/truncated restriction payloads);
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
from app.connectors.confluence import CONNECTOR, ConfluenceConnector
from app.connectors.confluence.connector import (
    _CASCADE_REFETCH_BUDGET,
    extract_storage_xhtml,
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


class FakeConfluence:
    """In-memory Confluence Cloud REST API double behind the real guarded client."""

    def __init__(self) -> None:
        self.me_email: str | None = "admin@acme.test"
        self.fail_me = False
        self.spaces: dict[str, dict[str, Any]] = {}
        self.pages_by_space: dict[str, list[dict[str, Any]]] = {}
        self.restrictions: dict[str, dict[str, Any]] = {}
        self.fail_restrictions_for: set[str] = set()
        self.descendants: dict[str, list[dict[str, Any]]] = {}
        self.fail_descendants_for: set[str] = set()
        self.attachments: dict[str, list[dict[str, Any]]] = {}
        self.attachment_bytes: dict[str, bytes] = {}
        self.attachment_declared_length: dict[str, int] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.cql_pages: dict[str, list[dict[str, Any]]] = {}
        self.cql_status_by_substring: dict[str, int] = {}
        self.rate_limit_once_paths: set[str] = set()
        self.requests: list[tuple[str, str]] = []

    def add_space(
        self,
        key: str,
        *,
        permissions: list[dict[str, Any]],
        base_url: str = "https://acme.atlassian.net/wiki",
    ) -> None:
        self.spaces[key] = {
            "key": key,
            "name": f"Space {key}",
            "permissions": permissions,
            "_links": {"base": base_url},
        }
        self.pages_by_space.setdefault(key, [])

    def add_page(
        self,
        space_key: str,
        page_id: str,
        *,
        title: str,
        xhtml: str,
        ancestors: list[dict[str, str]] | None = None,
        modified: str = "2026-07-18T10:00:00Z",
        status: str = "current",
        read_users: list[str] | None = None,
        read_groups: list[str] | None = None,
    ) -> dict[str, Any]:
        page: dict[str, Any] = {
            "id": page_id,
            "type": "page",
            "status": status,
            "title": title,
            "ancestors": ancestors or [],
            "version": {"when": modified},
            "body": {"storage": {"value": xhtml}},
            "_links": {"webui": f"/spaces/{space_key}/pages/{page_id}/{title.replace(' ', '+')}"},
        }
        self.pages_by_space.setdefault(space_key, []).append(page)
        self.restrictions[page_id] = {
            "operation": "read",
            "restrictions": {
                "user": {"results": [{"email": e} for e in (read_users or [])]},
                "group": {"results": [{"name": g} for g in (read_groups or [])]},
            },
        }
        for anc in ancestors or []:
            self.descendants.setdefault(anc["id"], []).append(page)
        return page

    def add_attachment(
        self,
        page_id: str,
        att_id: str,
        *,
        title: str,
        mime: str,
        content: bytes,
        declared_size: int | None = None,
        declared_content_length: int | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "id": att_id,
            "type": "attachment",
            "title": title,
            "metadata": {"mediaType": mime},
            "extensions": {
                "mediaType": mime,
                "fileSize": declared_size if declared_size is not None else len(content),
            },
            "version": {"when": "2026-07-18T10:00:00Z"},
            "_links": {"webui": f"/pages/viewpageattachments.action?pageId={page_id}#{att_id}"},
        }
        self.attachments.setdefault(page_id, []).append(entry)
        self.attachment_bytes[att_id] = content
        if declared_content_length is not None:
            self.attachment_declared_length[att_id] = declared_content_length

    def add_comment(self, page_id: str, comment_id: str, *, xhtml: str) -> None:
        self.comments.setdefault(page_id, []).append(
            {
                "id": comment_id,
                "type": "comment",
                "body": {"storage": {"value": xhtml}},
            }
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        self.requests.append((request.method, str(request.url)))

        for rate_path in list(self.rate_limit_once_paths):
            if path.endswith(rate_path):
                self.rate_limit_once_paths.remove(rate_path)
                return httpx.Response(429, headers={"Retry-After": "0"})

        if path == "/me":
            if self.fail_me:
                return httpx.Response(503, json={"error": "down"})
            if self.me_email is None:
                return self._json({})
            return self._json({"email": self.me_email})

        if "/space/" in path and path.endswith("/content/page"):
            space_key = path.split("/space/")[1].split("/")[0]
            return self._json({"results": self.pages_by_space.get(space_key, []), "_links": {}})

        if "/space/" in path:
            space_key = path.rsplit("/space/", 1)[1]
            space = self.spaces.get(space_key)
            if space is None:
                return httpx.Response(404, json={"message": "space not found"})
            return self._json(space)

        if path.endswith("/content/search"):
            cql = params.get("cql", "")
            for needle, status_code in self.cql_status_by_substring.items():
                if needle in cql:
                    return httpx.Response(status_code, json={"message": f"status {status_code}"})
            for needle, items in self.cql_pages.items():
                if needle in cql:
                    return self._json({"results": items, "_links": {}})
            return self._json({"results": [], "_links": {}})

        if path.endswith("/restriction/byOperation/read"):
            page_id = path.split("/content/")[1].split("/")[0]
            if page_id in self.fail_restrictions_for:
                return httpx.Response(500, json={"message": "acl fetch failed"})
            return self._json(
                self.restrictions.get(
                    page_id,
                    {
                        "operation": "read",
                        "restrictions": {"user": {"results": []}, "group": {"results": []}},
                    },
                )
            )

        if path.endswith("/descendant/page"):
            page_id = path.split("/content/")[1].split("/")[0]
            if page_id in self.fail_descendants_for:
                return httpx.Response(500, json={"message": "descendants failed"})
            return self._json({"results": self.descendants.get(page_id, []), "_links": {}})

        if path.endswith("/child/attachment"):
            page_id = path.split("/content/")[1].split("/")[0]
            return self._json({"results": self.attachments.get(page_id, []), "_links": {}})

        if "/child/attachment/" in path and path.endswith("/download"):
            att_id = path.split("/child/attachment/")[1].split("/")[0]
            content = self.attachment_bytes.get(att_id)
            if content is None:
                return httpx.Response(404)
            headers: dict[str, str] = {}
            if att_id in self.attachment_declared_length:
                headers["Content-Length"] = str(self.attachment_declared_length[att_id])
            return httpx.Response(200, content=content, headers=headers)

        if path.endswith("/child/comment"):
            page_id = path.split("/content/")[1].split("/")[0]
            return self._json({"results": self.comments.get(page_id, []), "_links": {}})

        return httpx.Response(404, json={"message": f"unrouted: {path}"})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


def _source(
    *,
    cloud_id: str = "cloud-123",
    space_keys: list[str] | None = None,
    site_url: str | None = "https://acme.atlassian.net/wiki",
    include_attachments: bool = True,
    include_comments: bool = True,
) -> Source:
    now = datetime.now(UTC)
    cfg: dict[str, object] = {
        "cloud_id": cloud_id,
        "space_keys": space_keys if space_keys is not None else ["ENG"],
        "include_attachments": include_attachments,
        "include_comments": include_comments,
    }
    if site_url is not None:
        cfg["site_url"] = site_url
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=ALICE_ID,
        type="confluence",
        config=cfg,
        status=SourceStatus.READY,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@asynccontextmanager
async def _guarded_client(fake: FakeConfluence) -> AsyncIterator[httpx.AsyncClient]:
    spec = CONNECTOR.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token="synthetic-atlassian-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture(autouse=True)
def _stub_egress_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.192.141.1")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


async def _drain(iterator: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in iterator]


# --- 1. Registration, OAuth spec, egress & health ----------------------------


def test_confluence_is_auto_discovered_by_registry() -> None:
    assert "confluence" in registered_types()
    assert get_connector("confluence") is CONNECTOR
    assert get_oauth_spec(CONNECTOR) is not None
    assert get_fetch_changes(CONNECTOR) is not None
    assert get_map_acl(CONNECTOR) is not None


def test_oauth_spec_uses_atlassian_3lo_and_pinned_hosts() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://auth.atlassian.com/authorize"
    assert spec.token_url == "https://auth.atlassian.com/oauth/token"
    assert spec.allowed_hosts == ("auth.atlassian.com", "api.atlassian.com")
    assert "offline_access" in spec.scopes
    assert "read:confluence-content.all" in spec.scopes
    assert "read:confluence-content.permission" in spec.scopes
    assert spec.extra_authorize_params["audience"] == "api.atlassian.com"
    assert spec.client_id == get_settings().confluence_oauth_client_id
    assert spec.client_secret == get_settings().confluence_oauth_client_secret


async def test_guarded_client_blocks_off_allowlist_hosts() -> None:
    fake = FakeConfluence()
    async with _guarded_client(fake) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.example.test/exfiltrate")


async def test_health_and_fetch_account_email() -> None:
    fake = FakeConfluence()
    src = _source()
    async with _guarded_client(fake) as http:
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
            "cloud_id": "site-abc-123",
            "space_keys": ["ENG", "OPS", "ENG", "~personal_1"],
            "site_url": "https://acme.atlassian.net/wiki/",
        }
    )
    assert normalized == {
        "cloud_id": "site-abc-123",
        "space_keys": ["ENG", "OPS", "~personal_1"],
        "site_url": "https://acme.atlassian.net/wiki",
        "include_attachments": True,
        "include_comments": True,
    }


@pytest.mark.parametrize(
    "bad_config",
    [
        {},
        {"cloud_id": "", "space_keys": ["ENG"]},
        {"cloud_id": "../escape", "space_keys": ["ENG"]},
        {"cloud_id": "cloud-1", "space_keys": []},
        {"cloud_id": "cloud-1", "space_keys": ['ENG" OR space="SECRET']},
        {"cloud_id": "cloud-1", "space_keys": [123]},
        {"cloud_id": "cloud-1", "space_keys": ["ENG"], "site_url": "http://acme.atlassian.net"},
        {
            "cloud_id": "cloud-1",
            "space_keys": ["ENG"],
            "site_url": "https://user:pass@acme.atlassian.net",
        },
        {"cloud_id": "cloud-1", "space_keys": ["ENG"], "include_attachments": "true"},
        {"cloud_id": "cloud-1", "space_keys": ["ENG"], "include_comments": 1},
        {"cloud_id": "cloud-1", "space_keys": ["ENG"], "unexpected": True},
    ],
)
def test_validate_config_rejects_malformed_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


# --- 3. Storage XHTML extraction ---------------------------------------------


def test_extract_storage_xhtml_preserves_structure_and_drops_macros_metadata() -> None:
    xhtml = """
    <h1>Incident Runbook</h1>
    <p>Follow these steps when <strong>latency</strong> spikes.</p>
    <h2>Mitigation Steps</h2>
    <ul>
      <li>Check dashboards</li>
      <li>Drain unhealthy pod</li>
    </ul>
    <table>
      <tr><th>Service</th><th>Owner</th></tr>
      <tr><td>API</td><td>Platform</td></tr>
    </table>
    <ac:structured-macro ac:name="code">
      <ac:parameter ac:name="language">bash</ac:parameter>
      <ac:plain-text-body><![CDATA[kubectl rollout restart deploy/api]]></ac:plain-text-body>
    </ac:structured-macro>
    <script>alert("xss")</script>
    """
    extracted = extract_storage_xhtml(xhtml)
    assert "# Incident Runbook" in extracted
    assert "## Mitigation Steps" in extracted
    assert "- Check dashboards" in extracted
    assert "Service | Owner" in extracted
    assert "API | Platform" in extracted
    assert "kubectl rollout restart deploy/api" in extracted
    assert "language" not in extracted
    assert "alert" not in extracted


# --- 4. Full sync ------------------------------------------------------------


async def test_full_sync_extracts_pages_comments_attachments_and_acls() -> None:
    fake = FakeConfluence()
    space_perms = [
        {
            "subjects": {
                "user": {
                    "results": [
                        {"email": "alice@acme.test"},
                        {"email": "bob@acme.test"},
                    ]
                },
                "group": {"results": [{"name": "eng-group"}]},
            },
            "operation": {"operation": "read", "targetType": "space"},
            "anonymousAccess": False,
        }
    ]
    fake.add_space("ENG", permissions=space_perms)
    fake.add_space("SECRET", permissions=space_perms)
    fake.add_page("SECRET", "secret-1", title="Unselected", xhtml="<p>do not sync</p>")

    fake.add_page(
        "ENG",
        "100",
        title="Engineering Home",
        xhtml="<h2>Welcome</h2><p>Root page.</p>",
    )
    fake.add_page(
        "ENG",
        "200",
        title="Security Runbook",
        xhtml="<h2>Rotation</h2><p>Rotate keys quarterly.</p>",
        ancestors=[{"id": "100", "title": "Engineering Home"}],
        read_users=["alice@acme.test"],  # restricted child page!
    )
    fake.add_comment("200", "c1", xhtml="<p>Verified by security team.</p>")
    fake.add_attachment(
        "200", "att-pdf", title="checklist.pdf", mime="application/pdf", content=b"%PDF-1.7 test"
    )
    fake.add_attachment("200", "att-img", title="logo.png", mime="image/png", content=b"\x89PNG")
    fake.rate_limit_once_paths.add("/space/ENG/content/page")

    src = _source(space_keys=["ENG"])
    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    cursor_data = json.loads(result.baseline_cursor)
    assert cursor_data["v"] == 1
    assert set(cursor_data["spaces"]) == {"ENG"}
    assert result.skipped_count == 1  # logo.png unsupported

    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {"page:100", "page:200", "attachment:att-pdf"}
    assert "page:secret-1" not in by_id

    root_doc = by_id["page:100"]
    assert root_doc.acl is not None
    assert root_doc.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
    assert root_doc.acl.scope_ids == frozenset({"space:ENG"})

    child_doc = by_id["page:200"]
    assert child_doc.title == "Security Runbook"
    assert child_doc.url == "https://acme.atlassian.net/wiki/spaces/ENG/pages/200/Security+Runbook"
    assert "Space: ENG | Path: Engineering Home" in child_doc.text
    assert "## Rotation" in child_doc.text
    assert "## Comments" in child_doc.text
    assert "Verified by security team." in child_doc.text
    assert child_doc.acl is not None
    # INV-2: restricted child page admits ONLY Alice — Bob is excluded despite space read!
    assert child_doc.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert child_doc.acl.scope_ids == frozenset({"space:ENG", "page:100"})

    att_doc = by_id["attachment:att-pdf"]
    assert att_doc.data == b"%PDF-1.7 test"
    assert att_doc.mime_type == "application/pdf"
    assert att_doc.acl is not None
    # Attachment inherits restricted parent page's exact ACL and scope chain!
    assert att_doc.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert att_doc.acl.scope_ids == frozenset({"space:ENG", "page:100", "page:200"})


async def test_full_sync_skips_oversize_attachments_and_unreadable_acls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONFLUENCE_FETCH_MAX_BYTES", "16")
    get_settings.cache_clear()
    try:
        fake = FakeConfluence()
        fake.add_space(
            "ENG",
            permissions=[
                {
                    "subject": {"type": "user", "email": "alice@acme.test"},
                    "operation": {"key": "read", "targetType": "space"},
                }
            ],
        )
        fake.add_page("ENG", "10", title="Good Page", xhtml="<p>ok</p>")
        fake.add_attachment(
            "10",
            "att-big-meta",
            title="big.pdf",
            mime="application/pdf",
            content=b"x" * 100,
            declared_size=100,
        )
        fake.add_attachment(
            "10",
            "att-big-stream",
            title="lying.txt",
            mime="text/plain",
            content=b"x" * 50,
            declared_size=5,  # lying metadata caught by streamed byte cap
        )
        fake.add_page("ENG", "11", title="Unreadable ACL", xhtml="<p>secret</p>")
        fake.fail_restrictions_for.add("11")

        src = _source(space_keys=["ENG"])
        async with _guarded_client(fake) as http:
            result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

        by_id = {doc.external_id: doc for doc in result.docs}
        assert set(by_id) == {"page:10"}  # page:11 skipped fail-closed, both attachments skipped
        assert result.skipped_count == 3
    finally:
        get_settings.cache_clear()


# --- 5. Incremental sync (CQL lastModified, deletions, cascades, errors) -----


async def test_incremental_sync_handles_upserts_and_archived_trashed_deletions() -> None:
    fake = FakeConfluence()
    fake.add_space(
        "ENG",
        permissions=[
            {
                "subject": {"type": "user", "email": "alice@acme.test"},
                "operation": {"key": "read", "targetType": "space"},
            }
        ],
    )
    updated = fake.add_page(
        "ENG",
        "201",
        title="Updated Guide",
        xhtml="<p>Fresh content.</p>",
        modified="2026-07-18T10:15:00Z",
    )
    fake.cql_pages["2026-07-18 10:00"] = [
        updated,
        {
            "id": "202",
            "type": "page",
            "status": "archived",
            "version": {"when": "2026-07-18T10:20:00Z"},
        },
        {
            "id": "203",
            "type": "page",
            "status": "trashed",
            "version": {"when": "2026-07-18T10:25:00Z"},
        },
    ]

    src = _source(space_keys=["ENG"])
    cursor = '{"v":1,"spaces":{"ENG":"2026-07-18T10:00:00Z"}}'
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert {doc.external_id for doc in page.upserts} == {"page:201"}
    assert page.deleted_external_ids == frozenset({"page:202", "page:203"})
    assert {"page:202", "page:203"} <= page.stale_scope_ids
    next_data = json.loads(page.next_cursor)
    assert next_data["spaces"]["ENG"] == "2026-07-18T10:25:00Z"

    # Resuming from next_cursor returns an empty terminal page cleanly.
    async with _guarded_client(fake) as http:
        resumed = await _drain(
            CONNECTOR.fetch_changes(
                src, page.next_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert len(resumed) == 1
    assert resumed[0].upserts == ()
    assert resumed[0].deleted_external_ids == frozenset()


async def test_incremental_sync_cascades_parent_restriction_tightening_to_children() -> None:
    fake = FakeConfluence()
    fake.add_space(
        "ENG",
        permissions=[
            {
                "subject": {"type": "user", "email": "alice@acme.test"},
                "operation": {"key": "read", "targetType": "space"},
            },
            {
                "subject": {"type": "user", "email": "bob@acme.test"},
                "operation": {"key": "read", "targetType": "space"},
            },
        ],
    )
    # Parent page tightened its read restriction to Alice only.
    parent = fake.add_page(
        "ENG",
        "parent-1",
        title="Parent",
        xhtml="<p>Parent page.</p>",
        modified="2026-07-18T11:05:00Z",
        read_users=["alice@acme.test"],
    )
    # Child page has no own restrictions, so it inherits parent-1's restriction!
    fake.add_page(
        "ENG",
        "child-1",
        title="Child",
        xhtml="<p>Child page.</p>",
        ancestors=[{"id": "parent-1", "title": "Parent"}],
        modified="2026-07-18T09:00:00Z",
    )
    fake.cql_pages["2026-07-18 11:00"] = [parent]

    src = _source(space_keys=["ENG"])
    cursor = '{"v":1,"spaces":{"ENG":"2026-07-18T11:00:00Z"}}'
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert "page:parent-1" in page.stale_scope_ids
    by_id = {doc.external_id: doc for doc in page.upserts}
    assert set(by_id) == {"page:parent-1", "page:child-1"}
    # Child page was re-examined and Bob is now excluded!
    assert by_id["page:child-1"].acl is not None
    assert by_id["page:child-1"].acl.principals == frozenset({f"user:{ALICE_ID}"})


async def test_incremental_sync_fails_closed_on_descendant_error_or_budget_exhaustion() -> None:
    fake = FakeConfluence()
    fake.add_space(
        "ENG",
        permissions=[
            {
                "subject": {"type": "user", "email": "alice@acme.test"},
                "operation": {"key": "read", "targetType": "space"},
            }
        ],
    )
    parent = fake.add_page("ENG", "p1", title="Parent", xhtml="<p>p</p>")
    fake.cql_pages["2026-07-18 10:00"] = [parent]
    fake.fail_descendants_for.add("p1")

    src = _source(space_keys=["ENG"])
    cursor = '{"v":1,"spaces":{"ENG":"2026-07-18T10:00:00Z"}}'
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "page:p1" in pages[0].stale_scope_ids

    # Budget exhaustion also triggers INCOMPLETE.
    fake2 = FakeConfluence()
    fake2.add_space(
        "ENG",
        permissions=[
            {
                "subject": {"type": "user", "email": "alice@acme.test"},
                "operation": {"key": "read", "targetType": "space"},
            }
        ],
    )
    p2 = fake2.add_page("ENG", "p2", title="Big Parent", xhtml="<p>p</p>")
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake2.add_page(
            "ENG",
            f"child-{idx}",
            title=f"Child {idx}",
            xhtml="<p>c</p>",
            ancestors=[{"id": "p2", "title": "Big Parent"}],
        )
    fake2.cql_pages["2026-07-18 10:00"] = [p2]
    async with _guarded_client(fake2) as http:
        pages2 = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )
    assert pages2[0].integrity is PageIntegrity.INCOMPLETE


async def test_incremental_sync_cursor_expired_and_transient_fault_semantics() -> None:
    fake = FakeConfluence()
    fake.add_space("ENG", permissions=[])
    fake.cql_status_by_substring["2020-01-01 00:00"] = 410
    fake.cql_status_by_substring["2021-01-01 00:00"] = 500
    src = _source(space_keys=["ENG"])

    async with _guarded_client(fake) as http:
        run = ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        # Malformed cursor -> CursorExpiredError before yielding.
        with pytest.raises(CursorExpiredError):
            await _drain(CONNECTOR.fetch_changes(src, "not-json", run))
        # Missing configured space -> CursorExpiredError before yielding.
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(
                    src, '{"v":1,"spaces":{"OTHER":"2026-07-18T10:00:00Z"}}', run
                )
            )
        # Provider HTTP 410 -> CursorExpiredError before yielding.
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(src, '{"v":1,"spaces":{"ENG":"2020-01-01T00:00:00Z"}}', run)
            )
        # Provider HTTP 500 -> ConnectorError (NOT CursorExpiredError).
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                CONNECTOR.fetch_changes(src, '{"v":1,"spaces":{"ENG":"2021-01-01T00:00:00Z"}}', run)
            )
        assert not isinstance(exc_info.value, CursorExpiredError)
        assert exc_info.value.code == "confluence_api_error"


# --- 6. Pure ACL mapping & INV-1 / INV-2 negative tests ----------------------


def _space_user(
    email: str, *, op: str = "read", target: str = "space", **extra: object
) -> dict[str, object]:
    return {
        "subject": {"type": "user", "email": email},
        "operation": {"key": op, "targetType": target},
        **extra,
    }


def _restriction(
    *,
    users: list[dict[str, object]] | None = None,
    groups: list[dict[str, object]] | None = None,
    operation: str = "read",
    **extra: object,
) -> dict[str, object]:
    return {
        "operation": operation,
        "restrictions": {
            "user": {"results": users or []},
            "group": {"results": groups or []},
        },
        **extra,
    }


def test_acl_restricted_child_never_leaks_via_parent_space_or_anonymous_grants() -> None:
    """INV-2: space grants anonymous + Bob, but child page restricts to Alice only."""
    raw: Mapping[str, object] = {
        "space_permissions": [
            {"subject": {"type": "anonymous"}, "operation": {"key": "read", "targetType": "space"}},
            _space_user("bob@acme.test"),
            _space_user("alice@acme.test"),
        ],
        "read_restrictions": [
            _restriction(),  # unrestricted parent
            _restriction(users=[{"email": "alice@acme.test"}]),  # restricted child
        ],
    }
    mapped = CONNECTOR.map_acl(raw, DEFAULT_CTX)
    assert mapped == frozenset({f"user:{ALICE_ID}"})
    assert "tenant" not in mapped
    assert f"user:{BOB_ID}" not in mapped


def test_acl_intersects_ancestor_and_child_restrictions_strictly() -> None:
    """INV-2: space={Alice,Bob,Carol} ∩ ancestor={Alice,Bob} ∩ child={Bob,Carol} = {Bob}."""
    raw: Mapping[str, object] = {
        "space_permissions": [
            _space_user("alice@acme.test"),
            _space_user("bob@acme.test"),
            _space_user("carol@acme.test"),
        ],
        "read_restrictions": [
            _restriction(users=[{"email": "alice@acme.test"}, {"email": "bob@acme.test"}]),
            _restriction(users=[{"email": "bob@acme.test"}, {"email": "carol@acme.test"}]),
        ],
    }
    assert CONNECTOR.map_acl(raw, DEFAULT_CTX) == frozenset({f"user:{BOB_ID}"})


def test_acl_page_restriction_cannot_escalate_past_space_permissions() -> None:
    """INV-2: Bob is in page restriction, but lacks space read → Bob denied."""
    raw: Mapping[str, object] = {
        "space_permissions": [_space_user("alice@acme.test")],
        "read_restrictions": [
            _restriction(users=[{"email": "alice@acme.test"}, {"email": "bob@acme.test"}])
        ],
    }
    assert CONNECTOR.map_acl(raw, DEFAULT_CTX) == frozenset({f"user:{ALICE_ID}"})


def test_acl_group_only_restriction_and_unmapped_accounts_fail_closed() -> None:
    """INV-2: group-only restriction or unmapped Atlassian account denies everyone."""
    # Group-only page restriction in a public space -> nobody.
    raw_group: Mapping[str, object] = {
        "space_permissions": [
            {"subject": {"type": "anonymous"}, "operation": {"key": "read", "targetType": "space"}}
        ],
        "read_restrictions": [_restriction(groups=[{"name": "exec-board"}])],
    }
    assert CONNECTOR.map_acl(raw_group, DEFAULT_CTX) == frozenset()

    # Unmapped / unattested Atlassian account (no email or unknown email) -> nobody.
    raw_unmapped: Mapping[str, object] = {
        "space_permissions": [
            _space_user("unknown@acme.test"),
            {
                "subject": {"type": "user", "accountId": "atlassian-id-no-email"},
                "operation": {"key": "read", "targetType": "space"},
            },
        ],
        "read_restrictions": [],
    }
    assert CONNECTOR.map_acl(raw_unmapped, DEFAULT_CTX) == frozenset()


def test_acl_missing_or_truncated_restrictions_fail_closed() -> None:
    """INV-2: omitting or truncating read_restrictions fails closed."""
    # Omitted read_restrictions key -> caller failed to prove page unrestricted -> deny.
    assert (
        CONNECTOR.map_acl({"space_permissions": [_space_user("alice@acme.test")]}, DEFAULT_CTX)
        == frozenset()
    )
    # Incomplete restriction layer -> deny.
    assert (
        CONNECTOR.map_acl(
            {
                "space_permissions": [_space_user("alice@acme.test")],
                "read_restrictions": [
                    _restriction(users=[{"email": "alice@acme.test"}], incomplete=True)
                ],
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )
    # Truncated size > len(results) -> deny.
    assert (
        CONNECTOR.map_acl(
            {
                "space_permissions": [_space_user("alice@acme.test")],
                "read_restrictions": [
                    {
                        "operation": "read",
                        "restrictions": {
                            "user": {"results": [{"email": "alice@acme.test"}], "size": 2},
                            "group": {"results": []},
                        },
                    }
                ],
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )


def test_acl_cross_tenant_isolation_never_maps_foreign_tenant_principal() -> None:
    """INV-1: Tenant A's ACL context never resolves Tenant B's user."""
    tenant_b_ctx = AclMappingContext(
        email_to_user_id={"foreign@tenant-b.test": FOREIGN_TENANT_USER_ID},
        evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
    )
    raw: Mapping[str, object] = {
        "space_permissions": [_space_user("alice@acme.test")],
        "read_restrictions": [],
    }
    assert CONNECTOR.map_acl(raw, tenant_b_ctx) == frozenset()


# --- 7. Conformance kit direct verification ----------------------------------


def test_confluence_passes_conformance_rules_and_prohibitions() -> None:
    kit.check_protocol_surface(CONNECTOR, expected_name="confluence")
    kit.check_domain_types_only(CONNECTOR)
    kit.check_oauth_spec(CONNECTOR.oauth_spec(), connector_name="confluence")
    kit.check_map_acl_fail_closed(CONNECTOR.map_acl, DEFAULT_CTX, connector_name="confluence")
    check_execution_context_prohibitions(connector_package_path("confluence"))
    assert isinstance(CONNECTOR, type) and issubclass(CONNECTOR, ConfluenceConnector)

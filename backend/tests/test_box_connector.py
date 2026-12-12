"""Offline unit & negative-security tests for the Box connector (Issue #1155, ADR-0019).

Exercises :class:`app.connectors.box.BoxConnector` over the framework's REAL
authenticated, host-pinned client (:func:`app.connectors.oauth.build_authenticated_client`)
backed by an in-memory ``FakeBox`` HTTP transport:

* config validation (INV-8) + OAuth 2.0 spec + pinned host enforcement;
* full sync: baseline ``/2.0/events`` ``stream_position`` capture, recursive
  folder traversal, text + binary (302 → ``dl.boxcloud.com``) files, Box Notes,
  custom metadata templates, comments, deep links, byte-cap & unsupported skips;
* incremental ``fetch_changes``: multi-page ``stream_position`` replay, event
  deduplication, trashed/deleted files, out-of-scope moves, folder collaboration
  cascades (``stale_scope_ids`` + budget + enumeration failure → ``INCOMPLETE``),
  HTTP 410 / scope-drift cursor expiry;
* pure fail-closed ``map_acl`` & INV-1/INV-2 negative tests (unexpanded groups,
  open/company shared links, ``uploader`` role, pending/expiring shares,
  direct-only reduction, cross-tenant isolation).
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest import mock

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
from app.connectors.box import CONNECTOR, BoxConnector
from app.connectors.box.acl import CONTENT_READ_ROLES, map_acl
from app.connectors.box.connector import _CASCADE_REFETCH_BUDGET, _encode_cursor
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.domain.entities import Source, SourceStatus

ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
TENANT_B_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
    },
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


def _source(
    *,
    folder_ids: list[str] | None = None,
    site_url: str | None = None,
    include_comments: bool = True,
    include_metadata: bool = True,
) -> Source:
    cfg: dict[str, object] = {
        "folder_ids": folder_ids if folder_ids is not None else ["0"],
        "include_comments": include_comments,
        "include_metadata": include_metadata,
    }
    if site_url is not None:
        cfg["site_url"] = site_url
    now = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=ALICE_ID,
        type="box",
        config=BoxConnector.validate_config(cfg),
        status=SourceStatus.READY,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


async def _drain(it: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in it]


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "74.112.186.157"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _guarded_client(fake: FakeBox) -> httpx.AsyncClient:
    return build_authenticated_client(
        CONNECTOR.oauth_spec(),
        access_token="box-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )


class FakeBox:
    """In-memory Box Content API v2 test double."""

    def __init__(self) -> None:
        self.fail_all = False
        self.me_email: str = "admin@acme.test"
        self.now_stream_position: str = "1000"
        self.folders: dict[str, dict[str, Any]] = {
            "0": {
                "id": "0",
                "type": "folder",
                "name": "All Files",
                "item_status": "active",
                "path_collection": {"total_count": 0, "entries": []},
                "parent": None,
            }
        }
        self.folder_children: dict[str, list[dict[str, Any]]] = {"0": []}
        self.files: dict[str, dict[str, Any]] = {}
        self.file_contents: dict[str, bytes] = {}
        self.file_redirects: dict[str, str] = {}
        self.file_collaborations: dict[str, list[dict[str, Any]]] = {}
        self.folder_collaborations: dict[str, list[dict[str, Any]]] = {}
        self.file_comments: dict[str, list[dict[str, Any]]] = {}
        self.file_metadata: dict[str, list[dict[str, Any]]] = {}
        self.events_pages: dict[str, dict[str, Any]] = {}
        self.expired_positions: set[str] = set()
        self.fault_positions: set[str] = set()
        self.fail_folder_items: set[str] = set()
        self.fail_file_collabs: set[str] = set()
        self.fail_folder_collabs: set[str] = set()
        self.rate_limit_once: set[str] = set()
        self.page_size_override: int | None = None
        self.requests: list[str] = []

    def add_folder(
        self,
        folder_id: str,
        *,
        name: str,
        parent_id: str = "0",
        item_status: str = "active",
        collaborations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        parent = self.folders.get(parent_id)
        ancestors: list[dict[str, Any]] = []
        if parent is not None:
            ancestors.extend(parent.get("path_collection", {}).get("entries", []))
            ancestors.append({"type": "folder", "id": parent["id"], "name": parent["name"]})
        folder: dict[str, Any] = {
            "id": folder_id,
            "type": "folder",
            "name": name,
            "item_status": item_status,
            "parent": {"type": "folder", "id": parent_id, "name": parent["name"]}
            if parent
            else None,
            "path_collection": {"total_count": len(ancestors), "entries": ancestors},
            "owned_by": {"type": "user", "id": "u-alice", "login": "alice@acme.test"},
            "shared_link": None,
        }
        self.folders[folder_id] = folder
        self.folder_children.setdefault(folder_id, [])
        if parent_id in self.folder_children:
            self.folder_children[parent_id].append(folder)
        if collaborations is not None:
            self.folder_collaborations[folder_id] = list(collaborations)
        return folder

    def add_file(
        self,
        file_id: str,
        *,
        name: str,
        parent_id: str = "0",
        content: bytes = b"hello box",
        owner_email: str | None = "alice@acme.test",
        collaborations: list[dict[str, Any]] | None = None,
        comments: list[dict[str, Any]] | None = None,
        metadata: list[dict[str, Any]] | None = None,
        description: str = "",
        shared_link: dict[str, Any] | None = None,
        item_status: str = "active",
        declared_size: int | None = None,
        redirect_to: str | None = None,
        modified_at: str = "2026-07-20T11:00:00Z",
    ) -> dict[str, Any]:
        parent = self.folders.get(parent_id)
        ancestors: list[dict[str, Any]] = []
        if parent is not None:
            ancestors.extend(parent.get("path_collection", {}).get("entries", []))
            ancestors.append({"type": "folder", "id": parent["id"], "name": parent["name"]})
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        file_obj: dict[str, Any] = {
            "id": file_id,
            "type": "file",
            "name": name,
            "extension": ext,
            "description": description,
            "size": declared_size if declared_size is not None else len(content),
            "modified_at": modified_at,
            "content_modified_at": modified_at,
            "item_status": item_status,
            "parent": {"type": "folder", "id": parent_id, "name": parent["name"]}
            if parent
            else None,
            "path_collection": {"total_count": len(ancestors), "entries": ancestors},
            "owned_by": (
                {"type": "user", "id": "u-owner", "login": owner_email}
                if owner_email is not None
                else None
            ),
            "shared_link": shared_link,
        }
        self.files[file_id] = file_obj
        self.file_contents[file_id] = content
        if redirect_to is not None:
            self.file_redirects[file_id] = redirect_to
        if collaborations is not None:
            self.file_collaborations[file_id] = list(collaborations)
        if comments is not None:
            self.file_comments[file_id] = list(comments)
        if metadata is not None:
            self.file_metadata[file_id] = list(metadata)
        if parent_id in self.folder_children:
            self.folder_children[parent_id] = [
                c
                for c in self.folder_children[parent_id]
                if not (c.get("type") == "file" and c.get("id") == file_id)
            ]
            self.folder_children[parent_id].append(file_obj)
        return file_obj

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(f"{request.method} {request.url}")
        if self.fail_all:
            return httpx.Response(500, json={"type": "error", "message": "box unavailable"})

        host = (request.url.host or "").casefold()
        path = request.url.path
        params = request.url.params

        if path in self.rate_limit_once:
            self.rate_limit_once.discard(path)
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"message": "slow down"})

        # Direct download host (dl.boxcloud.com)
        if host == "dl.boxcloud.com":
            file_id = path.strip("/").split("/")[-1]
            data = self.file_contents.get(file_id)
            if data is None:
                return httpx.Response(404)
            return httpx.Response(
                200,
                content=data,
                headers={"Content-Length": str(len(data))},
            )

        if path == "/2.0/users/me":
            return self._json({"type": "user", "id": "u-admin", "login": self.me_email})

        if path == "/2.0/events":
            pos = params.get("stream_position", "")
            if pos == "now":
                return self._json(
                    {
                        "chunk_size": 0,
                        "next_stream_position": self.now_stream_position,
                        "entries": [],
                    }
                )
            if pos in self.expired_positions:
                return httpx.Response(410, json={"message": "stream_position expired"})
            if pos in self.fault_positions:
                return httpx.Response(500, json={"message": "box events error"})
            page = self.events_pages.get(
                pos,
                {"chunk_size": 0, "next_stream_position": pos, "entries": []},
            )
            return self._json(page)

        if path.startswith("/2.0/folders/"):
            rest = path[len("/2.0/folders/") :]
            parts = rest.split("/")
            folder_id = parts[0]
            if len(parts) == 1:
                folder = self.folders.get(folder_id)
                if folder is None:
                    return httpx.Response(404, json={"message": "folder not found"})
                return self._json(folder)
            if parts[1] == "items":
                if folder_id in self.fail_folder_items:
                    return httpx.Response(500, json={"message": "folder items failed"})
                all_items = self.folder_children.get(folder_id, [])
                if self.page_size_override is not None:
                    start = int(params.get("marker", "0"))
                    end = start + self.page_size_override
                    chunk = all_items[start:end]
                    payload: dict[str, Any] = {"entries": chunk, "limit": self.page_size_override}
                    if end < len(all_items):
                        payload["next_marker"] = str(end)
                    return self._json(payload)
                return self._json({"entries": all_items, "total_count": len(all_items)})
            if parts[1] == "collaborations":
                if folder_id in self.fail_folder_collabs:
                    return httpx.Response(500, json={"message": "folder collaborations failed"})
                return self._json({"entries": self.folder_collaborations.get(folder_id, [])})

        if path.startswith("/2.0/files/"):
            rest = path[len("/2.0/files/") :]
            parts = rest.split("/")
            file_id = parts[0]
            if len(parts) == 1:
                file_obj = self.files.get(file_id)
                if file_obj is None:
                    return httpx.Response(404, json={"message": "file not found"})
                return self._json(file_obj)
            if parts[1] == "content":
                if file_id in self.file_redirects:
                    return httpx.Response(302, headers={"Location": self.file_redirects[file_id]})
                data = self.file_contents.get(file_id)
                if data is None:
                    return httpx.Response(404)
                return httpx.Response(200, content=data)
            if parts[1] == "collaborations":
                if file_id in self.fail_file_collabs:
                    return httpx.Response(500, json={"message": "file collaborations failed"})
                return self._json({"entries": self.file_collaborations.get(file_id, [])})
            if parts[1] == "comments":
                entries = self.file_comments.get(file_id, [])
                return self._json({"entries": entries, "total_count": len(entries)})
            if parts[1] == "metadata":
                return self._json({"entries": self.file_metadata.get(file_id, [])})

        return httpx.Response(404, json={"message": f"unrouted {path}"})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )


# =============================================================================
# Config validation & OAuth spec
# =============================================================================


class TestBoxConfigAndOAuth:
    def test_valid_config_normalizes_and_deduplicates(self) -> None:
        out = BoxConnector.validate_config(
            {
                "folder_ids": ["100", " 200 ", "100"],
                "site_url": "https://acme.app.box.com/",
                "include_comments": False,
                "include_metadata": True,
            }
        )
        assert out == {
            "folder_ids": ["100", "200"],
            "site_url": "https://acme.app.box.com",
            "include_comments": False,
            "include_metadata": True,
        }

    @pytest.mark.parametrize(
        "bad_config",
        [
            {},
            {"folder_ids": []},
            {"folder_ids": ["abc"]},
            {"folder_ids": ["../0"]},
            {"folder_ids": [123]},
            {"folder_ids": ["0"], "include_comments": "true"},
            {"folder_ids": ["0"], "include_metadata": 1},
            {"folder_ids": ["0"], "site_url": "http://app.box.com"},
            {"folder_ids": ["0"], "site_url": "https://user:pass@app.box.com"},
            {"folder_ids": ["0"], "extra_field": "nope"},
        ],
    )
    def test_invalid_config_raises_typed_error(self, bad_config: dict[str, object]) -> None:
        with pytest.raises(ConnectorConfigError) as exc_info:
            BoxConnector.validate_config(bad_config)
        assert exc_info.value.code == "invalid_config"

    def test_oauth_spec_pins_box_hosts(self) -> None:
        spec = BoxConnector.oauth_spec()
        assert spec.authorize_url == "https://account.box.com/api/oauth2/authorize"
        assert spec.token_url == "https://api.box.com/oauth2/token"
        assert spec.allowed_hosts == ("account.box.com", "api.box.com", "dl.boxcloud.com")
        assert spec.scopes == ("root_readonly",)

    async def test_health_and_fetch_account_email(self) -> None:
        fake = FakeBox()
        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                assert await BoxConnector.fetch_account_email(http) == "admin@acme.test"
                ok = await BoxConnector.health(_source(), ConnectorRun(http=http))
                assert ok.healthy is True
                assert ok.detail == "admin@acme.test"

                fake.fail_all = True
                bad = await BoxConnector.health(_source(), ConnectorRun(http=http))
                assert bad.healthy is False
                assert bad.detail == "ConnectorError"


# =============================================================================
# Full sync
# =============================================================================


class TestBoxFullSync:
    async def test_full_sync_folders_files_metadata_comments_and_deep_links(self) -> None:
        fake = FakeBox()
        fake.now_stream_position = "55501"
        fake.add_folder(
            "100",
            name="Engineering",
            parent_id="0",
            collaborations=[
                {
                    "role": "viewer",
                    "status": "accepted",
                    "expires_at": None,
                    "accessible_by": {"type": "user", "login": "bob@acme.test"},
                }
            ],
        )
        fake.add_folder("200", name="Specs", parent_id="100")

        # Text file with metadata and comments
        fake.add_file(
            "1001",
            name="architecture.md",
            parent_id="200",
            content=b"Lumen Box Architecture Overview.",
            description="Core design doc",
            owner_email="alice@acme.test",
            metadata=[
                {
                    "$template": "engineeringDoc",
                    "$scope": "enterprise_1",
                    "$id": "internal-ignored",
                    "owner_team": "Platform",
                    "classification": "Internal",
                }
            ],
            comments=[
                {
                    "id": "c-1",
                    "message": "Approved for Q3 rollout.",
                    "created_at": "2026-07-20T10:30:00Z",
                    "created_by": {"name": "Bob Builder", "login": "bob@acme.test"},
                }
            ],
        )
        # Binary PDF via 302 redirect to dl.boxcloud.com + metadata → emits binary + context doc
        fake.add_file(
            "1002",
            name="q3-plan.pdf",
            parent_id="100",
            content=b"%PDF-1.4 binary-pdf-payload",
            owner_email="alice@acme.test",
            redirect_to="https://dl.boxcloud.com/d/1002",
            metadata=[{"$template": "finance", "quarter": "Q3"}],
        )
        # Box Note JSON extraction
        fake.add_file(
            "1003",
            name="standup.boxnote",
            parent_id="100",
            content=json.dumps({"atext": {"text": "Daily standup notes from Box Note."}}).encode(),
            owner_email="alice@acme.test",
        )
        # Unsupported binary format (.zip) → skipped
        fake.add_file(
            "1004",
            name="archive.zip",
            parent_id="100",
            content=b"PK\x03\x04...",
            owner_email="alice@acme.test",
        )

        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                result = await BoxConnector.sync(
                    _source(folder_ids=["100"], site_url="https://acme.app.box.com"),
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )

        assert isinstance(result, FullSyncResult)
        assert result.baseline_cursor == _encode_cursor("55501", ("100",))
        assert result.skipped_count == 1

        by_id = {d.external_id: d for d in result.docs}
        assert set(by_id) == {"file:1001", "file:1002", "file:1002:context", "file:1003"}

        md_doc = by_id["file:1001"]
        assert md_doc.url == "https://acme.app.box.com/file/1001"
        assert "All Files > Engineering > Specs" in md_doc.text
        assert "Core design doc" in md_doc.text
        assert "Lumen Box Architecture Overview." in md_doc.text
        assert "### engineeringDoc" in md_doc.text
        assert "- owner_team: Platform" in md_doc.text
        assert "$id" not in md_doc.text
        assert "Bob Builder (2026-07-20T10:30:00Z): Approved for Q3 rollout." in md_doc.text
        assert md_doc.acl is not None
        assert md_doc.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
        assert md_doc.acl.scope_ids == frozenset({"folder:0", "folder:100", "folder:200"})

        pdf_doc = by_id["file:1002"]
        assert pdf_doc.data == b"%PDF-1.4 binary-pdf-payload"
        assert pdf_doc.mime_type == "application/pdf"
        assert pdf_doc.url == "https://acme.app.box.com/file/1002"
        assert pdf_doc.acl is not None
        assert pdf_doc.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

        pdf_ctx_doc = by_id["file:1002:context"]
        assert "quarter: Q3" in pdf_ctx_doc.text
        assert pdf_ctx_doc.acl == pdf_doc.acl

        note_doc = by_id["file:1003"]
        assert "Daily standup notes from Box Note." in note_doc.text

    async def test_full_sync_skips_oversize_declared_and_streamed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core import config

        fake = FakeBox()
        fake.add_folder("100", name="Docs", parent_id="0")
        # Declared size exceeds cap (16 bytes)
        fake.add_file("2001", name="big-declared.txt", parent_id="100", content=b"x" * 20)
        # Lying size=4 but actual streamed body is 25 bytes > cap
        fake.add_file(
            "2002",
            name="big-streamed.txt",
            parent_id="100",
            content=b"y" * 25,
            declared_size=4,
        )
        # Under cap
        fake.add_file("2003", name="small.txt", parent_id="100", content=b"fits")

        real_settings = config.get_settings()
        monkeypatch.setattr(real_settings, "box_fetch_max_bytes", 16)

        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                result = await BoxConnector.sync(
                    _source(folder_ids=["100"]),
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )

        assert [d.external_id for d in result.docs] == ["file:2003"]
        assert result.skipped_count == 2

    async def test_download_redirect_to_unpinned_host_is_refused(self) -> None:
        fake = FakeBox()
        fake.add_folder("100", name="Docs", parent_id="0")
        fake.add_file(
            "3001",
            name="evil.pdf",
            parent_id="100",
            content=b"%PDF",
            redirect_to="https://evil.example.test/steal-token",
        )
        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                with pytest.raises(ConnectorError) as exc_info:
                    await BoxConnector.sync(
                        _source(folder_ids=["100"]),
                        ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                    )
        assert exc_info.value.code == "box_api_error"
        assert not any("evil.example.test" in req for req in fake.requests)

    async def test_failed_acl_fetch_skips_file_fail_closed(self) -> None:
        fake = FakeBox()
        fake.add_folder("100", name="Docs", parent_id="0")
        fake.add_file("4001", name="unreadable-acl.txt", parent_id="100", content=b"secret")
        fake.add_file("4002", name="readable-acl.txt", parent_id="100", content=b"ok")
        fake.fail_file_collabs.add("4001")

        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                result = await BoxConnector.sync(
                    _source(folder_ids=["100"]),
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )

        assert [d.external_id for d in result.docs] == ["file:4002"]
        assert result.skipped_count == 1

    async def test_marker_pagination_and_429_backoff(self) -> None:
        fake = FakeBox()
        fake.page_size_override = 1
        fake.add_folder("100", name="Paginated", parent_id="0")
        fake.add_file("5001", name="a.txt", parent_id="100", content=b"alpha")
        fake.add_file("5002", name="b.txt", parent_id="100", content=b"beta")
        fake.rate_limit_once.add("/2.0/folders/100/items")

        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                result = await BoxConnector.sync(
                    _source(folder_ids=["100"]),
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )

        assert {d.external_id for d in result.docs} == {"file:5001", "file:5002"}


# =============================================================================
# Incremental sync (/2.0/events stream_position)
# =============================================================================


class TestBoxIncrementalSync:
    async def test_multi_page_events_upserts_deletions_dedup_and_cursor_advance(self) -> None:
        fake = FakeBox()
        fake.add_folder("100", name="Engineering", parent_id="0")
        fake.add_folder("999", name="Outside", parent_id="0")
        fake.add_file("6001", name="updated.txt", parent_id="100", content=b"v2 content")
        fake.add_file("6003", name="moved-out.txt", parent_id="999", content=b"outside")

        fake.events_pages["pos-1"] = {
            "chunk_size": 3,
            "next_stream_position": "pos-2",
            "entries": [
                {
                    "event_id": "evt-1",
                    "event_type": "ITEM_UPLOAD",
                    "source": {"type": "file", "id": "6001", "item_status": "active"},
                },
                # Duplicate event_id should be ignored
                {
                    "event_id": "evt-1",
                    "event_type": "ITEM_UPLOAD",
                    "source": {"type": "file", "id": "6001", "item_status": "active"},
                },
                # Read-only preview event should be ignored
                {
                    "event_id": "evt-preview",
                    "event_type": "ITEM_PREVIEW",
                    "source": {"type": "file", "id": "6001"},
                },
            ],
        }
        fake.events_pages["pos-2"] = {
            "chunk_size": 2,
            "next_stream_position": "pos-3",
            "entries": [
                {
                    "event_id": "evt-trash",
                    "event_type": "ITEM_TRASH",
                    "source": {"type": "file", "id": "6002", "item_status": "trashed"},
                },
                {
                    "event_id": "evt-move-out",
                    "event_type": "ITEM_MOVE",
                    "source": {"type": "file", "id": "6003", "item_status": "active"},
                },
            ],
        }
        fake.events_pages["pos-3"] = {
            "chunk_size": 0,
            "next_stream_position": "pos-3",
            "entries": [],
        }

        cursor = _encode_cursor("pos-1", ("100",))
        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                pages = await _drain(
                    BoxConnector.fetch_changes(
                        _source(folder_ids=["100"]),
                        cursor,
                        ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                    )
                )

        assert len(pages) == 3
        assert [d.external_id for d in pages[0].upserts] == ["file:6001"]
        assert pages[0].next_cursor == _encode_cursor("pos-2", ("100",))
        assert pages[0].integrity is PageIntegrity.COMPLETE

        assert pages[1].deleted_external_ids == frozenset(
            {"file:6002", "file:6002:context", "file:6003", "file:6003:context"}
        )
        assert pages[1].next_cursor == _encode_cursor("pos-3", ("100",))
        assert pages[1].integrity is PageIntegrity.COMPLETE

        assert pages[2].upserts == ()
        assert pages[2].next_cursor == _encode_cursor("pos-3", ("100",))

    async def test_folder_collaboration_cascade_emits_stale_scope_and_refreshes_acl(self) -> None:
        fake = FakeBox()
        # Bob's folder collaboration was just revoked; only Alice owns the file now.
        fake.add_folder("100", name="Finance", parent_id="0", collaborations=[])
        fake.add_file("7001", name="budget.txt", parent_id="100", content=b"Q4 budget")

        fake.events_pages["pos-10"] = {
            "chunk_size": 1,
            "next_stream_position": "pos-11",
            "entries": [
                {
                    "event_id": "evt-collab-rm",
                    "event_type": "COLLAB_REMOVE",
                    "source": {
                        "type": "collaboration",
                        "id": "collab-1",
                        "item": {"type": "folder", "id": "100"},
                    },
                }
            ],
        }
        fake.events_pages["pos-11"] = {
            "chunk_size": 0,
            "next_stream_position": "pos-11",
            "entries": [],
        }

        cursor = _encode_cursor("pos-10", ("100",))
        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                pages = await _drain(
                    BoxConnector.fetch_changes(
                        _source(folder_ids=["100"]),
                        cursor,
                        ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                    )
                )

        assert "folder:100" in pages[0].stale_scope_ids
        assert pages[0].integrity is PageIntegrity.COMPLETE
        assert len(pages[0].upserts) == 1
        doc = pages[0].upserts[0]
        assert doc.external_id == "file:7001"
        assert doc.acl is not None
        assert doc.acl.principals == frozenset({f"user:{ALICE_ID}"})

    async def test_cascade_enumeration_failure_marks_incomplete(self) -> None:
        fake = FakeBox()
        fake.add_folder("100", name="Secret", parent_id="0")
        fake.fail_folder_items.add("100")
        fake.events_pages["pos-20"] = {
            "chunk_size": 1,
            "next_stream_position": "pos-21",
            "entries": [
                {
                    "event_id": "evt-c-fail",
                    "event_type": "COLLAB_REMOVE",
                    "source": {"type": "folder", "id": "100"},
                }
            ],
        }
        fake.events_pages["pos-21"] = {
            "chunk_size": 0,
            "next_stream_position": "pos-21",
            "entries": [],
        }

        cursor = _encode_cursor("pos-20", ("100",))
        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                pages = await _drain(
                    BoxConnector.fetch_changes(
                        _source(folder_ids=["100"]),
                        cursor,
                        ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                    )
                )

        assert "folder:100" in pages[0].stale_scope_ids
        assert pages[0].integrity is PageIntegrity.INCOMPLETE

    async def test_cascade_budget_exhaustion_marks_incomplete(self) -> None:
        fake = FakeBox()
        fake.add_folder("100", name="Huge", parent_id="0")
        for idx in range(_CASCADE_REFETCH_BUDGET + 1):
            fake.add_file(f"8{idx:04d}", name=f"doc-{idx}.txt", parent_id="100", content=b"hi")
        fake.events_pages["pos-30"] = {
            "chunk_size": 1,
            "next_stream_position": "pos-31",
            "entries": [
                {
                    "event_id": "evt-budget",
                    "event_type": "COLLAB_ROLE_CHANGE",
                    "source": {"type": "folder", "id": "100"},
                }
            ],
        }
        fake.events_pages["pos-31"] = {
            "chunk_size": 0,
            "next_stream_position": "pos-31",
            "entries": [],
        }

        cursor = _encode_cursor("pos-30", ("100",))
        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                pages = await _drain(
                    BoxConnector.fetch_changes(
                        _source(folder_ids=["100"]),
                        cursor,
                        ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                    )
                )

        assert "folder:100" in pages[0].stale_scope_ids
        assert pages[0].integrity is PageIntegrity.INCOMPLETE
        assert len(pages[0].upserts) == _CASCADE_REFETCH_BUDGET

    async def test_expired_and_mismatched_cursors_raise_cursor_expired(self) -> None:
        fake = FakeBox()
        fake.expired_positions.add("pos-gone")

        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                run = ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                # Malformed JSON cursor
                with pytest.raises(CursorExpiredError):
                    await _drain(BoxConnector.fetch_changes(_source(), "not-json", run))
                # Folder scope changed
                with pytest.raises(CursorExpiredError):
                    await _drain(
                        BoxConnector.fetch_changes(
                            _source(folder_ids=["200"]),
                            _encode_cursor("pos-1", ("100",)),
                            run,
                        )
                    )
                # Provider HTTP 410
                with pytest.raises(CursorExpiredError):
                    await _drain(
                        BoxConnector.fetch_changes(
                            _source(folder_ids=["0"]),
                            _encode_cursor("pos-gone", ("0",)),
                            run,
                        )
                    )

    async def test_events_provider_500_is_connector_error_not_cursor_expired(self) -> None:
        fake = FakeBox()
        fake.fault_positions.add("pos-500")
        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                with pytest.raises(ConnectorError) as exc_info:
                    await _drain(
                        BoxConnector.fetch_changes(
                            _source(folder_ids=["0"]),
                            _encode_cursor("pos-500", ("0",)),
                            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                        )
                    )
        assert not isinstance(exc_info.value, CursorExpiredError)
        assert exc_info.value.code == "box_api_error"


# =============================================================================
# ACL negative tests (INV-1 & INV-2)
# =============================================================================


class TestBoxAclNegativeSecurity:
    def test_open_and_company_shared_links_always_fail_closed(self) -> None:
        """INV-2: open, company, and passworded Box shared_links never widen to tenant."""
        for shared_link in (
            {
                "url": "https://app.box.com/s/openlink",
                "access": "open",
                "effective_access": "open",
                "is_password_enabled": False,
                "unshared_at": None,
            },
            {
                "url": "https://app.box.com/s/companylink",
                "access": "company",
                "effective_access": "company",
                "is_password_enabled": False,
            },
            {
                "url": "https://app.box.com/s/pwlink",
                "access": "open",
                "is_password_enabled": True,
            },
        ):
            principals = map_acl(
                {"collaborations": [], "shared_link": shared_link},
                DEFAULT_CTX,
            )
            assert principals == frozenset(), f"shared_link must fail closed: {shared_link}"

    def test_unexpanded_enterprise_group_fails_closed(self) -> None:
        """INV-2: Box enterprise groups are unexpanded in v1 and grant nobody."""
        principals = map_acl(
            {
                "collaborations": [
                    {
                        "role": "viewer",
                        "status": "accepted",
                        "accessible_by": {
                            "type": "group",
                            "id": "grp-eng",
                            "name": "Engineering",
                        },
                    }
                ]
            },
            DEFAULT_CTX,
        )
        assert principals == frozenset()

    def test_uploader_pending_rejected_expiring_and_inactive_entries_denied(self) -> None:
        raw = {
            "collaborations": [
                {
                    "role": "uploader",
                    "status": "accepted",
                    "accessible_by": {"type": "user", "login": "alice@acme.test"},
                },
                {
                    "role": "viewer",
                    "status": "pending",
                    "accessible_by": {"type": "user", "login": "alice@acme.test"},
                },
                {
                    "role": "viewer",
                    "status": "rejected",
                    "accessible_by": {"type": "user", "login": "alice@acme.test"},
                },
                {
                    "role": "viewer",
                    "status": "accepted",
                    "expires_at": "2099-01-01T00:00:00Z",
                    "accessible_by": {"type": "user", "login": "alice@acme.test"},
                },
                {
                    "role": "viewer",
                    "status": "accepted",
                    "accessible_by": {
                        "type": "user",
                        "login": "alice@acme.test",
                        "status": "inactive",
                    },
                },
            ]
        }
        assert map_acl(raw, DEFAULT_CTX) == frozenset()

    def test_all_content_read_roles_admitted_and_allow_list_intersects(self) -> None:
        for role in CONTENT_READ_ROLES:
            got = map_acl(
                {
                    "collaborations": [
                        {
                            "role": role,
                            "status": "accepted",
                            "accessible_by": {"type": "user", "login": "alice@acme.test"},
                        }
                    ]
                },
                DEFAULT_CTX,
            )
            assert got == frozenset({f"user:{ALICE_ID}"})

        # Owner + collaborator intersected with explicit allow_list narrows to Alice only.
        narrowed = map_acl(
            {
                "owner": {"type": "user", "login": "alice@acme.test"},
                "collaborations": [
                    {
                        "role": "editor",
                        "status": "accepted",
                        "accessible_by": {"type": "user", "login": "bob@acme.test"},
                    }
                ],
                "allow_list": [{"type": "user", "login": "alice@acme.test"}],
            },
            DEFAULT_CTX,
        )
        assert narrowed == frozenset({f"user:{ALICE_ID}"})

    def test_cross_tenant_isolation_inv1(self) -> None:
        """INV-1: a Box item shared with tenant A users grants nobody in tenant B."""
        tenant_b_ctx = AclMappingContext(
            email_to_user_id={"carol@other-tenant.test": TENANT_B_USER_ID},
            evaluated_at=DEFAULT_CTX.evaluated_at,
        )
        raw = {
            "owner": {"type": "user", "login": "alice@acme.test"},
            "collaborations": [
                {
                    "role": "editor",
                    "status": "accepted",
                    "accessible_by": {"type": "user", "login": "bob@acme.test"},
                }
            ],
            "shared_link": {"access": "open", "effective_access": "open"},
        }
        assert map_acl(raw, DEFAULT_CTX) == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
        assert map_acl(raw, tenant_b_ctx) == frozenset()

    async def test_egress_guard_blocks_off_allowlist_host(self) -> None:
        fake = FakeBox()
        with _guard_stubbed():
            async with _guarded_client(fake) as http:
                with pytest.raises(EgressNotAllowedError):
                    await http.get("https://evil.example.test/exfil")

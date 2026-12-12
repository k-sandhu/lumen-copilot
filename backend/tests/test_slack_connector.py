"""Offline tests for the Slack connector (#1125, ADR-0019).

Covers:
* config validation (``all_channels``, ``selected_channels``, invalid inputs);
* ``oauth_spec()`` endpoints, scopes, pinned hosts, deployment config reads;
* ``fetch_account_email()`` + ``health()`` (healthy & fault-reporting);
* full ``sync()`` over public & private channels, thread grouping with Slack
  deep links, user display names & mention resolution, supported file
  attachments (including oversize / unsupported / off-host skips);
* incremental ``fetch_changes()``: new messages, thread reply updates under
  stable ``external_id``, ``message_deleted`` & ``tombstone`` deletions,
  archived/inaccessible channels, channel membership ACL cascades, budget
  exhaustion & enumeration failure emitting ``PageIntegrity.INCOMPLETE``,
  invalid cursor raising ``CursorExpiredError`` before any page, transient 500
  raising ``ConnectorError`` (not ``CursorExpiredError``), and 429 backoff;
* private channel ACL isolation negative tests (INV-1 / INV-2), unattested
  emails, deactivated users, and Sources API admin-gate / OpenAPI validation.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.db.session as db_session
import app.net.egress as net_egress
from app.api.deps import get_object_store_dep
from app.auth import Principal, mint_access_token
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
from app.connectors.oauth import build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.connectors.slack import CONNECTOR
from app.connectors.slack.acl import map_acl
from app.connectors.slack.connector import _CASCADE_REFETCH_BUDGET, _acl_hash, _decode_cursor
from app.core.config import get_settings
from app.db.repositories import SourceRepository, TenantRepository, UserRepository
from app.domain.entities import Role, Source, SourceStatus
from app.main import create_app
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip — register ORM tables on Base.metadata

_SPEC_PATH = Path(__file__).resolve().parents[2] / "contracts" / "openapi.yaml"

ALICE_ID = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
BOB_ID = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
CAROL_ID = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")

_NOW = datetime(2026, 12, 12, 18, 0, tzinfo=UTC)


def _ctx(emails: dict[str, uuid.UUID] | None = None) -> AclMappingContext:
    mapping = (
        {"alice@acme.test": ALICE_ID, "bob@acme.test": BOB_ID} if emails is None else dict(emails)
    )
    return AclMappingContext(email_to_user_id=mapping, evaluated_at=_NOW)


def _slack_source(config: dict[str, object] | None = None) -> Source:
    cfg = config if config is not None else {"mode": "all_channels", "include_private": True}
    normalized = CONNECTOR.validate_config(dict(cfg))
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=ALICE_ID,
        type="slack",
        config=normalized,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


class FakeSlack:
    """In-memory Slack Web API + files.slack.com double (plain JSON/bytes)."""

    def __init__(self) -> None:
        self.team_id = "T01ACME"
        self.team_name = "Acme Workspace"
        self.workspace_url = "https://acme.slack.com/"
        self.auth_user_id = "U01ALICE"
        self.users: dict[str, dict[str, Any]] = {}
        self.channels: dict[str, dict[str, Any]] = {}
        self.members: dict[str, list[str]] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.replies: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.files: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.fail_all = False
        self.fail_members_of: set[str] = set()
        self.fail_history_of: set[str] = set()
        self.inaccessible_channels: set[str] = set()
        self.fault_oldest_tokens: set[str] = set()
        self.truncated_oldest_tokens: set[str] = set()
        self.rate_limit_once: set[str] = set()
        self.requests: list[tuple[str, str]] = []

    def add_user(
        self,
        user_id: str,
        *,
        display_name: str,
        email: str | None = None,
        deleted: bool = False,
        is_bot: bool = False,
    ) -> None:
        profile: dict[str, Any] = {"display_name": display_name, "real_name": display_name}
        if email is not None:
            profile["email"] = email
        self.users[user_id] = {
            "id": user_id,
            "name": display_name.lower().replace(" ", "."),
            "real_name": display_name,
            "deleted": deleted,
            "is_bot": is_bot,
            "profile": profile,
        }

    def add_channel(
        self,
        channel_id: str,
        *,
        name: str,
        is_private: bool = False,
        is_archived: bool = False,
        is_ext_shared: bool = False,
        members: list[str] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": channel_id,
            "name": name,
            "is_channel": not is_private,
            "is_group": is_private,
            "is_private": is_private,
            "is_archived": is_archived,
            "is_ext_shared": is_ext_shared,
            "is_im": False,
            "is_mpim": False,
        }
        self.channels[channel_id] = entry
        self.members[channel_id] = list(members or [])
        self.history.setdefault(channel_id, [])
        return entry

    def add_message(
        self,
        channel_id: str,
        *,
        ts: str,
        user: str,
        text: str,
        replies: list[dict[str, Any]] | None = None,
        files: list[dict[str, Any]] | None = None,
        subtype: str | None = None,
        deleted_ts: str | None = None,
    ) -> dict[str, Any]:
        msg: dict[str, Any] = {"ts": ts, "user": user, "text": text}
        if subtype is not None:
            msg["subtype"] = subtype
        if deleted_ts is not None:
            msg["deleted_ts"] = deleted_ts
        if files is not None:
            msg["files"] = files
        if replies:
            msg["thread_ts"] = ts
            msg["reply_count"] = len(replies)
            self.replies[(channel_id, ts)] = [dict(msg), *replies]
        self.history.setdefault(channel_id, []).append(msg)
        return msg

    def add_file(
        self,
        path: str,
        content: bytes,
        *,
        headers: dict[str, str] | None = None,
    ) -> str:
        url = f"https://files.slack.com/{path.lstrip('/')}"
        self.files[url] = (content, dict(headers or {}))
        return url

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").casefold()
        path = request.url.path
        self.requests.append((host, path))
        if self.fail_all:
            return httpx.Response(500, json={"ok": False, "error": "internal_error"})

        if host == "files.slack.com":
            url = str(request.url)
            stored = self.files.get(url)
            if stored is None:
                return httpx.Response(404)
            body, headers = stored
            return httpx.Response(200, content=body, headers=headers)

        method = path.rsplit("/", 1)[-1]
        if method in self.rate_limit_once:
            self.rate_limit_once.remove(method)
            return httpx.Response(429, headers={"Retry-After": "0"})

        params = request.url.params
        if method == "auth.test":
            return self._json(
                {
                    "ok": True,
                    "url": self.workspace_url,
                    "team": self.team_name,
                    "team_id": self.team_id,
                    "user_id": self.auth_user_id,
                }
            )
        if method == "users.info":
            uid = params.get("user", "")
            user = self.users.get(uid)
            if user is None:
                return self._json({"ok": False, "error": "user_not_found"})
            return self._json({"ok": True, "user": user})
        if method == "conversations.list":
            types = set(params.get("types", "public_channel").split(","))
            exclude_archived = params.get("exclude_archived") == "true"
            out: list[dict[str, Any]] = []
            for ch in self.channels.values():
                if exclude_archived and ch.get("is_archived"):
                    continue
                if ch.get("is_private") and "private_channel" not in types:
                    continue
                if not ch.get("is_private") and "public_channel" not in types:
                    continue
                out.append(dict(ch))
            return self._json(
                {"ok": True, "channels": out, "response_metadata": {"next_cursor": ""}}
            )
        if method == "conversations.info":
            cid = params.get("channel", "")
            if cid in self.inaccessible_channels or cid not in self.channels:
                return self._json({"ok": False, "error": "channel_not_found"})
            return self._json({"ok": True, "channel": dict(self.channels[cid])})
        if method == "conversations.members":
            cid = params.get("channel", "")
            if cid in self.fail_members_of:
                return httpx.Response(500, json={"ok": False, "error": "internal_error"})
            return self._json(
                {
                    "ok": True,
                    "members": list(self.members.get(cid, [])),
                    "response_metadata": {"next_cursor": ""},
                }
            )
        if method == "conversations.history":
            cid = params.get("channel", "")
            oldest = params.get("oldest")
            if cid in self.fail_history_of:
                return httpx.Response(500, json={"ok": False, "error": "internal_error"})
            if oldest is not None and oldest in self.fault_oldest_tokens:
                return httpx.Response(500, json={"ok": False, "error": "transient_error"})
            if oldest is not None and oldest in self.truncated_oldest_tokens:
                return self._json({"ok": True, "messages": [], "has_more": True})
            msgs = list(self.history.get(cid, []))
            if oldest is not None:
                msgs = [m for m in msgs if float(m["ts"]) > float(oldest)]
            return self._json(
                {
                    "ok": True,
                    "messages": msgs,
                    "has_more": False,
                    "response_metadata": {"next_cursor": ""},
                }
            )
        if method == "conversations.replies":
            cid = params.get("channel", "")
            ts = params.get("ts", "")
            msgs = list(self.replies.get((cid, ts), []))
            return self._json(
                {
                    "ok": True,
                    "messages": msgs,
                    "has_more": False,
                    "response_metadata": {"next_cursor": ""},
                }
            )
        return httpx.Response(404, json={"ok": False, "error": "unknown_method"})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


@dataclass(frozen=True)
class _Run:
    http: httpx.AsyncClient
    acl_context: AclMappingContext | None = None


@asynccontextmanager
async def _client(
    fake: FakeSlack, monkeypatch: pytest.MonkeyPatch | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    """Build the REAL framework-authenticated guarded client around ``FakeSlack``."""
    spec = CONNECTOR.oauth_spec()
    if monkeypatch is not None:
        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "54.192.0.1")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
    client = build_authenticated_client(
        spec,
        access_token="xoxb-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


def _seed_standard_workspace() -> FakeSlack:
    fake = FakeSlack()
    fake.add_user("U01ALICE", display_name="Alice Chen", email="alice@acme.test")
    fake.add_user("U02BOB", display_name="Bob Rivera", email="bob@acme.test")
    fake.add_user("U03UNATTESTED", display_name="Unattested Eve", email="eve@acme.test")
    fake.add_user("U04DEACT", display_name="Former User", email="former@acme.test", deleted=True)
    fake.add_user("U05BOT", display_name="BuildBot", email="bot@acme.test", is_bot=True)

    fake.add_channel(
        "C01GENERAL",
        name="general",
        is_private=False,
        members=["U01ALICE", "U02BOB", "U05BOT"],
    )
    fake.add_channel(
        "G02SECRET",
        name="exec-private",
        is_private=True,
        members=["U01ALICE", "U03UNATTESTED", "U04DEACT"],
    )

    txt_url = fake.add_file("files-pri/T01/notes.txt", b"Quarterly roadmap summary.")
    pdf_url = fake.add_file("files-pri/T01/board.pdf", b"%PDF-1.4\nboard-deck")
    big_url = fake.add_file(
        "files-pri/T01/huge.pdf",
        b"X" * 1024,
        headers={"Content-Length": str(30 * 1024 * 1024)},
    )

    fake.add_message(
        "C01GENERAL",
        ts="1700000100.000100",
        user="U01ALICE",
        text="Welcome <@U02BOB> to the Q4 launch!",
        replies=[
            {
                "ts": "1700000105.000200",
                "thread_ts": "1700000100.000100",
                "user": "U02BOB",
                "text": "Thanks <@U01ALICE>, attaching notes.",
                "files": [
                    {
                        "id": "F01TXT",
                        "name": "notes.txt",
                        "title": "Launch Notes",
                        "mimetype": "text/plain",
                        "size": 26,
                        "url_private_download": txt_url,
                        "permalink": "https://acme.slack.com/files/U02BOB/F01TXT/notes.txt",
                        "timestamp": 1700000105,
                    },
                    {
                        "id": "F02IMG",
                        "name": "banner.png",
                        "mimetype": "image/png",
                        "size": 1200,
                        "url_private_download": "https://files.slack.com/files-pri/T01/banner.png",
                    },
                    {
                        "id": "F03EVIL",
                        "name": "evil.txt",
                        "mimetype": "text/plain",
                        "size": 10,
                        "url_private_download": "https://evil.example.test/steal.txt",
                    },
                ],
            }
        ],
    )
    fake.add_message(
        "C01GENERAL",
        ts="1700000110.000100",
        user="U02BOB",
        text="joined the channel",
        subtype="channel_join",
    )
    fake.add_message(
        "G02SECRET",
        ts="1700000200.000100",
        user="U01ALICE",
        text="Confidential board plan for Q4.",
        files=[
            {
                "id": "F04PDF",
                "name": "board.pdf",
                "title": "Board Deck",
                "mimetype": "application/pdf",
                "size": 19,
                "url_private_download": pdf_url,
                "timestamp": 1700000200,
            },
            {
                "id": "F05BIG",
                "name": "huge.pdf",
                "mimetype": "application/pdf",
                "size": 30 * 1024 * 1024,
                "url_private_download": big_url,
            },
        ],
    )
    return fake


# --- registration & capabilities ---------------------------------------------


def test_slack_connector_is_auto_discovered_with_all_capabilities() -> None:
    assert "slack" in registered_types()
    connector = get_connector("slack")
    assert connector is CONNECTOR
    spec = get_oauth_spec(connector)
    assert spec is not None
    assert spec.authorize_url == "https://slack.com/oauth/v2/authorize"
    assert spec.token_url == "https://slack.com/api/oauth.v2.access"
    assert spec.allowed_hosts == ("slack.com", "api.slack.com", "files.slack.com")
    assert spec.client_id == get_settings().slack_oauth_client_id
    assert spec.client_secret == get_settings().slack_oauth_client_secret
    assert get_fetch_changes(connector) is not None
    assert get_map_acl(connector) is not None


# --- config validation -------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            {"mode": "all_channels"},
            {"mode": "all_channels", "include_private": True, "include_attachments": True},
        ),
        (
            {"mode": "all_channels", "include_private": False, "include_attachments": False},
            {"mode": "all_channels", "include_private": False, "include_attachments": False},
        ),
        (
            {"mode": "selected_channels", "channel_ids": ["C01GENERAL", "G02SECRET", "C01GENERAL"]},
            {
                "mode": "selected_channels",
                "channel_ids": ["C01GENERAL", "G02SECRET"],
                "include_attachments": True,
            },
        ),
    ],
)
def test_validate_config_accepts_valid_shapes(
    raw: dict[str, object], expected: dict[str, object]
) -> None:
    assert CONNECTOR.validate_config(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"mode": "dm_all"},
        {"mode": "all_channels", "channel_ids": ["C01GENERAL"]},
        {"mode": "all_channels", "include_private": "yes"},
        {"mode": "selected_channels"},
        {"mode": "selected_channels", "channel_ids": []},
        {"mode": "selected_channels", "channel_ids": ["D01DIRECT"]},
        {"mode": "selected_channels", "channel_ids": ["not-a-channel"]},
        {"mode": "selected_channels", "channel_ids": ["C01GENERAL"], "include_private": False},
        {"mode": "all_channels", "include_attachments": "true"},
    ],
)
def test_validate_config_rejects_invalid_shapes(bad: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad)
    assert exc_info.value.code == "invalid_config"


# --- identity probe & health -------------------------------------------------


async def test_fetch_account_email_and_health(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _seed_standard_workspace()
    async with _client(fake, monkeypatch) as http:
        email = await CONNECTOR.fetch_account_email(http)
        assert email == "alice@acme.test"
        health = await CONNECTOR.health(
            _slack_source(), ConnectorRun(http=http, acl_context=_ctx())
        )
        assert health.healthy is True
        assert health.detail == "Acme Workspace"

    fake.fail_all = True
    async with _client(fake, monkeypatch) as http:
        unhealthy = await CONNECTOR.health(
            _slack_source(), ConnectorRun(http=http, acl_context=_ctx())
        )
        assert unhealthy.healthy is False
        assert unhealthy.detail


# --- full sync: threads, deep links, mentions, attachments, ACLs -------------


async def test_full_sync_groups_threads_resolves_mentions_downloads_attachments_and_mirrors_acls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _seed_standard_workspace()
    async with _client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(_slack_source(), ConnectorRun(http=http, acl_context=_ctx()))

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    cursor_channels = _decode_cursor(result.baseline_cursor)
    assert set(cursor_channels) == {"C01GENERAL", "G02SECRET"}
    assert cursor_channels["C01GENERAL"].oldest == "1700000110.000100"
    assert cursor_channels["G02SECRET"].oldest == "1700000200.000100"

    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {
        "slack:C01GENERAL:msg:1700000100.000100",
        "slack:C01GENERAL:file:F01TXT",
        "slack:G02SECRET:msg:1700000200.000100",
        "slack:G02SECRET:file:F04PDF",
    }
    # Skipped: banner.png (unsupported), evil.txt (off-host), huge.pdf (oversize)
    assert result.skipped_count == 3

    # Thread doc: grouped replies, display names, resolved mentions, deep link, public ACL
    thread_doc = by_id["slack:C01GENERAL:msg:1700000100.000100"]
    assert thread_doc.url == "https://acme.slack.com/archives/C01GENERAL/p1700000100000100"
    assert "Alice Chen: Welcome @Bob Rivera to the Q4 launch!" in thread_doc.text
    assert "Bob Rivera: Thanks @Alice Chen, attaching notes." in thread_doc.text
    assert thread_doc.acl is not None
    assert thread_doc.acl.scope_ids == frozenset({"C01GENERAL"})
    assert "tenant" in thread_doc.acl.principals
    assert f"user:{ALICE_ID}" in thread_doc.acl.principals
    assert f"user:{BOB_ID}" in thread_doc.acl.principals

    # Text attachment decoded cleanly
    txt_doc = by_id["slack:C01GENERAL:file:F01TXT"]
    assert txt_doc.text == "Quarterly roadmap summary."
    assert txt_doc.data is None
    assert txt_doc.url == "https://acme.slack.com/files/U02BOB/F01TXT/notes.txt"

    # Private channel doc & PDF attachment: strict private member ACL (ONLY Alice!)
    secret_doc = by_id["slack:G02SECRET:msg:1700000200.000100"]
    assert secret_doc.acl is not None
    assert secret_doc.acl.scope_ids == frozenset({"G02SECRET"})
    assert secret_doc.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert "tenant" not in secret_doc.acl.principals
    assert f"user:{BOB_ID}" not in secret_doc.acl.principals

    pdf_doc = by_id["slack:G02SECRET:file:F04PDF"]
    assert pdf_doc.data == b"%PDF-1.4\nboard-deck"
    assert pdf_doc.mime_type == "application/pdf"
    assert pdf_doc.acl == secret_doc.acl

    # Off-host file URL was NEVER dialled
    assert all(host != "evil.example.test" for host, _ in fake.requests)


async def test_sync_handles_429_rate_limit_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _seed_standard_workspace()
    fake.rate_limit_once.add("conversations.list")
    async with _client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(_slack_source(), ConnectorRun(http=http, acl_context=_ctx()))
    assert len(result.docs) == 4


# --- incremental sync, deletions, archival, ACL cascades ---------------------


async def test_incremental_sync_new_messages_deletions_and_archival(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _seed_standard_workspace()
    source = _slack_source()
    async with _client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_ctx())
        full = await CONNECTOR.sync(source, run)
        assert full.baseline_cursor is not None

        # 1. Add a new message and a message_deleted event in #general
        fake.add_message(
            "C01GENERAL",
            ts="1700000300.000100",
            user="U02BOB",
            text="Follow-up launch checklist.",
        )
        fake.add_message(
            "C01GENERAL",
            ts="1700000305.000100",
            user="U01ALICE",
            text="",
            subtype="message_deleted",
            deleted_ts="1700000100.000100",
        )
        # 2. Archive #exec-private
        fake.channels["G02SECRET"]["is_archived"] = True

        pages = await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert [d.external_id for d in page.upserts] == ["slack:C01GENERAL:msg:1700000300.000100"]
    assert "slack:C01GENERAL:msg:1700000100.000100" in page.deleted_external_ids
    assert "slack:G02SECRET:msg:1700000200.000100" in page.deleted_external_ids
    assert "slack:G02SECRET:file:F04PDF" in page.deleted_external_ids
    assert page.stale_scope_ids == frozenset({"G02SECRET"})


async def test_incremental_sync_membership_removal_triggers_acl_cascade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing a user from a private channel emits stale_scope_ids & re-emits narrowed ACL."""
    fake = _seed_standard_workspace()
    fake.members["G02SECRET"] = ["U01ALICE", "U02BOB"]
    source = _slack_source({"mode": "selected_channels", "channel_ids": ["G02SECRET"]})

    async with _client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_ctx())
        full = await CONNECTOR.sync(source, run)
        assert full.baseline_cursor is not None
        initial_doc = next(
            d for d in full.docs if d.external_id == "slack:G02SECRET:msg:1700000200.000100"
        )
        assert initial_doc.acl is not None
        assert initial_doc.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

        # Remove Bob from the private channel
        fake.members["G02SECRET"] = ["U01ALICE"]
        pages = await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert page.stale_scope_ids == frozenset({"G02SECRET"})
    refreshed = next(
        d for d in page.upserts if d.external_id == "slack:G02SECRET:msg:1700000200.000100"
    )
    assert refreshed.acl is not None
    assert refreshed.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert f"user:{BOB_ID}" not in refreshed.acl.principals


async def test_cascade_budget_exhaustion_and_enumeration_failure_emit_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSlack()
    fake.add_user("U01ALICE", display_name="Alice", email="alice@acme.test")
    fake.add_channel("G02SECRET", name="secret", is_private=True, members=["U01ALICE"])
    for idx in range(_CASCADE_REFETCH_BUDGET + 2):
        fake.add_message(
            "G02SECRET",
            ts=f"170000{idx:04d}.000100",
            user="U01ALICE",
            text=f"Secret note {idx}",
        )
    source = _slack_source({"mode": "selected_channels", "channel_ids": ["G02SECRET"]})
    stale_cursor = (
        'slack-v1:{"channels":{"G02SECRET":{"acl_hash":"stale-hash","oldest":"1700000000.000100"}}}'
    )

    async with _client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_ctx())
        budget_pages = await _drain(CONNECTOR.fetch_changes(source, stale_cursor, run))
        assert budget_pages[0].stale_scope_ids == frozenset({"G02SECRET"})
        assert budget_pages[0].integrity is PageIntegrity.INCOMPLETE

        fake.fail_history_of.add("G02SECRET")
        enum_pages = await _drain(CONNECTOR.fetch_changes(source, stale_cursor, run))
        assert enum_pages[0].stale_scope_ids == frozenset({"G02SECRET"})
        assert enum_pages[0].integrity is PageIntegrity.INCOMPLETE


async def test_invalid_cursor_raises_cursor_expired_before_yielding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _seed_standard_workspace()
    async with _client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_ctx())
        for bad_cursor in ("", "legacy-token", "slack-v1:not-json", 'slack-v1:{"channels":[]}'):
            with pytest.raises(CursorExpiredError):
                await _drain(CONNECTOR.fetch_changes(_slack_source(), bad_cursor, run))


async def test_transient_history_fault_raises_connector_error_not_cursor_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _seed_standard_workspace()
    fake.fault_oldest_tokens.add("1700000999.000500")
    source = _slack_source({"mode": "selected_channels", "channel_ids": ["C01GENERAL"]})

    # Compute matching ACL hash so fetch_changes hits conversations.history(oldest=...)
    raw_acl = {
        "channel_type": "public",
        "is_private": False,
        "grants": [
            {"type": "public", "role": "member"},
            {
                "type": "user",
                "role": "member",
                "email": "alice@acme.test",
                "deleted": False,
                "is_bot": False,
                "inherited": False,
            },
            {
                "type": "user",
                "role": "member",
                "email": "bob@acme.test",
                "deleted": False,
                "is_bot": False,
                "inherited": False,
            },
        ],
    }
    cursor = (
        f'slack-v1:{{"channels":{{"C01GENERAL":{{"acl_hash":"{_acl_hash(raw_acl)}",'
        f'"oldest":"1700000999.000500"}}}}}}'
    )
    async with _client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=_ctx())
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(CONNECTOR.fetch_changes(source, cursor, run))
        assert not isinstance(exc_info.value, CursorExpiredError)
        assert exc_info.value.code == "slack_api_error"


# --- INV-2 ACL mapper negative tests -----------------------------------------


def test_private_channel_ignores_public_and_inherited_grants_and_unattested_emails() -> None:
    ctx = _ctx()
    raw: dict[str, object] = {
        "channel_type": "private",
        "is_private": True,
        "grants": [
            {"type": "public", "role": "member"},
            {"type": "user", "role": "member", "email": "bob@acme.test", "inherited": True},
            {"type": "user", "role": "member", "email": "eve@acme.test", "inherited": False},
            {
                "type": "user",
                "role": "member",
                "email": "alice@acme.test",
                "deleted": True,
                "inherited": False,
            },
            {
                "type": "user",
                "role": "member",
                "email": "alice@acme.test",
                "is_bot": True,
                "inherited": False,
            },
            {"type": "usergroup", "role": "member", "handle": "execs", "inherited": False},
            {"type": "domain", "role": "member", "domain": "acme.test"},
        ],
    }
    assert map_acl(raw, ctx) == frozenset()


def test_missing_or_malformed_acl_fails_closed() -> None:
    ctx = _ctx()
    for bad in (
        {},
        {"channel_type": "public"},
        {"channel_type": "public", "is_private": False},
        {
            "channel_type": "unknown",
            "is_private": False,
            "grants": [{"type": "public", "role": "member"}],
        },
        {
            "channel_type": "public",
            "is_private": "no",
            "grants": [{"type": "public", "role": "member"}],
        },
    ):
        assert map_acl(bad, ctx) == frozenset()


# --- Sources API + OpenAPI contract + INV-1/INV-5 negative tests -------------


@pytest_asyncio.fixture
async def sqlite_db() -> AsyncIterator[None]:
    """Fresh in-memory SQLite database for offline Sources API verification."""
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(copy_sqlite_schema)
    prev_engine = db_session._engine
    prev_maker = db_session._sessionmaker
    db_session._engine = engine
    db_session._sessionmaker = async_sessionmaker(
        bind=engine, expire_on_commit=False, autoflush=False
    )
    try:
        yield
    finally:
        db_session._engine = prev_engine
        db_session._sessionmaker = prev_maker
        await engine.dispose()


async def test_slack_source_api_admin_gated_contract_valid_and_tenant_isolated(
    sqlite_db: None,
) -> None:
    settings = get_settings()
    app = create_app(settings)
    app.dependency_overrides[get_object_store_dep] = lambda: object()

    async with db_session.session_scope() as session:
        t1 = await TenantRepository(session).create(name="Acme")
        t2 = await TenantRepository(session).create(name="Foreign")
        u1_repo = UserRepository(session, t1.id)
        admin = await u1_repo.create(email="admin@acme.test", password_hash="h", roles=[Role.ADMIN])
        member = await u1_repo.create(
            email="member@acme.test", password_hash="h", roles=[Role.MEMBER]
        )
        u2_repo = UserRepository(session, t2.id)
        foreign_admin = await u2_repo.create(
            email="admin@foreign.test", password_hash="h", roles=[Role.ADMIN]
        )
        await session.commit()

    def _bearer(
        user_id: uuid.UUID, tenant_id: uuid.UUID, roles: tuple[Role, ...]
    ) -> dict[str, str]:
        token = mint_access_token(Principal(user_id, tenant_id, roles), settings).token
        return {"Authorization": f"Bearer {token}"}

    payload = {
        "type": "slack",
        "config": {
            "mode": "selected_channels",
            "channel_ids": ["C01GENERAL", "G02SECRET"],
            "include_attachments": True,
        },
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # INV-5: non-admin cannot create a managed slack source (403)
        denied = await client.post(
            "/api/v1/sources",
            json=payload,
            headers=_bearer(member.id, t1.id, (Role.MEMBER,)),
        )
        assert denied.status_code == 403

        # Admin creates a pending_auth slack source (201)
        created = await client.post(
            "/api/v1/sources",
            json=payload,
            headers=_bearer(admin.id, t1.id, (Role.ADMIN,)),
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["type"] == "slack"
        assert body["status"] == "pending_auth"
        assert body["config"] == {
            "mode": "selected_channels",
            "channel_ids": ["C01GENERAL", "G02SECRET"],
            "include_attachments": True,
        }

        # Validate wire response against contracts/openapi.yaml SlackSource schema
        spec = yaml.safe_load(_SPEC_PATH.read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(
            {"$ref": "#/components/schemas/SlackSource"},
            resolver=None,
        )
        # Resolve local component refs inline via referencing / RefResolver fallback
        schema_with_defs = {
            "$ref": "#/components/schemas/SlackSource",
            "components": spec["components"],
        }
        jsonschema.validate(instance=body, schema=schema_with_defs)
        assert validator is not None

        # INV-1: cross-tenant sync / delete returns 404 (existence non-disclosure)
        source_id = body["id"]
        for method, path in (
            ("POST", f"/api/v1/sources/{source_id}/sync"),
            ("DELETE", f"/api/v1/sources/{source_id}"),
        ):
            resp = await client.request(
                method,
                path,
                headers=_bearer(foreign_admin.id, t2.id, (Role.ADMIN,)),
            )
            assert resp.status_code == 404

    # Verify DB row persisted with expected type
    async with db_session.session_scope() as session:
        row = await SourceRepository(session, t1.id).get(uuid.UUID(source_id))
        assert row is not None
        assert row.type == "slack"
        assert row.status is SourceStatus.PENDING_AUTH

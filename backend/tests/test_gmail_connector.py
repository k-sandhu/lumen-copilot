"""Offline unit + negative-security tests for the Gmail connector (Issue #1147).

Covers:
* Auto-discovery & OAuth spec (read-only ``gmail.readonly`` scope, pinned Google hosts).
* Config validation (label filters, exclusions, query, attachments, spam/trash, bounds).
* Full ``sync()`` (baseline ``historyId`` captured before enumeration, thread grouping,
  Subject/From/To/Cc/Date headers, HTML extraction, Gmail deep links, bounded attachments).
* Incremental ``fetch_changes()`` (``messagesAdded``, ``messagesDeleted``, ``labelsAdded``,
  ``labelsRemoved``, multi-page resume, HTTP 404 expired ``historyId`` → ``CursorExpiredError``,
  mailbox-switch invalidation, per-thread failure & budget exhaustion → ``INCOMPLETE``).
* Strict mailbox-owner ACL mirroring (INV-1, INV-2): message participants (From/To/Cc)
  NEVER gain access to another user's mailbox; unattested owners fail closed; delegates,
  groups, domains, revoked/expiring/metadata grants all deny.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator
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
from app.connectors.gmail import CONNECTOR, GmailConnector
from app.connectors.gmail.acl import build_mailbox_owner_acl, map_acl
from app.connectors.gmail.connector import (
    _CASCADE_REFETCH_BUDGET,
    _MAX_ATTACHMENTS_PER_THREAD,
    extract_email_html,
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

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
        "carol@acme.test": CAROL_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


def _b64url(raw: bytes | str) -> str:
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def make_message(
    msg_id: str,
    *,
    thread_id: str,
    subject: str = "Q3 Roadmap",
    sender: str = "bob@acme.test",
    to: str = "alice@acme.test",
    cc: str | None = None,
    date: str = "Sat, 18 Jul 2026 10:00:00 +0000",
    internal_date_ms: str = "1784368800000",
    label_ids: list[str] | None = None,
    plain_body: str | None = "Hello from Gmail.",
    html_body: str | None = None,
    snippet: str = "",
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    headers: list[dict[str, str]] = [
        {"name": "Subject", "value": subject},
        {"name": "From", "value": sender},
        {"name": "To", "value": to},
        {"name": "Date", "value": date},
    ]
    if cc is not None:
        headers.append({"name": "Cc", "value": cc})

    parts: list[dict[str, Any]] = []
    if plain_body is not None:
        parts.append({"mimeType": "text/plain", "body": {"data": _b64url(plain_body)}})
    if html_body is not None:
        parts.append({"mimeType": "text/html", "body": {"data": _b64url(html_body)}})
    if attachments:
        parts.extend(attachments)

    payload: dict[str, Any]
    if len(parts) == 1 and not attachments:
        payload = {
            "mimeType": parts[0]["mimeType"],
            "headers": headers,
            "body": parts[0]["body"],
        }
    else:
        payload = {
            "mimeType": "multipart/mixed",
            "headers": headers,
            "parts": parts,
        }

    return {
        "id": msg_id,
        "threadId": thread_id,
        "labelIds": list(label_ids) if label_ids is not None else ["INBOX"],
        "snippet": snippet,
        "internalDate": internal_date_ms,
        "payload": payload,
    }


class FakeGmail:
    """In-memory scriptable Gmail REST v1 server double."""

    def __init__(self, *, email: str = "alice@acme.test", history_id: str = "100") -> None:
        self.email = email
        self.history_id = history_id
        self.threads: dict[str, dict[str, Any]] = {}
        self.attachments: dict[tuple[str, str], bytes] = {}
        self.attachment_declared_size: dict[tuple[str, str], int] = {}
        # Keyed by (startHistoryId, pageToken) -> response JSON dict
        self.history_pages: dict[tuple[str, str | None], dict[str, Any]] = {}
        self.expired_history_ids: set[str] = set()
        self.fault_history_ids: set[str] = set()
        self.fail_threads: set[str] = set()
        self.fail_all = False
        self.fail_profile_email = False
        self.rate_limit_once_paths: set[str] = set()
        self.requests: list[tuple[str, dict[str, list[str]]]] = []
        self._rate_limited_seen: set[str] = set()

    def add_thread(
        self,
        thread_id: str,
        messages: list[dict[str, Any]],
        *,
        history_id: str | None = None,
    ) -> dict[str, Any]:
        thread: dict[str, Any] = {
            "id": thread_id,
            "historyId": history_id or self.history_id,
            "messages": messages,
        }
        self.threads[thread_id] = thread
        return thread

    def add_attachment(
        self,
        message_id: str,
        attachment_id: str,
        data: bytes,
        *,
        declared_size: int | None = None,
    ) -> None:
        self.attachments[(message_id, attachment_id)] = data
        if declared_size is not None:
            self.attachment_declared_size[(message_id, attachment_id)] = declared_size

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        multi: dict[str, list[str]] = {}
        for k, v in request.url.params.multi_items():
            multi.setdefault(k, []).append(v)
        self.requests.append((path, multi))

        if path in self.rate_limit_once_paths and path not in self._rate_limited_seen:
            self._rate_limited_seen.add(path)
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate_limit"})

        if self.fail_all:
            return httpx.Response(500, json={"error": "gmail unavailable"})

        if path.endswith("/users/me/profile"):
            if self.fail_profile_email:
                return self._json({"historyId": self.history_id})
            return self._json({"emailAddress": self.email, "historyId": self.history_id})

        if path.endswith("/users/me/threads"):
            req_labels = set(multi.get("labelIds", []))
            include_spam_trash = multi.get("includeSpamTrash") == ["true"]
            matched: list[dict[str, Any]] = []
            for tid, thread in self.threads.items():
                msgs = thread.get("messages") or []
                labels = {
                    lbl for m in msgs for lbl in (m.get("labelIds") or []) if isinstance(lbl, str)
                }
                if not include_spam_trash and labels and labels <= {"SPAM", "TRASH"}:
                    continue
                if req_labels and not req_labels.issubset(labels):
                    continue
                matched.append({"id": tid, "historyId": thread.get("historyId", self.history_id)})
            return self._json({"threads": matched})

        if "/users/me/threads/" in path:
            tid = path.rsplit("/users/me/threads/", 1)[1]
            if tid in self.fail_threads:
                return httpx.Response(500, json={"error": "thread backend error"})
            thread_opt = self.threads.get(tid)
            if thread_opt is None:
                return httpx.Response(404, json={"error": "thread not found"})
            return self._json(thread_opt)

        if path.endswith("/users/me/history"):
            start_hid = (multi.get("startHistoryId") or [""])[0]
            pt_list = multi.get("pageToken")
            page_token = pt_list[0] if pt_list else None
            if start_hid in self.expired_history_ids:
                return httpx.Response(404, json={"error": "historyId too old"})
            if start_hid in self.fault_history_ids:
                return httpx.Response(500, json={"error": "transient history failure"})
            page = self.history_pages.get((start_hid, page_token))
            if page is None:
                next_hid = str(int(self.history_id) + 1) if self.history_id.isdigit() else "200"
                return self._json({"history": [], "historyId": next_hid})
            return self._json(page)

        if "/users/me/messages/" in path and "/attachments/" in path:
            after = path.split("/users/me/messages/", 1)[1]
            msg_id, att_id = after.split("/attachments/", 1)
            raw = self.attachments.get((msg_id, att_id))
            if raw is None:
                return httpx.Response(404, json={"error": "attachment not found"})
            size = self.attachment_declared_size.get((msg_id, att_id), len(raw))
            return self._json({"size": size, "data": _b64url(raw)})

        return httpx.Response(404, json={"error": "unrouted"})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )


def _source(config: dict[str, object] | None = None) -> Source:
    now = datetime.now(UTC)
    stored = CONNECTOR.validate_config(dict(config or {}))
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=ALICE_ID,
        type="gmail",
        config=stored,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@asynccontextmanager
async def _guarded_client(fake: FakeGmail) -> AsyncIterator[httpx.AsyncClient]:
    spec = CONNECTOR.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token="gmail-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


@pytest.fixture
def stub_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "142.250.4.95")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


# --- registration, OAuth spec, config ----------------------------------------


def test_gmail_is_auto_discovered_by_registry() -> None:
    assert "gmail" in registered_types()
    assert get_connector("gmail") is CONNECTOR
    assert CONNECTOR is GmailConnector


def test_gmail_oauth_spec_pins_google_hosts_and_readonly_scope() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://accounts.google.com/o/oauth2/v2/auth"
    assert spec.token_url == "https://oauth2.googleapis.com/token"
    assert spec.scopes == ("https://www.googleapis.com/auth/gmail.readonly",)
    assert spec.allowed_hosts == (
        "accounts.google.com",
        "oauth2.googleapis.com",
        "gmail.googleapis.com",
    )
    assert spec.extra_authorize_params == {"access_type": "offline", "prompt": "consent"}
    assert spec.client_id == get_settings().gmail_oauth_client_id
    assert spec.client_secret == get_settings().gmail_oauth_client_secret


def test_validate_config_defaults_and_options() -> None:
    assert CONNECTOR.validate_config({}) == {
        "include_attachments": True,
        "include_spam_trash": False,
    }
    full = CONNECTOR.validate_config(
        {
            "label_ids": ["INBOX", "Label_42", "INBOX"],
            "exclude_label_ids": ["CATEGORY_PROMOTIONS"],
            "query": "  has:attachment  ",
            "include_attachments": False,
            "include_spam_trash": True,
            "max_threads": 250,
            "collection_id": str(uuid.uuid4()),
        }
    )
    assert full == {
        "include_attachments": False,
        "include_spam_trash": True,
        "label_ids": ["INBOX", "Label_42"],
        "exclude_label_ids": ["CATEGORY_PROMOTIONS"],
        "query": "has:attachment",
        "max_threads": 250,
    }


@pytest.mark.parametrize(
    "bad_config",
    [
        {"unknown_key": 1},
        {"label_ids": "INBOX"},
        {"label_ids": [""]},
        {"label_ids": [123]},
        {"label_ids": ["../evil"]},
        {"label_ids": ["INBOX OR 1=1"]},
        {"exclude_label_ids": ["BAD SPACE"]},
        {"label_ids": ["INBOX"], "exclude_label_ids": ["INBOX"]},
        {"query": 42},
        {"query": "line1\nline2"},
        {"query": "x" * 501},
        {"include_attachments": "yes"},
        {"include_spam_trash": 1},
        {"max_threads": 0},
        {"max_threads": -5},
        {"max_threads": True},
        {"max_threads": 999_999},
    ],
)
def test_validate_config_rejects_invalid_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


# --- health & account email --------------------------------------------------


async def test_health_and_fetch_account_email(stub_egress: None) -> None:
    fake = FakeGmail(email="alice@acme.test", history_id="500")
    async with _guarded_client(fake) as http:
        assert await CONNECTOR.fetch_account_email(http) == "alice@acme.test"
        healthy = await CONNECTOR.health(
            _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
        assert healthy.healthy is True
        assert healthy.detail == "alice@acme.test"

    fake.fail_profile_email = True
    async with _guarded_client(fake) as http:
        missing = await CONNECTOR.health(
            _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
        assert missing.healthy is False
        assert missing.detail == "missing_profile_email"

    fake.fail_all = True
    async with _guarded_client(fake) as http:
        down = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert down.healthy is False
        assert down.detail == "ConnectorError"


# --- HTML extraction ---------------------------------------------------------


def test_extract_email_html_strips_scripts_and_preserves_structure() -> None:
    html = (
        "<html><head><title>Ignored</title><style>.x{color:red}</style></head>"
        "<body><p>Hello <b>team</b>,</p><script>alert(1)</script>"
        "<ul><li>Item A</li><li>Item B</li></ul></body></html>"
    )
    text = extract_email_html(html)
    assert "Hello team," in text
    assert "- Item A" in text
    assert "- Item B" in text
    assert "alert(1)" not in text
    assert "color:red" not in text
    assert "Ignored" not in text


# --- full sync ---------------------------------------------------------------


async def test_full_sync_groups_threads_captures_history_id_and_extracts_attachments(
    stub_egress: None,
) -> None:
    fake = FakeGmail(email="alice@acme.test", history_id="4200")
    pdf_bytes = b"%PDF-1.4 roadmap"
    fake.add_attachment("m-2", "att-pdf", pdf_bytes)
    fake.add_attachment("m-2", "att-png", b"\x89PNG\r\n")
    fake.add_attachment("m-2", "att-big", b"X" * 50, declared_size=30 * 1024 * 1024)

    fake.add_thread(
        "t-1",
        [
            make_message(
                "m-2",
                thread_id="t-1",
                subject="Re: Q3 Launch",
                sender="carol@acme.test",
                to="alice@acme.test",
                cc="bob@acme.test",
                date="Sat, 18 Jul 2026 11:00:00 +0000",
                internal_date_ms="1784372400000",
                label_ids=["INBOX", "IMPORTANT"],
                plain_body=None,
                html_body="<div><p>Looks good — see attached PDF.</p></div>",
                attachments=[
                    {
                        "filename": "roadmap.pdf",
                        "mimeType": "application/pdf",
                        "body": {"attachmentId": "att-pdf", "size": len(pdf_bytes)},
                    },
                    {
                        "filename": "logo.png",
                        "mimeType": "image/png",
                        "body": {"attachmentId": "att-png", "size": 6},
                    },
                    {
                        "filename": "huge.pdf",
                        "mimeType": "application/pdf",
                        "body": {"attachmentId": "att-big", "size": 30 * 1024 * 1024},
                    },
                ],
            ),
            make_message(
                "m-1",
                thread_id="t-1",
                subject="Q3 Launch",
                sender="bob@acme.test",
                to="alice@acme.test",
                date="Sat, 18 Jul 2026 10:00:00 +0000",
                internal_date_ms="1784368800000",
                label_ids=["INBOX"],
                plain_body="Initial Q3 launch proposal.",
            ),
        ],
    )
    # Trashed thread must be excluded by default.
    fake.add_thread(
        "t-trash",
        [
            make_message(
                "m-trash",
                thread_id="t-trash",
                subject="Deleted draft",
                label_ids=["TRASH"],
                plain_body="Should not sync.",
            )
        ],
    )

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source({"label_ids": ["INBOX"]}),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert isinstance(result, FullSyncResult)
    # Profile (baseline historyId) must be fetched BEFORE thread enumeration.
    assert fake.requests[0][0].endswith("/users/me/profile")
    assert fake.requests[1][0].endswith("/users/me/threads")

    assert result.baseline_cursor == json.dumps(
        {"history_id": "4200", "mailbox": "alice@acme.test", "v": 1},
        separators=(",", ":"),
        sort_keys=True,
    )
    # 1 unsupported image + 1 oversized PDF skipped.
    assert result.skipped_count == 2

    docs_by_id = {d.external_id: d for d in result.docs}
    assert set(docs_by_id) == {"thread:t-1", "attachment:t-1:m-2:att-pdf"}

    thread_doc = docs_by_id["thread:t-1"]
    assert thread_doc.title == "Q3 Launch"
    assert thread_doc.url == "https://mail.google.com/mail/u/0/#all/t-1"
    # Chronological order: m-1 appears before m-2.
    assert thread_doc.text.index("Initial Q3 launch proposal.") < thread_doc.text.index(
        "Looks good — see attached PDF."
    )
    assert "From: bob@acme.test" in thread_doc.text
    assert "Cc: bob@acme.test" in thread_doc.text
    assert thread_doc.modified_at == datetime.fromtimestamp(1784372400.0, tz=UTC)

    # Strict mailbox-owner ACL: ONLY Alice (mailbox owner), NEVER Bob or Carol
    # even though both are attested tenant users in From/Cc headers!
    assert thread_doc.acl is not None
    assert thread_doc.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert {"mailbox:alice@acme.test", "thread:t-1", "label:INBOX", "label:IMPORTANT"} == (
        thread_doc.acl.scope_ids
    )

    att_doc = docs_by_id["attachment:t-1:m-2:att-pdf"]
    assert att_doc.title == "Q3 Launch — roadmap.pdf"
    assert att_doc.data == pdf_bytes
    assert att_doc.mime_type == "application/pdf"
    assert att_doc.url == "https://mail.google.com/mail/u/0/#all/t-1"
    assert att_doc.acl == thread_doc.acl


async def test_full_sync_filters_trashed_messages_and_enforces_attachment_caps(
    stub_egress: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGmail(email="alice@acme.test", history_id="500")
    # Thread has one live INBOX message + one trashed message; only live message syncs.
    many_atts = []
    for i in range(_MAX_ATTACHMENTS_PER_THREAD + 3):
        att_id = f"att-{i}"
        fake.add_attachment("m-live", att_id, f"doc-{i}".encode())
        many_atts.append(
            {
                "filename": f"note-{i}.txt",
                "mimeType": "text/plain",
                "body": {"attachmentId": att_id, "size": 6},
            }
        )
    # Plus an attachment whose declared size lies (under cap) but actual body exceeds cap.
    fake.add_attachment("m-live", "att-sneaky", b"A" * 1024, declared_size=10)
    many_atts[0] = {
        "filename": "sneaky.txt",
        "mimeType": "text/plain",
        "body": {"attachmentId": "att-sneaky", "size": 10},
    }

    fake.add_thread(
        "t-mixed",
        [
            make_message(
                "m-live",
                thread_id="t-mixed",
                subject="Mixed Thread",
                label_ids=["INBOX"],
                plain_body="Visible message.",
                attachments=many_atts,
            ),
            make_message(
                "m-del",
                thread_id="t-mixed",
                subject="Mixed Thread",
                label_ids=["TRASH"],
                plain_body="Secret trashed reply.",
            ),
        ],
    )

    # Cap at 500 bytes so att-sneaky (1024 bytes actual) is rejected by stream/decode cap.
    monkeypatch.setenv("GMAIL_FETCH_MAX_BYTES", "500")
    get_settings.cache_clear()
    try:
        async with _guarded_client(fake) as http:
            result = await CONNECTOR.sync(
                _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
    finally:
        get_settings.cache_clear()

    thread_doc = next(d for d in result.docs if d.external_id == "thread:t-mixed")
    assert "Visible message." in thread_doc.text
    assert "Secret trashed reply." not in thread_doc.text
    att_docs = [d for d in result.docs if d.external_id and d.external_id.startswith("attachment:")]
    # 1 sneaky oversized skipped + 3 over per-thread cap skipped; remaining 19 extracted.
    assert len(att_docs) == _MAX_ATTACHMENTS_PER_THREAD - 1
    assert result.skipped_count == 4


async def test_full_sync_retries_429_and_maps_5xx_to_typed_error(stub_egress: None) -> None:
    fake = FakeGmail(email="alice@acme.test", history_id="77")
    fake.add_thread("t-1", [make_message("m-1", thread_id="t-1", plain_body="Retry ok.")])
    fake.rate_limit_once_paths.add("/gmail/v1/users/me/threads")

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert len(result.docs) == 1

    fake.fail_all = True
    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert exc_info.value.code == "gmail_api_error"


# --- incremental historyId sync ----------------------------------------------


async def test_incremental_sync_handles_adds_deletes_and_label_transitions(
    stub_egress: None,
) -> None:
    fake = FakeGmail(email="alice@acme.test", history_id="100")
    fake.add_thread(
        "t-new",
        [make_message("m-new", thread_id="t-new", subject="New Mail", label_ids=["INBOX"])],
    )
    # Thread archived out of INBOX -> reconciled as deleted when label_ids=["INBOX"]
    fake.add_thread(
        "t-archived",
        [make_message("m-arch", thread_id="t-archived", subject="Archived", label_ids=["SENT"])],
    )
    # Thread moved to TRASH -> reconciled as deleted
    fake.add_thread(
        "t-trashed",
        [
            make_message(
                "m-tr", thread_id="t-trashed", subject="Trashed", label_ids=["INBOX", "TRASH"]
            )
        ],
    )
    # Note: "t-gone" is absent from fake.threads -> threads.get returns 404 -> deleted

    fake.history_pages[("100", None)] = {
        "history": [
            {"id": "101", "messagesAdded": [{"message": {"id": "m-new", "threadId": "t-new"}}]},
            {"id": "102", "messagesDeleted": [{"message": {"id": "m-gone", "threadId": "t-gone"}}]},
            {
                "id": "103",
                "labelsRemoved": [
                    {
                        "message": {"id": "m-arch", "threadId": "t-archived"},
                        "labelIds": ["INBOX"],
                    }
                ],
            },
            {
                "id": "104",
                "labelsAdded": [
                    {
                        "message": {"id": "m-tr", "threadId": "t-trashed"},
                        "labelIds": ["TRASH"],
                    }
                ],
            },
        ],
        "historyId": "105",
    }

    cursor = json.dumps({"v": 1, "history_id": "100", "mailbox": "alice@acme.test"})
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"label_ids": ["INBOX"]}),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert [d.external_id for d in page.upserts] == ["thread:t-new"]
    assert page.deleted_external_ids == frozenset(
        {"thread:t-gone", "thread:t-archived", "thread:t-trashed"}
    )
    assert {
        "label:INBOX",
        "label:TRASH",
        "thread:t-gone",
        "thread:t-archived",
        "thread:t-trashed",
    } <= (page.stale_scope_ids)
    assert json.loads(page.next_cursor) == {
        "v": 1,
        "history_id": "105",
        "mailbox": "alice@acme.test",
    }


async def test_incremental_sync_multi_page_pagination_and_resume(stub_egress: None) -> None:
    fake = FakeGmail(email="alice@acme.test", history_id="300")
    fake.add_thread("t-1", [make_message("m-1", thread_id="t-1", subject="Page 1")])
    fake.add_thread("t-2", [make_message("m-2", thread_id="t-2", subject="Page 2")])

    fake.history_pages[("200", None)] = {
        "history": [
            {"id": "201", "messagesAdded": [{"message": {"id": "m-1", "threadId": "t-1"}}]}
        ],
        "nextPageToken": "pt-2",
        "historyId": "250",
    }
    fake.history_pages[("200", "pt-2")] = {
        "history": [
            {"id": "202", "messagesAdded": [{"message": {"id": "m-2", "threadId": "t-2"}}]}
        ],
        "historyId": "300",
    }

    start = json.dumps({"v": 1, "history_id": "200", "mailbox": "alice@acme.test"})
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), start, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 2
    assert [d.external_id for d in pages[0].upserts] == ["thread:t-1"]
    assert json.loads(pages[0].next_cursor) == {
        "v": 1,
        "history_id": "200",
        "mailbox": "alice@acme.test",
        "page_token": "pt-2",
    }
    assert [d.external_id for d in pages[1].upserts] == ["thread:t-2"]
    assert json.loads(pages[1].next_cursor) == {
        "v": 1,
        "history_id": "300",
        "mailbox": "alice@acme.test",
    }

    # Simulate crash recovery resuming from page 0's persisted cursor.
    async with _guarded_client(fake) as http:
        resumed = await _drain(
            CONNECTOR.fetch_changes(
                _source(), pages[0].next_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert len(resumed) == 1
    assert [d.external_id for d in resumed[0].upserts] == ["thread:t-2"]


async def test_incremental_sync_404_expired_history_id_raises_before_any_page(
    stub_egress: None,
) -> None:
    fake = FakeGmail(email="alice@acme.test", history_id="999")
    fake.expired_history_ids.add("10")

    cursor = json.dumps({"v": 1, "history_id": "10", "mailbox": "alice@acme.test"})
    yielded: list[SyncPage] = []
    async with _guarded_client(fake) as http:
        with pytest.raises(CursorExpiredError):
            async for page in CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            ):
                yielded.append(page)
    assert yielded == []


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "not-json",
        "{}",
        json.dumps({"v": 99, "history_id": "100"}),
        json.dumps({"v": 1, "history_id": "abc"}),
        json.dumps({"v": 1, "history_id": "100", "mailbox": "other@acme.test"}),
    ],
)
async def test_incremental_sync_malformed_or_other_mailbox_cursor_expires(
    stub_egress: None, bad_cursor: str
) -> None:
    fake = FakeGmail(email="alice@acme.test", history_id="999")
    async with _guarded_client(fake) as http:
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(), bad_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                )
            )


async def test_incremental_sync_500_raises_connector_error_not_cursor_expired(
    stub_egress: None,
) -> None:
    fake = FakeGmail(email="alice@acme.test", history_id="500")
    fake.fault_history_ids.add("400")
    cursor = json.dumps({"v": 1, "history_id": "400", "mailbox": "alice@acme.test"})

    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                )
            )
    assert not isinstance(exc_info.value, CursorExpiredError)
    assert exc_info.value.code == "gmail_api_error"


async def test_incremental_sync_thread_fetch_error_and_budget_exhaustion_emit_incomplete(
    stub_egress: None,
) -> None:
    # 1. Per-thread fetch failure -> INCOMPLETE
    fake = FakeGmail(email="alice@acme.test", history_id="500")
    fake.fail_threads.add("t-broken")
    fake.history_pages[("400", None)] = {
        "history": [
            {"id": "401", "messagesAdded": [{"message": {"id": "m-b", "threadId": "t-broken"}}]}
        ],
        "historyId": "500",
    }
    cursor = json.dumps({"v": 1, "history_id": "400", "mailbox": "alice@acme.test"})
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "mailbox:alice@acme.test" in pages[0].stale_scope_ids

    # 2. Budget exhaustion -> INCOMPLETE
    bulk_fake = FakeGmail(email="alice@acme.test", history_id="600")
    added = []
    for i in range(_CASCADE_REFETCH_BUDGET + 1):
        tid = f"t-{i}"
        bulk_fake.add_thread(tid, [make_message(f"m-{i}", thread_id=tid)])
        added.append({"message": {"id": f"m-{i}", "threadId": tid}})
    bulk_fake.history_pages[("400", None)] = {
        "history": [{"id": "401", "messagesAdded": added}],
        "historyId": "600",
    }
    async with _guarded_client(bulk_fake) as http:
        bulk_pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert len(bulk_pages) == 1
    assert bulk_pages[0].integrity is PageIntegrity.INCOMPLETE
    assert len(bulk_pages[0].upserts) == _CASCADE_REFETCH_BUDGET


# --- strict mailbox-owner ACL negative tests (INV-1, INV-2) ------------------


async def test_unattested_mailbox_owner_fails_closed_to_empty_principals(
    stub_egress: None,
) -> None:
    fake = FakeGmail(email="unattested@acme.test", history_id="10")
    fake.add_thread(
        "t-priv",
        [
            make_message(
                "m-1",
                thread_id="t-priv",
                sender="alice@acme.test",
                to="unattested@acme.test",
                cc="bob@acme.test",
                plain_body="Private mailbox content.",
            )
        ],
    )
    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert len(result.docs) == 1
    doc = result.docs[0]
    assert doc.acl is not None
    # Even though Alice and Bob are attested and appear in From/Cc, the mailbox
    # owner is unattested -> fail closed to empty set (INV-2).
    assert doc.acl.principals == frozenset()


def test_map_acl_strict_mailbox_owner_and_fail_closed_negatives() -> None:
    # Owner attested -> only owner principal
    owner_raw = build_mailbox_owner_acl("ALICE@Acme.TEST")
    assert map_acl(owner_raw, DEFAULT_CTX) == frozenset({f"user:{ALICE_ID}"})

    # Empty / whitespace owner -> nobody
    assert map_acl(build_mailbox_owner_acl(""), DEFAULT_CTX) == frozenset()
    assert map_acl(build_mailbox_owner_acl("   "), DEFAULT_CTX) == frozenset()

    # Delegates, groups, domains, revoked, expiring, metadata-only, unknown -> nobody
    for denied_raw in (
        {
            "grants": [
                {"type": "delegate", "role": "reader", "email": "bob@acme.test", "origin": "direct"}
            ],
            "direct_only": True,
        },
        {
            "grants": [
                {"type": "group", "role": "reader", "email": "eng@acme.test", "origin": "direct"}
            ],
            "direct_only": True,
        },
        {
            "grants": [
                {"type": "domain", "role": "reader", "domain": "acme.test", "origin": "direct"}
            ],
            "direct_only": True,
        },
        {"grants": [{"type": "anyone", "role": "reader", "origin": "direct"}], "direct_only": True},
        {
            "grants": [
                {
                    "type": "owner",
                    "role": "owner",
                    "email": "alice@acme.test",
                    "origin": "inherited",
                }
            ],
            "direct_only": True,
        },
        {
            "grants": [
                {
                    "type": "owner",
                    "role": "owner",
                    "email": "alice@acme.test",
                    "origin": "direct",
                    "deleted": True,
                }
            ],
            "direct_only": True,
        },
        {
            "grants": [
                {
                    "type": "owner",
                    "role": "owner",
                    "email": "alice@acme.test",
                    "origin": "direct",
                    "expirationTime": "2099-01-01T00:00:00Z",
                }
            ],
            "direct_only": True,
        },
        {
            "grants": [
                {
                    "type": "owner",
                    "role": "owner",
                    "email": "alice@acme.test",
                    "origin": "direct",
                    "view": "metadata",
                }
            ],
            "direct_only": True,
        },
        {
            "grants": [
                {"type": "owner", "role": "send_as", "email": "alice@acme.test", "origin": "direct"}
            ],
            "direct_only": True,
        },
        {
            "grants": [
                {"type": "owner", "role": "owner", "email": "mallory@acme.test", "origin": "direct"}
            ],
            "direct_only": True,
        },
        {},
        {"grants": "bad"},
    ):
        assert map_acl(denied_raw, DEFAULT_CTX) == frozenset(), f"must deny: {denied_raw!r}"


def test_gmail_passes_conformance_rules_and_prohibitions() -> None:
    kit.check_protocol_surface(CONNECTOR, expected_name="gmail")
    kit.check_domain_types_only(CONNECTOR)
    kit.check_oauth_spec(CONNECTOR.oauth_spec(), connector_name="gmail")
    kit.check_map_acl_fail_closed(CONNECTOR.map_acl, DEFAULT_CTX, connector_name="gmail")
    check_execution_context_prohibitions(connector_package_path("gmail"))

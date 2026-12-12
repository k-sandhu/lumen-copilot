"""Offline tests for the Google Calendar connector (Issue #1148, ADR-0019).

Exercises the real :class:`~app.connectors.gcal.GcalConnector` over the real
framework-guarded HTTP client (:func:`app.connectors.oauth.build_authenticated_client`)
backed by an in-memory ``httpx.MockTransport`` — zero network, zero Google SDK.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Sequence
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
from app.connectors.gcal import CONNECTOR, GcalConnector
from app.connectors.gcal.connector import (
    _CASCADE_REFETCH_BUDGET,
    acl_fingerprint,
    clean_description,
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
TENANT_B_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
        "carol@acme.test": CAROL_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


class FakeGcal:
    """In-memory Google Calendar REST API v3 double."""

    def __init__(self) -> None:
        self.primary_email: str | None = "alice@acme.test"
        self.calendars: dict[str, dict[str, Any]] = {
            "primary": {"id": "alice@acme.test", "summary": "Alice Primary", "timeZone": "UTC"}
        }
        self.acls: dict[str, list[dict[str, Any]]] = {
            "primary": [
                {"scope": {"type": "user", "value": "alice@acme.test"}, "role": "owner"},
            ]
        }
        self.events: dict[str, list[dict[str, Any]]] = {"primary": []}
        self.full_sync_tokens: dict[str, str | None] = {"primary": "sync-baseline-1"}
        # Keyed by (calendar_id, sync_token, page_token) -> response dict
        self.delta_pages: dict[tuple[str, str, str | None], dict[str, Any]] = {}
        self.expired_tokens: set[str] = set()
        self.fault_tokens: set[str] = set()
        self.fail_all = False
        self.fail_acl_for: set[str] = set()
        self.fail_full_events_for: set[str] = set()
        self.rate_limit_remaining = 0
        self.page_size = 500
        self.requests: list[tuple[str, str]] = []

    def add_calendar(
        self,
        calendar_id: str,
        *,
        summary: str,
        acl_rules: list[dict[str, Any]],
        sync_token: str | None = "sync-baseline-1",
    ) -> None:
        self.calendars[calendar_id] = {"id": calendar_id, "summary": summary, "timeZone": "UTC"}
        self.acls[calendar_id] = list(acl_rules)
        self.events.setdefault(calendar_id, [])
        self.full_sync_tokens[calendar_id] = sync_token

    def add_event(
        self,
        calendar_id: str,
        event_id: str,
        *,
        summary: str = "Team Sync",
        start: dict[str, Any] | None = None,
        end: dict[str, Any] | None = None,
        status: str = "confirmed",
        visibility: str = "default",
        description: str | None = None,
        location: str | None = None,
        organizer: dict[str, Any] | None = None,
        attendees: list[dict[str, Any]] | None = None,
        hangout_link: str | None = None,
        conference_data: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        recurrence: list[str] | None = None,
        guests_can_see_other_guests: bool | None = None,
        html_link: str | None = None,
        updated: str = "2026-07-18T10:00:00Z",
    ) -> dict[str, Any]:
        evt: dict[str, Any] = {
            "id": event_id,
            "status": status,
            "summary": summary,
            "visibility": visibility,
            "start": start or {"dateTime": "2026-07-20T09:00:00Z", "timeZone": "UTC"},
            "end": end or {"dateTime": "2026-07-20T09:30:00Z", "timeZone": "UTC"},
            "updated": updated,
            "htmlLink": html_link
            or f"https://calendar.google.com/calendar/event?eid={calendar_id}-{event_id}",
        }
        if description is not None:
            evt["description"] = description
        if location is not None:
            evt["location"] = location
        if organizer is not None:
            evt["organizer"] = organizer
        if attendees is not None:
            evt["attendees"] = attendees
        if hangout_link is not None:
            evt["hangoutLink"] = hangout_link
        if conference_data is not None:
            evt["conferenceData"] = conference_data
        if attachments is not None:
            evt["attachments"] = attachments
        if recurrence is not None:
            evt["recurrence"] = recurrence
        if guests_can_see_other_guests is not None:
            evt["guestsCanSeeOtherGuests"] = guests_can_see_other_guests
        self.events.setdefault(calendar_id, []).append(evt)
        return evt

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, str(request.url)))
        if self.fail_all:
            return httpx.Response(500, json={"error": "google calendar unavailable"})
        if self.rate_limit_remaining > 0:
            self.rate_limit_remaining -= 1
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate_limit"})

        path = request.url.path
        params = request.url.params

        if path == "/calendar/v3/calendars/primary":
            if self.primary_email is None:
                return self._json({"id": "primary", "summary": "Primary"})
            cal = self.calendars.get("primary") or {
                "id": self.primary_email,
                "summary": "Primary",
            }
            return self._json({**cal, "id": self.primary_email})

        if path.startswith("/calendar/v3/calendars/"):
            rest = path[len("/calendar/v3/calendars/") :]
            if rest.endswith("/acl"):
                cal_id = httpx.URL(f"https://x/{rest[:-4]}").path.lstrip("/")
                if cal_id in self.fail_acl_for:
                    return httpx.Response(500, json={"error": "acl unavailable"})
                rules = self.acls.get(cal_id, [])
                return self._paginate_list(rules, page_token=params.get("pageToken"))

            if rest.endswith("/events"):
                cal_id = httpx.URL(f"https://x/{rest[:-7]}").path.lstrip("/")
                sync_token = params.get("syncToken")
                page_token = params.get("pageToken")
                cal_meta = self.calendars.get(cal_id, {"summary": cal_id})
                if sync_token is not None:
                    if sync_token in self.expired_tokens:
                        return httpx.Response(410, json={"error": "sync token expired"})
                    if sync_token in self.fault_tokens:
                        return httpx.Response(500, json={"error": "transient error"})
                    delta = self.delta_pages.get((cal_id, sync_token, page_token))
                    if delta is not None:
                        return self._json(delta)
                    return self._json(
                        {
                            "summary": cal_meta.get("summary", cal_id),
                            "items": [],
                            "nextSyncToken": f"{sync_token}-next",
                        }
                    )
                if cal_id in self.fail_full_events_for:
                    return httpx.Response(500, json={"error": "events enumeration failed"})
                items = list(self.events.get(cal_id, []))
                start_idx = int(page_token) if page_token and page_token.isdigit() else 0
                batch = items[start_idx : start_idx + self.page_size]
                body: dict[str, Any] = {
                    "summary": cal_meta.get("summary", cal_id),
                    "items": batch,
                }
                if start_idx + self.page_size < len(items):
                    body["nextPageToken"] = str(start_idx + self.page_size)
                else:
                    tok = self.full_sync_tokens.get(cal_id)
                    if tok is not None:
                        body["nextSyncToken"] = tok
                return self._json(body)

            cal_id = httpx.URL(f"https://x/{rest}").path.lstrip("/")
            found_cal = self.calendars.get(cal_id)
            if found_cal is None:
                return httpx.Response(404, json={"error": "calendar not found"})
            return self._json(found_cal)

        return httpx.Response(404, json={"error": "unrouted"})

    def _paginate_list(
        self, items: list[dict[str, Any]], *, page_token: str | None
    ) -> httpx.Response:
        start_idx = int(page_token) if page_token and page_token.isdigit() else 0
        batch = items[start_idx : start_idx + self.page_size]
        payload: dict[str, Any] = {"items": batch}
        if start_idx + self.page_size < len(items):
            payload["nextPageToken"] = str(start_idx + self.page_size)
        return self._json(payload)

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


def _source(
    calendar_ids: Sequence[str] = ("primary",),
    *,
    include_description: bool = True,
    include_attendees: bool = True,
) -> Source:
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=ALICE_ID,
        type="gcal",
        config={
            "calendar_ids": list(calendar_ids),
            "include_description": include_description,
            "include_attendees": include_attendees,
        },
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@asynccontextmanager
async def _guarded_client(fake: FakeGcal) -> AsyncIterator[httpx.AsyncClient]:
    client = build_authenticated_client(
        CONNECTOR.oauth_spec(),
        access_token="gcal-test-token",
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
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "142.250.4.95")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


# --- Registry, OAuth & config validation -------------------------------------


def test_gcal_is_auto_discovered_by_registry() -> None:
    assert "gcal" in registered_types()
    assert get_connector("gcal") is CONNECTOR
    assert CONNECTOR is GcalConnector


def test_gcal_oauth_spec() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://accounts.google.com/o/oauth2/v2/auth"
    assert spec.token_url == "https://oauth2.googleapis.com/token"
    assert spec.scopes == ("https://www.googleapis.com/auth/calendar.readonly",)
    assert spec.allowed_hosts == (
        "accounts.google.com",
        "oauth2.googleapis.com",
        "www.googleapis.com",
    )
    assert spec.extra_authorize_params == {"access_type": "offline", "prompt": "consent"}
    assert spec.client_id == get_settings().gcal_oauth_client_id
    assert spec.client_secret == get_settings().gcal_oauth_client_secret


def test_validate_config_normalizes_and_deduplicates() -> None:
    normalized = CONNECTOR.validate_config(
        {
            "calendar_ids": [" primary ", "eng@group.calendar.google.com", "primary"],
            "include_description": False,
        }
    )
    assert normalized == {
        "calendar_ids": ["primary", "eng@group.calendar.google.com"],
        "include_description": False,
        "include_attendees": True,
    }


@pytest.mark.parametrize(
    "bad_config",
    [
        {},
        {"calendar_ids": []},
        {"calendar_ids": "primary"},
        {"calendar_ids": [""]},
        {"calendar_ids": [123]},
        {"calendar_ids": ["../etc/passwd"]},
        {"calendar_ids": ["team/calendar"]},
        {"calendar_ids": ["primary?foo=bar"]},
        {"calendar_ids": ["primary"], "include_description": "true"},
        {"calendar_ids": ["primary"], "include_attendees": 0},
        {"calendar_ids": ["primary"], "extra_key": "nope"},
    ],
)
def test_validate_config_rejects_invalid_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


# --- Identity probe & health -------------------------------------------------


async def test_health_and_account_email_probe() -> None:
    fake = FakeGcal()
    async with _guarded_client(fake) as http:
        email = await CONNECTOR.fetch_account_email(http)
        health = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert email == "alice@acme.test"
    assert health.healthy is True
    assert health.detail == "alice@acme.test"


async def test_health_reports_fault_without_raising() -> None:
    fake = FakeGcal()
    fake.fail_all = True
    async with _guarded_client(fake) as http:
        health = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert health.healthy is False
    assert health.detail == "ConnectorError"


async def test_fetch_account_email_returns_none_when_primary_id_not_email() -> None:
    fake = FakeGcal()
    fake.primary_email = None
    async with _guarded_client(fake) as http:
        assert await CONNECTOR.fetch_account_email(http) is None


# --- Full sync ---------------------------------------------------------------


async def test_full_sync_indexes_event_fields_links_attendees_and_acl() -> None:
    fake = FakeGcal()
    fake.add_event(
        "primary",
        "evt-q3",
        summary="Q3 Architecture Review",
        description=(
            "<p>Review <b>storage</b> &amp; search roadmap.</p><ul><li>OpenSearch</li></ul>"
        ),
        location="HQ Room 4B",
        recurrence=["RRULE:FREQ=WEEKLY;BYDAY=MO"],
        organizer={"email": "alice@acme.test", "displayName": "Alice Smith"},
        attendees=[
            {
                "email": "alice@acme.test",
                "displayName": "Alice Smith",
                "responseStatus": "accepted",
                "organizer": True,
            },
            {
                "email": "bob@acme.test",
                "displayName": "Bob Jones",
                "responseStatus": "tentative",
                "optional": True,
            },
            {
                "email": "room-4b@resource.calendar.google.com",
                "displayName": "HQ Room 4B",
                "resource": True,
            },
            {
                "email": "external@partner.test",
                "displayName": "External Partner",
                "responseStatus": "accepted",
            },
        ],
        hangout_link="https://meet.google.com/abc-defg-hij",
        conference_data={
            "conferenceSolution": {"name": "Google Meet"},
            "entryPoints": [
                {
                    "entryPointType": "video",
                    "uri": "https://meet.google.com/abc-defg-hij",
                    "label": "meet.google.com/abc-defg-hij",
                },
                {
                    "entryPointType": "phone",
                    "uri": "tel:+1-555-0100",
                    "pin": "123456#",
                },
            ],
        },
        attachments=[
            {
                "title": "Q3 Roadmap.pdf",
                "mimeType": "application/pdf",
                "fileUrl": "https://drive.google.com/file/d/file123/view",
            }
        ],
    )
    fake.add_event(
        "primary",
        "evt-all-day",
        summary="Company Offsite",
        start={"date": "2026-08-01"},
        end={"date": "2026-08-02"},
        organizer={"email": "alice@acme.test"},
    )
    fake.add_event("primary", "evt-cancelled-old", summary="Cancelled", status="cancelled")

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert isinstance(result, FullSyncResult)
    assert result.skipped_count == 0
    assert result.baseline_cursor is not None
    cursor_data = json.loads(result.baseline_cursor)
    assert cursor_data["v"] == 1
    assert cursor_data["calendars"]["primary"]["sync_token"] == "sync-baseline-1"
    assert cursor_data["calendars"]["primary"]["acl_hash"] == acl_fingerprint(fake.acls["primary"])

    by_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_id) == {"event:primary:evt-q3", "event:primary:evt-all-day"}

    q3 = by_id["event:primary:evt-q3"]
    assert q3.title == "Q3 Architecture Review"
    assert q3.url == "https://calendar.google.com/calendar/event?eid=primary-evt-q3"
    assert q3.modified_at == datetime(2026, 7, 18, 10, 0, tzinfo=UTC)
    assert q3.acl is not None
    assert q3.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
    assert q3.acl.scope_ids == frozenset({"calendar:primary"})
    assert "Calendar: Alice Primary" in q3.text
    assert "When: 2026-07-20T09:00:00Z (UTC) to 2026-07-20T09:30:00Z (UTC)" in q3.text
    assert "Location: HQ Room 4B" in q3.text
    assert "Recurrence: RRULE:FREQ=WEEKLY;BYDAY=MO" in q3.text
    assert "Organizer: Alice Smith <alice@acme.test>" in q3.text
    assert "## Meeting Links (Google Meet)" in q3.text
    assert q3.text.count("https://meet.google.com/abc-defg-hij") == 1  # deduplicated
    assert "tel:+1-555-0100 [pin: 123456#]" in q3.text
    assert "Bob Jones <bob@acme.test> (tentative, optional)" in q3.text
    assert "## Rooms / Resources" in q3.text
    assert "HQ Room 4B <room-4b@resource.calendar.google.com>" in q3.text
    assert "Review storage & search roadmap." in q3.text
    assert "- OpenSearch" in q3.text
    assert (
        "Q3 Roadmap.pdf (application/pdf): https://drive.google.com/file/d/file123/view" in q3.text
    )

    offsite = by_id["event:primary:evt-all-day"]
    assert "When: 2026-08-01 (all-day) to 2026-08-02 (all-day)" in offsite.text


async def test_full_sync_respects_guests_hidden_and_config_flags() -> None:
    fake = FakeGcal()
    fake.add_event(
        "primary",
        "evt-hidden-guests",
        summary="Confidential All-Hands",
        description="Secret agenda",
        guests_can_see_other_guests=False,
        attendees=[{"email": "bob@acme.test", "responseStatus": "accepted"}],
    )

    async with _guarded_client(fake) as http:
        res = await CONNECTOR.sync(
            _source(include_description=False),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert len(res.docs) == 1
    doc = res.docs[0]
    assert "## Attendees" not in doc.text
    assert "## Description" not in doc.text
    assert "Secret agenda" not in doc.text
    # Attendee still gets ACL principal even when guest list is omitted from prose.
    assert doc.acl is not None
    assert f"user:{BOB_ID}" in doc.acl.principals


async def test_full_sync_paginates_events_and_multiple_calendars() -> None:
    fake = FakeGcal()
    fake.page_size = 2
    fake.add_calendar(
        "eng@group.calendar.google.com",
        summary="Engineering",
        acl_rules=[{"scope": {"type": "user", "value": "bob@acme.test"}, "role": "owner"}],
        sync_token="eng-sync-1",
    )
    for i in range(3):
        fake.add_event("primary", f"p-{i}", summary=f"Primary {i}")
    fake.add_event("eng@group.calendar.google.com", "e-1", summary="Eng Sync")

    async with _guarded_client(fake) as http:
        res = await CONNECTOR.sync(
            _source(calendar_ids=["primary", "eng@group.calendar.google.com"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert {d.external_id for d in res.docs} == {
        "event:primary:p-0",
        "event:primary:p-1",
        "event:primary:p-2",
        "event:eng@group.calendar.google.com:e-1",
    }
    assert res.baseline_cursor is not None
    decoded = json.loads(res.baseline_cursor)
    assert decoded["calendars"]["primary"]["sync_token"] == "sync-baseline-1"
    assert decoded["calendars"]["eng@group.calendar.google.com"]["sync_token"] == "eng-sync-1"


async def test_full_sync_missing_next_sync_token_fails_typed() -> None:
    fake = FakeGcal()
    fake.full_sync_tokens["primary"] = None
    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert exc_info.value.code == "gcal_api_error"


# --- Incremental syncToken replay & deletions --------------------------------


async def test_incremental_sync_handles_upserts_cancelled_deletions_and_pagination() -> None:
    fake = FakeGcal()
    initial_hash = acl_fingerprint(fake.acls["primary"])
    start_cursor = json.dumps(
        {"v": 1, "calendars": {"primary": {"sync_token": "tok-1", "acl_hash": initial_hash}}}
    )
    fake.delta_pages[("primary", "tok-1", None)] = {
        "summary": "Alice Primary",
        "items": [
            {
                "id": "evt-updated",
                "status": "confirmed",
                "summary": "Updated Title",
                "start": {"dateTime": "2026-07-21T10:00:00Z"},
                "end": {"dateTime": "2026-07-21T11:00:00Z"},
                "updated": "2026-07-19T08:00:00Z",
                "attendees": [{"email": "bob@acme.test", "responseStatus": "accepted"}],
            }
        ],
        "nextPageToken": "pg-2",
    }
    fake.delta_pages[("primary", "tok-1", "pg-2")] = {
        "summary": "Alice Primary",
        "items": [{"id": "evt-removed", "status": "cancelled"}],
        "nextSyncToken": "tok-2",
    }

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), start_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 2
    assert pages[0].integrity is PageIntegrity.COMPLETE
    assert [d.external_id for d in pages[0].upserts] == ["event:primary:evt-updated"]
    assert pages[0].deleted_external_ids == frozenset()
    p0_cursor = json.loads(pages[0].next_cursor)
    assert p0_cursor["calendars"]["primary"]["page_token"] == "pg-2"
    assert p0_cursor["calendars"]["primary"]["sync_token"] == "tok-1"

    assert pages[1].integrity is PageIntegrity.COMPLETE
    assert pages[1].upserts == ()
    assert pages[1].deleted_external_ids == frozenset({"event:primary:evt-removed"})
    p1_cursor = json.loads(pages[1].next_cursor)
    assert "page_token" not in p1_cursor["calendars"]["primary"]
    assert p1_cursor["calendars"]["primary"]["sync_token"] == "tok-2"


async def test_incremental_sync_http_410_raises_cursor_expired_before_yielding() -> None:
    fake = FakeGcal()
    fake.expired_tokens.add("tok-gone")
    cursor = json.dumps(
        {
            "v": 1,
            "calendars": {
                "primary": {
                    "sync_token": "tok-gone",
                    "acl_hash": acl_fingerprint(fake.acls["primary"]),
                }
            },
        }
    )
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
        "",
        "not-json",
        '{"v": 99, "calendars": {}}',
        '{"v": 1, "calendars": {}}',
        '{"v": 1, "calendars": {"primary": {"sync_token": "", "acl_hash": "x"}}}',
        '{"v": 1, "calendars": {"primary": {"sync_token": "tok", "acl_hash": 123}}}',
    ],
)
async def test_incremental_sync_rejects_malformed_cursor_as_expired(bad_cursor: str) -> None:
    fake = FakeGcal()
    async with _guarded_client(fake) as http:
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(), bad_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                )
            )


async def test_incremental_sync_retries_429_and_succeeds() -> None:
    fake = FakeGcal()
    fake.rate_limit_remaining = 2
    cursor = json.dumps(
        {
            "v": 1,
            "calendars": {
                "primary": {
                    "sync_token": "tok-1",
                    "acl_hash": acl_fingerprint(fake.acls["primary"]),
                }
            },
        }
    )
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.COMPLETE


async def test_incremental_sync_exhausted_429_raises_rate_limited() -> None:
    fake = FakeGcal()
    fake.rate_limit_remaining = 10
    cursor = json.dumps(
        {
            "v": 1,
            "calendars": {
                "primary": {
                    "sync_token": "tok-1",
                    "acl_hash": acl_fingerprint(fake.acls["primary"]),
                }
            },
        }
    )
    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                )
            )
    assert exc_info.value.code == "gcal_rate_limited"


# --- Calendar ACL cascade & fail-closed integrity ----------------------------


async def test_calendar_acl_change_emits_stale_scope_and_refreshes_events() -> None:
    fake = FakeGcal()
    fake.acls["primary"] = [
        {"scope": {"type": "user", "value": "alice@acme.test"}, "role": "owner"},
        {"scope": {"type": "user", "value": "bob@acme.test"}, "role": "reader"},
    ]
    fake.add_event("primary", "evt-1", summary="Sprint Planning")

    async with _guarded_client(fake) as http:
        full = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert full.baseline_cursor is not None
        assert full.docs[0].acl is not None
        assert full.docs[0].acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

        # Revoke Bob's calendar reader role; Google's events delta stays empty.
        fake.acls["primary"] = [
            {"scope": {"type": "user", "value": "alice@acme.test"}, "role": "owner"},
        ]
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), full.baseline_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.COMPLETE
    assert pages[0].stale_scope_ids == frozenset({"calendar:primary"})
    assert len(pages[0].upserts) == 1
    refreshed = pages[0].upserts[0]
    assert refreshed.acl is not None
    assert refreshed.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert f"user:{BOB_ID}" not in refreshed.acl.principals


async def test_calendar_acl_fetch_failure_fails_page_closed() -> None:
    fake = FakeGcal()
    fake.fail_acl_for.add("primary")
    old_hash = acl_fingerprint(fake.acls["primary"])
    cursor = json.dumps(
        {"v": 1, "calendars": {"primary": {"sync_token": "tok-1", "acl_hash": old_hash}}}
    )
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert pages[0].stale_scope_ids == frozenset({"calendar:primary"})
    assert json.loads(pages[0].next_cursor)["calendars"]["primary"]["acl_hash"] == old_hash


async def test_cascade_enumeration_failure_and_budget_exhaustion_emit_incomplete() -> None:
    fake = FakeGcal()
    fake.fail_full_events_for.add("primary")
    cursor = json.dumps(
        {"v": 1, "calendars": {"primary": {"sync_token": "tok-1", "acl_hash": "old-hash"}}}
    )
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "calendar:primary" in pages[0].stale_scope_ids

    # Budget exhaustion
    fake2 = FakeGcal()
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake2.add_event("primary", f"evt-{idx}", summary=f"Event {idx}")
    async with _guarded_client(fake2) as http:
        pages2 = await _drain(
            CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert pages2[0].integrity is PageIntegrity.INCOMPLETE
    assert "calendar:primary" in pages2[0].stale_scope_ids


# --- Private event & INV-1 / INV-2 negative ACL tests ------------------------


def test_private_event_restricts_to_owner_and_explicit_attendees_only() -> None:
    raw: dict[str, object] = {
        "calendar_acl": [
            {"scope": {"type": "user", "value": "alice@acme.test"}, "role": "owner"},
            {"scope": {"type": "user", "value": "bob@acme.test"}, "role": "reader"},
            {"scope": {"type": "user", "value": "carol@acme.test"}, "role": "writer"},
            {"scope": {"type": "default"}, "role": "reader"},
        ],
        "visibility": "private",
        "organizer": {"email": "alice@acme.test"},
        "attendees": [{"email": "carol@acme.test", "responseStatus": "accepted"}],
    }
    principals = CONNECTOR.map_acl(raw, DEFAULT_CTX)
    assert principals == frozenset({f"user:{ALICE_ID}", f"user:{CAROL_ID}"})
    # Bob (calendar reader) and tenant (public default) MUST NOT see private event.
    assert f"user:{BOB_ID}" not in principals
    assert "tenant" not in principals


def test_confidential_event_restricts_like_private() -> None:
    raw: dict[str, object] = {
        "calendar_acl": [
            {"scope": {"type": "default"}, "role": "reader"},
            {"scope": {"type": "user", "value": "bob@acme.test"}, "role": "reader"},
        ],
        "visibility": "confidential",
        "attendees": [{"email": "alice@acme.test", "responseStatus": "accepted"}],
    }
    assert CONNECTOR.map_acl(raw, DEFAULT_CTX) == frozenset({f"user:{ALICE_ID}"})


def test_cross_tenant_user_receives_no_principal_inv1() -> None:
    tenant_b_ctx = AclMappingContext(
        email_to_user_id={"outsider@tenant-b.test": TENANT_B_USER_ID},
        evaluated_at=DEFAULT_CTX.evaluated_at,
    )
    raw: dict[str, object] = {
        "calendar_acl": [
            {"scope": {"type": "user", "value": "alice@acme.test"}, "role": "owner"},
        ],
        "visibility": "private",
        "attendees": [{"email": "bob@acme.test", "responseStatus": "accepted"}],
    }
    assert CONNECTOR.map_acl(raw, tenant_b_ctx) == frozenset()


def test_unknown_visibility_and_disqualified_entries_fail_closed_inv2() -> None:
    assert (
        CONNECTOR.map_acl(
            {
                "calendar_acl": [
                    {"scope": {"type": "user", "value": "alice@acme.test"}, "role": "owner"}
                ],
                "visibility": "unmodelled_future_visibility",
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )
    assert (
        CONNECTOR.map_acl(
            {
                "calendar_acl": [
                    {
                        "scope": {"type": "user", "value": "alice@acme.test"},
                        "role": "owner",
                        "expirationTime": None,
                    },
                    {
                        "scope": {"type": "user", "value": "bob@acme.test"},
                        "role": "reader",
                        "view": "metadata",
                    },
                ],
                "visibility": "default",
                "attendees": [
                    {"email": "carol@acme.test", "deleted": True},
                    {"email": "alice@acme.test", "resource": True},
                ],
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )


def test_clean_description_strips_html_and_scripts() -> None:
    html = "<div>Hello<script>alert(1)</script><p>Agenda</p><ul><li>Item 1</li></ul></div>"
    cleaned = clean_description(html)
    assert "alert(1)" not in cleaned
    assert "Hello" in cleaned
    assert "Agenda" in cleaned
    assert "- Item 1" in cleaned


def test_gcal_passes_conformance_rules_and_prohibitions() -> None:
    kit.check_protocol_surface(CONNECTOR, expected_name="gcal")
    kit.check_domain_types_only(CONNECTOR)
    kit.check_oauth_spec(CONNECTOR.oauth_spec(), connector_name="gcal")
    kit.check_map_acl_fail_closed(CONNECTOR.map_acl, DEFAULT_CTX, connector_name="gcal")
    check_execution_context_prohibitions(connector_package_path("gcal"))

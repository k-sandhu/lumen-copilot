"""The ``intercom`` subject for the reusable INV-2 ACL kit (issue #1159).

Binds the **real** :func:`app.connectors.intercom.acl.map_acl` and
:meth:`app.connectors.intercom.connector.IntercomConnector.fetch_changes` to the
kit's connector-agnostic contract:

* every required ADR-0019 §2 effective-read case (``REQUIRED_CASE_IDS``) plus
  Intercom-specific fail-closed guards (conversations/tickets/notes rejecting
  public visibility and public grants, unexpanded team inboxes failing closed,
  draft Help Center articles denying all);
* an independent source oracle (``_source_admits``) written from Intercom's
  semantics so ``mapped ⊆ source`` proves never-escalate;
* real cascade probes (``enumeration_failure``, ``budget_exhausted``,
  ``healthy_cascade``) driving ``IntercomConnector.fetch_changes`` through the
  real host-pinned authenticated client.
"""

from __future__ import annotations

import contextlib
import json
import random
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from unittest import mock

import httpx

import app.net.egress as net_egress
from app.connectors.base import AclMappingContext, ConnectorRun, SyncPage
from app.connectors.intercom import CONNECTOR
from app.connectors.intercom.acl import CONTENT_READ_ROLES, map_acl
from app.connectors.intercom.connector import _CASCADE_REFETCH_BUDGET, _encode_cursor
from app.connectors.oauth import build_authenticated_client
from app.domain.entities import Source, SourceStatus

from .subject import AclCase, AclSubject, CascadeProbe

SHARING_DOMAIN = "acme.test"
ALICE = "alice@acme.test"
BOB = "bob@acme.test"
MALLORY = "mallory@acme.test"
GUEST = "guest@partner.test"

_IDS: dict[str, uuid.UUID] = {
    ALICE: uuid.UUID("66666666-6666-4666-8666-666666666661"),
    BOB: uuid.UUID("66666666-6666-4666-8666-666666666662"),
    MALLORY: uuid.UUID("66666666-6666-4666-8666-666666666663"),
    GUEST: uuid.UUID("66666666-6666-4666-8666-666666666664"),
}
_ATTESTED = {ALICE: _IDS[ALICE], BOB: _IDS[BOB]}

CONTEXT = AclMappingContext(
    email_to_user_id=dict(_ATTESTED),
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


def _raw(
    *grants: Mapping[str, object],
    visibility: str = "restricted",
    resource_type: str = "conversation",
    archived: bool = False,
    draft: bool = False,
    direct_only: bool = False,
    unexpanded: bool = False,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "visibility": visibility,
        "resource_type": resource_type,
        "archived": archived,
        "draft": draft,
        "direct_only": direct_only,
        "unexpanded": unexpanded,
        "grants": list(grants),
    }
    return payload


def _user(email: str, **overrides: object) -> dict[str, object]:
    grant: dict[str, object] = {
        "type": "user",
        "role": "teammate",
        "email": email,
        "active": True,
        "origin": "direct",
    }
    grant.update(overrides)
    return grant


# --- independent Intercom source oracle --------------------------------------


def _grant_readable_at_source(grant: Mapping[str, object]) -> bool:
    if grant.get("active") is not True:
        return False
    if grant.get("revoked") or grant.get("deleted") or grant.get("archived"):
        return False
    for key in ("expiresAt", "expirationTime"):
        expires = grant.get(key)
        if isinstance(expires, str) and expires:
            try:
                if datetime.fromisoformat(expires.replace("Z", "+00:00")) <= CONTEXT.evaluated_at:
                    return False
            except ValueError:
                return False
    if grant.get("scope") == "metadata" or grant.get("view") == "metadata":
        return False
    role = grant.get("role")
    return not (isinstance(role, str) and role in {"", "none"})


def _grant_principals(grant: Mapping[str, object], *, allow_public: bool) -> set[str]:
    kind = grant.get("type")
    if kind == "user":
        email = grant.get("email")
        uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
        return {f"user:{uid}"} if uid is not None else set()
    if kind == "public":
        if not allow_public:
            return set()
        return {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
    if kind == "domain":
        domain = grant.get("domain")
        if not isinstance(domain, str):
            return set()
        return {
            f"user:{uid}"
            for email, uid in _IDS.items()
            if email.rsplit("@", 1)[-1] == domain.casefold()
        }
    if kind in {"team", "group"}:
        members = grant.get("_members")
        if not isinstance(members, list):
            return set()
        found = (_IDS.get(str(m).casefold()) for m in members)
        return {f"user:{uid}" for uid in found if uid is not None}
    return set()


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    visibility = raw.get("visibility")
    resource_type = raw.get("resource_type")
    if visibility not in {"public", "restricted"}:
        return frozenset()
    if resource_type not in {"article", "conversation", "ticket", "note"}:
        return frozenset()
    if resource_type != "article" and visibility == "public":
        return frozenset()
    if raw.get("archived") or raw.get("deleted") or raw.get("draft"):
        return frozenset()
    if raw.get("unexpanded"):
        return frozenset()
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()
    allow_public = visibility == "public" and resource_type == "article"
    direct_only = raw.get("direct_only") is True
    allowed: set[str] = set()
    for grant in grants:
        if not isinstance(grant, Mapping):
            continue
        if direct_only and grant.get("origin") == "inherited":
            continue
        if not _grant_readable_at_source(grant):
            continue
        allowed |= _grant_principals(grant, allow_public=allow_public)
    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "outsider@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "billing_only", "none", "")
_TYPES = ("user", "public", "team", "group", "domain", "contact")
_RESOURCES = ("article", "conversation", "ticket", "note")
_VISIBILITIES = ("public", "restricted")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_SCOPES = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    resource_type = rng.choice(_RESOURCES)
    visibility = rng.choice(_VISIBILITIES)
    grants: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_TYPES)
        grant: dict[str, object] = {
            "type": kind,
            "role": rng.choice(_ROLES),
            "active": rng.random() < 0.8,
        }
        if kind == "user":
            grant["email"] = rng.choice(_EMAILS)
        elif kind == "domain":
            grant["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind in {"team", "group"}:
            grant["team_id"] = "team-support"
            grant["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.2:
            grant["revoked"] = rng.choice((True, False))
        if rng.random() < 0.25:
            grant["expiresAt"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.25:
            grant["scope"] = rng.choice(_SCOPES)
        if rng.random() < 0.4:
            grant["origin"] = rng.choice(("direct", "inherited"))
        grants.append(grant)
    return _raw(
        *grants,
        visibility=visibility,
        resource_type=resource_type,
        archived=rng.random() < 0.1,
        draft=rng.random() < 0.1,
        direct_only=rng.random() < 0.35,
        unexpanded=rng.random() < 0.15,
    )


# --- required & Intercom-specific cases --------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE), visibility="restricted", resource_type="conversation"),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="an attested active team-inbox teammate matched by case-folded email",
    ),
    AclCase(
        id="public",
        raw=_raw(
            {"type": "public", "role": "viewer", "active": True, "origin": "direct"},
            visibility="public",
            resource_type="article",
        ),
        admits=frozenset({"tenant"}),
        why="a published public Intercom Help Center article admits every tenant member",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(visibility="restricted", resource_type="conversation"),
        admits=frozenset(),
        why="a restricted conversation with no teammate grants admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(
            {"type": "team", "role": "teammate", "active": True, "team_id": "team-1"},
            visibility="restricted",
            resource_type="conversation",
        ),
        admits=frozenset(),
        why="unexpanded Intercom teams/groups grant nobody in v1",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(
            {"type": "domain", "role": "viewer", "active": True, "domain": SHARING_DOMAIN},
            visibility="public",
            resource_type="article",
        ),
        admits=frozenset(),
        why="no verified workspace<->tenant domain binding; guests outside domain must be denied",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user(MALLORY), visibility="restricted", resource_type="conversation"),
        admits=frozenset(),
        why="an unattested teammate email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user(ALICE, active=False), visibility="restricted", resource_type="conversation"),
        admits=frozenset(),
        why="an inactive or non-inbox-seat teammate grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(
            _user(ALICE, expiresAt="2099-01-01T00:00:00Z"),
            visibility="restricted",
            resource_type="conversation",
        ),
        admits=frozenset(),
        why="any expiresAt present denies (no time-boxed grants in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(
            _user(ALICE, scope="metadata"), visibility="restricted", resource_type="conversation"
        ),
        admits=frozenset(),
        why="metadata-only scope never grants content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(
            _user(ALICE, role="billing_only"),
            visibility="restricted",
            resource_type="conversation",
        ),
        admits=frozenset(),
        why="an unmodelled Intercom role denies",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw(
            {"type": "contact", "role": "viewer", "active": True},
            visibility="restricted",
            resource_type="conversation",
        ),
        admits=frozenset(),
        why="an unmodelled principal type (contact/lead) denies",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(
            _user(ALICE, origin="inherited"),
            visibility="restricted",
            resource_type="note",
            direct_only=True,
        ),
        admits=frozenset(),
        why="direct_only ignores inherited entries on restricted internal notes",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user(ALICE, origin="direct"),
            _user(BOB, origin="inherited"),
            visibility="restricted",
            resource_type="note",
            direct_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="limited-access direct_only admits only direct principals",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="missing visibility/resource_type/grants payload fails closed",
    ),
    # --- extra Intercom-specific fail-closed cases ---------------------------
    AclCase(
        id="conversation_rejects_public_visibility",
        raw=_raw(
            {"type": "public", "role": "viewer", "active": True},
            visibility="public",
            resource_type="conversation",
        ),
        admits=frozenset(),
        why="conversations can never be public (fail closed)",
    ),
    AclCase(
        id="ticket_rejects_public_grant",
        raw=_raw(
            {"type": "public", "role": "viewer", "active": True},
            visibility="restricted",
            resource_type="ticket",
        ),
        admits=frozenset(),
        why="tickets reject public grants (fail closed)",
    ),
    AclCase(
        id="note_rejects_public_grant",
        raw=_raw(
            {"type": "public", "role": "viewer", "active": True},
            visibility="restricted",
            resource_type="note",
        ),
        admits=frozenset(),
        why="internal notes reject public grants (fail closed)",
    ),
    AclCase(
        id="unexpanded_team_inbox_fails_closed",
        raw=_raw(
            _user(ALICE),
            visibility="restricted",
            resource_type="conversation",
            unexpanded=True,
        ),
        admits=frozenset(),
        why="unexpanded team inbox fails closed even if stale entries are present",
    ),
    AclCase(
        id="draft_article_grants_nobody",
        raw=_raw(
            {"type": "public", "role": "viewer", "active": True},
            visibility="public",
            resource_type="article",
            draft=True,
        ),
        admits=frozenset(),
        why="unpublished draft Help Center article grants nobody",
    ),
    AclCase(
        id="case_folded_email",
        raw=_raw(_user("ALICE@Acme.TEST"), visibility="restricted", resource_type="conversation"),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="email matching is case-folded",
    ),
    *[
        AclCase(
            id=f"content_read_role:{role}",
            raw=_raw(
                _user(ALICE, role=role), visibility="restricted", resource_type="conversation"
            ),
            admits=frozenset({f"user:{_IDS[ALICE]}"}),
            why=f"{role} is in Intercom's content-read role set",
        )
        for role in sorted(CONTENT_READ_ROLES)
    ],
)


# --- real cascade probes driving IntercomConnector.fetch_changes -------------


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "34.197.76.213"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _intercom_source() -> Source:
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="intercom",
        config={
            "app_id": "acme123",
            "include_conversations": True,
            "include_tickets": False,
            "include_articles": False,
        },
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


def _sample_conversation(idx: int) -> dict[str, Any]:
    return {
        "id": f"conv-{idx}",
        "title": f"Support thread {idx}",
        "state": "open",
        "created_at": 1752830000,
        "updated_at": 1752831000,
        "team_assignee_id": "team-support",
        "admin_assignee_id": "admin-alice",
        "source": {
            "type": "conversation",
            "body": f"<p>Customer question {idx}</p>",
            "author": {"type": "user", "name": "Customer"},
        },
        "conversation_parts": {"conversation_parts": []},
    }


async def _run_probe(
    *,
    team_conversations: list[dict[str, Any]],
    fail_team_search: bool = False,
) -> Sequence[SyncPage]:
    by_id = {str(c["id"]): c for c in team_conversations}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/admins":
            return httpx.Response(
                200,
                json={
                    "admins": [
                        {
                            "id": "admin-alice",
                            "name": "Alice",
                            "email": ALICE,
                            "has_inbox_seat": True,
                        }
                    ]
                },
            )
        if path == "/teams":
            return httpx.Response(
                200,
                json={
                    "teams": [
                        {
                            "id": "team-support",
                            "name": "Support",
                            "admin_ids": ["admin-alice"],
                        }
                    ]
                },
            )
        if path == "/conversations/search":
            body = json.loads(request.content.decode("utf-8"))
            query = body.get("query") if isinstance(body.get("query"), dict) else {}
            if query.get("field") == "team_assignee_id":
                if fail_team_search:
                    return httpx.Response(500, json={"errors": [{"code": "upstream_failed"}]})
                return httpx.Response(200, json={"conversations": team_conversations, "pages": {}})
            return httpx.Response(200, json={"conversations": [], "pages": {}})
        if path.startswith("/conversations/"):
            cid = path.rsplit("/", 1)[1]
            conv = by_id.get(cid)
            if conv is None:
                return httpx.Response(404, json={"errors": [{"code": "not_found"}]})
            return httpx.Response(200, json=dict(conv))
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    cursor = _encode_cursor(
        updated_at=1752835000,
        team_hashes={"team-support": "stale-prior-hash"},
        article_ids=(),
    )
    with _guard_stubbed():
        client = build_authenticated_client(
            CONNECTOR.oauth_spec(),
            access_token="probe-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(handler),
        )
        try:
            run = ConnectorRun(http=client, acl_context=CONTEXT)
            return [page async for page in CONNECTOR.fetch_changes(_intercom_source(), cursor, run)]
        finally:
            await client.aclose()


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    return await _run_probe(team_conversations=[_sample_conversation(1)], fail_team_search=True)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    convs = [_sample_conversation(i) for i in range(_CASCADE_REFETCH_BUDGET + 1)]
    return await _run_probe(team_conversations=convs, fail_team_search=False)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    return await _run_probe(team_conversations=[_sample_conversation(1)], fail_team_search=False)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="descendant conversation search for a changed Intercom team inbox fails",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed Intercom team inbox has more descendants than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, enumerable team-inbox cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

SUBJECT = AclSubject(
    name="intercom",
    declared_map_acl=map_acl,
    context=CONTEXT,
    tenant_users=dict(_IDS),
    attested_email=ALICE,
    attested_user_id=_IDS[ALICE],
    unattested_email=MALLORY,
    guest_email=GUEST,
    sharing_domain=SHARING_DOMAIN,
    cases=_CASES,
    source_admits=_source_admits,
    generate=_generate,
    single_user_acl=lambda email: _raw(
        _user(email), visibility="restricted", resource_type="conversation"
    ),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "PROBES", "SHARING_DOMAIN", "SUBJECT"]

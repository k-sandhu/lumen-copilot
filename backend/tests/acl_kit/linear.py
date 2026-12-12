"""The ``linear`` subject for the reusable INV-2 ACL kit (issue #1150).

Binds the **real** :func:`app.connectors.linear.acl.map_acl` and
:meth:`app.connectors.linear.connector.LinearConnector.fetch_changes` to the
kit's connector-agnostic contract:

* every required ADR-0019 §2 effective-read case (``REQUIRED_CASE_IDS``) plus
  Linear-specific fail-closed guards (private team ignoring public grant,
  archived team, missing ``private`` flag);
* an independent source oracle (``_source_admits``) written from Linear's
  semantics so ``mapped ⊆ source`` proves never-escalate;
* real cascade probes (``enumeration_failure``, ``budget_exhausted``,
  ``healthy_cascade``) driving ``LinearConnector.fetch_changes`` through the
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
from app.connectors.linear import CONNECTOR
from app.connectors.linear.acl import CONTENT_READ_ROLES, map_acl
from app.connectors.linear.connector import _CASCADE_REFETCH_BUDGET
from app.connectors.oauth import build_authenticated_client
from app.domain.entities import Source, SourceStatus

from .subject import AclCase, AclSubject, CascadeProbe

SHARING_DOMAIN = "acme.test"
ALICE = "alice@acme.test"
BOB = "bob@acme.test"
MALLORY = "mallory@acme.test"
GUEST = "guest@partner.test"

_IDS: dict[str, uuid.UUID] = {
    ALICE: uuid.UUID("55555555-5555-4555-8555-555555555551"),
    BOB: uuid.UUID("55555555-5555-4555-8555-555555555552"),
    MALLORY: uuid.UUID("55555555-5555-4555-8555-555555555553"),
    GUEST: uuid.UUID("55555555-5555-4555-8555-555555555554"),
}
_ATTESTED = {ALICE: _IDS[ALICE], BOB: _IDS[BOB]}

CONTEXT = AclMappingContext(
    email_to_user_id=dict(_ATTESTED),
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


def _raw(
    *grants: Mapping[str, object],
    private: bool = True,
    archived: bool = False,
    direct_only: bool = False,
) -> dict[str, object]:
    return {
        "private": private,
        "archived": archived,
        "direct_only": direct_only,
        "grants": list(grants),
    }


def _user(email: str, **overrides: object) -> dict[str, object]:
    grant: dict[str, object] = {
        "type": "user",
        "role": "member",
        "email": email,
        "active": True,
        "origin": "direct",
    }
    grant.update(overrides)
    return grant


# --- independent source oracle -----------------------------------------------


def _grant_readable_at_source(grant: Mapping[str, object]) -> bool:
    if grant.get("active") is not True:
        return False
    if grant.get("revoked") or grant.get("deleted") or grant.get("archived"):
        return False
    expires = grant.get("expiresAt")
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


def _grant_principals(grant: Mapping[str, object], *, is_private: bool) -> set[str]:
    kind = grant.get("type")
    if kind == "user":
        email = grant.get("email")
        uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
        return {f"user:{uid}"} if uid is not None else set()
    if kind == "public":
        if is_private:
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
    if kind == "group":
        members = grant.get("_members")
        if not isinstance(members, list):
            return set()
        found = (_IDS.get(str(m).casefold()) for m in members)
        return {f"user:{uid}" for uid in found if uid is not None}
    return set()


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    is_private = raw.get("private")
    if not isinstance(is_private, bool):
        return frozenset()
    if raw.get("archived"):
        return frozenset()
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()
    direct_only = raw.get("direct_only") is True
    allowed: set[str] = set()
    for grant in grants:
        if not isinstance(grant, Mapping):
            continue
        if direct_only and grant.get("origin") == "inherited":
            continue
        if not _grant_readable_at_source(grant):
            continue
        allowed |= _grant_principals(grant, is_private=is_private)
    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "outsider@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "billing_only", "none", "")
_TYPES = ("user", "public", "domain", "group", "bot_app")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_SCOPES = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    is_private = rng.random() < 0.65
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
        elif kind == "group":
            grant["group_id"] = "grp-1"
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
        private=is_private,
        archived=rng.random() < 0.1,
        direct_only=rng.random() < 0.35,
    )


# --- cases -------------------------------------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE), private=True),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="an attested active private-team member matched by case-folded email",
    ),
    AclCase(
        id="public",
        raw=_raw(
            {"type": "public", "role": "viewer", "active": True, "origin": "direct"}, private=False
        ),
        admits=frozenset({"tenant"}),
        why="a public Linear team admits every tenant member",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(private=True),
        admits=frozenset(),
        why="a private Linear team with no members admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(
            {"type": "group", "role": "member", "active": True, "group_id": "g-1"}, private=True
        ),
        admits=frozenset(),
        why="unexpanded external groups grant nobody in v1",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(
            {"type": "domain", "role": "viewer", "active": True, "domain": SHARING_DOMAIN},
            private=False,
        ),
        admits=frozenset(),
        why="no verified workspace<->tenant domain binding; guests outside domain must be denied",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user(MALLORY), private=True),
        admits=frozenset(),
        why="an unattested member email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user(ALICE, active=False), private=True),
        admits=frozenset(),
        why="an inactive/deactivated Linear team member grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user(ALICE, expiresAt="2099-01-01T00:00:00Z"), private=True),
        admits=frozenset(),
        why="any expiresAt present denies (no time-boxed grants in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user(ALICE, scope="metadata"), private=True),
        admits=frozenset(),
        why="metadata-only scope never grants content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, role="billing_only"), private=True),
        admits=frozenset(),
        why="an unmodelled Linear role denies",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "bot_app", "role": "member", "active": True}, private=True),
        admits=frozenset(),
        why="an unmodelled principal type denies",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_user(ALICE, origin="inherited"), private=True, direct_only=True),
        admits=frozenset(),
        why="direct_only ignores inherited entries",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user(ALICE, origin="direct"),
            _user(BOB, origin="inherited"),
            private=True,
            direct_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="limited-access direct_only admits only direct principals",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="missing private/grants payload fails closed (never defaults to public)",
    ),
    # --- extra Linear-specific fail-closed cases ------------------------------
    AclCase(
        id="private_team_ignores_public_grant",
        raw=_raw({"type": "public", "role": "viewer", "active": True}, private=True),
        admits=frozenset(),
        why="a private team rejects any public grant (fail closed)",
    ),
    AclCase(
        id="archived_team_grants_nobody",
        raw=_raw(
            {"type": "public", "role": "viewer", "active": True}, private=False, archived=True
        ),
        admits=frozenset(),
        why="an archived team grants nobody",
    ),
    AclCase(
        id="case_folded_email",
        raw=_raw(_user("ALICE@Acme.TEST"), private=True),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="email matching is case-folded",
    ),
    *[
        AclCase(
            id=f"content_read_role:{role}",
            raw=_raw(_user(ALICE, role=role), private=True),
            admits=frozenset({f"user:{_IDS[ALICE]}"}),
            why=f"{role} is in Linear's content-read role set",
        )
        for role in sorted(CONTENT_READ_ROLES)
    ],
)


# --- real cascade probes driving LinearConnector.fetch_changes ---------------


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "104.18.32.7"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _linear_source() -> Source:
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="linear",
        config={"include_projects": True, "include_cycles": True, "include_comments": True},
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


async def _run_probe(
    *,
    team_issues: list[dict[str, Any]],
    fail_team_issues: bool = False,
) -> Sequence[SyncPage]:
    team_node: dict[str, Any] = {
        "id": "team-sec",
        "key": "SEC",
        "name": "Security",
        "description": "Private security team",
        "private": True,
        "archivedAt": None,
        "updatedAt": "2026-07-20T11:30:00Z",
        "members": {
            "nodes": [{"id": "u1", "email": ALICE, "active": True, "admin": False}],
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        query = str(body.get("query", ""))
        variables = body.get("variables") or {}
        flt = variables.get("filter") if isinstance(variables, dict) else None
        if "query Teams" in query:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "teams": {
                            "nodes": [team_node],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                },
            )
        if "query Issues" in query:
            is_team_cascade = isinstance(flt, dict) and "team" in flt
            if is_team_cascade:
                if fail_team_issues:
                    return httpx.Response(500, json={"error": "upstream failed"})
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "issues": {
                                "nodes": team_issues,
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            }
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "issues": {
                            "nodes": [],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                },
            )
        for field in ("projects", "cycles", "comments"):
            if f"query {field.capitalize()}" in query:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            field: {
                                "nodes": [],
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            }
                        }
                    },
                )
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    with _guard_stubbed():
        client = build_authenticated_client(
            CONNECTOR.oauth_spec(),
            access_token="probe-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(handler),
        )
        try:
            run = ConnectorRun(http=client, acl_context=CONTEXT)
            return [
                page
                async for page in CONNECTOR.fetch_changes(
                    _linear_source(), "linear-v1:2026-07-20T11:00:00Z", run
                )
            ]
        finally:
            await client.aclose()


def _sample_issue(idx: int) -> dict[str, Any]:
    return {
        "id": f"iss-{idx}",
        "identifier": f"SEC-{idx}",
        "title": f"Security issue {idx}",
        "description": "Details",
        "url": f"https://linear.app/acme/issue/SEC-{idx}",
        "updatedAt": "2026-07-20T10:00:00Z",
        "archivedAt": None,
        "trashed": False,
        "team": {"id": "team-sec", "key": "SEC", "name": "Security", "private": True},
        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
    }


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    return await _run_probe(team_issues=[_sample_issue(1)], fail_team_issues=True)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    issues = [_sample_issue(i) for i in range(_CASCADE_REFETCH_BUDGET + 1)]
    return await _run_probe(team_issues=issues, fail_team_issues=False)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    return await _run_probe(team_issues=[_sample_issue(1)], fail_team_issues=False)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="descendant issue listing for a changed Linear team fails",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed Linear team has more descendants than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, enumerable team cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

SUBJECT = AclSubject(
    name="linear",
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
    single_user_acl=lambda email: _raw(_user(email), private=True),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "PROBES", "SHARING_DOMAIN", "SUBJECT"]

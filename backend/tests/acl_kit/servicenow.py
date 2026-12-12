"""The ``servicenow`` subject for the reusable INV-2 ACL kit (issue #1158).

Binds the **real** :func:`app.connectors.servicenow.acl.map_acl` and
:meth:`app.connectors.servicenow.connector.ServiceNowConnector.fetch_changes`
to the kit's connector-agnostic contract:

* every required ADR-0019 §2 effective-read case (``REQUIRED_CASE_IDS``) plus
  ServiceNow-specific fail-closed guards (``cannot_read_user_criteria``,
  scripted/advanced criteria, unexpanded ``match_all`` criteria, incident and
  change-request rejection of ``public`` grants, unexpanded ``assignment_group``
  and ServiceNow ``role`` entries);
* an independent source oracle (``_source_admits``) written from ServiceNow's
  semantics so ``mapped ⊆ source`` proves never-escalate;
* real cascade probes (``enumeration_failure``, ``budget_exhausted``,
  ``healthy_cascade``) driving ``ServiceNowConnector.fetch_changes`` through
  the real host-pinned authenticated client.
"""

from __future__ import annotations

import contextlib
import random
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from unittest import mock

import httpx

import app.net.egress as net_egress
from app.connectors.base import AclMappingContext, ConnectorRun, SyncPage
from app.connectors.oauth import build_authenticated_client
from app.connectors.servicenow import CONNECTOR
from app.connectors.servicenow.acl import (
    CHANGE_READ_ROLES,
    INCIDENT_READ_ROLES,
    KB_READ_ROLES,
    RECORD_TYPES,
    map_acl,
)
from app.connectors.servicenow.connector import _CASCADE_REFETCH_BUDGET, DEFAULT_INSTANCE_HOST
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
    record_type: str = "kb_knowledge",
    active: bool = True,
    direct_only: bool = False,
    cannot_read: Sequence[Mapping[str, object]] = (),
    unexpanded_required_criteria: bool = False,
) -> dict[str, object]:
    return {
        "record_type": record_type,
        "active": active,
        "direct_only": direct_only,
        "unexpanded_required_criteria": unexpanded_required_criteria,
        "grants": list(grants),
        "cannot_read": list(cannot_read),
    }


def _user(
    email: str,
    *,
    role: str = "reader",
    origin: str = "direct",
    **overrides: object,
) -> dict[str, object]:
    grant: dict[str, object] = {
        "type": "user",
        "role": role,
        "email": email,
        "active": True,
        "origin": origin,
    }
    grant.update(overrides)
    return grant


# --- independent ServiceNow source oracle ------------------------------------


def _grant_readable_at_source(grant: Mapping[str, object]) -> bool:
    if grant.get("active") is not True:
        return False
    if grant.get("deleted") or grant.get("revoked") or grant.get("archived"):
        return False
    for key in ("expiration_time", "expirationTime", "expires_at"):
        expires = grant.get(key)
        if isinstance(expires, str) and expires:
            try:
                if datetime.fromisoformat(expires.replace("Z", "+00:00")) <= CONTEXT.evaluated_at:
                    return False
            except ValueError:
                return False
    if grant.get("view") == "metadata" or grant.get("scope") == "metadata":
        return False
    role = grant.get("role")
    return not (isinstance(role, str) and role in {"", "none"})


def _grant_principals(grant: Mapping[str, object], *, record_type: str) -> set[str]:
    kind = grant.get("type")
    if kind == "user":
        email = grant.get("email")
        uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
        return {f"user:{uid}"} if uid is not None else set()
    if kind == "public":
        if record_type != "kb_knowledge":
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
    if kind in {"group", "role"}:
        members = grant.get("_members")
        if not isinstance(members, list):
            return set()
        found = (_IDS.get(str(m).casefold()) for m in members)
        return {f"user:{uid}" for uid in found if uid is not None}
    return set()


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    record_type = raw.get("record_type")
    if not isinstance(record_type, str) or record_type not in RECORD_TYPES:
        return frozenset()
    if raw.get("active") is not True:
        return frozenset()
    if raw.get("unexpanded_required_criteria"):
        return frozenset()
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()
    cannot_read = raw.get("cannot_read", [])
    if not isinstance(cannot_read, list):
        return frozenset()

    direct_only = raw.get("direct_only") is True
    allowed: set[str] = set()
    for grant in grants:
        if not isinstance(grant, Mapping):
            continue
        if direct_only and grant.get("origin") != "direct":
            continue
        if not _grant_readable_at_source(grant):
            continue
        allowed |= _grant_principals(grant, record_type=record_type)

    for deny in cannot_read:
        if not isinstance(deny, Mapping):
            return frozenset()
        if deny.get("active") is False:
            continue
        if deny.get("active") is not True:
            return frozenset()
        deny_type = deny.get("type")
        if deny_type == "user":
            email = deny.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.discard(f"user:{uid}")
                allowed.discard("tenant")
        elif deny_type in {"group", "role"}:
            members = deny.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.discard(f"user:{uid}")
                        allowed.discard("tenant")
        elif deny_type == "public":
            return frozenset()

    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "outsider@elsewhere.test")
_RECORD_TYPE_LIST = tuple(sorted(RECORD_TYPES))
_ROLES_BY_TYPE: dict[str, tuple[str, ...]] = {
    "kb_knowledge": (*sorted(KB_READ_ROLES), "unknown_role", "none", ""),
    "incident": (*sorted(INCIDENT_READ_ROLES), "unknown_role", "none", ""),
    "change_request": (*sorted(CHANGE_READ_ROLES), "unknown_role", "none", ""),
}
_TYPES = ("user", "public", "domain", "group", "role", "criteria_advanced")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    record_type = rng.choice(_RECORD_TYPE_LIST)
    roles = _ROLES_BY_TYPE[record_type]
    grants: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_TYPES)
        grant: dict[str, object] = {
            "type": kind,
            "role": rng.choice(roles),
            "active": rng.random() < 0.85,
            "origin": rng.choice(("direct", "inherited")),
        }
        if kind == "user":
            grant["email"] = rng.choice(_EMAILS)
        elif kind == "domain":
            grant["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind in {"group", "role"}:
            grant["group_id"] = "grp-itil"
            grant["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.15:
            grant["deleted"] = rng.choice((True, False))
        if rng.random() < 0.2:
            grant["expiration_time"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            grant["view"] = rng.choice(_VIEWS)
        grants.append(grant)

    cannot_read: list[dict[str, object]] = []
    if rng.random() < 0.25:
        deny_kind = rng.choice(("user", "group", "role", "criteria_advanced"))
        deny: dict[str, object] = {"type": deny_kind, "active": rng.random() < 0.85}
        if deny_kind == "user":
            deny["email"] = rng.choice(_EMAILS)
        elif deny_kind in {"group", "role"}:
            deny["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        cannot_read.append(deny)

    return _raw(
        *grants,
        record_type=record_type,
        active=rng.random() < 0.9,
        direct_only=rng.random() < 0.35,
        cannot_read=cannot_read,
        unexpanded_required_criteria=rng.random() < 0.1,
    )


# --- required & ServiceNow-specific cases ------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE, role="reader"), record_type="kb_knowledge"),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested user listed in KB can_read_user_criteria maps to that user",
    ),
    AclCase(
        id="public",
        raw=_raw(
            {"type": "public", "role": "reader", "active": True, "origin": "inherited"},
            record_type="kb_knowledge",
        ),
        admits=frozenset({"tenant"}),
        why="published KB article in an unrestricted knowledge base maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(record_type="incident"),
        admits=frozenset(),
        why="record with no grants admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(
            {
                "type": "group",
                "role": "assigned_to",
                "group_id": "grp-itil",
                "active": True,
                "origin": "direct",
            },
            record_type="incident",
        ),
        admits=frozenset(),
        why="unexpanded ServiceNow assignment_group grants nobody in v1",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(
            {
                "type": "domain",
                "role": "reader",
                "domain": SHARING_DOMAIN,
                "active": True,
                "origin": "direct",
            },
            record_type="kb_knowledge",
        ),
        admits=frozenset(),
        why="unexpanded org/domain scope grants nobody (guests outside domain denied)",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user(MALLORY, role="caller"), record_type="incident"),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user(ALICE, role="caller", active=False), record_type="incident"),
        admits=frozenset(),
        why="deactivated ServiceNow sys_user grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(
            _user(ALICE, role="reader", expiration_time="2099-01-01T00:00:00Z"),
            record_type="kb_knowledge",
        ),
        admits=frozenset(),
        why="any expiration_time key present denies (no time-boxed grants in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user(ALICE, role="reader", view="metadata"), record_type="kb_knowledge"),
        admits=frozenset(),
        why="metadata-only view never grants content read access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, role="sn_future_role"), record_type="incident"),
        admits=frozenset(),
        why="unmodelled ServiceNow role denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw(
            {"type": "criteria_advanced", "role": "reader", "active": True, "origin": "direct"},
            record_type="kb_knowledge",
        ),
        admits=frozenset(),
        why="scripted/advanced user criteria fails closed to nobody",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(
            _user(ALICE, role="reader", origin="inherited"),
            record_type="kb_knowledge",
            direct_only=True,
        ),
        admits=frozenset(),
        why="article-level can_read criteria suppresses inherited KB-base grants",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user(ALICE, role="reader", origin="direct"),
            _user(BOB, role="reader", origin="inherited"),
            record_type="kb_knowledge",
            direct_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="limited-access KB article admits only direct article criteria principals",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="missing record_type/grants fails closed to nobody",
    ),
    # --- ServiceNow-specific fail-closed invariants --------------------------
    AclCase(
        id="incident_rejects_public_grant",
        raw=_raw(
            {"type": "public", "role": "caller", "active": True, "origin": "direct"},
            record_type="incident",
        ),
        admits=frozenset(),
        why="incidents never admit tenant-wide public grants",
    ),
    AclCase(
        id="change_request_rejects_public_grant",
        raw=_raw(
            {"type": "public", "role": "requested_by", "active": True, "origin": "direct"},
            record_type="change_request",
        ),
        admits=frozenset(),
        why="change requests never admit tenant-wide public grants",
    ),
    AclCase(
        id="cannot_read_excludes_user",
        raw=_raw(
            _user(ALICE, role="reader"),
            _user(BOB, role="reader"),
            record_type="kb_knowledge",
            cannot_read=[{"type": "user", "email": BOB, "active": True}],
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="cannot_read_user_criteria removes Bob while preserving Alice",
    ),
    AclCase(
        id="cannot_read_on_public_kb_fails_closed",
        raw=_raw(
            {"type": "public", "role": "reader", "active": True, "origin": "inherited"},
            record_type="kb_knowledge",
            cannot_read=[{"type": "user", "email": BOB, "active": True}],
        ),
        admits=frozenset(),
        why="cannot subtract one user from tenant principal in v1 — fail closed",
    ),
    AclCase(
        id="cannot_read_group_fails_closed",
        raw=_raw(
            _user(ALICE, role="reader"),
            record_type="kb_knowledge",
            cannot_read=[{"type": "group", "group_id": "grp-deny", "active": True}],
        ),
        admits=frozenset(),
        why="unexpanded group in cannot_read_user_criteria fails closed to nobody",
    ),
    AclCase(
        id="role_only_fails_closed",
        raw=_raw(
            {"type": "role", "role": "itil", "active": True, "origin": "direct"},
            record_type="kb_knowledge",
        ),
        admits=frozenset(),
        why="unexpanded ServiceNow roles grant nobody in v1",
    ),
    AclCase(
        id="inactive_record_grants_nobody",
        raw=_raw(
            {"type": "public", "role": "reader", "active": True, "origin": "inherited"},
            record_type="kb_knowledge",
            active=False,
        ),
        admits=frozenset(),
        why="retired or inactive records grant nobody",
    ),
    AclCase(
        id="unexpanded_required_criteria_fails_closed",
        raw=_raw(
            _user(ALICE, role="reader"),
            record_type="kb_knowledge",
            unexpanded_required_criteria=True,
        ),
        admits=frozenset(),
        why="match_all user criteria with unexpanded dimensions fails closed",
    ),
    AclCase(
        id="incident_caller_and_assigned_to",
        raw=_raw(
            _user(ALICE, role="caller"),
            _user(BOB, role="assigned_to"),
            record_type="incident",
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}", f"user:{_IDS[BOB]}"}),
        why="incident caller and assigned_to both map when attested and active",
    ),
    AclCase(
        id="change_request_requested_by_and_watch_list",
        raw=_raw(
            _user(ALICE, role="requested_by"),
            _user(BOB, role="watch_list"),
            record_type="change_request",
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}", f"user:{_IDS[BOB]}"}),
        why="change request requested_by and watch_list map when attested and active",
    ),
)


# --- real cascade probes driving ServiceNowConnector.fetch_changes -----------


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "199.91.138.10"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _servicenow_source() -> Source:
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="servicenow",
        config={
            "instance_host": DEFAULT_INSTANCE_HOST,
            "tables": ["kb_knowledge"],
            "include_comments": True,
        },
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


def _sample_kb_article(idx: int) -> dict[str, Any]:
    return {
        "sys_id": f"kb-art-{idx}",
        "number": f"KB000{idx:04d}",
        "short_description": f"Runbook {idx}",
        "text": f"<p>ServiceNow runbook body {idx}.</p>",
        "kb_knowledge_base": {"value": "kb-base-sec", "display_value": "Security KB"},
        "workflow_state": "published",
        "active": "true",
        "can_read_user_criteria": "",
        "cannot_read_user_criteria": "",
        "sys_updated_on": "2026-07-20 10:00:00",
    }


async def _run_probe(
    *,
    kb_articles: list[dict[str, Any]],
    fail_descendants: bool = False,
) -> Sequence[SyncPage]:
    kb_base_row: dict[str, Any] = {
        "sys_id": "kb-base-sec",
        "title": "Security KB",
        "active": "true",
        "can_read_user_criteria": "uc-alice",
        "cannot_read_user_criteria": "",
        "sys_updated_on": "2026-07-20 11:30:00",
    }
    uc_row: dict[str, Any] = {
        "sys_id": "uc-alice",
        "name": "Alice Only",
        "active": "true",
        "user": "u-alice",
        "group": "",
        "role": "",
        "company": "",
        "department": "",
        "location": "",
        "match_all": "false",
        "advanced": "false",
        "script": "",
        "sys_updated_on": "2026-07-20 09:00:00",
    }
    alice_row: dict[str, Any] = {
        "sys_id": "u-alice",
        "email": ALICE,
        "user_name": "alice",
        "name": "Alice",
        "active": "true",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = request.url.params.get("sysparm_query", "")
        if path.endswith("/api/now/table/sys_audit_delete"):
            return httpx.Response(200, json={"result": []})
        if path.endswith("/api/now/table/kb_knowledge_base"):
            return httpx.Response(200, json={"result": [kb_base_row]})
        if path.endswith("/api/now/table/user_criteria"):
            if "sys_idIN" in query:
                return httpx.Response(200, json={"result": [uc_row]})
            return httpx.Response(200, json={"result": []})
        if path.endswith("/api/now/table/sys_user"):
            return httpx.Response(200, json={"result": [alice_row]})
        if path.endswith("/api/now/table/kb_knowledge"):
            if "kb_knowledge_base=kb-base-sec" in query:
                if fail_descendants:
                    return httpx.Response(500, json={"error": {"message": "upstream failure"}})
                return httpx.Response(
                    200,
                    json={"result": kb_articles},
                    headers={"X-Total-Count": str(len(kb_articles))},
                )
            return httpx.Response(200, json={"result": []})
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
                    _servicenow_source(),
                    '{"v":1,"since":"2026-07-20T11:00:00Z"}',
                    run,
                )
            ]
        finally:
            await client.aclose()


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    return await _run_probe(kb_articles=[_sample_kb_article(1)], fail_descendants=True)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    articles = [_sample_kb_article(i) for i in range(_CASCADE_REFETCH_BUDGET + 1)]
    return await _run_probe(kb_articles=articles, fail_descendants=False)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    return await _run_probe(kb_articles=[_sample_kb_article(1)], fail_descendants=False)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="descendant KB article listing for a changed ServiceNow knowledge base fails",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed ServiceNow knowledge base has more articles than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, enumerable ServiceNow KB cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

SUBJECT = AclSubject(
    name="servicenow",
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
    single_user_acl=lambda email: _raw(_user(email, role="reader"), record_type="kb_knowledge"),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "PROBES", "SHARING_DOMAIN", "SUBJECT"]

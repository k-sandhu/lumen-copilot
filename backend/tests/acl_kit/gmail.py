"""The ``gmail`` ACL kit subject — binds :func:`app.connectors.gmail.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, Gmail-specific strict
mailbox-owner negatives (delegates, direct-only mailbox enforcement), an
independent source-semantics oracle, a fuzz generator, and the §3 cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.gmail.acl import CONTENT_READ_ROLES, build_mailbox_owner_acl, map_acl

from .gmail_probes import PROBES
from .subject import AclCase, AclSubject

SHARING_DOMAIN = "acme.test"
ALICE = "alice@acme.test"
BOB = "bob@acme.test"
MALLORY = "mallory@acme.test"
GUEST = "guest@partner.test"

_IDS: dict[str, uuid.UUID] = {
    ALICE: uuid.UUID("11111111-1111-4111-8111-111111111111"),
    BOB: uuid.UUID("22222222-2222-4222-8222-222222222222"),
    MALLORY: uuid.UUID("33333333-3333-4333-8333-333333333333"),
    GUEST: uuid.UUID("44444444-4444-4444-8444-444444444444"),
}
_ATTESTED = {ALICE: _IDS[ALICE], BOB: _IDS[BOB]}

CONTEXT = AclMappingContext(
    email_to_user_id=dict(_ATTESTED),
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


def _raw(*grants: Mapping[str, object], direct_only: bool = True) -> dict[str, object]:
    return {"grants": list(grants), "direct_only": direct_only}


def _owner(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "owner",
        "role": "owner",
        "email": email,
        "origin": "direct",
    }
    entry.update(overrides)
    return entry


def _user(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "user",
        "role": "reader",
        "email": email,
        "origin": "direct",
    }
    entry.update(overrides)
    return entry


# --- independent Gmail source oracle -----------------------------------------


def _grant_live(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted"):
        return False
    expires = entry.get("expirationTime")
    if isinstance(expires, str) and expires:
        try:
            if datetime.fromisoformat(expires.replace("Z", "+00:00")) <= CONTEXT.evaluated_at:
                return False
        except ValueError:
            return False
    if entry.get("view") == "metadata":
        return False
    role = entry.get("role")
    if isinstance(role, str) and role in {"", "none"}:
        return False
    return True


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent permissive oracle for Gmail mailbox ACLs."""
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()
    direct_only = raw.get("direct_only") is True
    allowed: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and entry.get("origin") == "inherited":
            continue
        if not _grant_live(entry):
            continue
        kind = entry.get("type")
        if kind in {"owner", "user", "delegate"}:
            email = entry.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
        elif kind == "anyone" and not direct_only:
            allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        elif kind == "domain":
            domain = entry.get("domain")
            if isinstance(domain, str):
                allowed |= {
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == domain.casefold()
                }
        elif kind == "group":
            members = entry.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "stranger@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "send_as", "none", "")
_TYPES = ("owner", "user", "delegate", "anyone", "domain", "group", "futureType")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    grants: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_TYPES)
        entry: dict[str, object] = {
            "type": kind,
            "role": rng.choice(_ROLES),
            "origin": rng.choice(("direct", "inherited")),
        }
        if kind in {"owner", "user", "delegate"}:
            entry["email"] = rng.choice(_EMAILS)
        elif kind == "domain":
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind == "group":
            entry["email"] = "eng@acme.test"
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.25:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.25:
            entry["expirationTime"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.25:
            entry["view"] = rng.choice(_VIEWS)
        grants.append(entry)
    return _raw(*grants, direct_only=rng.random() < 0.5)


# --- required & Gmail-specific cases -----------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=build_mailbox_owner_acl(ALICE),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested mailbox owner matched by case-folded email",
    ),
    AclCase(
        id="public",
        raw=_raw({"type": "anyone", "role": "reader", "origin": "direct"}, direct_only=False),
        admits=frozenset({"tenant"}),
        why="explicitly public non-personal archive maps to tenant principal",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="empty mailbox grants admit nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw({"type": "group", "role": "reader", "email": "eng@acme.test", "origin": "direct"}),
        admits=frozenset(),
        why="groups/distribution lists are unexpanded in v1 — fail closed",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(
            {"type": "domain", "role": "reader", "domain": SHARING_DOMAIN, "origin": "direct"}
        ),
        admits=frozenset(),
        why="no verified domain binding in v1; tenant may hold outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=build_mailbox_owner_acl(MALLORY),
        admits=frozenset(),
        why="unattested mailbox owner fails closed to nobody",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_owner(ALICE, deleted=True)),
        admits=frozenset(),
        why="revoked/deleted mailbox grant admits nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_owner(ALICE, expirationTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expirationTime key denies (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_owner(ALICE, view="metadata")),
        admits=frozenset(),
        why="metadata-only view never grants email body access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_owner(ALICE, role="send_as")),
        admits=frozenset(),
        why="non-content-read or unknown role denies",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "futureType", "role": "reader", "origin": "direct"}),
        admits=frozenset(),
        why="unmodelled grant type denies",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_owner(ALICE, origin="inherited"), direct_only=True),
        admits=frozenset(),
        why="direct_only personal mailbox ignores inherited grants",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _owner(ALICE, origin="direct"),
            _user(BOB, origin="inherited"),
            direct_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="strict personal mailbox admits only direct mailbox owner, never inherited principals",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent grants payload fails closed to nobody",
    ),
    # Gmail-specific extra negatives
    AclCase(
        id="delegate_denied_in_v1",
        raw=_raw({"type": "delegate", "role": "reader", "email": BOB, "origin": "direct"}),
        admits=frozenset(),
        why="mailbox delegates are not expanded in v1 — fail closed",
    ),
    AclCase(
        id="anyone_denied_in_direct_mailbox_mode",
        raw=_raw({"type": "anyone", "role": "reader", "origin": "direct"}, direct_only=True),
        admits=frozenset(),
        why="personal mailbox direct_only mode never widens to tenant",
    ),
    AclCase(
        id="case_folded_owner_email",
        raw=build_mailbox_owner_acl("ALICE@Acme.TEST"),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="mailbox owner email matching is case-folded",
    ),
    *[
        AclCase(
            id=f"content_read_role:{role}",
            raw=_raw(_owner(ALICE, role=role)),
            admits=frozenset({f"user:{_IDS[ALICE]}"}),
            why=f"{role} is in Gmail CONTENT_READ_ROLES and admits on its own",
        )
        for role in sorted(CONTENT_READ_ROLES)
    ],
)

SUBJECT = AclSubject(
    name="gmail",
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
    single_user_acl=build_mailbox_owner_acl,
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

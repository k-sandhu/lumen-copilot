"""The ``figma`` ACL kit subject — binds :func:`app.connectors.figma.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, Figma-specific team/project/org
negatives, an independent permissive source-semantics oracle, a fuzz generator,
and the §3 cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.figma.acl import CONTENT_READ_ROLES, map_acl

from .figma_probes import PROBES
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


def _raw(*permissions: Mapping[str, object], direct_only: bool = False) -> dict[str, object]:
    return {"permissions": list(permissions), "direct_only": direct_only}


def _user(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "user",
        "role": "viewer",
        "email": email,
        "origin": "direct",
    }
    entry.update(overrides)
    return entry


# --- independent Figma source oracle -----------------------------------------


def _entry_live(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted") or entry.get("revoked"):
        return False
    if "active" in entry and entry.get("active") is not True:
        return False
    for exp_key in ("expirationTime", "expires_at"):
        expires = entry.get(exp_key)
        if isinstance(expires, str) and expires:
            try:
                if datetime.fromisoformat(expires.replace("Z", "+00:00")) <= CONTEXT.evaluated_at:
                    return False
            except ValueError:
                return False
    if entry.get("view") == "metadata":
        return False
    role = entry.get("role")
    if isinstance(role, str) and role in {"", "none", "billing"}:
        return False
    return True


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent permissive oracle for Figma file/project/team ACLs."""
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()
    direct_only = (
        raw.get("direct_only") is True or raw.get("inherited_permissions_disabled") is True
    )
    allowed: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and entry.get("origin") == "inherited":
            continue
        if not _entry_live(entry):
            continue
        kind = entry.get("type")
        if kind == "user":
            email = entry.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
        elif kind == "anyone" and not direct_only:
            allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        elif kind in {"domain", "org"}:
            domain = entry.get("domain") or SHARING_DOMAIN
            if isinstance(domain, str):
                allowed |= {
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == domain.casefold()
                }
        elif kind in {"team", "group"}:
            members = entry.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "stranger@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "billing", "prototype_only", "none", "")
_TYPES = ("user", "anyone", "team", "group", "org", "domain", "futureType")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "prototype_only", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    permissions: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_TYPES)
        entry: dict[str, object] = {
            "type": kind,
            "role": rng.choice(_ROLES),
            "origin": rng.choice(("direct", "inherited")),
        }
        if kind == "user":
            entry["email"] = rng.choice(_EMAILS)
        elif kind in {"domain", "org"}:
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind in {"team", "group"}:
            entry["name"] = "design-team"
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.2:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["revoked"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["active"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["expirationTime"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            entry["view"] = rng.choice(_VIEWS)
        permissions.append(entry)
    return _raw(*permissions, direct_only=rng.random() < 0.4)


# --- required & Figma-specific cases -----------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE, role="editor")),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested Figma project/file member matched by case-folded email",
    ),
    AclCase(
        id="public",
        raw=_raw({"type": "anyone", "role": "viewer", "origin": "direct"}, direct_only=False),
        admits=frozenset({"tenant"}),
        why="explicitly link-public Figma file maps to tenant principal",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="empty Figma permissions list admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw({"type": "team", "role": "viewer", "name": "Design Team", "origin": "inherited"}),
        admits=frozenset(),
        why="unexpanded Figma team/group fails closed in v1",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(
            {"type": "domain", "role": "viewer", "domain": SHARING_DOMAIN, "origin": "inherited"}
        ),
        admits=frozenset(),
        why="no verified domain binding in v1; tenant may hold outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user(MALLORY)),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user(ALICE, deleted=True)),
        admits=frozenset(),
        why="deleted/revoked Figma membership grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user(ALICE, expirationTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expirationTime key denies (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user(ALICE, view="metadata")),
        admits=frozenset(),
        why="metadata-only view never grants Figma file content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, role="billing")),
        admits=frozenset(),
        why="non-content-read or unknown Figma role denies",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "futureType", "role": "viewer", "origin": "direct"}),
        admits=frozenset(),
        why="unmodelled Figma principal type denies",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_user(ALICE, origin="inherited"), direct_only=True),
        admits=frozenset(),
        why="invite-only project/file ignores inherited team memberships",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user(ALICE, origin="direct"),
            _user(BOB, origin="inherited"),
            direct_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="invite-only Figma project admits only direct members, never inherited team members",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent permissions payload fails closed to nobody",
    ),
    # Extra Figma-specific cases
    AclCase(
        id="org_wide_denied_in_v1",
        raw=_raw(
            {"type": "org", "role": "viewer", "domain": SHARING_DOMAIN, "origin": "inherited"}
        ),
        admits=frozenset(),
        why="Figma org-wide grant fails closed without verified org<->tenant binding",
    ),
    AclCase(
        id="anyone_denied_in_direct_only_mode",
        raw=_raw({"type": "anyone", "role": "viewer", "origin": "direct"}, direct_only=True),
        admits=frozenset(),
        why="invite-only direct_only mode never widens to tenant",
    ),
    AclCase(
        id="case_folded_member_email",
        raw=_raw(_user("ALICE@Acme.TEST")),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="member email matching is case-folded",
    ),
    *[
        AclCase(
            id=f"content_read_role:{role}",
            raw=_raw(_user(ALICE, role=role)),
            admits=frozenset({f"user:{_IDS[ALICE]}"}),
            why=f"{role} is in Figma CONTENT_READ_ROLES and admits on its own",
        )
        for role in sorted(CONTENT_READ_ROLES)
    ],
)

SUBJECT = AclSubject(
    name="figma",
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
    single_user_acl=lambda email: _raw(_user(email)),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

"""The ``onedrive`` ACL kit subject — proves ADR-0019 §2 for OneDrive (Issue #955).

Binds the real :func:`app.connectors.onedrive.acl.map_acl` to the kit's
contract: every required ADR-0019 §2 deny/admit rule, an independent OneDrive
source oracle, a fuzz generator for the never-escalate property, and real
cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.onedrive.acl import CONTENT_READ_ROLES, map_acl

from .onedrive_probes import PROBES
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


def _raw(*entries: Mapping[str, object], direct_only: bool = False) -> dict[str, object]:
    return {"permissions": list(entries), "inheritedPermissionsDisabled": direct_only}


def _user(email: str, *, roles: list[str] | None = None, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "roles": roles if roles is not None else ["read"],
        "grantedToV2": {"user": {"email": email}},
    }
    entry.update(overrides)
    return entry


def _direct(entry: dict[str, object]) -> dict[str, object]:
    return {**entry, "inheritedFrom": None}


def _inherited(entry: dict[str, object]) -> dict[str, object]:
    return {**entry, "inheritedFrom": {"driveId": "b!drive-1", "id": "folder-parent"}}


# --- independent OneDrive source oracle --------------------------------------


def _entry_is_readable_at_source(entry: Mapping[str, object]) -> bool:
    """Would OneDrive itself let this entry's principals read content right now?"""
    if entry.get("deleted") or entry.get("revoked") or "@removed" in entry:
        return False
    if entry.get("hasPassword"):
        return False
    for key in ("expirationDateTime", "expirationTime"):
        expires = entry.get(key)
        if isinstance(expires, str) and expires:
            try:
                if datetime.fromisoformat(expires.replace("Z", "+00:00")) <= CONTEXT.evaluated_at:
                    return False
            except ValueError:
                return False
    if entry.get("view") == "metadata":
        return False
    roles = entry.get("roles")
    if not isinstance(roles, list) or not roles:
        return False
    if all(isinstance(r, str) and r in {"", "none"} for r in roles):
        return False
    return True


def _provably_inherited(entry: Mapping[str, object]) -> bool:
    if entry.get("inherited") is True:
        return True
    inherited_from = entry.get("inheritedFrom")
    return isinstance(inherited_from, Mapping) and bool(inherited_from)


def _identity_principals_at_source(identity_set: Mapping[str, object]) -> set[str]:
    allowed: set[str] = set()
    for user_key in ("user", "siteUser"):
        u = identity_set.get(user_key)
        if isinstance(u, Mapping):
            email = u.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
    for group_key in ("group", "siteGroup"):
        g = identity_set.get(group_key)
        if isinstance(g, Mapping):
            members = g.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return allowed


def _principals_the_source_would_admit(entry: Mapping[str, object]) -> set[str]:
    link = entry.get("link")
    if isinstance(link, Mapping):
        scope = link.get("scope")
        if scope == "anonymous":
            return {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        if scope == "organization":
            return {
                f"user:{uid}"
                for email, uid in _IDS.items()
                if email.rsplit("@", 1)[-1] == SHARING_DOMAIN
            }
        if scope != "users":
            return set()

    allowed: set[str] = set()
    single = entry.get("grantedToV2") or entry.get("grantedTo")
    if isinstance(single, Mapping):
        allowed |= _identity_principals_at_source(single)
    many = entry.get("grantedToIdentitiesV2") or entry.get("grantedToIdentities")
    if isinstance(many, list):
        for item in many:
            if isinstance(item, Mapping):
                allowed |= _identity_principals_at_source(item)
    return allowed


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent OneDrive audience oracle (superset where fixture is ambiguous)."""
    if raw.get("incomplete") is True:
        return frozenset()
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()
    direct_only = (
        raw.get("inheritedPermissionsDisabled") is True or raw.get("hasUniquePermissions") is True
    )
    allowed: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and _provably_inherited(entry):
            continue
        if not _entry_is_readable_at_source(entry):
            continue
        allowed |= _principals_the_source_would_admit(entry)
    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "futureRole", "none", "")
_KINDS = ("user", "group", "anonymous_link", "org_link", "users_link", "application")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    entries: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_KINDS)
        entry: dict[str, object] = {"roles": [rng.choice(_ROLES)]}
        if kind == "user":
            entry["grantedToV2"] = {"user": {"email": rng.choice(_EMAILS)}}
        elif kind == "group":
            entry["grantedToV2"] = {
                "group": {
                    "id": "grp-eng",
                    "email": "eng@acme.test",
                    "_members": list(rng.sample(_EMAILS, rng.randint(0, 2))),
                }
            }
        elif kind == "anonymous_link":
            entry["link"] = {"type": rng.choice(("view", "edit", "embed")), "scope": "anonymous"}
        elif kind == "org_link":
            entry["link"] = {"type": rng.choice(("view", "edit")), "scope": "organization"}
        elif kind == "users_link":
            entry["link"] = {"type": "view", "scope": "users"}
            entry["grantedToIdentitiesV2"] = [
                {"user": {"email": e}} for e in rng.sample(_EMAILS, rng.randint(0, 2))
            ]
        else:
            entry["grantedToV2"] = {"application": {"id": "app-1"}}

        if rng.random() < 0.25:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.25:
            entry["hasPassword"] = rng.choice((True, False))
        if rng.random() < 0.25:
            entry["expirationDateTime"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            entry["view"] = rng.choice(_VIEWS)
        if rng.random() < 0.4:
            entry["inheritedFrom"] = rng.choice(
                (None, {"driveId": "b!drive-1", "id": "folder-parent"})
            )
        entries.append(entry)
    return _raw(*entries, direct_only=rng.random() < 0.4)


# --- required + extra fixtures -----------------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="an attested tenant user matched by case-folded email",
    ),
    AclCase(
        id="public",
        raw=_raw({"roles": ["read"], "link": {"type": "view", "scope": "anonymous"}}),
        admits=frozenset({"tenant"}),
        why="anonymous public link: every tenant member is a strict subset of the audience",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="an empty mirror admits no one, including the owner",
    ),
    AclCase(
        id="group_only",
        raw=_raw(
            {
                "roles": ["read"],
                "grantedToV2": {"group": {"id": "grp-eng", "email": "eng@acme.test"}},
            }
        ),
        admits=frozenset(),
        why="unmapped/unexpanded groups fail closed in v1",
    ),
    AclCase(
        id="domain_only",
        raw=_raw({"roles": ["read"], "link": {"type": "view", "scope": "organization"}}),
        admits=frozenset(),
        why="organization-scoped sharing link is domain-bound; tenant holds outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user(MALLORY)),
        admits=frozenset(),
        why="an email with no identity attestation maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user(ALICE, deleted=True)),
        admits=frozenset(),
        why="a deleted permission entry grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user(ALICE, expirationDateTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="ANY expirationDateTime denies — a mirror can never outlive a temporal grant",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user(ALICE, view="metadata")),
        admits=frozenset(),
        why="a view=metadata entry never grants content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, roles=["futureRole"])),
        admits=frozenset(),
        why="an unmodelled role denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"roles": ["read"], "grantedToV2": {"application": {"id": "bot-1"}}}),
        admits=frozenset(),
        why="an unmodelled principal type (application) denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_inherited(_user(ALICE)), direct_only=True),
        admits=frozenset(),
        why="inheritedPermissionsDisabled ignores inherited entries still in the list",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(_direct(_user(ALICE)), _inherited(_user(BOB)), direct_only=True),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="a unique-permissions item admits only provably direct principals",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent permissions payload fails closed to nobody",
    ),
    # --- extra OneDrive-specific fixtures ------------------------------------
    AclCase(
        id="case_folded_email",
        raw=_raw(_user("ALICE@Acme.TEST")),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="email matching is case-folded",
    ),
    AclCase(
        id="password_protected_anonymous_link",
        raw=_raw(
            {
                "roles": ["read"],
                "hasPassword": True,
                "link": {"type": "view", "scope": "anonymous"},
            }
        ),
        admits=frozenset(),
        why="a password-protected sharing link cannot be assumed open to the tenant",
    ),
    AclCase(
        id="embed_link_denied",
        raw=_raw({"roles": ["read"], "link": {"type": "embed", "scope": "anonymous"}}),
        admits=frozenset(),
        why="embed link type fails closed",
    ),
    AclCase(
        id="users_scoped_link",
        raw=_raw(
            {
                "roles": ["read"],
                "link": {"type": "view", "scope": "users"},
                "grantedToIdentitiesV2": [
                    {"user": {"email": ALICE}},
                    {"user": {"email": MALLORY}},
                ],
            }
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="users-scoped sharing link admits only attested listed identities",
    ),
    AclCase(
        id="null_expiry",
        raw=_raw(_user(ALICE, expirationDateTime=None)),
        admits=frozenset(),
        why="an explicit null expirationDateTime is an unmodelled state -> deny",
    ),
    AclCase(
        id="no_inheritance_proof_under_reduction",
        raw=_raw(_user(ALICE), direct_only=True),
        admits=frozenset(),
        why="entries lacking directness proof are ignored under inheritance reduction",
    ),
    AclCase(
        id="incomplete_flag_denies_all",
        raw={"incomplete": True, "permissions": [_user(ALICE)]},
        admits=frozenset(),
        why="incomplete ACL payload fails closed to nobody",
    ),
    *[
        AclCase(
            id=f"content_read_role:{role}",
            raw=_raw(_user(ALICE, roles=[role])),
            admits=frozenset({f"user:{_IDS[ALICE]}"}),
            why=f"{role} is in the OneDrive content-read role set",
        )
        for role in sorted(CONTENT_READ_ROLES)
    ],
)

SUBJECT = AclSubject(
    name="onedrive",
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

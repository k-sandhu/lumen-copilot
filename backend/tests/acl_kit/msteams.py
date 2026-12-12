"""The ``msteams`` ACL kit subject — binds :func:`app.connectors.msteams.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, an independent Microsoft
Teams source-semantics oracle (standard team inheritance vs private/shared
direct-only channel membership), a fuzz generator, and the §3 cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.msteams.acl import (
    DIRECT_ONLY_MEMBERSHIP_TYPES,
    KNOWN_MEMBERSHIP_TYPES,
    MEMBER_READ_ROLES,
    map_acl,
)

from .msteams_probes import PROBES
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


def _user(email: str, *, roles: list[str] | None = None, **extra: object) -> dict[str, object]:
    return {
        "@odata.type": "#microsoft.graph.aadUserConversationMember",
        "email": email,
        "roles": [] if roles is None else list(roles),
        **extra,
    }


def _raw(
    *team_members: Mapping[str, object],
    membership_type: str = "standard",
    channel_members: Sequence[Mapping[str, object]] | None = None,
    **extra: object,
) -> dict[str, object]:
    return {
        "membership_type": membership_type,
        "team_members": [dict(m) for m in team_members],
        "channel_members": [dict(m) for m in (channel_members or ())],
        **extra,
    }


# --- independent Microsoft Teams source oracle -------------------------------


def _is_entry_live(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted") or entry.get("removed"):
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
    return True


def _source_members_admit(entries: list[object], *, allow_public: bool) -> set[str]:
    allowed: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping) or not _is_entry_live(entry):
            continue
        odata_type = entry.get("@odata.type")
        explicit_type = entry.get("type")
        if explicit_type == "anyone":
            if allow_public:
                allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
            continue
        if explicit_type == "domain":
            domain = entry.get("domain")
            if isinstance(domain, str):
                allowed |= {
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == domain.casefold()
                }
            continue
        if explicit_type == "group":
            members = entry.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
            continue
        if explicit_type == "user" or odata_type == "#microsoft.graph.aadUserConversationMember":
            email = entry.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
    return allowed


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent Teams source semantics: standard team vs private/shared direct-only."""
    if raw.get("incomplete") is True:
        return frozenset()
    mtype = raw.get("membership_type")
    if not isinstance(mtype, str) or mtype not in KNOWN_MEMBERSHIP_TYPES:
        return frozenset()
    team_members = raw.get("team_members")
    channel_members = raw.get("channel_members")
    if not isinstance(team_members, list) or not isinstance(channel_members, list):
        return frozenset()

    if mtype in DIRECT_ONLY_MEMBERSHIP_TYPES:
        return frozenset(_source_members_admit(channel_members, allow_public=False))

    team_allowed = _source_members_admit(team_members, allow_public=True)
    if not team_allowed:
        return frozenset()
    if channel_members:
        channel_allowed = _source_members_admit(channel_members, allow_public=False)
        return frozenset(team_allowed & channel_allowed)
    return frozenset(team_allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES: tuple[list[str], ...] = (
    [],
    *([r] for r in sorted(MEMBER_READ_ROLES)),
    ["futureRole"],
)
_ENTRY_KINDS = ("aad_user", "explicit_user", "anyone", "domain", "group", "futureType")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)
_MEMBERSHIP_TYPES = ("standard", "private", "shared", "unknownType")


def _random_entry(rng: random.Random) -> dict[str, object]:
    kind = rng.choice(_ENTRY_KINDS)
    entry: dict[str, object] = {"roles": list(rng.choice(_ROLES))}
    if kind == "aad_user":
        entry["@odata.type"] = "#microsoft.graph.aadUserConversationMember"
        entry["email"] = rng.choice(_EMAILS)
    elif kind == "explicit_user":
        entry["type"] = "user"
        entry["email"] = rng.choice(_EMAILS)
    elif kind == "anyone":
        entry["type"] = "anyone"
    elif kind == "domain":
        entry["type"] = "domain"
        entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
    elif kind == "group":
        entry["type"] = "group"
        entry["id"] = "grp-eng"
        entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
    else:
        entry["type"] = "futureType"
        entry["email"] = rng.choice(_EMAILS)

    if rng.random() < 0.2:
        entry["deleted"] = rng.choice((True, False))
    if rng.random() < 0.2:
        entry["expirationTime"] = rng.choice(_EXPIRIES)
    if rng.random() < 0.2:
        entry["view"] = rng.choice(_VIEWS)
    return entry


def _generate(rng: random.Random) -> dict[str, object]:
    mtype = rng.choice(_MEMBERSHIP_TYPES)
    team_entries = [_random_entry(rng) for _ in range(rng.randint(0, 4))]
    channel_entries = [_random_entry(rng) for _ in range(rng.randint(0, 3))]
    return _raw(*team_entries, membership_type=mtype, channel_members=channel_entries)


# --- required & Teams-specific cases -----------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE, roles=["owner"])),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested team member in a standard channel",
    ),
    AclCase(
        id="public",
        raw=_raw({"type": "anyone", "roles": []}),
        admits=frozenset({"tenant"}),
        why="org-wide public standard channel maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="no team or channel members grants nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw({"type": "group", "id": "grp-eng", "roles": []}),
        admits=frozenset(),
        why="Entra groups are unexpanded in v1 — deliberate under-sharing",
    ),
    AclCase(
        id="domain_only",
        raw=_raw({"type": "domain", "domain": SHARING_DOMAIN, "roles": []}),
        admits=frozenset(),
        why="no verified domain binding in v1; tenant may contain outside guests",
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
        why="deleted/revoked member entry grants nobody",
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
        why="metadata-only view never grants content read access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, roles=["futureRole"])),
        admits=frozenset(),
        why="unmodelled conversationMember role denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "futureType", "email": ALICE, "roles": []}),
        admits=frozenset(),
        why="unmodelled member type denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(
            _user(ALICE, roles=["owner"]),
            {"type": "anyone", "roles": []},
            membership_type="private",
            channel_members=[],
        ),
        admits=frozenset(),
        why="private channel ignores inherited team members and org-wide public team grants",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user(ALICE, roles=["owner"]),
            _user(BOB),
            membership_type="private",
            channel_members=[_user(ALICE, roles=["owner"])],
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="private channel admits only Alice; Bob's team membership does not leak",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent ACL payload fails closed to nobody",
    ),
    # Extra Teams-specific invariants
    AclCase(
        id="shared_channel_direct_only",
        raw=_raw(
            _user(ALICE),
            _user(BOB),
            membership_type="shared",
            channel_members=[_user(ALICE)],
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="shared channel admits only direct channel members, ignoring team membership",
    ),
    AclCase(
        id="private_channel_denies_anyone",
        raw=_raw(
            membership_type="private",
            channel_members=[{"type": "anyone", "roles": []}],
        ),
        admits=frozenset(),
        why="private channels can never grant tenant-wide access",
    ),
    AclCase(
        id="incomplete_membership_fails_closed",
        raw=_raw(_user(ALICE), incomplete=True),
        admits=frozenset(),
        why="truncated/incomplete membership listing fails closed to nobody",
    ),
)

SUBJECT = AclSubject(
    name="msteams",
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

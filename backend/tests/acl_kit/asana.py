"""The ``asana`` subject for the ADR-0019 §2 INV-2 negative-test kit."""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.asana.acl import CONTENT_READ_ROLES, map_acl
from app.connectors.base import AclMappingContext

from .asana_probes import PROBES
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


def _raw(
    *entries: Mapping[str, object],
    privacy_setting: str = "private_to_members",
    public: bool = False,
    direct_only: bool = False,
    restrict_to_followers: bool = False,
    task_followers: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "privacy_setting": privacy_setting,
        "public": public,
        "direct_only": direct_only,
        "permissions": list(entries),
    }
    if restrict_to_followers:
        payload["restrict_to_followers"] = True
        payload["task_followers"] = task_followers if task_followers is not None else []
    return payload


def _user(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "user",
        "role": "editor",
        "email": email,
        "inherited": False,
    }
    entry.update(overrides)
    return entry


# --- independent Asana source oracle -----------------------------------------


def _entry_is_live(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted") or entry.get("revoked"):
        return False
    for key in ("expirationTime", "expires_at"):
        expires = entry.get(key)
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
    """Independent oracle of who Asana itself would let read this project/task."""
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()
    privacy = raw.get("privacy_setting")
    public_flag = raw.get("public")
    if privacy is None and public_flag is None:
        return frozenset()
    if privacy is not None and privacy not in {
        "public_to_workspace",
        "private",
        "private_to_members",
        "private_to_team",
    }:
        return frozenset()
    is_public = (privacy == "public_to_workspace" and public_flag is not False) or (
        privacy is None and public_flag is True
    )
    direct_only = raw.get("direct_only") is True

    allowed: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and entry.get("inherited") is True:
            continue
        if not _entry_is_live(entry):
            continue
        kind = entry.get("type")
        if kind == "user":
            email = entry.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
        elif kind == "anyone":
            if is_public:
                allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        elif kind == "domain":
            domain = entry.get("domain")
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

    if raw.get("restrict_to_followers") is True:
        followers = raw.get("task_followers")
        if not isinstance(followers, list):
            return frozenset()
        follower_allowed: set[str] = set()
        for entry in followers:
            if not isinstance(entry, Mapping):
                continue
            if direct_only and entry.get("inherited") is True:
                continue
            if not _entry_is_live(entry):
                continue
            if entry.get("type") == "user":
                email = entry.get("email")
                uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
                if uid is not None:
                    follower_allowed.add(f"user:{uid}")
        allowed &= follower_allowed

    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "future_role", "none", "")
_TYPES = ("user", "anyone", "team", "domain", "service_account")
_PRIVACIES = ("public_to_workspace", "private_to_members", "private_to_team", "private")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    privacy = rng.choice(_PRIVACIES)
    public = privacy == "public_to_workspace" if rng.random() < 0.8 else rng.choice((True, False))
    entries: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 5)):
        kind = rng.choice(_TYPES)
        entry: dict[str, object] = {"type": kind, "role": rng.choice(_ROLES)}
        if kind == "user":
            entry["email"] = rng.choice(_EMAILS)
            entry["inherited"] = rng.choice((True, False))
        elif kind == "domain":
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind == "team":
            entry["name"] = "eng"
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.2:
            entry["revoked"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["expires_at"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            entry["view"] = rng.choice(_VIEWS)
        entries.append(entry)

    restrict = rng.random() < 0.35
    followers: list[dict[str, object]] | None = None
    if restrict:
        followers = []
        for _ in range(rng.randint(0, 3)):
            f: dict[str, object] = {
                "type": rng.choice(("user", "team")),
                "role": rng.choice(_ROLES),
                "email": rng.choice(_EMAILS),
            }
            if rng.random() < 0.2:
                f["revoked"] = True
            followers.append(f)

    return _raw(
        *entries,
        privacy_setting=privacy,
        public=public,
        direct_only=rng.random() < 0.35,
        restrict_to_followers=restrict,
        task_followers=followers,
    )


# --- required & Asana-specific cases -----------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested member of a private Asana project",
    ),
    AclCase(
        id="public",
        raw=_raw(
            {"type": "anyone", "role": "viewer"},
            privacy_setting="public_to_workspace",
            public=True,
        ),
        admits=frozenset({"tenant"}),
        why="public_to_workspace Asana project maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="private project with no members grants nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(
            {"type": "team", "role": "editor", "name": "eng"},
            privacy_setting="private_to_team",
            public=False,
        ),
        admits=frozenset(),
        why="Asana teams are unexpanded in v1 — deliberate under-sharing",
    ),
    AclCase(
        id="domain_only",
        raw=_raw({"type": "domain", "role": "viewer", "domain": SHARING_DOMAIN}),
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
        raw=_raw(_user(ALICE, revoked=True)),
        admits=frozenset(),
        why="revoked project membership grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user(ALICE, expires_at="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expires_at key denies (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user(ALICE, view="metadata")),
        admits=frozenset(),
        why="metadata-only view never grants content read access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, role="future_role")),
        admits=frozenset(),
        why="unmodelled access_level denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "service_account", "role": "viewer", "email": ALICE}),
        admits=frozenset(),
        why="unmodelled principal type denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_user(ALICE, inherited=True), direct_only=True),
        admits=frozenset(),
        why="inherited project entry ignored when direct_only reduction is enabled",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user(ALICE, inherited=False),
            _user(BOB, inherited=True),
            direct_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="direct_only admits only direct member Alice, ignoring inherited Bob",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent ACL payload fails closed to nobody",
    ),
    # Extra Asana-specific invariants
    AclCase(
        id="private_project_denies_anyone_wildcard",
        raw=_raw(
            {"type": "anyone", "role": "viewer"},
            privacy_setting="private_to_members",
            public=False,
        ),
        admits=frozenset(),
        why="private project denies contradictory anyone wildcard",
    ),
    AclCase(
        id="task_follower_intersection_in_private_project",
        raw=_raw(
            _user(ALICE),
            restrict_to_followers=True,
            task_followers=[_user(ALICE, role="viewer"), _user(BOB, role="viewer")],
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="follower Bob is not a private-project member and is never escalated into access",
    ),
    AclCase(
        id="task_follower_intersection_in_public_project",
        raw=_raw(
            {"type": "anyone", "role": "viewer"},
            privacy_setting="public_to_workspace",
            public=True,
            restrict_to_followers=True,
            task_followers=[_user(ALICE, role="viewer")],
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="follower-restricted task in public workspace project narrows tenant to Alice only",
    ),
)

SUBJECT = AclSubject(
    name="asana",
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

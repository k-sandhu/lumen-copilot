"""The ``bitbucket`` subject for the ADR-0019 §2 INV-2 negative-test kit."""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.bitbucket.acl import CONTENT_READ_ROLES, map_acl

from .bitbucket_probes import PROBES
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
    is_private: bool = True,
    direct_only: bool = False,
) -> dict[str, object]:
    return {
        "is_private": is_private,
        "direct_only": direct_only,
        "permissions": list(entries),
    }


def _user(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "user",
        "role": "read",
        "email": email,
        "inherited": False,
    }
    entry.update(overrides)
    return entry


# --- independent source oracle -----------------------------------------------


def _entry_is_readable_at_source(entry: Mapping[str, object]) -> bool:
    if entry.get("revoked") or entry.get("deleted"):
        return False
    if entry.get("read") is False:
        return False
    expires = entry.get("expires_at")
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
    """Independent oracle of who Bitbucket itself would let read this repository."""
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()
    is_private = raw.get("is_private") is not False
    direct_only = raw.get("direct_only") is True
    allowed: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and entry.get("inherited") is True:
            continue
        if not _entry_is_readable_at_source(entry):
            continue
        kind = entry.get("type")
        if kind == "user":
            email = entry.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
        elif kind == "anyone":
            if not is_private:
                allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        elif kind == "domain":
            domain = entry.get("domain")
            if isinstance(domain, str):
                allowed |= {
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == domain.casefold()
                }
        elif kind in {"group", "workspace"}:
            members = entry.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "future_role", "none", "")
_TYPES = ("user", "anyone", "group", "domain", "access_key")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    entries: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_TYPES)
        entry: dict[str, object] = {"type": kind, "role": rng.choice(_ROLES)}
        if kind == "user":
            entry["email"] = rng.choice(_EMAILS)
            entry["inherited"] = rng.choice((True, False))
        elif kind == "domain":
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind == "group":
            entry["slug"] = "developers"
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.25:
            entry["revoked"] = rng.choice((True, False))
        if rng.random() < 0.25:
            entry["expires_at"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.25:
            entry["view"] = rng.choice(_VIEWS)
        if rng.random() < 0.2:
            entry["read"] = rng.choice((True, False))
        entries.append(entry)
    return _raw(
        *entries,
        is_private=rng.random() < 0.7,
        direct_only=rng.random() < 0.4,
    )


# --- subject fixtures --------------------------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="an attested repository user matched by case-folded email",
    ),
    AclCase(
        id="public",
        raw=_raw({"type": "anyone", "role": "read"}, is_private=False),
        admits=frozenset({"tenant"}),
        why="public repository: every tenant member is a subset of the public audience",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="a private repo with no user permissions admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw({"type": "group", "role": "read", "slug": "developers"}),
        admits=frozenset(),
        why=(
            "unexpanded workspace groups fail closed until verified SCIM/group mapping "
            "resolves members"
        ),
    ),
    AclCase(
        id="domain_only",
        raw=_raw({"type": "domain", "role": "read", "domain": SHARING_DOMAIN}),
        admits=frozenset(),
        why="domain shares fail closed in v1 because tenant may hold outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user(MALLORY)),
        admits=frozenset(),
        why="a repo user email with no identity attestation maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user(ALICE, revoked=True)),
        admits=frozenset(),
        why="a revoked user permission admits nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user(ALICE, expires_at="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expiring grant fails closed (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user(ALICE, view="metadata")),
        admits=frozenset(),
        why="a metadata-only view never grants repository content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, role="custom_unmodelled_role")),
        admits=frozenset(),
        why="an unmodelled Bitbucket repository permission level fails closed",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "access_key", "role": "read"}),
        admits=frozenset(),
        why="an unmodelled principal type fails closed",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_user(ALICE, inherited=True), direct_only=True),
        admits=frozenset(),
        why="direct_only ignores group/workspace-inherited grants",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user(ALICE, inherited=False),
            _user(BOB, inherited=True),
            direct_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="direct_only admits direct repo users only and drops inherited group grants",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent permissions field fails closed to nobody",
    ),
    AclCase(
        id="private_repo_blocks_anyone_wildcard",
        raw=_raw({"type": "anyone", "role": "read"}, is_private=True),
        admits=frozenset(),
        why="a private repository must never admit tenant even on a contradictory anyone entry",
    ),
    AclCase(
        id="missing_privacy_flag_fails_closed_for_anyone",
        raw={"permissions": [{"type": "anyone", "role": "read"}]},
        admits=frozenset(),
        why="omitting is_private defaults to private and blocks the anyone wildcard",
    ),
    *[
        AclCase(
            id=f"content_read_role:{role}",
            raw=_raw(_user(ALICE, role=role)),
            admits=frozenset({f"user:{_IDS[ALICE]}"}),
            why=f"{role} grants Bitbucket content read access",
        )
        for role in sorted(CONTENT_READ_ROLES)
    ],
)

SUBJECT = AclSubject(
    name="bitbucket",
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

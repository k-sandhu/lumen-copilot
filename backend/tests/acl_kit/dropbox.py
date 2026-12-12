"""The ``dropbox`` subject for the ADR-0019 §2 INV-2 negative-test kit."""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.dropbox.acl import CONTENT_READ_ROLES, map_acl

from .dropbox_probes import PROBES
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
    inherited_permissions_disabled: bool = False,
    no_access: bool = False,
    traverse_only: bool = False,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "inherited_permissions_disabled": inherited_permissions_disabled,
        "permissions": list(entries),
    }
    if no_access:
        payload["no_access"] = True
    if traverse_only:
        payload["traverse_only"] = True
    return payload


def _user(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "user",
        "role": "viewer",
        "email": email,
        "inherited": False,
    }
    entry.update(overrides)
    return entry


# --- independent source oracle -----------------------------------------------


def _entry_is_readable_at_source(entry: Mapping[str, object]) -> bool:
    if (
        entry.get("revoked")
        or entry.get("deleted")
        or entry.get("is_deleted")
        or entry.get("active") is False
        or entry.get("no_access") is True
        or entry.get("traverse_only") is True
    ):
        return False
    for exp_key in ("expirationTime", "expires_at", "expires"):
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
    if isinstance(role, str) and role in {"", "none"}:
        return False
    return True


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent oracle of who Dropbox itself would let read this item."""
    if raw.get("no_access") is True or raw.get("traverse_only") is True:
        return frozenset()
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()
    direct_only = (
        raw.get("inherited_permissions_disabled") is True or raw.get("direct_only") is True
    )
    allowed: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and (entry.get("inherited") is True or entry.get("is_inherited") is True):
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
            if entry.get("is_public_link") is not True and entry.get("shared_link") is not True:
                allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        elif kind in {"public_link", "shared_link"}:
            # Shared/public links may be bearer-accessible to link holders,
            # never to unauthenticated workspace search unless unrestricted.
            if not entry.get("require_password") and not entry.get("link_password"):
                allowed |= {f"user:{uid}" for uid in _IDS.values()}
        elif kind in {"domain", "team"}:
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

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "future_role", "none", "")
_TYPES = ("user", "anyone", "group", "domain", "team", "public_link", "shared_link", "invitee")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    entries: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_TYPES)
        entry: dict[str, object] = {"type": kind, "role": rng.choice(_ROLES)}
        if kind in {"user", "invitee"}:
            entry["email"] = rng.choice(_EMAILS)
            entry["inherited"] = rng.choice((True, False))
        elif kind in {"domain", "team"}:
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind == "group":
            entry["group_id"] = "g:eng"
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        elif kind in {"public_link", "shared_link"}:
            if rng.random() < 0.3:
                entry["require_password"] = True
        if rng.random() < 0.25:
            entry["revoked"] = rng.choice((True, False))
        if rng.random() < 0.25:
            entry["expires_at"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.25:
            entry["view"] = rng.choice(_VIEWS)
        entries.append(entry)
    return _raw(
        *entries,
        inherited_permissions_disabled=rng.random() < 0.4,
        no_access=rng.random() < 0.1,
    )


# --- subject fixtures --------------------------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="an attested shared-folder member matched by case-folded email",
    ),
    AclCase(
        id="public",
        raw=_raw({"type": "anyone", "role": "viewer"}),
        admits=frozenset({"tenant"}),
        why="explicit unrestricted public audience: every tenant member is a subset",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="an empty Dropbox allow-list admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw({"type": "group", "role": "viewer", "group_id": "g:eng"}),
        admits=frozenset(),
        why="unexpanded Dropbox Business groups fail closed in v1 (INV-2)",
    ),
    AclCase(
        id="domain_only",
        raw=_raw({"type": "domain", "role": "viewer", "domain": SHARING_DOMAIN}),
        admits=frozenset(),
        why="domain-restricted shares fail closed in v1 because tenant may hold outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user(MALLORY)),
        admits=frozenset(),
        why="a Dropbox member email with no identity attestation maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user(ALICE, revoked=True)),
        admits=frozenset(),
        why="a revoked shared-folder membership admits nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user(ALICE, expires_at="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expiring Dropbox share fails closed (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user(ALICE, view="metadata")),
        admits=frozenset(),
        why="a metadata-only view never grants Dropbox file content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, role="custom_unmodelled_role")),
        admits=frozenset(),
        why="an unmodelled Dropbox access level fails closed",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "external_app", "role": "viewer"}),
        admits=frozenset(),
        why="an unmodelled principal type fails closed",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_user(ALICE, inherited=True), inherited_permissions_disabled=True),
        admits=frozenset(),
        why="direct-only reduction ignores parent-folder inherited memberships",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user(ALICE, inherited=False),
            _user(BOB, inherited=True),
            inherited_permissions_disabled=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="limited-access item admits direct members only and drops inherited ones",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent permissions field fails closed to nobody",
    ),
    # Dropbox-specific fail-closed invariants
    AclCase(
        id="public_link_denied",
        raw=_raw({"type": "public_link", "role": "viewer", "url": "https://www.dropbox.com/s/abc"}),
        admits=frozenset(),
        why="Dropbox public links fail closed and never widen workspace search ACLs (INV-2)",
    ),
    AclCase(
        id="shared_link_denied",
        raw=_raw({"type": "shared_link", "role": "viewer"}),
        admits=frozenset(),
        why="Dropbox shared links fail closed per INV-2",
    ),
    AclCase(
        id="team_share_denied",
        raw=_raw({"type": "team", "role": "viewer", "domain": SHARING_DOMAIN}),
        admits=frozenset(),
        why="Dropbox team-wide shares fail closed without verified domain/SCIM binding",
    ),
    AclCase(
        id="pending_invitee_denied",
        raw=_raw({"type": "invitee", "role": "viewer", "email": ALICE}),
        admits=frozenset(),
        why="unaccepted pending invitees are not yet active folder members",
    ),
    AclCase(
        id="no_access_denies_all",
        raw=_raw(_user(ALICE), no_access=True),
        admits=frozenset(),
        why="no_access sharing_info denies everyone even if member entries are present",
    ),
    *[
        AclCase(
            id=f"content_read_role:{role}",
            raw=_raw(_user(ALICE, role=role)),
            admits=frozenset({f"user:{_IDS[ALICE]}"}),
            why=f"{role} grants Dropbox content read access",
        )
        for role in sorted(CONTENT_READ_ROLES)
    ],
)

SUBJECT = AclSubject(
    name="dropbox",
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

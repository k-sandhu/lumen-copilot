"""The ``notion`` subject for the ADR-0019 §2 INV-2 negative-test kit (#1129)."""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.notion.acl import CONTENT_READ_ROLES, map_acl

from .notion_probes import PROBES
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
    direct_only: bool = False,
    archived: bool = False,
    in_trash: bool = False,
) -> dict[str, object]:
    return {
        "archived": archived,
        "in_trash": in_trash,
        "inherited_permissions_disabled": direct_only,
        "permissions": list(entries),
    }


def _person(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {"type": "person", "role": "can_read", "email": email}
    entry.update(overrides)
    return entry


def _entry_readable_at_source(entry: Mapping[str, object]) -> bool:
    """Independent permissive oracle of Notion source readability."""
    if entry.get("revoked") or entry.get("deleted"):
        return False
    for key in ("expiration_time", "expires_at"):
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
    if raw.get("archived") is True or raw.get("in_trash") is True:
        return frozenset()
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()
    direct_only = raw.get("inherited_permissions_disabled") is True
    allowed: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and entry.get("inherited") is True:
            continue
        if not _entry_readable_at_source(entry):
            continue
        kind = entry.get("type")
        if kind in {"person", "user"}:
            email = entry.get("email")
            if not isinstance(email, str):
                person = entry.get("person")
                email = person.get("email") if isinstance(person, Mapping) else None
            user_id = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if user_id is not None:
                allowed.add(f"user:{user_id}")
        elif kind in {"public", "anyone"}:
            allowed.add("tenant")
            allowed.update(f"user:{uid}" for uid in _IDS.values())
        elif kind == "domain":
            domain = entry.get("domain")
            if isinstance(domain, str):
                allowed.update(
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == domain.casefold()
                )
        elif kind in {"group", "teamspace"}:
            members = entry.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return frozenset(allowed)


_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "future_role", "none", "")
_TYPES = (
    "person",
    "user",
    "public",
    "anyone",
    "domain",
    "workspace",
    "teamspace",
    "group",
    "bot",
    "future",
)
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    entries: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_TYPES)
        entry: dict[str, object] = {"type": kind, "role": rng.choice(_ROLES)}
        if kind in {"person", "user"}:
            if rng.random() < 0.5:
                entry["email"] = rng.choice(_EMAILS)
            else:
                entry["person"] = {"email": rng.choice(_EMAILS)}
        elif kind == "domain":
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind in {"group", "teamspace"}:
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.25:
            entry["revoked"] = rng.choice((True, False))
        if rng.random() < 0.25:
            entry["expiration_time"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.25:
            entry["view"] = rng.choice(_VIEWS)
        if rng.random() < 0.4:
            entry["inherited"] = rng.choice((True, False))
        entries.append(entry)
    return _raw(
        *entries,
        direct_only=rng.random() < 0.4,
        archived=rng.random() < 0.1,
        in_trash=rng.random() < 0.1,
    )


_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_person(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="an attested tenant user matched by case-folded email",
    ),
    AclCase(
        id="public",
        raw=_raw({"type": "public", "role": "can_read"}),
        admits=frozenset({"tenant"}),
        why="published Notion page: every tenant member is a strict subset of public web audience",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="empty permissions (standard workspace-token fail-closed posture) admit nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw({"type": "teamspace", "role": "can_read", "name": "Engineering"}),
        admits=frozenset(),
        why="teamspace/group shares are unexpanded in v1 and fail closed",
    ),
    AclCase(
        id="domain_only",
        raw=_raw({"type": "domain", "role": "can_read", "domain": SHARING_DOMAIN}),
        admits=frozenset(),
        why="no verified Notion workspace<->tenant domain binding; outside guests could exist",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_person(MALLORY)),
        admits=frozenset(),
        why="an unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_person(ALICE, revoked=True)),
        admits=frozenset(),
        why="a revoked permission entry grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_person(ALICE, expiration_time="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="ANY expiration_time key denies (v1 models no time-boxed shares)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_person(ALICE, view="metadata")),
        admits=frozenset(),
        why="a metadata-only view entry never grants content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_person(ALICE, role="future_role")),
        admits=frozenset(),
        why="an unmodelled role denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "future_type", "role": "can_read"}),
        admits=frozenset(),
        why="an unmodelled principal type denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_person(ALICE, inherited=True), direct_only=True),
        admits=frozenset(),
        why="restricted page breaks parent inheritance and ignores inherited entries",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _person(ALICE, inherited=False),
            _person(BOB, inherited=True),
            direct_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="restricted sub-page admits only its direct principals",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent permissions payload fails closed to nobody",
    ),
    # --- Notion-specific extra cases ---
    AclCase(
        id="archived_page_denies_all",
        raw=_raw(_person(ALICE), {"type": "public", "role": "can_read"}, archived=True),
        admits=frozenset(),
        why="archived pages deny all principals even if previously shared or public",
    ),
    AclCase(
        id="in_trash_page_denies_all",
        raw=_raw(_person(ALICE), in_trash=True),
        admits=frozenset(),
        why="trashed pages deny all principals",
    ),
    AclCase(
        id="workspace_share_denies_in_v1",
        raw=_raw({"type": "workspace", "role": "can_read"}),
        admits=frozenset(),
        why="workspace-wide Notion grant fails closed without verified tenant binding",
    ),
    AclCase(
        id="nested_person_email",
        raw=_raw({"type": "person", "role": "can_read", "person": {"email": "ALICE@Acme.TEST"}}),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="Notion nested person.email object matches case-folded attested user",
    ),
    *[
        AclCase(
            id=f"content_read_role:{role}",
            raw=_raw(_person(ALICE, role=role)),
            admits=frozenset({f"user:{_IDS[ALICE]}"}),
            why=f"{role} is in Notion's content-read role set",
        )
        for role in sorted(CONTENT_READ_ROLES)
    ],
)

SUBJECT = AclSubject(
    name="notion",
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
    single_user_acl=lambda email: _raw(_person(email)),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

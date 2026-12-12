"""The ``hubspot`` ACL kit subject — binds :func:`app.connectors.hubspot.acl.map_acl`."""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.hubspot.acl import READ_ROLES, map_acl

from .hubspot_probes import PROBES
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
    owner_only: bool = False,
    archived: bool = False,
) -> dict[str, object]:
    return {
        "grants": list(entries),
        "owner_only": owner_only,
        "archived": archived,
    }


def _owner(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "owner",
        "role": "owner",
        "email": email,
        "inherited": False,
    }
    entry.update(overrides)
    return entry


def _team(
    team_id: str,
    *,
    members: list[dict[str, object]] | None = None,
    resolved: bool = True,
    **overrides: object,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "team",
        "role": "team_member",
        "team_id": team_id,
        "resolved": resolved,
        "inherited": True,
    }
    if members is not None:
        entry["members"] = members
    entry.update(overrides)
    return entry


# --- independent HubSpot source oracle ---------------------------------------


def _entry_live_at_source(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted") or entry.get("archived") or entry.get("active") is False:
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


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent HubSpot source semantics (deliberately permissive on unknowns)."""
    if raw.get("archived") is True or raw.get("deleted") is True:
        return frozenset()
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()
    direct_only = raw.get("owner_only") is True or raw.get("inheritedPermissionsDisabled") is True

    allowed: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and entry.get("inherited") is True:
            continue
        if not _entry_live_at_source(entry):
            continue
        role = entry.get("role")
        if isinstance(role, str) and role in {"", "none"}:
            continue

        kind = entry.get("type")
        if kind in {"owner", "user"}:
            email = entry.get("email") or entry.get("emailAddress")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
        elif kind == "team":
            members = entry.get("members")
            if isinstance(members, list):
                for member in members:
                    if not isinstance(member, Mapping) or not _entry_live_at_source(member):
                        continue
                    email = member.get("email") or member.get("emailAddress")
                    uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
                    if uid is not None:
                        allowed.add(f"user:{uid}")
            hidden = entry.get("_members")
            if isinstance(hidden, list):
                for addr in hidden:
                    uid = _IDS.get(str(addr).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
        elif kind in {"public", "anyone"}:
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
            hidden = entry.get("_members")
            if isinstance(hidden, list):
                for addr in hidden:
                    uid = _IDS.get(str(addr).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES = (*sorted(READ_ROLES), "billing_only", "none", "")
_TYPES = ("owner", "user", "team", "public", "domain", "group", "portal_app")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _gen_grant(rng: random.Random) -> dict[str, object]:
    kind = rng.choice(_TYPES)
    entry: dict[str, object] = {"type": kind, "role": rng.choice(_ROLES)}
    if kind in {"owner", "user"}:
        entry["email"] = rng.choice(_EMAILS)
        entry["inherited"] = rng.choice((False, True))
    elif kind == "team":
        entry["team_id"] = "team-sales"
        resolved = rng.choice((True, False))
        entry["resolved"] = resolved
        entry["inherited"] = True
        if resolved:
            members: list[dict[str, object]] = []
            for _ in range(rng.randint(0, 3)):
                m: dict[str, object] = {"email": rng.choice(_EMAILS)}
                if rng.random() < 0.2:
                    m["archived"] = True
                if rng.random() < 0.2:
                    m["expirationTime"] = rng.choice(_EXPIRIES)
                members.append(m)
            entry["members"] = members
        else:
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
    elif kind == "domain":
        entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
    elif kind == "group":
        entry["name"] = "crm-list"
        entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))

    if rng.random() < 0.2:
        entry["deleted"] = rng.choice((True, False))
    if rng.random() < 0.2:
        entry["archived"] = rng.choice((True, False))
    if rng.random() < 0.2:
        entry["active"] = rng.choice((True, False))
    if rng.random() < 0.2:
        entry["expirationTime"] = rng.choice(_EXPIRIES)
    if rng.random() < 0.2:
        entry["view"] = rng.choice(_VIEWS)
    return entry


def _generate(rng: random.Random) -> dict[str, object]:
    grants = [_gen_grant(rng) for _ in range(rng.randint(0, 5))]
    return _raw(
        *grants,
        owner_only=rng.random() < 0.35,
        archived=rng.random() < 0.15,
    )


# --- required & HubSpot-specific cases ---------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_owner(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested HubSpot CRM owner maps to user:<uuid>",
    ),
    AclCase(
        id="public",
        raw=_raw({"type": "public", "role": "read", "inherited": False}),
        admits=frozenset({"tenant"}),
        why="published public HubSpot Knowledge Base article maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="record with no owner/team grants admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw({"type": "group", "role": "read", "name": "sales-list"}),
        admits=frozenset(),
        why="unexpanded HubSpot contact/access groups fail closed in v1",
    ),
    AclCase(
        id="domain_only",
        raw=_raw({"type": "domain", "role": "read", "domain": SHARING_DOMAIN}),
        admits=frozenset(),
        why="domain-restricted KB share denies in v1 (tenant may contain outside guests)",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_owner(MALLORY)),
        admits=frozenset(),
        why="unattested owner email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_owner(ALICE, deleted=True)),
        admits=frozenset(),
        why="deleted/revoked grant admits nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_owner(ALICE, expirationTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expirationTime key denies (no time-boxed shares in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_owner(ALICE, view="metadata")),
        admits=frozenset(),
        why="metadata-only view never grants CRM/KB content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_owner(ALICE, role="billing_only")),
        admits=frozenset(),
        why="non-read role fails closed",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "portal_app", "role": "read"}),
        admits=frozenset(),
        why="unmodelled principal type fails closed",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(
            _team("team-sales", members=[{"email": ALICE}]),
            owner_only=True,
        ),
        admits=frozenset(),
        why="team-inherited grant is ignored when owner_only scope is enabled",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _owner(ALICE, inherited=False),
            _team("team-sales", members=[{"email": BOB}]),
            owner_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="owner_only CRM record admits only the direct owner, not inherited team members",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent grants field fails closed to empty set",
    ),
    # HubSpot-specific team & owner cases
    AclCase(
        id="resolved_team_maps_attested_members",
        raw=_raw(
            _team(
                "team-sales",
                members=[{"email": ALICE}, {"email": BOB}, {"email": MALLORY}],
                resolved=True,
            )
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}", f"user:{_IDS[BOB]}"}),
        why="resolved HubSpot team admits attested members and drops unattested Mallory",
    ),
    AclCase(
        id="unmapped_team_fails_closed",
        raw=_raw(_team("team-unknown", resolved=False)),
        admits=frozenset(),
        why="unmapped HubSpot team fails closed to nobody per INV-2",
    ),
    AclCase(
        id="archived_owner_denied",
        raw=_raw(_owner(ALICE, archived=True)),
        admits=frozenset(),
        why="deactivated/archived HubSpot owner cannot access records",
    ),
    AclCase(
        id="archived_record_fails_closed",
        raw=_raw(_owner(ALICE), archived=True),
        admits=frozenset(),
        why="archived HubSpot record denies everyone even if owner grant is present",
    ),
)

SUBJECT = AclSubject(
    name="hubspot",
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
    single_user_acl=lambda email: _raw(_owner(email)),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

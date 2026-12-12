"""The ``sharepoint`` ACL kit subject — binds :func:`app.connectors.sharepoint.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, an independent SharePoint
Online source-semantics oracle (site/library inheritance vs broken inheritance
unique permissions, anonymous vs organization vs specific-people links, and
SharePoint ``sp.limited access``), a fuzz generator, and the §3 cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.sharepoint.acl import CONTENT_READ_ROLES, LINK_READ_TYPES, map_acl

from .sharepoint_probes import PROBES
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


def _user_entry(
    email: str,
    *,
    roles: list[str] | None = None,
    inherited_from: dict[str, str] | None = None,
    use_site_user: bool = False,
    **extra: object,
) -> dict[str, object]:
    key = "siteUser" if use_site_user else "user"
    entry: dict[str, object] = {
        "roles": ["read"] if roles is None else list(roles),
        "grantedToV2": {key: {"email": email}},
        **extra,
    }
    if inherited_from is not None:
        entry["inheritedFrom"] = dict(inherited_from)
    return entry


def _raw(
    *permissions: Mapping[str, object],
    has_unique_permissions: bool = False,
    **extra: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "permissions": [dict(p) for p in permissions],
        "has_unique_permissions": has_unique_permissions,
        **extra,
    }
    return payload


# --- independent SharePoint source oracle ------------------------------------


def _is_entry_live(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted") or entry.get("removed"):
        return False
    if entry.get("hasPassword") is True:
        return False
    for exp_key in ("expirationDateTime", "expirationTime"):
        expires = entry.get(exp_key)
        if isinstance(expires, str) and expires:
            try:
                if datetime.fromisoformat(expires.replace("Z", "+00:00")) <= CONTEXT.evaluated_at:
                    return False
            except ValueError:
                return False
    if entry.get("view") == "metadata":
        return False
    return True


def _source_identity_set_admits(id_set: Mapping[str, object]) -> set[str]:
    allowed: set[str] = set()
    for user_key in ("user", "siteUser"):
        u = id_set.get(user_key)
        if isinstance(u, Mapping):
            email = u.get("email")
            if isinstance(email, str):
                uid = _IDS.get(email.casefold())
                if uid is not None:
                    allowed.add(f"user:{uid}")
    for grp_key in ("group", "siteGroup"):
        g = id_set.get(grp_key)
        if isinstance(g, Mapping):
            members = g.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return allowed


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent permissive SharePoint source semantics (never-escalate oracle)."""
    if raw.get("incomplete") is True or raw.get("deleted") or raw.get("removed"):
        return frozenset()
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()

    reduce_to_direct = (
        raw.get("has_unique_permissions") is True
        or raw.get("inherited_permissions_disabled") is True
    )
    allowed: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping) or not _is_entry_live(entry):
            continue
        if reduce_to_direct:
            if entry.get("inherited") is True:
                continue
            if "inheritedFrom" in entry and entry["inheritedFrom"] is not None:
                continue
        roles = entry.get("roles")
        if not isinstance(roles, list) or not roles:
            continue
        if any(
            not isinstance(r, str) or r.strip().casefold() == "sp.limited access" for r in roles
        ):
            continue

        link = entry.get("link")
        if isinstance(link, Mapping):
            scope = link.get("scope")
            if scope == "anonymous":
                allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
            elif scope == "organization":
                # Only org-domain members, never outside guests.
                allowed |= {
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == SHARING_DOMAIN
                }
            elif scope == "users":
                for key in ("grantedToIdentitiesV2", "grantedToIdentities"):
                    ids = entry.get(key)
                    if isinstance(ids, list):
                        for item in ids:
                            if isinstance(item, Mapping):
                                allowed |= _source_identity_set_admits(item)
            continue

        for key in ("grantedToV2", "grantedTo"):
            id_set = entry.get(key)
            if isinstance(id_set, Mapping):
                allowed |= _source_identity_set_admits(id_set)
        for key in ("grantedToIdentitiesV2", "grantedToIdentities"):
            ids = entry.get(key)
            if isinstance(ids, list):
                for item in ids:
                    if isinstance(item, Mapping):
                        allowed |= _source_identity_set_admits(item)

    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES: tuple[list[str], ...] = (
    *([r] for r in sorted(CONTENT_READ_ROLES)),
    ["sp.limited access"],
    ["futureRole"],
    [],
)
_ENTRY_KINDS = (
    "user",
    "siteUser",
    "group",
    "siteGroup",
    "anonymous_link",
    "org_link",
    "users_link",
    "application",
)
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _random_entry(rng: random.Random) -> dict[str, object]:
    kind = rng.choice(_ENTRY_KINDS)
    entry: dict[str, object] = {"roles": list(rng.choice(_ROLES))}

    if kind == "user":
        entry["grantedToV2"] = {"user": {"email": rng.choice(_EMAILS)}}
    elif kind == "siteUser":
        entry["grantedToV2"] = {"siteUser": {"email": rng.choice(_EMAILS)}}
    elif kind == "group":
        entry["grantedToV2"] = {
            "group": {
                "id": "aad-grp-1",
                "email": "eng@acme.test",
                "_members": list(rng.sample(_EMAILS, rng.randint(0, 2))),
            }
        }
    elif kind == "siteGroup":
        entry["grantedToV2"] = {
            "siteGroup": {
                "id": "5",
                "displayName": "Site Members",
                "_members": list(rng.sample(_EMAILS, rng.randint(0, 2))),
            }
        }
    elif kind == "anonymous_link":
        entry["link"] = {
            "scope": "anonymous",
            "type": rng.choice((*sorted(LINK_READ_TYPES), "upload")),
        }
    elif kind == "org_link":
        entry["link"] = {
            "scope": "organization",
            "type": rng.choice((*sorted(LINK_READ_TYPES), "upload")),
        }
    elif kind == "users_link":
        entry["link"] = {
            "scope": "users",
            "type": rng.choice((*sorted(LINK_READ_TYPES), "upload")),
        }
        entry["grantedToIdentitiesV2"] = [{"user": {"email": rng.choice(_EMAILS)}}]
    else:
        entry["grantedToV2"] = {"application": {"id": "app-bot"}}

    if rng.random() < 0.35:
        entry["inheritedFrom"] = {"driveId": "drv-1", "id": "root"}
    if rng.random() < 0.2:
        entry["deleted"] = rng.choice((True, False))
    if rng.random() < 0.2:
        entry["hasPassword"] = rng.choice((True, False))
    if rng.random() < 0.2:
        entry["expirationDateTime"] = rng.choice(_EXPIRIES)
    if rng.random() < 0.2:
        entry["view"] = rng.choice(_VIEWS)
    return entry


def _generate(rng: random.Random) -> dict[str, object]:
    entries = [_random_entry(rng) for _ in range(rng.randint(0, 5))]
    return _raw(*entries, has_unique_permissions=rng.choice((True, False)))


# --- required & SharePoint-specific cases ------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user_entry(ALICE, roles=["read"])),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested direct SharePoint user permission maps to user:<uuid>",
    ),
    AclCase(
        id="public",
        raw=_raw({"roles": ["read"], "link": {"scope": "anonymous", "type": "view"}}),
        admits=frozenset({"tenant"}),
        why="unguarded anonymous SharePoint sharing link maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="empty SharePoint permissions list grants nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(
            {
                "roles": ["read"],
                "grantedToV2": {
                    "group": {"id": "aad-grp-eng", "email": "eng@acme.test", "_members": [ALICE]}
                },
            }
        ),
        admits=frozenset(),
        why="unmapped Entra group fails closed in default context",
    ),
    AclCase(
        id="domain_only",
        raw=_raw({"roles": ["read"], "link": {"scope": "organization", "type": "view"}}),
        admits=frozenset(),
        why="organization-scoped link denies because tenant may contain outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user_entry(MALLORY)),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user_entry(ALICE, deleted=True)),
        admits=frozenset(),
        why="deleted/revoked SharePoint permission entry grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user_entry(ALICE, expirationDateTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expirationDateTime key denies (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user_entry(ALICE, view="metadata")),
        admits=frozenset(),
        why="metadata-only view never grants content read access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user_entry(ALICE, roles=["futureRole"])),
        admits=frozenset(),
        why="unmodelled SharePoint role denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"roles": ["read"], "grantedToV2": {"application": {"id": "app-1"}}}),
        admits=frozenset(),
        why="application/unknown principal type denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(
            _user_entry(ALICE, inherited_from={"driveId": "drv-1", "id": "root"}),
            has_unique_permissions=True,
        ),
        admits=frozenset(),
        why="broken inheritance ignores inheritedFrom site/library permissions",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user_entry(ALICE, roles=["owner"]),
            _user_entry(BOB, roles=["read"], inherited_from={"driveId": "drv-1", "id": "root"}),
            has_unique_permissions=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="broken inheritance admits direct Alice only; site member Bob cannot access",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent permissions payload fails closed to nobody",
    ),
    # SharePoint-specific extra invariants
    AclCase(
        id="sp_limited_access_role_denied",
        raw=_raw(_user_entry(ALICE, roles=["sp.limited access"])),
        admits=frozenset(),
        why="SharePoint sp.limited access is traversal-only and never grants content read",
    ),
    AclCase(
        id="site_group_denied",
        raw=_raw(
            {
                "roles": ["read"],
                "grantedToV2": {
                    "siteGroup": {"id": "5", "displayName": "Site Members", "_members": [ALICE]}
                },
            }
        ),
        admits=frozenset(),
        why="SharePoint-local siteGroup fails closed in v1",
    ),
    AclCase(
        id="password_protected_link_denied",
        raw=_raw(
            {
                "roles": ["read"],
                "hasPassword": True,
                "link": {"scope": "anonymous", "type": "view"},
            }
        ),
        admits=frozenset(),
        why="password-protected anonymous sharing link never widens to tenant",
    ),
    AclCase(
        id="specific_people_link_admits_listed_only",
        raw=_raw(
            {
                "roles": ["read"],
                "link": {"scope": "users", "type": "view"},
                "grantedToIdentitiesV2": [{"user": {"email": ALICE}}],
            }
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="specific-people sharing link admits listed attested user only",
    ),
    AclCase(
        id="site_user_contribute_admitted",
        raw=_raw(_user_entry(ALICE, roles=["sp.contribute"], use_site_user=True)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested SharePoint siteUser with sp.contribute maps to user:<uuid>",
    ),
)

SUBJECT = AclSubject(
    name="sharepoint",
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
    single_user_acl=lambda email: _raw(_user_entry(email)),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

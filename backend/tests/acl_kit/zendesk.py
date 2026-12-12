"""The ``zendesk`` ACL kit subject — binds :func:`app.connectors.zendesk.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, an independent Zendesk
source-semantics oracle (tickets vs Help Center articles, public vs private/
internal notes, user segments), a fuzz generator, and the §3 cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.zendesk.acl import (
    ARTICLE_PUBLIC_ROLES,
    ARTICLE_STAFF_ROLES,
    TICKET_AGENT_ONLY_ROLES,
    TICKET_PUBLIC_READ_ROLES,
    map_acl,
)

from .subject import AclCase, AclSubject
from .zendesk_probes import PROBES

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


def _user(
    email: str,
    *,
    role: str = "assignee",
    inherited: bool = False,
    **extra: object,
) -> dict[str, object]:
    return {
        "type": "user",
        "role": role,
        "email": email,
        "inherited": inherited,
        **extra,
    }


def _ticket_raw(
    *entries: Mapping[str, object],
    is_public: bool = True,
    has_internal_comments: bool = False,
    **extra: object,
) -> dict[str, object]:
    return {
        "resource_type": "ticket",
        "is_public": is_public,
        "has_internal_comments": has_internal_comments,
        "permissions": [dict(e) for e in entries],
        **extra,
    }


def _article_raw(
    *entries: Mapping[str, object],
    visibility: str = "everyone",
    draft: bool = False,
    user_segment: Mapping[str, object] | None = None,
    **extra: object,
) -> dict[str, object]:
    return {
        "resource_type": "article",
        "visibility": visibility,
        "draft": draft,
        "user_segment": dict(user_segment) if user_segment is not None else None,
        "permissions": [dict(e) for e in entries],
        **extra,
    }


# --- independent Zendesk source oracle ---------------------------------------


def _is_entry_live(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted") or entry.get("suspended") or entry.get("active") is False:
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
    return True


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent Zendesk source semantics (deliberately permissive superset)."""
    if not isinstance(raw, Mapping) or not _is_entry_live(raw):
        return frozenset()
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()

    resource_type = raw.get("resource_type")
    allowed: set[str] = set()

    if resource_type == "article":
        if raw.get("draft") is True:
            return frozenset()
        visibility = raw.get("visibility")
        if visibility not in {"everyone", "staff", "signed_in_users"}:
            return frozenset()
        direct_only = raw.get("inherited_permissions_disabled") is True
        for entry in permissions:
            if not isinstance(entry, Mapping) or not _is_entry_live(entry):
                continue
            if direct_only and entry.get("inherited") is True:
                continue
            kind = entry.get("type")
            if kind == "everyone" and visibility == "everyone" and not direct_only:
                allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
            elif kind == "user":
                email = entry.get("email")
                uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
                if uid is not None:
                    allowed.add(f"user:{uid}")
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

    if resource_type == "ticket":
        is_public = raw.get("is_public")
        if not isinstance(is_public, bool):
            return frozenset()
        has_internal = raw.get("has_internal_comments", False)
        if not isinstance(has_internal, bool):
            return frozenset()
        direct_only = (
            (not is_public) or has_internal or (raw.get("inherited_permissions_disabled") is True)
        )
        for entry in permissions:
            if not isinstance(entry, Mapping) or not _is_entry_live(entry):
                continue
            if direct_only and entry.get("inherited") is True:
                continue
            kind = entry.get("type")
            role = entry.get("role")
            if kind == "user":
                if direct_only and role in {"requester", "collaborator"}:
                    continue
                email = entry.get("email")
                uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
                if uid is not None:
                    allowed.add(f"user:{uid}")
            elif kind == "group":
                members = entry.get("_members")
                if isinstance(members, list):
                    for member in members:
                        uid = _IDS.get(str(member).casefold())
                        if uid is not None:
                            allowed.add(f"user:{uid}")
            elif kind == "domain":
                domain = entry.get("domain")
                if isinstance(domain, str):
                    allowed |= {
                        f"user:{uid}"
                        for email, uid in _IDS.items()
                        if email.rsplit("@", 1)[-1] == domain.casefold()
                    }
        return frozenset(allowed)

    return frozenset()


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_TICKET_ROLES = (*sorted(TICKET_PUBLIC_READ_ROLES | TICKET_AGENT_ONLY_ROLES), "futureRole", "")
_ARTICLE_ROLES = (*sorted(ARTICLE_PUBLIC_ROLES | ARTICLE_STAFF_ROLES), "futureRole", "")
_TYPES = ("user", "everyone", "group", "domain", "organization", "futureType")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    is_article = rng.random() < 0.45
    roles = _ARTICLE_ROLES if is_article else _TICKET_ROLES
    entries: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 5)):
        kind = rng.choice(_TYPES)
        entry: dict[str, object] = {
            "type": kind,
            "role": rng.choice(roles),
            "inherited": rng.choice((True, False)),
        }
        if kind == "user":
            entry["email"] = rng.choice(_EMAILS)
        elif kind == "domain":
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind == "group":
            entry["group_id"] = rng.choice((10, 20))
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.2:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.15:
            entry["suspended"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["expirationTime"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            entry["view"] = rng.choice(_VIEWS)
        entries.append(entry)

    if is_article:
        vis = rng.choice(("everyone", "staff", "signed_in_users", "unknown"))
        seg: dict[str, object] | None = None
        if rng.random() < 0.5:
            seg = {
                "user_type": vis if vis in {"everyone", "staff", "signed_in_users"} else "staff",
                "group_ids": [20] if rng.random() < 0.4 else [],
                "organization_ids": [5] if rng.random() < 0.2 else [],
                "tags": ["vip"] if rng.random() < 0.2 else [],
            }
        return _article_raw(
            *entries,
            visibility=vis,
            draft=rng.random() < 0.15,
            user_segment=seg,
            inherited_permissions_disabled=rng.random() < 0.2,
        )

    return _ticket_raw(
        *entries,
        is_public=rng.choice((True, False)),
        has_internal_comments=rng.choice((True, False)),
        inherited_permissions_disabled=rng.random() < 0.2,
    )


# --- required & Zendesk-specific cases ---------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_ticket_raw(_user(ALICE, role="assignee")),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested ticket assignee maps to that user principal",
    ),
    AclCase(
        id="public",
        raw=_article_raw({"type": "everyone", "role": "viewer"}, visibility="everyone"),
        admits=frozenset({"tenant"}),
        why="public Help Center article (visibility=everyone) maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_ticket_raw(),
        admits=frozenset(),
        why="ticket with no participants grants nobody",
    ),
    AclCase(
        id="group_only",
        raw=_ticket_raw({"type": "group", "role": "agent", "group_id": 20}),
        admits=frozenset(),
        why="unexpanded Zendesk agent groups fail closed in v1",
    ),
    AclCase(
        id="domain_only",
        raw=_article_raw(
            {"type": "domain", "role": "viewer", "domain": SHARING_DOMAIN},
            visibility="everyone",
        ),
        admits=frozenset(),
        why="no verified domain binding in v1; tenant may contain outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=_ticket_raw(_user(MALLORY, role="assignee")),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_ticket_raw(_user(ALICE, role="assignee", deleted=True)),
        admits=frozenset(),
        why="deleted/revoked user entry grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_ticket_raw(_user(ALICE, role="assignee", expirationTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expirationTime key denies (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_ticket_raw(_user(ALICE, role="assignee", view="metadata")),
        admits=frozenset(),
        why="metadata-only view never grants content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_ticket_raw(_user(ALICE, role="futureRole")),
        admits=frozenset(),
        why="unmodelled Zendesk role denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_ticket_raw({"type": "futureType", "role": "assignee", "email": ALICE}),
        admits=frozenset(),
        why="unmodelled principal type denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_ticket_raw(
            _user(ALICE, role="requester", inherited=True),
            is_public=False,
            has_internal_comments=True,
        ),
        admits=frozenset(),
        why="private/internal-note ticket denies inherited requester access",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_ticket_raw(
            _user(ALICE, role="assignee", inherited=False),
            _user(BOB, role="requester", inherited=True),
            is_public=False,
            has_internal_comments=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="private ticket with internal notes admits direct assignee Alice only, never Bob",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent ACL payload fails closed to nobody",
    ),
    # Extra Zendesk-specific invariants
    AclCase(
        id="staff_article_with_group_restriction_denies",
        raw=_article_raw(
            _user(ALICE, role="staff"),
            visibility="staff",
            user_segment={"user_type": "staff", "group_ids": [20]},
        ),
        admits=frozenset(),
        why="staff Help Center article scoped to unexpanded agent groups fails closed",
    ),
    AclCase(
        id="signed_in_help_center_article_denies",
        raw=_article_raw(
            {"type": "everyone", "role": "viewer"},
            visibility="signed_in_users",
        ),
        admits=frozenset(),
        why="signed_in_users Help Center articles never widen to tenant in v1",
    ),
    AclCase(
        id="suspended_agent_denied",
        raw=_ticket_raw(_user(ALICE, role="assignee", suspended=True)),
        admits=frozenset(),
        why="suspended Zendesk agent is denied",
    ),
)

SUBJECT = AclSubject(
    name="zendesk",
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
    single_user_acl=lambda email: _ticket_raw(_user(email, role="assignee")),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

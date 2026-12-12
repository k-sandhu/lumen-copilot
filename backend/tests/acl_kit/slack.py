"""The ``slack`` ACL kit subject (#1125, ADR-0019 §2).

Binds :func:`app.connectors.slack.acl.map_acl` to the shared INV-2 kit:
one fixture per required ADR-0019 §2 effective-read rule, an independent
Slack source-audience oracle (``_source_admits``), a fuzz generator, and
real cascade probes (:mod:`tests.acl_kit.slack_probes`).
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.slack.acl import CONTENT_READ_ROLES, map_acl

from .slack_probes import PROBES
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
    evaluated_at=datetime(2026, 12, 12, 18, 0, tzinfo=UTC),
)


def _raw(
    *grants: Mapping[str, object],
    channel_type: str = "private",
    is_private: bool = True,
) -> dict[str, object]:
    return {
        "channel_type": channel_type,
        "is_private": is_private,
        "grants": list(grants),
    }


def _user(email: str, *, inherited: bool = False, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "user",
        "role": "member",
        "email": email,
        "deleted": False,
        "is_bot": False,
        "inherited": inherited,
    }
    entry.update(overrides)
    return entry


# --- independent Slack source oracle -----------------------------------------


def _grant_readable_at_source(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted") or entry.get("is_bot") is True:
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
    role = entry.get("role")
    if isinstance(role, str) and role in {"", "none"}:
        return False
    return True


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent model of who Slack itself would let read this channel."""
    channel_type = raw.get("channel_type")
    is_private = raw.get("is_private")
    grants = raw.get("grants")
    if channel_type not in {"public", "private"} or not isinstance(is_private, bool):
        return frozenset()
    if not isinstance(grants, list):
        return frozenset()
    direct_only = is_private or channel_type == "private"
    allowed: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping):
            continue
        if not _grant_readable_at_source(entry):
            continue
        kind = entry.get("type")
        if kind == "public":
            if direct_only:
                continue
            allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        elif kind == "user":
            if direct_only and entry.get("inherited") is True:
                continue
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
        elif kind == "usergroup":
            members = entry.get("_members")
            if isinstance(members, list):
                for member_email in members:
                    uid = _IDS.get(str(member_email).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "outsider@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "futureRole", "none", "")
_TYPES = ("user", "public", "domain", "usergroup", "futureType")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    is_private = rng.random() < 0.55
    channel_type = "private" if is_private else "public"
    grants: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_TYPES)
        entry: dict[str, object] = {"type": kind, "role": rng.choice(_ROLES)}
        if kind == "user":
            entry["email"] = rng.choice(_EMAILS)
            entry["inherited"] = rng.choice((True, False))
            if rng.random() < 0.2:
                entry["is_bot"] = True
        elif kind == "domain":
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test"))
        elif kind == "usergroup":
            entry["handle"] = "eng"
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.25:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["expirationTime"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            entry["view"] = rng.choice(_VIEWS)
        grants.append(entry)
    return _raw(*grants, channel_type=channel_type, is_private=is_private)


# --- required + extra ACL fixtures -------------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="an attested direct private-channel member matched by case-folded email",
    ),
    AclCase(
        id="public",
        raw=_raw({"type": "public", "role": "member"}, channel_type="public", is_private=False),
        admits=frozenset({"tenant"}),
        why="workspace public channel admits the tenant principal",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="a private channel with no mappable members admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw({"type": "usergroup", "role": "member", "handle": "eng", "inherited": False}),
        admits=frozenset(),
        why="Slack usergroups are unexpanded in v1 (fail closed)",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(
            {"type": "domain", "role": "member", "domain": SHARING_DOMAIN},
            channel_type="public",
            is_private=False,
        ),
        admits=frozenset(),
        why="domain-restricted grants never map to tenant in v1 (tenant may include guests)",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user(MALLORY)),
        admits=frozenset(),
        why="an unattested Slack member email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user(ALICE, deleted=True)),
        admits=frozenset(),
        why="a deactivated Slack user grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user(ALICE, expirationTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expirationTime present denies (no time-boxed grants in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user(ALICE, view="metadata")),
        admits=frozenset(),
        why="a metadata-only grant never admits message content",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, role="futureRole")),
        admits=frozenset(),
        why="an unmodelled role fails closed",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"type": "futureType", "role": "member", "inherited": False}),
        admits=frozenset(),
        why="an unmodelled grant type fails closed",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_user(ALICE, inherited=True)),
        admits=frozenset(),
        why="private channels ignore inherited grants",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user(ALICE, inherited=False),
            _user(BOB, inherited=True),
            {"type": "public", "role": "member"},
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="a private channel admits only its direct active attested members",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="missing channel ACL payload fails closed",
    ),
    # --- extra Slack-specific cases ------------------------------------------
    AclCase(
        id="bot_user_denied",
        raw=_raw(_user(ALICE, is_bot=True)),
        admits=frozenset(),
        why="bot accounts never map to human principals",
    ),
    AclCase(
        id="case_folded_email",
        raw=_raw(_user("ALICE@Acme.TEST")),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="Slack email matching is case-folded",
    ),
    *[
        AclCase(
            id=f"content_read_role:{role}",
            raw=_raw(_user(ALICE, role=role)),
            admits=frozenset({f"user:{_IDS[ALICE]}"}),
            why=f"{role} is in Slack's content-read role set",
        )
        for role in sorted(CONTENT_READ_ROLES)
    ],
)

SUBJECT = AclSubject(
    name="slack",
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

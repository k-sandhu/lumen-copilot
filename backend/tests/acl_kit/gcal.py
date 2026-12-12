"""The ``gcal`` ACL kit subject — binds :func:`app.connectors.gcal.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, an independent Google
Calendar source-semantics oracle, a fuzz generator, and the §3 cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.gcal.acl import (
    CALENDAR_READ_ROLES,
    KNOWN_VISIBILITIES,
    PRIVATE_VISIBILITIES,
    map_acl,
)

from .gcal_probes import PROBES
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


def _rule(
    scope_type: str,
    value: str | None = None,
    *,
    role: str = "reader",
    **extra: object,
) -> dict[str, object]:
    scope: dict[str, object] = {"type": scope_type}
    if value is not None:
        scope["value"] = value
    return {"scope": scope, "role": role, **extra}


def _user_rule(email: str, *, role: str = "owner", **extra: object) -> dict[str, object]:
    return _rule("user", email, role=role, **extra)


def _raw(
    *calendar_acl: Mapping[str, object],
    visibility: str = "default",
    organizer: Mapping[str, object] | None = None,
    attendees: Sequence[Mapping[str, object]] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "calendar_acl": list(calendar_acl),
        "visibility": visibility,
        "attendees": list(attendees) if attendees is not None else [],
    }
    if organizer is not None:
        payload["organizer"] = dict(organizer)
    return payload


# --- independent Google Calendar source oracle -------------------------------


def _is_entry_live(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted"):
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
    """Independent Google Calendar source semantics (superset oracle)."""
    calendar_acl = raw.get("calendar_acl")
    if not isinstance(calendar_acl, list):
        return frozenset()
    visibility = raw.get("visibility", "default")
    if visibility is None:
        visibility = "default"
    if not isinstance(visibility, str) or visibility not in KNOWN_VISIBILITIES:
        return frozenset()
    attendees = raw.get("attendees", [])
    if attendees is None:
        attendees = []
    if not isinstance(attendees, list):
        return frozenset()

    is_private = visibility in PRIVATE_VISIBILITIES
    allowed: set[str] = set()

    for rule in calendar_acl:
        if not isinstance(rule, Mapping) or not _is_entry_live(rule):
            continue
        role = rule.get("role")
        if not isinstance(role, str) or role in {"", "none", "freeBusyReader"}:
            continue
        if is_private and role not in {"owner", "writer"}:
            continue
        scope = rule.get("scope")
        if not isinstance(scope, Mapping) or not _is_entry_live(scope):
            continue
        scope_type = scope.get("type")
        if scope_type == "user":
            val = scope.get("value")
            uid = _IDS.get(val.casefold()) if isinstance(val, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
        elif scope_type == "default" and not is_private:
            allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        elif scope_type == "domain" and not is_private:
            domain = scope.get("value")
            if isinstance(domain, str):
                allowed |= {
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == domain.casefold()
                }
        elif scope_type == "group" and not is_private:
            members = scope.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")

    organizer = raw.get("organizer")
    if isinstance(organizer, Mapping) and _is_entry_live(organizer):
        if organizer.get("resource") is not True:
            email = organizer.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")

    for att in attendees:
        if not isinstance(att, Mapping) or not _is_entry_live(att):
            continue
        if att.get("resource") is True:
            continue
        email = att.get("email")
        uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
        if uid is not None:
            allowed.add(f"user:{uid}")

    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES = (*sorted(CALENDAR_READ_ROLES), "freeBusyReader", "none", "futureRole", "")
_SCOPE_TYPES = ("user", "default", "domain", "group", "futureType")
_VISIBILITIES = (*sorted(KNOWN_VISIBILITIES), "futureVisibility")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    rules: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 5)):
        kind = rng.choice(_SCOPE_TYPES)
        scope: dict[str, object] = {"type": kind}
        if kind == "user":
            scope["value"] = rng.choice(_EMAILS)
        elif kind == "domain":
            scope["value"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind == "group":
            scope["value"] = "eng@acme.test"
            scope["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        entry: dict[str, object] = {"scope": scope, "role": rng.choice(_ROLES)}
        if rng.random() < 0.2:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["expirationTime"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            entry["view"] = rng.choice(_VIEWS)
        rules.append(entry)

    attendees: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 3)):
        att: dict[str, object] = {"email": rng.choice(_EMAILS), "responseStatus": "accepted"}
        if rng.random() < 0.15:
            att["resource"] = True
        if rng.random() < 0.15:
            att["deleted"] = True
        if rng.random() < 0.15:
            att["expirationTime"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.15:
            att["view"] = rng.choice(_VIEWS)
        attendees.append(att)

    organizer: dict[str, object] | None = None
    if rng.random() < 0.4:
        organizer = {"email": rng.choice(_EMAILS)}
        if rng.random() < 0.15:
            organizer["deleted"] = True

    return _raw(
        *rules,
        visibility=rng.choice(_VISIBILITIES),
        organizer=organizer,
        attendees=attendees,
    )


# --- required & Google Calendar-specific cases -------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user_rule(ALICE, role="owner")),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested calendar owner on a default-visibility event",
    ),
    AclCase(
        id="public",
        raw=_raw(_rule("default", role="reader"), visibility="public"),
        admits=frozenset({"tenant"}),
        why="public calendar non-private event maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="no calendar rules and no attendees grants nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(_rule("group", "eng@acme.test", role="reader")),
        admits=frozenset(),
        why="groups are unexpanded in v1 — deliberate under-sharing",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(_rule("domain", SHARING_DOMAIN, role="reader")),
        admits=frozenset(),
        why="no verified domain binding in v1; tenant may contain outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user_rule(MALLORY, role="owner")),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user_rule(ALICE, role="owner", deleted=True)),
        admits=frozenset(),
        why="deleted calendar ACL rule grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user_rule(ALICE, role="owner", expirationTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expirationTime key denies (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user_rule(ALICE, role="freeBusyReader")),
        admits=frozenset(),
        why="freeBusyReader reveals only free/busy status, never event content",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user_rule(ALICE, role="futureRole")),
        admits=frozenset(),
        why="unmodelled calendar role denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw(_rule("futureType", ALICE, role="reader")),
        admits=frozenset(),
        why="unmodelled scope type denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(
            _user_rule(ALICE, role="reader"),
            _rule("default", role="reader"),
            visibility="private",
        ),
        admits=frozenset(),
        why="private event ignores inherited calendar readers and public rules",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user_rule(BOB, role="reader"),
            _rule("default", role="reader"),
            visibility="private",
            attendees=[{"email": ALICE, "responseStatus": "accepted"}],
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="private event admits explicit attendee Alice only; reader Bob and tenant denied",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent calendar_acl payload fails closed to nobody",
    ),
    # Extra Google Calendar-specific cases
    AclCase(
        id="private_event_admits_owner_and_attendee_not_reader",
        raw=_raw(
            _user_rule(ALICE, role="owner"),
            _user_rule(BOB, role="reader"),
            visibility="private",
            attendees=[{"email": ALICE, "responseStatus": "accepted"}],
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="private event admits calendar owner Alice but not calendar reader Bob",
    ),
    AclCase(
        id="view_metadata_flag_denied",
        raw=_raw(_user_rule(ALICE, role="reader", view="metadata")),
        admits=frozenset(),
        why="view=metadata flag never grants content access",
    ),
    AclCase(
        id="resource_attendee_ignored",
        raw=_raw(attendees=[{"email": ALICE, "resource": True}]),
        admits=frozenset(),
        why="conference room resource entries never mint user principals",
    ),
)

SUBJECT = AclSubject(
    name="gcal",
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
    single_user_acl=lambda email: _raw(_user_rule(email, role="owner")),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

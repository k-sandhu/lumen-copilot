"""The ``salesforce`` ACL kit subject — binds :func:`app.connectors.salesforce.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, an independent Salesforce
sharing-rule source-semantics oracle, a fuzz generator, and the §3 Account
implicit-sharing cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.salesforce.acl import READ_ACCESS_LEVELS, map_acl

from .salesforce_probes import PROBES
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


def _grant(
    principal_type: str,
    *,
    access_level: str = "Read",
    direct: bool = True,
    row_cause: str = "Manual",
    **extra: object,
) -> dict[str, object]:
    return {
        "principal_type": principal_type,
        "access_level": access_level,
        "row_cause": row_cause,
        "direct": direct,
        **extra,
    }


def _user_grant(email: str, **kwargs: object) -> dict[str, object]:
    return _grant("user", email=email, **kwargs)  # type: ignore[arg-type]


def _raw(
    *grants: Mapping[str, object],
    inherited_disabled: bool = False,
    incomplete: bool = False,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "grants": list(grants),
        "inherited_disabled": inherited_disabled,
    }
    if incomplete:
        payload["incomplete"] = True
    return payload


# --- independent Salesforce source oracle ------------------------------------


def _is_entry_live(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted"):
        return False
    if "active" in entry and entry.get("active") is not True:
        return False
    if "has_read_access" in entry and entry.get("has_read_access") is not True:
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
    """Independent Salesforce sharing-rule source semantics (deliberately permissive)."""
    if raw.get("incomplete") is True:
        return frozenset()
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()
    inherited_disabled = raw.get("inherited_disabled", False)
    if not isinstance(inherited_disabled, bool):
        return frozenset()

    allowed: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping) or not _is_entry_live(entry):
            continue
        level = entry.get("access_level")
        if isinstance(level, str) and level in {"", "None"}:
            continue
        if inherited_disabled and entry.get("direct") is not True:
            continue
        ptype = entry.get("principal_type")
        if ptype == "user":
            email = entry.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
        elif ptype == "public":
            allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        elif ptype == "domain":
            domain = entry.get("domain")
            if isinstance(domain, str):
                allowed |= {
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == domain.casefold()
                }
        elif ptype in {"group", "queue", "role", "role_and_subordinates", "territory"}:
            members = entry.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_LEVELS = (*sorted(READ_ACCESS_LEVELS), "None", "Transfer", "FutureLevel", "")
_TYPES = (
    "user",
    "public",
    "group",
    "queue",
    "role",
    "role_and_subordinates",
    "territory",
    "domain",
    "futureType",
)
_CAUSES = ("Owner", "Manual", "UserRecordAccess", "Rule", "ImplicitParent", "Territory")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    grants: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 6)):
        ptype = rng.choice(_TYPES)
        entry: dict[str, object] = {
            "principal_type": ptype,
            "access_level": rng.choice(_LEVELS),
            "row_cause": rng.choice(_CAUSES),
            "direct": rng.choice((True, False)),
        }
        if ptype == "user":
            entry["email"] = rng.choice(_EMAILS)
        elif ptype == "domain":
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif ptype in {"group", "queue", "role", "role_and_subordinates", "territory"}:
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.2:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["active"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["has_read_access"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["expirationTime"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            entry["view"] = rng.choice(_VIEWS)
        grants.append(entry)

    return _raw(
        *grants,
        inherited_disabled=rng.random() < 0.3,
        incomplete=rng.random() < 0.1,
    )


# --- required & Salesforce-specific cases ------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user_grant(ALICE, access_level="Owner", row_cause="Owner", direct=True)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested Salesforce record owner / UserRecordAccess reader maps to that user",
    ),
    AclCase(
        id="public",
        raw=_raw(_grant("public", access_level="Read", row_cause="PublicKnowledgeBase")),
        admits=frozenset({"tenant"}),
        why="published Public Knowledge Base article (IsVisibleInPkb=True) maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="no sharing grants admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(_grant("group", principal_id="00G000000000001AAA", row_cause="Rule")),
        admits=frozenset(),
        why="Salesforce Public Groups/Queues are unexpanded in v1 — deliberate under-sharing",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(_grant("domain", domain=SHARING_DOMAIN)),
        admits=frozenset(),
        why="no verified domain binding in v1; tenant may contain outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user_grant(MALLORY)),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user_grant(ALICE, deleted=True)),
        admits=frozenset(),
        why="revoked/deleted share row grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user_grant(ALICE, expirationTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expirationTime key denies (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user_grant(ALICE, view="metadata")),
        admits=frozenset(),
        why="metadata-only view never grants content read access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user_grant(ALICE, access_level="Transfer")),
        admits=frozenset(),
        why="unmodelled Salesforce access level denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw(_grant("role_and_subordinates", principal_id="00E000000000001AAA")),
        admits=frozenset(),
        why="unexpanded role_and_subordinates / unknown principal type denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(
            _user_grant(ALICE, row_cause="ImplicitParent", direct=False),
            inherited_disabled=True,
        ),
        admits=frozenset(),
        why="private record (IsPrivate=True / inherited_disabled) ignores inherited parent share",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user_grant(ALICE, access_level="Owner", row_cause="Owner", direct=True),
            _user_grant(BOB, access_level="Read", row_cause="ImplicitParent", direct=False),
            inherited_disabled=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="private record admits only direct owner Alice; Bob's inherited share is ignored",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent grants payload fails closed to nobody",
    ),
    # Extra Salesforce-specific invariants
    AclCase(
        id="role_and_territory_fail_closed",
        raw=_raw(
            _grant("role", principal_id="00E000000000001AAA", row_cause="Rule"),
            _grant("territory", principal_id="0MI000000000001AAA", row_cause="Territory"),
        ),
        admits=frozenset(),
        why="unexpanded Salesforce roles and territories fail closed per INV-2",
    ),
    AclCase(
        id="inactive_user_and_denied_ura_fail_closed",
        raw=_raw(
            _user_grant(ALICE, active=False),
            _user_grant(BOB, has_read_access=False),
        ),
        admits=frozenset(),
        why="inactive Salesforce user or HasReadAccess=False denies access",
    ),
    AclCase(
        id="incomplete_acl_fails_closed",
        raw=_raw(_user_grant(ALICE), incomplete=True),
        admits=frozenset(),
        why="incomplete ACL payload fails closed even when an attested user is listed",
    ),
)

SUBJECT = AclSubject(
    name="salesforce",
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
    single_user_acl=lambda email: _raw(_user_grant(email)),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

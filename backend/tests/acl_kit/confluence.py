"""The ``confluence`` ACL kit subject — binds :func:`app.connectors.confluence.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, an independent Confluence
source-semantics oracle (``space_read ∩ active_page_restrictions``), a fuzz
generator, and the §3 cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.confluence.acl import SPACE_READ_OPERATIONS, SPACE_READ_TARGETS, map_acl

from .confluence_probes import PROBES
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


def _space_entry(
    subject: dict[str, object],
    *,
    op: str = "read",
    target: str = "space",
    **extra: object,
) -> dict[str, object]:
    return {
        "subject": subject,
        "operation": {"key": op, "targetType": target},
        **extra,
    }


def _user_space(email: str, **kwargs: object) -> dict[str, object]:
    op = str(kwargs.pop("op", "read"))
    target = str(kwargs.pop("target", "space"))
    return _space_entry({"type": "user", "email": email}, op=op, target=target, **kwargs)


def _restriction(
    *,
    users: list[dict[str, object]] | None = None,
    groups: list[dict[str, object]] | None = None,
    operation: str = "read",
) -> dict[str, object]:
    return {
        "operation": operation,
        "restrictions": {
            "user": {"results": users or []},
            "group": {"results": groups or []},
        },
    }


def _raw(
    *space_entries: Mapping[str, object],
    restrictions: Sequence[Mapping[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "space_permissions": list(space_entries),
        "read_restrictions": list(restrictions) if restrictions is not None else [],
    }


# --- independent Confluence source oracle ------------------------------------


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


def _source_space_admits(entries: list[object]) -> set[str]:
    allowed: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping) or not _is_entry_live(entry):
            continue
        op = entry.get("operation")
        if not isinstance(op, Mapping):
            continue
        key = op.get("key")
        if isinstance(key, str) and key in {"", "none", "delete"}:
            continue
        subj = entry.get("subject")
        if not isinstance(subj, Mapping) or not _is_entry_live(subj):
            continue
        kind = subj.get("type")
        if kind == "user":
            email = subj.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                allowed.add(f"user:{uid}")
        elif kind == "anonymous":
            allowed |= {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
        elif kind == "domain":
            domain = subj.get("domain")
            if isinstance(domain, str):
                allowed |= {
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == domain.casefold()
                }
        elif kind == "group":
            members = subj.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return allowed


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent Confluence source semantics: space_read ∩ active_restrictions."""
    space_perms = raw.get("space_permissions")
    read_restrictions = raw.get("read_restrictions")
    if not isinstance(space_perms, list) or not isinstance(read_restrictions, list):
        return frozenset()
    effective = _source_space_admits(space_perms)
    if not effective:
        return frozenset()

    for layer in read_restrictions:
        if not isinstance(layer, Mapping) or layer.get("operation") != "read":
            return frozenset()
        restrictions = layer.get("restrictions")
        if not isinstance(restrictions, Mapping):
            return frozenset()
        user_bucket = restrictions.get("user")
        group_bucket = restrictions.get("group")
        raw_users = user_bucket.get("results") if isinstance(user_bucket, Mapping) else None
        raw_groups = group_bucket.get("results") if isinstance(group_bucket, Mapping) else None
        users: list[object] = raw_users if isinstance(raw_users, list) else []
        groups: list[object] = raw_groups if isinstance(raw_groups, list) else []
        if not users and not groups and layer.get("restricted") is not True:
            continue
        layer_allowed: set[str] = set()
        for user in users:
            if not isinstance(user, Mapping) or not _is_entry_live(user):
                continue
            email = user.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
            if uid is not None:
                layer_allowed.add(f"user:{uid}")
        for grp in groups:
            if isinstance(grp, Mapping) and isinstance(grp.get("_members"), list):
                for member in grp["_members"]:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        layer_allowed.add(f"user:{uid}")
        # Page restrictions never admit anonymous/tenant.
        effective = effective & layer_allowed
        if not effective:
            return frozenset()
    return frozenset(effective)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_OPS = (*sorted(SPACE_READ_OPERATIONS), "futureOp", "delete", "")
_TARGETS = (*sorted(SPACE_READ_TARGETS), "comment", "futureTarget")
_SUBJECT_TYPES = ("user", "anonymous", "domain", "group", "futureType")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    space_entries: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 5)):
        kind = rng.choice(_SUBJECT_TYPES)
        subj: dict[str, object] = {"type": kind}
        if kind == "user":
            subj["email"] = rng.choice(_EMAILS)
        elif kind == "domain":
            subj["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind == "group":
            subj["name"] = "eng"
            subj["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        entry: dict[str, object] = {
            "subject": subj,
            "operation": {"key": rng.choice(_OPS), "targetType": rng.choice(_TARGETS)},
        }
        if rng.random() < 0.2:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["expirationTime"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            entry["view"] = rng.choice(_VIEWS)
        space_entries.append(entry)

    layers: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 2)):
        users: list[dict[str, object]] = []
        for _ in range(rng.randint(0, 3)):
            u: dict[str, object] = {"email": rng.choice(_EMAILS)}
            if rng.random() < 0.2:
                u["deleted"] = True
            if rng.random() < 0.2:
                u["expirationTime"] = rng.choice(_EXPIRIES)
            users.append(u)
        groups: list[dict[str, object]] = []
        if rng.random() < 0.3:
            groups.append(
                {"name": "execs", "_members": list(rng.sample(_EMAILS, rng.randint(0, 2)))}
            )
        layers.append(_restriction(users=users, groups=groups))

    return _raw(*space_entries, restrictions=layers)


# --- required & Confluence-specific cases ------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user_space(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested space reader on an unrestricted page",
    ),
    AclCase(
        id="public",
        raw=_raw(_space_entry({"type": "anonymous"})),
        admits=frozenset({"tenant"}),
        why="anonymous public Confluence space without page restrictions maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="no space read permissions grants nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(_space_entry({"type": "group", "name": "eng"})),
        admits=frozenset(),
        why="groups are unexpanded in v1 — deliberate under-sharing",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(_space_entry({"type": "domain", "domain": SHARING_DOMAIN})),
        admits=frozenset(),
        why="no verified domain binding in v1; tenant may contain outside guests",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user_space(MALLORY)),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user_space(ALICE, deleted=True)),
        admits=frozenset(),
        why="deleted space permission grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_user_space(ALICE, expirationTime="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="any expirationTime key denies (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_user_space(ALICE, view="metadata")),
        admits=frozenset(),
        why="metadata-only view never grants content read access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user_space(ALICE, op="futureOp")),
        admits=frozenset(),
        why="unmodelled operation denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw(_space_entry({"type": "futureType"})),
        admits=frozenset(),
        why="unmodelled subject type denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(
            _user_space(ALICE),
            restrictions=[_restriction(groups=[{"name": "execs"}])],
        ),
        admits=frozenset(),
        why="inherited space read is revoked when child page restricts to an unexpanded group",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user_space(ALICE),
            _user_space(BOB),
            restrictions=[_restriction(users=[{"email": ALICE}])],
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="restricted child page admits only Alice; Bob's parent-space grant does not leak",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent ACL payload fails closed to nobody",
    ),
    # Extra Confluence-specific invariants
    AclCase(
        id="restricted_child_in_public_space",
        raw=_raw(
            _space_entry({"type": "anonymous"}),
            restrictions=[_restriction(users=[{"email": ALICE}])],
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="restricted child in anonymous public space narrows from tenant to Alice only",
    ),
    AclCase(
        id="missing_read_restrictions_fails_closed",
        raw={"space_permissions": [_user_space(ALICE)]},
        admits=frozenset(),
        why="omitting read_restrictions fails closed rather than serving space-wide access",
    ),
)

SUBJECT = AclSubject(
    name="confluence",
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
    single_user_acl=lambda email: _raw(_user_space(email)),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

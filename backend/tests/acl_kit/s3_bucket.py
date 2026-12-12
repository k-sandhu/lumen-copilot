"""The ``s3_bucket`` ACL kit subject — binds :func:`app.connectors.s3_bucket.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, an independent S3/bucket
source-semantics oracle (bucket/prefix policy + object allow-list narrowing +
direct-only inheritance reduction), a fuzz generator, and the §3 cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.s3_bucket.acl import OBJECT_READ_ACTIONS, map_acl

from .s3_bucket_probes import PROBES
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
    action: str = "s3:GetObject",
    **extra: object,
) -> dict[str, object]:
    return {"type": principal_type, "action": action, **extra}


def _user_grant(email: str, *, action: str = "s3:GetObject", **extra: object) -> dict[str, object]:
    return _grant("user", action=action, email=email, **extra)


def _raw(
    *bucket_grants: Mapping[str, object],
    object_grants: Sequence[Mapping[str, object]] = (),
    inherit_policy: bool = True,
) -> dict[str, object]:
    return {
        "bucket_grants": list(bucket_grants),
        "object_grants": list(object_grants),
        "inherit_policy": inherit_policy,
    }


# --- independent S3 source oracle --------------------------------------------


def _is_entry_live(entry: Mapping[str, object]) -> bool:
    effect = entry.get("effect")
    if effect is not None and effect != "allow":
        return False
    if entry.get("deleted") or entry.get("revoked"):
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


def _source_eval_grants(entries: list[object]) -> set[str]:
    allowed: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping) or not _is_entry_live(entry):
            continue
        action = entry.get("action") if entry.get("action") is not None else entry.get("role")
        if isinstance(action, str) and action in {
            "",
            "s3:PutObject",
            "s3:DeleteObject",
            "s3:HeadObject",
        }:
            continue
        kind = entry.get("type")
        if kind == "user":
            email = entry.get("email")
            uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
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
            members = entry.get("_members")
            if isinstance(members, list):
                for member in members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")
    return allowed


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent object-storage source semantics."""
    if raw.get("acl_incomplete") is True:
        return frozenset()
    bucket_grants = raw.get("bucket_grants")
    object_grants = raw.get("object_grants")
    if not isinstance(bucket_grants, list) or not isinstance(object_grants, list):
        return frozenset()
    inherit = raw.get("inherit_policy", True)
    if not isinstance(inherit, bool):
        return frozenset()
    if not inherit:
        return frozenset(_source_eval_grants(object_grants))
    bucket_allowed = _source_eval_grants(bucket_grants)
    if not bucket_allowed:
        return frozenset()
    if not object_grants and raw.get("object_restricted") is not True:
        return frozenset(bucket_allowed)
    object_allowed = _source_eval_grants(object_grants)
    return frozenset(bucket_allowed & object_allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ACTIONS = (*sorted(OBJECT_READ_ACTIONS), "s3:PutObject", "s3:HeadObject", "futureAction", "")
_TYPES = ("user", "public", "domain", "group", "iam_role", "futureType")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _rand_grant(rng: random.Random) -> dict[str, object]:
    kind = rng.choice(_TYPES)
    entry: dict[str, object] = {"type": kind, "action": rng.choice(_ACTIONS)}
    if kind == "user":
        entry["email"] = rng.choice(_EMAILS)
    elif kind == "domain":
        entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
    elif kind == "group":
        entry["group"] = "eng"
        entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
    if rng.random() < 0.15:
        entry["effect"] = rng.choice(("allow", "deny"))
    if rng.random() < 0.15:
        entry["deleted"] = rng.choice((True, False))
    if rng.random() < 0.15:
        entry["expirationTime"] = rng.choice(_EXPIRIES)
    if rng.random() < 0.15:
        entry["view"] = rng.choice(_VIEWS)
    return entry


def _generate(rng: random.Random) -> dict[str, object]:
    bucket_entries = [_rand_grant(rng) for _ in range(rng.randint(0, 5))]
    object_entries = [_rand_grant(rng) for _ in range(rng.randint(0, 3))]
    return _raw(
        *bucket_entries,
        object_grants=object_entries,
        inherit_policy=rng.choice((True, True, False)),
    )


# --- required & S3-specific cases -------------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user_grant(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested user with s3:GetObject on bucket/prefix policy",
    ),
    AclCase(
        id="public",
        raw=_raw(_grant("public")),
        admits=frozenset({"tenant"}),
        why="publicly readable bucket without object restrictions maps to tenant",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="empty bucket and object grants admit nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(_grant("group", group="eng")),
        admits=frozenset(),
        why="groups are unexpanded in v1 — deliberate under-sharing",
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
        why="deleted/revoked grant admits nobody",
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
        why="metadata-only view never grants object content read access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user_grant(ALICE, action="s3:PutObject")),
        admits=frozenset(),
        why="non-read action denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw(_grant("iam_role", arn="arn:aws:iam::123456789012:role/app")),
        admits=frozenset(),
        why="unmodelled IAM role principal denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_user_grant(ALICE), object_grants=[], inherit_policy=False),
        admits=frozenset(),
        why="inherited bucket policy grant is ignored when inherit_policy=False",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _user_grant(ALICE),
            _user_grant(BOB),
            object_grants=[_user_grant(ALICE)],
            inherit_policy=False,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="direct-only object grants admit only Alice; Bob's bucket grant does not leak",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent ACL payload fails closed to nobody",
    ),
    # Extra S3-specific invariants
    AclCase(
        id="narrowed_object_in_public_bucket",
        raw=_raw(
            _grant("public"),
            object_grants=[_user_grant(ALICE)],
            inherit_policy=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="object allow-list in public bucket narrows from tenant to Alice only",
    ),
    AclCase(
        id="explicit_deny_effect_grants_nobody",
        raw=_raw(_user_grant(ALICE, effect="deny")),
        admits=frozenset(),
        why="explicit IAM deny effect never grants access",
    ),
)

SUBJECT = AclSubject(
    name="s3_bucket",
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

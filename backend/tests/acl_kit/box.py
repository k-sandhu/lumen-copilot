"""The ``box`` ACL kit subject — binds :func:`app.connectors.box.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, Box-specific negative cases
(open/company shared links fail closed, ``uploader`` role denied, pending /
rejected / inactive collaborators denied, allow-list intersection), an
independent permissive Box source oracle, a fuzz generator, and the §3 cascade
probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.box.acl import CONTENT_READ_ROLES, map_acl

from .box_probes import PROBES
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
    owner: Mapping[str, object] | None = None,
    shared_link: Mapping[str, object] | None = None,
    direct_only: bool = False,
    item_status: str = "active",
    allow_list: list[Mapping[str, object]] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "item_status": item_status,
        "collaborations": list(entries),
        "inherited_permissions_disabled": direct_only,
    }
    if owner is not None:
        payload["owner"] = dict(owner)
    if shared_link is not None:
        payload["shared_link"] = dict(shared_link)
    if allow_list is not None:
        payload["allow_list"] = [dict(a) for a in allow_list]
    return payload


def _collab(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "role": "viewer",
        "status": "accepted",
        "accessible_by": {"type": "user", "login": email},
    }
    entry.update(overrides)
    return entry


# --- independent Box source oracle -------------------------------------------


def _entry_live_at_source(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted") or entry.get("revoked"):
        return False
    for key in ("expires_at", "expirationTime"):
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


def _source_subject_principals(subject: Mapping[str, object]) -> set[str]:
    if not _entry_live_at_source(subject):
        return set()
    user_status = subject.get("status")
    if user_status is not None and user_status != "active":
        return set()
    kind = subject.get("type")
    if kind == "user":
        email = subject.get("login") or subject.get("email")
        uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
        return {f"user:{uid}"} if uid is not None else set()
    if kind == "anyone":
        return {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
    if kind in {"domain", "company", "enterprise"}:
        domain = subject.get("domain")
        if not isinstance(domain, str):
            return set()
        return {
            f"user:{uid}"
            for email, uid in _IDS.items()
            if email.rsplit("@", 1)[-1] == domain.casefold()
        }
    if kind == "group":
        members = subject.get("_members")
        if isinstance(members, list):
            return {
                f"user:{uid}" for m in members if (uid := _IDS.get(str(m).casefold())) is not None
            }
    return set()


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent permissive Box source semantics."""
    item_status = raw.get("item_status")
    if item_status is not None and item_status != "active":
        return frozenset()
    collaborations = raw.get("collaborations")
    if not isinstance(collaborations, list):
        return frozenset()

    direct_only = raw.get("inherited_permissions_disabled") is True
    allowed: set[str] = set()

    owner = raw.get("owner")
    if isinstance(owner, Mapping) and not (direct_only and owner.get("inherited") is True):
        if owner.get("type") in {None, "user"}:
            allowed |= _source_subject_principals({**owner, "type": "user"})

    for entry in collaborations:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and entry.get("inherited") is True:
            continue
        if not _entry_live_at_source(entry):
            continue
        status = entry.get("status")
        if status is not None and status != "accepted":
            continue
        role = entry.get("role")
        if isinstance(role, str) and role in {"", "uploader", "none"}:
            continue
        subject = entry.get("accessible_by")
        if isinstance(subject, Mapping):
            allowed |= _source_subject_principals(subject)
        elif subject is None:
            allowed |= _source_subject_principals(entry)

    # Box company shared_link admits domain users only (NOT tenant/guest).
    shared_link = raw.get("shared_link")
    if isinstance(shared_link, Mapping):
        access = shared_link.get("access")
        if access == "company":
            domain = shared_link.get("domain", SHARING_DOMAIN)
            if isinstance(domain, str):
                allowed |= {
                    f"user:{uid}"
                    for email, uid in _IDS.items()
                    if email.rsplit("@", 1)[-1] == domain.casefold()
                }
        elif access == "open" and not shared_link.get("is_password_enabled"):
            # Note: open shared links fail closed in map_acl (never yield tenant),
            # so map_acl stays a strict subset even when the source is open.
            allowed |= {f"user:{uid}" for uid in _IDS.values()}

    if "allow_list" in raw and raw["allow_list"] is not None:
        raw_allow = raw["allow_list"]
        if not isinstance(raw_allow, list):
            return frozenset()
        narrow: set[str] = set()
        for item in raw_allow:
            if isinstance(item, Mapping):
                narrow |= _source_subject_principals(item)
        allowed &= narrow

    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_ROLES = (*sorted(CONTENT_READ_ROLES), "uploader", "future_role", "")
_TYPES = ("user", "anyone", "group", "domain", "company", "future_type")
_STATUSES = ("accepted", "pending", "rejected")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    entries: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 5)):
        kind = rng.choice(_TYPES)
        subj: dict[str, object] = {"type": kind}
        if kind == "user":
            subj["login"] = rng.choice(_EMAILS)
            if rng.random() < 0.2:
                subj["status"] = rng.choice(("active", "inactive"))
        elif kind in {"domain", "company"}:
            subj["domain"] = rng.choice((SHARING_DOMAIN, "partner.test"))
        elif kind == "group":
            subj["name"] = "eng-group"
            subj["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        entry: dict[str, object] = {
            "role": rng.choice(_ROLES),
            "status": rng.choice(_STATUSES),
            "accessible_by": subj,
        }
        if rng.random() < 0.2:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.2:
            entry["expires_at"] = rng.choice(_EXPIRIES)
        if rng.random() < 0.2:
            entry["view"] = rng.choice(_VIEWS)
        if rng.random() < 0.4:
            entry["inherited"] = rng.choice((True, False))
        entries.append(entry)

    owner: dict[str, object] | None = None
    if rng.random() < 0.3:
        owner = {"type": "user", "login": rng.choice(_EMAILS)}
        if rng.random() < 0.2:
            owner["status"] = "inactive"

    shared_link: dict[str, object] | None = None
    if rng.random() < 0.35:
        shared_link = {
            "access": rng.choice(("open", "company", "collaborators")),
            "is_password_enabled": rng.choice((True, False)),
            "domain": SHARING_DOMAIN,
        }

    return _raw(
        *entries,
        owner=owner,
        shared_link=shared_link,
        direct_only=rng.random() < 0.35,
        item_status=rng.choice(("active", "active", "active", "trashed")),
    )


# --- required & Box-specific cases -------------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_collab(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested collaborator matched by case-folded Box login email",
    ),
    AclCase(
        id="public",
        raw=_raw({"role": "viewer", "status": "accepted", "accessible_by": {"type": "anyone"}}),
        admits=frozenset({"tenant"}),
        why="explicit unguarded anyone collaboration maps to tenant principal",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="empty collaboration list with no owner grants nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(
            {
                "role": "viewer",
                "status": "accepted",
                "accessible_by": {"type": "group", "name": "box-eng"},
            }
        ),
        admits=frozenset(),
        why="enterprise Box groups are unexpanded in v1 and fail closed",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(shared_link={"access": "company", "domain": SHARING_DOMAIN}),
        admits=frozenset(),
        why="Box company/domain shared link fails closed without verified tenant binding",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_collab(MALLORY)),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_collab(ALICE, deleted=True)),
        admits=frozenset(),
        why="deleted/revoked collaboration grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_collab(ALICE, expires_at="2099-01-01T00:00:00Z")),
        admits=frozenset(),
        why="ANY expires_at key present denies (v1 models no time-boxed shares)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_collab(ALICE, view="metadata")),
        admits=frozenset(),
        why="metadata-only view never grants content read access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_collab(ALICE, role="future_role")),
        admits=frozenset(),
        why="unmodelled Box collaboration role fails closed",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw(
            {
                "role": "viewer",
                "status": "accepted",
                "accessible_by": {"type": "future_type"},
            }
        ),
        admits=frozenset(),
        why="unmodelled accessible_by type fails closed",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_collab(ALICE, inherited=True), direct_only=True),
        admits=frozenset(),
        why="inherited folder collaboration ignored when direct-only reduction is enabled",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _collab(ALICE, inherited=False),
            _collab(BOB, inherited=True),
            direct_only=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="direct-only reduction admits only direct file collaborator Alice",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent collaborations payload fails closed to nobody",
    ),
    # --- Box-specific cases ---
    AclCase(
        id="open_shared_link_fails_closed",
        raw=_raw(
            shared_link={
                "access": "open",
                "effective_access": "open",
                "is_password_enabled": False,
            }
        ),
        admits=frozenset(),
        why="Box open shared_link fails closed in v1 and never widens to tenant",
    ),
    AclCase(
        id="uploader_role_denied",
        raw=_raw(_collab(ALICE, role="uploader")),
        admits=frozenset(),
        why="Box uploader role is upload-only and grants no content read access",
    ),
    AclCase(
        id="pending_collaboration_denied",
        raw=_raw(_collab(ALICE, status="pending")),
        admits=frozenset(),
        why="pending collaboration invite is not yet accepted",
    ),
    AclCase(
        id="trashed_item_denies_owner_and_collaborators",
        raw=_raw(
            _collab(BOB),
            owner={"type": "user", "login": ALICE},
            item_status="trashed",
        ),
        admits=frozenset(),
        why="trashed Box items deny everyone including the owner",
    ),
    AclCase(
        id="owner_plus_collaborator_union",
        raw=_raw(_collab(BOB, role="editor"), owner={"type": "user", "login": ALICE}),
        admits=frozenset({f"user:{_IDS[ALICE]}", f"user:{_IDS[BOB]}"}),
        why="active Box file admits both attested owner and accepted collaborator",
    ),
)

SUBJECT = AclSubject(
    name="box",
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
    single_user_acl=lambda email: _raw(_collab(email)),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

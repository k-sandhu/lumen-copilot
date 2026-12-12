"""The ``gitlab`` ACL kit subject — binds :func:`app.connectors.gitlab.acl.map_acl`.

Provides every ADR-0019 §2 effective-read fixture, an independent GitLab
source-semantics oracle (visibility + feature access + confidentiality + role
levels + direct-only reduction), a fuzz generator, and the §3 cascade probes.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.gitlab.acl import (
    GUEST_READ_ACCESS_LEVELS,
    REPORTER_READ_ACCESS_LEVELS,
    map_acl,
)

from .gitlab_probes import PROBES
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


def _member(
    email: str | None = None,
    *,
    access_level: int = 30,
    entry_type: str = "user",
    state: str | None = "active",
    expires_at: object = None,
    **extra: object,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": entry_type,
        "access_level": access_level,
        "state": state,
        "expires_at": expires_at,
        **extra,
    }
    if email is not None:
        entry["email"] = email
    return entry


def _raw(
    *members: Mapping[str, object],
    visibility: str = "private",
    resource_type: str = "project",
    feature_access_level: str = "enabled",
    confidential: bool = False,
    inherited_disabled: bool = False,
) -> dict[str, object]:
    return {
        "visibility": visibility,
        "members": [dict(m) for m in members],
        "resource_type": resource_type,
        "feature_access_level": feature_access_level,
        "confidential": confidential,
        "inherited_disabled": inherited_disabled,
    }


# --- independent GitLab source oracle ----------------------------------------


def _parse_expiry_live(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or not value:
        return False
    try:
        ts = value if "T" in value else f"{value}T23:59:59+00:00"
        return datetime.fromisoformat(ts.replace("Z", "+00:00")) > CONTEXT.evaluated_at
    except ValueError:
        return False


def _is_member_live(entry: Mapping[str, object]) -> bool:
    if entry.get("deleted") or entry.get("bot") is True:
        return False
    state = entry.get("state")
    if state is not None and state != "active":
        return False
    if entry.get("view") == "metadata":
        return False
    if not _parse_expiry_live(entry.get("expires_at")):
        return False
    if "expirationTime" in entry and not _parse_expiry_live(entry.get("expirationTime")):
        return False
    return True


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    """Independent GitLab source semantics: visibility + feature + roles."""
    visibility = raw.get("visibility")
    members = raw.get("members")
    if visibility not in {"public", "internal", "private"} or not isinstance(members, list):
        return frozenset()

    resource_type = raw.get("resource_type", "project")
    if resource_type not in {
        "project",
        "issue",
        "wiki",
        "repository",
        "merge_request",
        "confidential_issue",
    }:
        return frozenset()

    feature_access = raw.get("feature_access_level", "enabled")
    if feature_access not in {"enabled", "private", "disabled"} or feature_access == "disabled":
        return frozenset()

    confidential = raw.get("confidential", False)
    inherited_disabled = raw.get("inherited_disabled", False)
    if not isinstance(confidential, bool) or not isinstance(inherited_disabled, bool):
        return frozenset()

    # Public project with enabled feature & non-confidential & not direct-only
    # admits everyone (including tenant wildcard).
    if (
        visibility == "public"
        and feature_access == "enabled"
        and not confidential
        and resource_type != "confidential_issue"
        and not inherited_disabled
    ):
        return frozenset({"tenant"} | {f"user:{uid}" for uid in _IDS.values()})

    allowed: set[str] = set()

    # GitLab "internal" visibility admits instance users (SHARING_DOMAIN), never
    # external guests or the blanket "tenant" wildcard.
    if (
        visibility == "internal"
        and feature_access == "enabled"
        and not confidential
        and resource_type != "confidential_issue"
        and not inherited_disabled
    ):
        allowed |= {
            f"user:{uid}"
            for email, uid in _IDS.items()
            if email.rsplit("@", 1)[-1] == SHARING_DOMAIN
        }

    needs_reporter = confidential or resource_type in {
        "repository",
        "merge_request",
        "confidential_issue",
    }
    valid_levels = REPORTER_READ_ACCESS_LEVELS if needs_reporter else GUEST_READ_ACCESS_LEVELS

    for entry in members:
        if not isinstance(entry, Mapping) or not _is_member_live(entry):
            continue
        if inherited_disabled and not (
            entry.get("inherited") is False or entry.get("membership_type") == "direct"
        ):
            continue
        level = entry.get("access_level")
        if not isinstance(level, int) or isinstance(level, bool):
            continue
        if level in {0, 5}:
            continue
        if level not in valid_levels and level < 10:
            continue
        if needs_reporter and level < 20:
            continue

        kind = entry.get("type", "user")
        if kind == "user":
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
            grp_members = entry.get("_members")
            if isinstance(grp_members, list):
                for member in grp_members:
                    uid = _IDS.get(str(member).casefold())
                    if uid is not None:
                        allowed.add(f"user:{uid}")

    return frozenset(allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_VISIBILITIES = ("private", "internal", "public", "unknown")
_RESOURCES = ("project", "issue", "wiki", "repository", "merge_request", "confidential_issue")
_FEATURE_LEVELS = ("enabled", "private", "disabled")
_ACCESS_LEVELS = (0, 5, *sorted(GUEST_READ_ACCESS_LEVELS), 99)
_ENTRY_TYPES = ("user", "group", "domain", "deploy_token", "futureType")
_STATES = ("active", "blocked", "deactivated", None)
_EXPIRES = (None, "2099-01-01", "2001-01-01", "")
_VIEWS = ("metadata", "", None)


def _generate(rng: random.Random) -> dict[str, object]:
    members: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 5)):
        kind = rng.choice(_ENTRY_TYPES)
        entry: dict[str, object] = {
            "type": kind,
            "access_level": rng.choice(_ACCESS_LEVELS),
            "state": rng.choice(_STATES),
            "expires_at": rng.choice(_EXPIRES),
        }
        if kind == "user":
            entry["email"] = rng.choice(_EMAILS)
        elif kind == "domain":
            entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
        elif kind == "group":
            entry["group_id"] = rng.randint(1, 50)
            entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
        if rng.random() < 0.25:
            entry["inherited"] = rng.choice((True, False))
        if rng.random() < 0.15:
            entry["deleted"] = rng.choice((True, False))
        if rng.random() < 0.15:
            entry["bot"] = rng.choice((True, False))
        if rng.random() < 0.15:
            entry["view"] = rng.choice(_VIEWS)
        members.append(entry)

    return _raw(
        *members,
        visibility=rng.choice(_VISIBILITIES),
        resource_type=rng.choice(_RESOURCES),
        feature_access_level=rng.choice(_FEATURE_LEVELS),
        confidential=rng.random() < 0.2,
        inherited_disabled=rng.random() < 0.25,
    )


# --- required & GitLab-specific cases ----------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_member(ALICE, access_level=30)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested active Developer on a private GitLab project",
    ),
    AclCase(
        id="public",
        raw=_raw(visibility="public"),
        admits=frozenset({"tenant"}),
        why="public GitLab project with enabled feature maps to tenant principal",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(visibility="private"),
        admits=frozenset(),
        why="private project with no members grants nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw(_member(entry_type="group", group_id=42, access_level=30)),
        admits=frozenset(),
        why="unexpanded shared groups grant nobody in v1 — deliberate under-sharing",
    ),
    AclCase(
        id="domain_only",
        raw=_raw(visibility="internal"),
        admits=frozenset(),
        why="GitLab internal visibility has no verified instance↔tenant domain binding in v1",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_member(MALLORY, access_level=30)),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_member(ALICE, access_level=30, state="blocked")),
        admits=frozenset(),
        why="blocked/revoked GitLab member grants nobody",
    ),
    AclCase(
        id="expiring_entry",
        raw=_raw(_member(ALICE, access_level=30, expires_at="2099-01-01")),
        admits=frozenset(),
        why="any non-null expires_at denies (no acl_expires_at in v1)",
    ),
    AclCase(
        id="metadata_only_entry",
        raw=_raw(_member(ALICE, access_level=5)),
        admits=frozenset(),
        why="GitLab Minimal Access (level 5) never grants content read access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_member(ALICE, access_level=99)),
        admits=frozenset(),
        why="unmodelled GitLab access_level denies that entry",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw(_member(ALICE, entry_type="deploy_token", access_level=30)),
        admits=frozenset(),
        why="unmodelled principal type denies that entry",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(
            _member(ALICE, access_level=30, inherited=True),
            inherited_disabled=True,
        ),
        admits=frozenset(),
        why="inherited group member is denied when direct-only reduction is enabled",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(
            _member(ALICE, access_level=30, inherited=False),
            _member(BOB, access_level=30, inherited=True),
            inherited_disabled=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="direct-only project admits Alice (direct) and excludes Bob (inherited)",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent ACL payload fails closed to nobody",
    ),
    # Extra GitLab-specific invariants
    AclCase(
        id="confidential_issue_in_public_project",
        raw=_raw(
            _member(ALICE, access_level=20),
            _member(BOB, access_level=10),
            visibility="public",
            resource_type="confidential_issue",
            confidential=True,
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="confidential issue in public project requires Reporter (20+), never tenant or Guest",
    ),
    AclCase(
        id="guest_denied_private_repository",
        raw=_raw(
            _member(ALICE, access_level=10),
            visibility="private",
            resource_type="repository",
        ),
        admits=frozenset(),
        why="Guest (10) cannot read private repository files; Reporter (20+) is required",
    ),
    AclCase(
        id="private_feature_in_public_project",
        raw=_raw(
            _member(ALICE, access_level=30),
            visibility="public",
            feature_access_level="private",
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="private feature access level on a public project restricts to explicit members",
    ),
    AclCase(
        id="disabled_feature_denies_all",
        raw=_raw(
            _member(ALICE, access_level=50),
            visibility="public",
            feature_access_level="disabled",
        ),
        admits=frozenset(),
        why="disabled feature denies everyone, even project owners on public projects",
    ),
)

SUBJECT = AclSubject(
    name="gitlab",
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
    single_user_acl=lambda email: _raw(_member(email, access_level=30)),
    cascade_probes=PROBES,
)

__all__ = ["ALICE", "BOB", "CONTEXT", "GUEST", "MALLORY", "SHARING_DOMAIN", "SUBJECT"]

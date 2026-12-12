"""The ``jira`` ACL subject — binds Jira Cloud's real ``map_acl`` to the INV-2 kit."""

from __future__ import annotations

import random
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from app.connectors.base import AclMappingContext
from app.connectors.jira.acl import BROWSE_PERMISSIONS, map_acl

from .jira_probes import PROBES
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
    issue_security: object = None,
    direct_only: bool = False,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "grants": list(entries),
        "inheritedPermissionsDisabled": direct_only,
    }
    if issue_security is not None:
        payload["issue_security"] = issue_security
    return payload


def _user(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "permission": "BROWSE_PROJECTS",
        "type": "user",
        "emailAddress": email,
    }
    entry.update(overrides)
    return entry


def _sec_user(email: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {"type": "user", "emailAddress": email}
    entry.update(overrides)
    return entry


# --- independent source oracle -----------------------------------------------


def _entry_readable_at_source(entry: Mapping[str, object], *, require_browse: bool) -> bool:
    if entry.get("deleted"):
        return False
    if entry.get("active") is False:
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
    if require_browse:
        perm = entry.get("permission")
        if isinstance(perm, str) and perm not in BROWSE_PERMISSIONS and perm in {"", "NONE"}:
            return False
    return True


def _principals_for_entry(entry: Mapping[str, object]) -> set[str]:
    kind = entry.get("type")
    if kind == "user":
        email = entry.get("emailAddress")
        uid = _IDS.get(email.casefold()) if isinstance(email, str) else None
        return {f"user:{uid}"} if uid is not None else set()
    if kind == "anyone":
        return {"tenant"} | {f"user:{uid}" for uid in _IDS.values()}
    if kind == "domain":
        domain = entry.get("domain")
        if not isinstance(domain, str):
            return set()
        return {
            f"user:{uid}"
            for email, uid in _IDS.items()
            if email.rsplit("@", 1)[-1] == domain.casefold()
        }
    if kind in {"group", "projectRole"}:
        members = entry.get("_members")
        if not isinstance(members, list):
            return set()
        found = (_IDS.get(str(m).casefold()) for m in members)
        return {f"user:{uid}" for uid in found if uid is not None}
    return set()


def _source_eval_entries(
    entries: list[object], *, direct_only: bool, require_browse: bool
) -> set[str]:
    allowed: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if direct_only and entry.get("inherited") is True:
            continue
        if not _entry_readable_at_source(entry, require_browse=require_browse):
            continue
        allowed |= _principals_for_entry(entry)
    return allowed


def _source_admits(raw: Mapping[str, object]) -> frozenset[str]:
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()
    direct_only = raw.get("inheritedPermissionsDisabled") is True
    project_allowed = _source_eval_entries(grants, direct_only=direct_only, require_browse=True)
    if not project_allowed:
        return frozenset()
    if "issue_security" in raw and raw["issue_security"] is not None:
        sec = raw["issue_security"]
        if not isinstance(sec, Mapping):
            return frozenset()
        members = sec.get("members")
        if not isinstance(members, list):
            return frozenset()
        sec_allowed = _source_eval_entries(members, direct_only=direct_only, require_browse=False)
        return frozenset(project_allowed & sec_allowed)
    return frozenset(project_allowed)


# --- fuzz generator ----------------------------------------------------------

_EMAILS = (ALICE, BOB, MALLORY, GUEST, "nobody@elsewhere.test")
_PERMS = ("BROWSE_PROJECTS", "EDIT_ISSUES", "ADMINISTER_PROJECTS", "NONE", "")
_TYPES = ("user", "anyone", "domain", "group", "projectRole", "applicationRole")
_EXPIRIES = ("2099-01-01T00:00:00Z", "2001-01-01T00:00:00Z", "", None)
_VIEWS = ("metadata", "", None)


def _gen_entry(rng: random.Random, *, with_perm: bool) -> dict[str, object]:
    kind = rng.choice(_TYPES)
    entry: dict[str, object] = {"type": kind}
    if with_perm:
        entry["permission"] = rng.choice(_PERMS)
    if kind == "user":
        entry["emailAddress"] = rng.choice(_EMAILS)
        if rng.random() < 0.2:
            entry["active"] = rng.choice((True, False))
    elif kind == "domain":
        entry["domain"] = rng.choice((SHARING_DOMAIN, "partner.test", "elsewhere.test"))
    elif kind in {"group", "projectRole"}:
        entry["name"] = "jira-eng"
        entry["_members"] = list(rng.sample(_EMAILS, rng.randint(0, 2)))
    if rng.random() < 0.2:
        entry["deleted"] = rng.choice((True, False))
    if rng.random() < 0.2:
        entry["expirationTime"] = rng.choice(_EXPIRIES)
    if rng.random() < 0.2:
        entry["view"] = rng.choice(_VIEWS)
    if rng.random() < 0.35:
        entry["inherited"] = rng.choice((True, False))
    return entry


def _generate(rng: random.Random) -> dict[str, object]:
    grants = [_gen_entry(rng, with_perm=True) for _ in range(rng.randint(0, 5))]
    issue_security: object = None
    if rng.random() < 0.45:
        sec_members = [_gen_entry(rng, with_perm=False) for _ in range(rng.randint(0, 4))]
        issue_security = {"level_id": "lvl-1", "members": sec_members}
    return _raw(*grants, issue_security=issue_security, direct_only=rng.random() < 0.35)


# --- required & Jira-specific cases ------------------------------------------

_CASES: tuple[AclCase, ...] = (
    AclCase(
        id="direct_user",
        raw=_raw(_user(ALICE)),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="attested user holding BROWSE_PROJECTS maps to user:<uuid>",
    ),
    AclCase(
        id="public",
        raw=_raw({"permission": "BROWSE_PROJECTS", "type": "anyone"}),
        admits=frozenset({"tenant"}),
        why="public/anonymous Jira project maps to the tenant-wide principal",
    ),
    AclCase(
        id="empty_acl",
        raw=_raw(),
        admits=frozenset(),
        why="empty project permission scheme admits nobody",
    ),
    AclCase(
        id="group_only",
        raw=_raw({"permission": "BROWSE_PROJECTS", "type": "group", "name": "jira-eng"}),
        admits=frozenset(),
        why="unexpanded Jira groups fail closed in v1",
    ),
    AclCase(
        id="domain_only",
        raw=_raw({"permission": "BROWSE_PROJECTS", "type": "domain", "domain": SHARING_DOMAIN}),
        admits=frozenset(),
        why="domain-only grants deny in v1 (tenant may contain outside guests)",
    ),
    AclCase(
        id="unattested_user",
        raw=_raw(_user(MALLORY)),
        admits=frozenset(),
        why="unattested email maps to nothing",
    ),
    AclCase(
        id="revoked_entry",
        raw=_raw(_user(ALICE, deleted=True)),
        admits=frozenset(),
        why="revoked/deleted permission grant denies",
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
        why="metadata-only view never grants issue content access",
    ),
    AclCase(
        id="unknown_role",
        raw=_raw(_user(ALICE, permission="ADMINISTER_PROJECTS")),
        admits=frozenset(),
        why="non-BROWSE_PROJECTS permission does not grant issue content read",
    ),
    AclCase(
        id="unknown_type",
        raw=_raw({"permission": "BROWSE_PROJECTS", "type": "applicationRole"}),
        admits=frozenset(),
        why="unmodelled holder type fails closed",
    ),
    AclCase(
        id="inherited_under_reduction",
        raw=_raw(_user(ALICE, inherited=True), direct_only=True),
        admits=frozenset(),
        why="inherited grant ignored when direct-only reduction is enabled",
    ),
    AclCase(
        id="limited_access_direct_only",
        raw=_raw(_user(ALICE, inherited=False), _user(BOB, inherited=True), direct_only=True),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="limited-access direct-only mode admits only direct principals",
    ),
    AclCase(
        id="missing_acl_payload",
        raw={},
        admits=frozenset(),
        why="absent grants field fails closed to empty set",
    ),
    # Jira-specific issue security scheme cases
    AclCase(
        id="issue_security_narrows_project_browse",
        raw=_raw(
            _user(ALICE),
            _user(BOB),
            issue_security={"level_id": "10001", "members": [_sec_user(ALICE)]},
        ),
        admits=frozenset({f"user:{_IDS[ALICE]}"}),
        why="issue-level security intersects project browse grants (Bob excluded)",
    ),
    AclCase(
        id="issue_security_group_only_fails_closed",
        raw=_raw(
            _user(ALICE),
            issue_security={
                "level_id": "10002",
                "members": [{"type": "group", "name": "secops"}],
            },
        ),
        admits=frozenset(),
        why="restricted security level with unexpanded group fails closed",
    ),
    AclCase(
        id="issue_security_malformed_fails_closed",
        raw=_raw(_user(ALICE), issue_security="unexpanded"),
        admits=frozenset(),
        why="malformed issue_security field fails closed",
    ),
    AclCase(
        id="inactive_jira_user_denied",
        raw=_raw(_user(ALICE, active=False)),
        admits=frozenset(),
        why="deactivated Jira user cannot read issues",
    ),
)

SUBJECT = AclSubject(
    name="jira",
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

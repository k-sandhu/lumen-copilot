"""Pure, fail-closed GitLab project & role ACL mapper (ADR-0019 §2, Issue #1151).

GitLab authorizes project content reads using **project visibility**, **feature
access levels**, **resource confidentiality**, and **project/group membership
roles**:

* ``visibility == "public"`` — every tenant member can read non-confidential
  content when the enclosing feature is ``"enabled"`` and direct-only reduction
  is not active, so the safe wildcard ``ctx.tenant_principal`` (``"tenant"``)
  applies (subset proof holds even for guest tenant members).
* ``visibility == "internal"`` — GitLab internal projects are restricted to
  authenticated users of the GitLab instance (analogous to domain-restricted
  shares). Without a verified GitLab-instance↔Lumen-tenant binding in v1,
  ``"internal"`` NEVER maps to ``"tenant"``; access narrows to attested explicit
  members only (deliberate under-sharing, INV-2).
* ``visibility == "private"`` — only explicit/inherited members with a
  sufficient GitLab role and an attested Lumen email may read.
* **Role thresholds:**
  - Repository files, merge requests, and confidential issues require
    **Reporter or higher** (``access_level`` in ``{20, 30, 40, 50}``).
  - Standard issues, wiki pages, and general project docs require **Guest or
    higher** (``access_level`` in ``{10, 15, 20, 30, 40, 50}``).
  - ``Minimal Access`` (``5``), ``No Access`` (``0``), or any unknown role
    grants **no content access** (fail closed).
* **Confidential issues & private/disabled features:**
  - ``confidential=True`` or ``feature_access_level == "private"`` suppresses
    public/tenant wildcard access and enforces explicit membership.
  - ``feature_access_level == "disabled"`` denies everyone.
* **Entry disqualifiers (fail closed):**
  - Inactive/blocked/revoked state (``state != "active"`` when present, or
    ``deleted=True``), bot accounts, time-boxed memberships (any non-null
    ``expires_at`` or presence of ``expirationTime``), metadata-only views
    (presence of ``view``), unexpanded groups (``type == "group"``), domain
    entries (``type == "domain"``), or unknown entry types each deny that entry.
* **Inheritance reduction:** when ``inherited_disabled=True``, only entries
  explicitly marked direct (``inherited is False`` or
  ``membership_type == "direct"``) are considered; inherited group memberships
  and public wildcards are ignored.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# GitLab numeric access levels (https://docs.gitlab.com/ee/api/access_requests.html):
# 5 = Minimal Access (metadata/traversal only — never grants content read)
# 10 = Guest, 15 = Planner, 20 = Reporter, 30 = Developer, 40 = Maintainer, 50 = Owner
GUEST_READ_ACCESS_LEVELS = frozenset({10, 15, 20, 30, 40, 50})
REPORTER_READ_ACCESS_LEVELS = frozenset({20, 30, 40, 50})

# Resource types requiring Reporter (20+) rather than Guest (10+).
_REPORTER_RESOURCES = frozenset({"repository", "merge_request", "confidential_issue"})
_KNOWN_RESOURCES = frozenset(
    {"project", "issue", "wiki", "repository", "merge_request", "confidential_issue"}
)

_KNOWN_VISIBILITIES = frozenset({"public", "internal", "private"})
_KNOWN_FEATURE_ACCESS = frozenset({"enabled", "private", "disabled"})
_ACTIVE_STATES = frozenset({"active"})


def _is_int_level(value: object) -> bool:
    """True for exact ints only (rejects booleans since ``bool`` subclasses ``int``)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when a member entry carries a revoked, time-boxed, bot, or metadata state."""
    if entry.get("deleted"):
        return True
    if entry.get("bot") is True:
        return True
    if "expirationTime" in entry:
        return True
    # GitLab REST /members/all always includes `"expires_at": null` for permanent
    # members; any non-None value (future, past, or empty string) is time-boxed
    # or malformed and must fail closed in v1 (ADR-0019 §2).
    if entry.get("expires_at") is not None:
        return True
    if "view" in entry:
        return True
    state = entry.get("state")
    if state is not None and (not isinstance(state, str) or state not in _ACTIVE_STATES):
        return True
    return False


def _is_direct_entry(entry: Mapping[str, object]) -> bool:
    """True iff an entry is explicitly marked as direct (non-inherited) membership."""
    if entry.get("inherited") is False:
        return True
    return entry.get("membership_type") == "direct"


def _map_member_entry(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    allowed_levels: frozenset[int],
    inherited_disabled: bool,
) -> str | None:
    """Map ONE normalized GitLab member entry to a Lumen principal, or ``None``."""
    if _entry_disqualified(entry):
        return None

    if inherited_disabled and not _is_direct_entry(entry):
        return None

    level = entry.get("access_level")
    if not _is_int_level(level) or level not in allowed_levels:
        return None

    entry_type = entry.get("type", "user")
    if entry_type == "user":
        email = entry.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)

    # group (unexpanded in v1), domain (no verified binding in v1), and any
    # unknown principal type (deploy_token, bot, futureType) ⇒ deny.
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map GitLab project visibility + member roles → Lumen principals (fail closed).

    Expected ``raw`` shape::

        {
            "visibility": "private" | "internal" | "public",
            "members": [
                {
                    "type": "user",
                    "email": "alice@acme.test",
                    "access_level": 30,
                    "state": "active",
                    "expires_at": None,
                    "inherited": False,
                },
                ...
            ],
            # Optional narrowing flags:
            "resource_type": "project" | "issue" | "wiki" | "repository"
                             | "merge_request" | "confidential_issue",
            "feature_access_level": "enabled" | "private" | "disabled",
            "confidential": False,
            "inherited_disabled": False,
        }

    Missing or invalid ``visibility`` or ``members`` fails closed to ``frozenset()``.
    """
    visibility = raw.get("visibility")
    members = raw.get("members")
    if (
        not isinstance(visibility, str)
        or visibility not in _KNOWN_VISIBILITIES
        or not isinstance(members, list)
    ):
        return frozenset()

    resource_type = raw.get("resource_type", "project")
    if not isinstance(resource_type, str) or resource_type not in _KNOWN_RESOURCES:
        return frozenset()

    feature_access = raw.get("feature_access_level", "enabled")
    if not isinstance(feature_access, str) or feature_access not in _KNOWN_FEATURE_ACCESS:
        return frozenset()
    if feature_access == "disabled":
        return frozenset()

    confidential = raw.get("confidential", False)
    if not isinstance(confidential, bool):
        return frozenset()

    inherited_disabled = raw.get("inherited_disabled", False)
    if not isinstance(inherited_disabled, bool):
        return frozenset()

    # Public project with an enabled feature, non-confidential resource, and no
    # direct-only reduction admits all tenant members (safe wildcard).
    if (
        visibility == "public"
        and feature_access == "enabled"
        and not confidential
        and resource_type != "confidential_issue"
        and not inherited_disabled
    ):
        return frozenset({ctx.tenant_principal})

    # Confidential issues, repository code, and merge requests require Reporter
    # (20+) in GitLab; regular issues and wiki pages allow Guest (10+).
    allowed_levels = (
        REPORTER_READ_ACCESS_LEVELS
        if (confidential or resource_type in _REPORTER_RESOURCES)
        else GUEST_READ_ACCESS_LEVELS
    )

    principals: set[str] = set()
    for entry in members:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_member_entry(
            entry,
            ctx,
            allowed_levels=allowed_levels,
            inherited_disabled=inherited_disabled,
        )
        if principal is not None:
            principals.add(principal)

    return frozenset(principals)


__all__ = (
    "GUEST_READ_ACCESS_LEVELS",
    "REPORTER_READ_ACCESS_LEVELS",
    "map_acl",
)

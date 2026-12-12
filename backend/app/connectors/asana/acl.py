"""Pure, fail-closed Asana ACL mapper (ADR-0019 §2, Issue #1157).

Asana visibility is enforced at the project level and optionally narrowed by
task-level follower restrictions:

1. **Project visibility & membership** —
   * A workspace-public project (``privacy_setting="public_to_workspace"`` and
     ``public=True``, not contradictory) with an ``anyone`` grant maps to the
     ``tenant`` principal (every tenant member can read tasks in a public
     workspace project; subset proof holds).
   * A private project (``privacy_setting`` in ``{"private",
     "private_to_members", "private_to_team"}`` or ``public=False``) restricts
     strictly to **attested** direct ``user`` members holding a content-read
     role (INV-2). Any contradictory ``anyone`` entry on a private project is
     denied; unexpanded ``team`` / ``group`` / ``domain`` entries grant nobody.
2. **Task follower intersection** — when ``restrict_to_followers=True``, the
   project's effective principal set is **intersected** with attested
   ``task_followers`` entries. A follower who is not a member of a private
   project is never escalated into access; a public project narrowed to
   followers drops ``tenant`` and admits only those attested followers.
3. **Inheritance reduction & entry disqualification** — when ``direct_only=True``,
   entries marked ``inherited=True`` are ignored. Any entry carrying
   ``deleted``/``revoked``, an ``expirationTime``/``expires_at`` key, a ``view``
   key, or an unmodelled role/type denies that entry. Missing visibility
   metadata or missing ``permissions`` fails closed to ``frozenset()``.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Asana project/task access levels that grant content read access. Covers both
# Asana's ``access_level`` enum (admin/editor/commenter/viewer) and legacy
# ``write_access`` values (full_write/comment_only), plus owner/member.
CONTENT_READ_ROLES = frozenset(
    {
        "admin",
        "editor",
        "commenter",
        "viewer",
        "full_write",
        "comment_only",
        "owner",
        "member",
    }
)

# Known Asana project privacy settings. Anything outside these sets fails closed.
PUBLIC_PRIVACY_SETTINGS = frozenset({"public_to_workspace"})
PRIVATE_PRIVACY_SETTINGS = frozenset({"private", "private_to_members", "private_to_team"})


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry carries a revoked, time-boxed, or metadata-only state.

    Tests **key presence** for expiration and ``view`` (ADR-0019 §2): v1 models
    neither time-boxed grants nor metadata-only views, so an explicit ``null``
    or empty value is still an unmodelled state that denies.
    """
    if entry.get("deleted") or entry.get("revoked"):
        return True
    if "expirationTime" in entry or "expires_at" in entry:
        return True
    return "view" in entry


def _resolve_project_visibility(raw: Mapping[str, object]) -> bool | None:
    """Resolve whether the project is provably public (``True``), private (``False``),
    or unprovable/contradictory (``None`` → fail closed).
    """
    has_privacy = "privacy_setting" in raw and raw["privacy_setting"] is not None
    has_public = "public" in raw and raw["public"] is not None

    if not has_privacy and not has_public:
        return None

    privacy_public: bool | None = None
    if has_privacy:
        privacy = raw["privacy_setting"]
        if not isinstance(privacy, str):
            return None
        if privacy in PUBLIC_PRIVACY_SETTINGS:
            privacy_public = True
        elif privacy in PRIVATE_PRIVACY_SETTINGS:
            privacy_public = False
        else:
            return None

    flag_public: bool | None = None
    if has_public:
        flag = raw["public"]
        if not isinstance(flag, bool):
            return None
        flag_public = flag

    if privacy_public is not None and flag_public is not None:
        if privacy_public != flag_public:
            # Contradictory metadata (e.g. private_to_members + public=True):
            # fail closed by treating as private rather than widening to public.
            return False
        return privacy_public

    return privacy_public if privacy_public is not None else flag_public


def _map_entry(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    is_public: bool,
    direct_only: bool,
    allow_anyone: bool,
) -> str | None:
    """Map ONE normalized Asana permission/follower entry, or ``None`` (deny)."""
    if _entry_disqualified(entry):
        return None
    if direct_only and entry.get("inherited") is True:
        return None

    role = entry.get("role")
    if not isinstance(role, str) or role not in CONTENT_READ_ROLES:
        return None

    kind = entry.get("type")
    if kind == "user":
        email = entry.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)
    if kind == "anyone":
        if is_public and allow_anyone:
            return ctx.tenant_principal
        return None
    # team / group (unexpanded in v1), domain (no verified binding in v1), and
    # any unknown type ⇒ deny.
    return None


def _intersect_principals(
    left: frozenset[str],
    right: frozenset[str],
    *,
    tenant_principal: str,
) -> frozenset[str]:
    """Intersect two principal sets where ``tenant_principal`` covers all tenant users."""
    if not left or not right:
        return frozenset()
    left_all = tenant_principal in left
    right_all = tenant_principal in right
    if left_all and right_all:
        return frozenset({tenant_principal})
    if left_all:
        return right
    if right_all:
        return left
    return left & right


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map Asana project visibility/memberships + optional task followers → principals.

    Expected ``raw`` shape::

        {
            "privacy_setting": "private_to_members",  # or public_to_workspace / private
            "public": False,                          # optional bool
            "direct_only": False,                     # True ignores inherited=True
            "permissions": [
                {"type": "user", "role": "editor", "email": "alice@acme.test", "inherited": False},
                ...
            ],
            "restrict_to_followers": False,           # True intersects with task_followers
            "task_followers": [                       # required list when restricted
                {"type": "user", "role": "viewer", "email": "alice@acme.test"},
            ],
        }

    Missing ``permissions`` or missing/unparseable project visibility fails closed
    to ``frozenset()``.
    """
    is_public = _resolve_project_visibility(raw)
    if is_public is None:
        return frozenset()

    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()

    raw_direct_only = raw.get("direct_only", False)
    if not isinstance(raw_direct_only, bool):
        return frozenset()
    direct_only = raw_direct_only

    project_principals: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_entry(
            entry,
            ctx,
            is_public=is_public,
            direct_only=direct_only,
            allow_anyone=True,
        )
        if principal is not None:
            project_principals.add(principal)

    effective = frozenset(project_principals)
    if not effective:
        return frozenset()

    raw_restrict = raw.get("restrict_to_followers", False)
    if not isinstance(raw_restrict, bool):
        return frozenset()

    if raw_restrict:
        followers = raw.get("task_followers")
        if not isinstance(followers, list):
            return frozenset()
        follower_principals: set[str] = set()
        for entry in followers:
            if not isinstance(entry, Mapping):
                continue
            # Task-level follower restrictions never grant wildcard ``anyone`` access.
            principal = _map_entry(
                entry,
                ctx,
                is_public=False,
                direct_only=direct_only,
                allow_anyone=False,
            )
            if principal is not None:
                follower_principals.add(principal)
        effective = _intersect_principals(
            effective,
            frozenset(follower_principals),
            tenant_principal=ctx.tenant_principal,
        )

    return effective


__all__ = (
    "CONTENT_READ_ROLES",
    "PRIVATE_PRIVACY_SETTINGS",
    "PUBLIC_PRIVACY_SETTINGS",
    "map_acl",
)

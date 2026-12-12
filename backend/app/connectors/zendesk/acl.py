"""Pure, fail-closed Zendesk ACL mapper (ADR-0019 §2, Issue #1153).

Maps Zendesk Support ticket and Help Center (Guide) article permissions to
Lumen principals (``user:<uuid>`` / ``tenant``) under the exclusive
``acl_enforced`` mirror-only model (spec 0004 §2.2, INV-2):

1. **Help Center articles (``resource_type="article"``):**
   * ``visibility="everyone"`` (public article with ``user_segment_id=None`` or
     an unrestricted ``user_type="everyone"`` segment, not draft/deleted):
     ``{"type": "everyone", "role": "viewer"}`` maps to ``ctx.tenant_principal``
     (``"tenant"``) because every tenant member can read the article publicly at
     the source regardless of email domain (subset proof holds).
   * ``visibility="staff"`` (agent/admin-only Help Center article): never admits
     ``"tenant"``; admits only attested direct staff users when the user segment
     carries **no** unexpanded ``group_ids``, ``organization_ids``, ``tags``, or
     ``or_tags`` restriction. Any unexpanded agent-group/org/tag restriction
     fails closed to ``frozenset()``.
   * ``visibility="signed_in_users"``, domain restrictions, drafts, deleted
     articles, or missing/unknown visibility fail closed to ``frozenset()``.

2. **Support tickets (``resource_type="ticket"``):**
   * Support tickets **never** map to ``"tenant"`` (even if a payload injects an
     ``everyone`` entry).
   * **Public ticket without internal comments** (``is_public=True`` and
     ``has_internal_comments=False``): admits attested direct ``assignee``,
     ``agent``, ``admin``, ``follower``, ``requester``, and ``collaborator``
     entries.
   * **Private ticket or ticket with internal agent notes**
     (``is_public=False`` or ``has_internal_comments=True`` or
     ``inherited_permissions_disabled=True``): applies direct agent-only
     reduction — admits **only** non-inherited attested ``assignee``, ``agent``,
     ``admin``, and ``follower`` entries. End-user ``requester`` and
     ``collaborator`` entries and any ``inherited=True`` entry are denied so
     internal notes and private tickets never leak (INV-2).
   * Unexpanded Zendesk agent groups (``type="group"``), organizations, domains,
     unattested emails, revoked/deleted/suspended/inactive entries, entries with
     ``expirationTime`` / ``expires_at``, metadata-only ``view`` entries, and
     unknown roles or types always fail closed.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Support ticket roles eligible on a public ticket with no internal notes.
TICKET_PUBLIC_READ_ROLES = frozenset(
    {"assignee", "agent", "admin", "follower", "requester", "collaborator"}
)

# Support ticket roles eligible on private tickets or tickets containing
# internal agent notes (end-user requester/collaborator strictly excluded).
TICKET_AGENT_ONLY_ROLES = frozenset({"assignee", "agent", "admin", "follower"})

# Help Center article roles eligible on public vs staff-only articles.
ARTICLE_PUBLIC_ROLES = frozenset({"viewer", "reader", "agent", "admin", "staff"})
ARTICLE_STAFF_ROLES = frozenset({"agent", "admin", "staff"})

# User-segment restriction fields that narrow audience via unexpanded groups,
# organizations, or tags in v1 (fail closed when non-empty or malformed).
_UNEXPANDED_SEGMENT_KEYS = ("group_ids", "organization_ids", "tags", "or_tags")


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry or payload carries a revoked, time-boxed, or metadata state.

    Tests **key presence** for ``expirationTime`` / ``expires_at`` and ``view``
    (ADR-0019 §2): v1 models neither time-boxed grants nor metadata-only views,
    so an explicit ``None`` or empty value still denies.
    """
    if entry.get("deleted"):
        return True
    if entry.get("suspended"):
        return True
    if entry.get("active") is False:
        return True
    if "expirationTime" in entry or "expires_at" in entry:
        return True
    return "view" in entry


def _segment_disqualifies(segment: object, *, expected_user_type: str) -> bool:
    """True when a Help Center user segment imposes unmodelled/unexpanded limits."""
    if segment is None:
        return False
    if not isinstance(segment, Mapping):
        return True
    if _entry_disqualified(segment):
        return True
    user_type = segment.get("user_type")
    if user_type is not None and user_type != expected_user_type:
        return True
    for key in _UNEXPANDED_SEGMENT_KEYS:
        if key not in segment:
            continue
        val = segment[key]
        if val is None:
            continue
        if not isinstance(val, list) or len(val) > 0:
            return True
    return False


def _map_user_entry(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    allowed_roles: frozenset[str],
    direct_only: bool,
) -> str | None:
    """Map ONE direct user entry to ``user:<uuid>``, or ``None`` (deny)."""
    if direct_only and entry.get("inherited") is True:
        return None
    role = entry.get("role")
    if not isinstance(role, str) or role not in allowed_roles:
        return None
    email = entry.get("email")
    if not isinstance(email, str) or not email:
        return None
    return ctx.principal_for_email(email)


def _map_article_acl(
    raw: Mapping[str, object], permissions: list[object], ctx: AclMappingContext
) -> frozenset[str]:
    """Map a Zendesk Help Center article's raw ACL payload."""
    if raw.get("draft") is True:
        return frozenset()
    visibility = raw.get("visibility")
    if not isinstance(visibility, str) or visibility not in {"everyone", "staff"}:
        return frozenset()
    if _segment_disqualifies(raw.get("user_segment"), expected_user_type=visibility):
        return frozenset()

    direct_only = raw.get("inherited_permissions_disabled") is True
    principals: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if _entry_disqualified(entry):
            continue
        entry_type = entry.get("type")
        if visibility == "everyone":
            if (
                entry_type == "everyone"
                and not direct_only
                and entry.get("inherited") is not True
                and isinstance(entry.get("role"), str)
                and entry.get("role") in ARTICLE_PUBLIC_ROLES
            ):
                principals.add(ctx.tenant_principal)
            elif entry_type == "user":
                principal = _map_user_entry(
                    entry,
                    ctx,
                    allowed_roles=ARTICLE_PUBLIC_ROLES,
                    direct_only=direct_only,
                )
                if principal is not None:
                    principals.add(principal)
        elif entry_type == "user":
            principal = _map_user_entry(
                entry,
                ctx,
                allowed_roles=ARTICLE_STAFF_ROLES,
                direct_only=direct_only,
            )
            if principal is not None:
                principals.add(principal)
        # group (unexpanded agent groups), domain, organization, signed_in_users,
        # and unknown types always map to nothing.
    return frozenset(principals)


def _map_ticket_acl(
    raw: Mapping[str, object], permissions: list[object], ctx: AclMappingContext
) -> frozenset[str]:
    """Map a Zendesk Support ticket's raw ACL payload."""
    is_public = raw.get("is_public")
    if not isinstance(is_public, bool):
        return frozenset()
    has_internal = raw.get("has_internal_comments", False)
    if not isinstance(has_internal, bool):
        return frozenset()

    direct_only = (
        (not is_public) or has_internal or (raw.get("inherited_permissions_disabled") is True)
    )
    allowed_roles = TICKET_AGENT_ONLY_ROLES if direct_only else TICKET_PUBLIC_READ_ROLES

    principals: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if _entry_disqualified(entry):
            continue
        if entry.get("type") != "user":
            # Support tickets never admit `everyone` (tenant-wide), unexpanded
            # agent `group`s, `domain`s, `organization`s, or unknown types.
            continue
        principal = _map_user_entry(
            entry,
            ctx,
            allowed_roles=allowed_roles,
            direct_only=direct_only,
        )
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a Zendesk ticket or Help Center article ACL payload → Lumen principals.

    Expected ``raw`` shapes::

        # Support ticket
        {
            "resource_type": "ticket",
            "is_public": True,
            "has_internal_comments": False,
            "permissions": [
                {"type": "user", "role": "assignee", "email": "alice@acme.test"},
                {"type": "user", "role": "requester", "email": "bob@acme.test"},
                {"type": "group", "role": "agent", "group_id": 20},
            ],
        }

        # Help Center article
        {
            "resource_type": "article",
            "visibility": "everyone",  # or "staff"
            "draft": False,
            "user_segment": None,
            "permissions": [
                {"type": "everyone", "role": "viewer"},
            ],
        }

    Missing/unknown ``resource_type`` or ``permissions`` fails closed to
    ``frozenset()``.
    """
    if not isinstance(raw, Mapping):
        return frozenset()
    if _entry_disqualified(raw):
        return frozenset()
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()

    resource_type = raw.get("resource_type")
    if resource_type == "ticket":
        return _map_ticket_acl(raw, permissions, ctx)
    if resource_type == "article":
        return _map_article_acl(raw, permissions, ctx)
    return frozenset()


__all__ = (
    "ARTICLE_PUBLIC_ROLES",
    "ARTICLE_STAFF_ROLES",
    "TICKET_AGENT_ONLY_ROLES",
    "TICKET_PUBLIC_READ_ROLES",
    "map_acl",
)

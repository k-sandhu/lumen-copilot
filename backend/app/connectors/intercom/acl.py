"""Intercom ACL mapper — pure, fail-closed (ADR-0019 §2, issue #1159).

Mirrors Intercom's visibility boundary over the frozen
:class:`~app.connectors.base.AclMappingContext` (the framework's attested
identity snapshot). Pure: no I/O, no clock reads, no module state —
deterministic and unit-testable with zero mocks.

Canonical raw ACL shape::

    {
        "visibility": "public" | "restricted",
        "resource_type": "article" | "conversation" | "ticket" | "note",
        "archived": False,       # optional; truthy ⇒ deny (also deleted/draft)
        "direct_only": False,    # optional inheritance-reduction flag
        "unexpanded": False,     # optional; truthy when team/teammate expansion failed ⇒ deny
        "grants": [
            {
                "type": "user" | "public" | "team" | "group" | "domain" | ...,
                "role": "owner" | "admin" | "teammate" | "member" | "viewer",
                "email": "alice@acme.test",   # required when type == "user"
                "active": True,               # MUST be explicit True
                "origin": "direct" | "inherited",
            },
            ...
        ],
    }

Fail-closed guarantees (INV-2 / ADR-0019 §2):

* Missing or unknown ``visibility`` or ``resource_type`` ⇒ deny.
* **Conversations, tickets, and internal notes are NEVER public**: if
  ``resource_type != "article"``, ``visibility == "public"`` fails closed and
  any ``type="public"`` grant is rejected even if present.
* Public Help Center articles (``resource_type == "article"`` and
  ``visibility == "public"``) admit ``tenant`` via an explicit active
  ``type="public"`` grant; draft, archived, deleted, or internal articles never
  admit ``tenant``.
* Unexpanded teams or teammates (``unexpanded=True``, or ``type="team"`` /
  ``type="group"`` grants) fail closed to ``frozenset()`` — never widen to
  workspace/tenant.
* Inactive, revoked, deleted, archived, time-boxed (``expiresAt`` /
  ``expirationTime`` key present), or metadata-only (``scope`` / ``view`` key
  present) grants fail closed.
* Domain grants (``type="domain"``), unattested emails, and unknown roles or
  types fail closed.
* When ``direct_only=True``, only entries whose ``origin == "direct"`` are
  considered; inherited entries are ignored.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.connectors.base import AclMappingContext

# Content-read roles admitted in v1. Any other role fails closed.
CONTENT_READ_ROLES = frozenset({"owner", "admin", "teammate", "member", "viewer"})

# Valid Intercom resource types and visibility modes.
VALID_RESOURCE_TYPES = frozenset({"article", "conversation", "ticket", "note"})
VALID_VISIBILITIES = frozenset({"public", "restricted"})


def _map_grant(
    grant: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    allow_public: bool,
) -> str | None:
    """Map ONE Intercom ACL grant entry to a Lumen principal, or ``None`` (deny)."""
    if grant.get("active") is not True:
        return None
    if grant.get("revoked") or grant.get("deleted") or grant.get("archived"):
        return None
    # Key presence (not truthiness): v1 models neither time-boxed grants nor
    # metadata-only views, so an explicit null/empty key still fails closed.
    if "expiresAt" in grant or "expirationTime" in grant:
        return None
    if "scope" in grant or "view" in grant:
        return None
    role = grant.get("role")
    if not isinstance(role, str) or role not in CONTENT_READ_ROLES:
        return None
    entry_type = grant.get("type")
    if entry_type == "user":
        email = grant.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)
    if entry_type == "public":
        # Only published public Help Center articles admit the tenant principal.
        if not allow_public:
            return None
        return ctx.tenant_principal
    # team / group (unexpanded in v1), domain (no verified workspace<->tenant
    # domain binding in v1), contact/lead, and any unknown type ⇒ deny.
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map an Intercom item's raw ACL payload to a Lumen principal set.

    Pure and fail-closed: anything missing, malformed, archived/deleted/draft,
    unexpanded, or unmappable returns ``frozenset()``.
    """
    visibility = raw.get("visibility")
    resource_type = raw.get("resource_type")
    if not isinstance(visibility, str) or visibility not in VALID_VISIBILITIES:
        return frozenset()
    if not isinstance(resource_type, str) or resource_type not in VALID_RESOURCE_TYPES:
        return frozenset()
    # Conversations, tickets, and internal notes are NEVER public in Intercom.
    if resource_type != "article" and visibility == "public":
        return frozenset()
    if raw.get("archived") or raw.get("deleted") or raw.get("draft"):
        return frozenset()
    # Explicit fail-closed signal when a team inbox or teammate could not be
    # expanded from /teams or /admins (INV-2).
    if raw.get("unexpanded"):
        return frozenset()
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()

    allow_public = visibility == "public" and resource_type == "article"
    direct_only = raw.get("direct_only") is True

    principals: set[str] = set()
    for grant in grants:
        if not isinstance(grant, Mapping):
            continue
        if direct_only and grant.get("origin") != "direct":
            continue
        principal = _map_grant(grant, ctx, allow_public=allow_public)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


def _is_active_inbox_teammate(admin: Mapping[str, Any]) -> bool:
    """True when an Intercom admin record represents an active inbox teammate."""
    if admin.get("deleted") or admin.get("archived") or admin.get("disabled"):
        return False
    if admin.get("active") is False:
        return False
    # Intercom teammates without an inbox seat cannot read team inbox threads.
    return admin.get("has_inbox_seat") is not False


def _admin_grant(
    admin: Mapping[str, Any],
    *,
    origin: str = "direct",
) -> dict[str, object] | None:
    email = admin.get("email")
    if not isinstance(email, str) or not email.strip():
        return None
    active = _is_active_inbox_teammate(admin)
    raw_role = admin.get("role")
    role = raw_role if isinstance(raw_role, str) and raw_role in CONTENT_READ_ROLES else "teammate"
    return {
        "type": "user",
        "email": email.strip(),
        "role": role,
        "active": active,
        "origin": origin,
    }


def build_article_acl_payload(
    article: Mapping[str, Any],
    *,
    admins_by_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, object]:
    """Convert an Intercom Help Center article into a canonical raw ACL dict.

    * Draft, archived, or deleted articles produce a fail-closed empty payload.
    * Published public articles emit a ``public`` viewer grant (mapped to
      ``tenant``).
    * Internal/restricted articles (``visibility == "internal"`` /
      ``is_internal=True`` / ``restricted=True`` / ``audience == "internal"``)
      never emit ``public``; they admit only explicitly expanded active
      teammates (author + allowed teammates, or workspace inbox teammates when
      no narrower list is declared).
    """
    state = article.get("state")
    if (
        article.get("deleted")
        or article.get("archived")
        or (isinstance(state, str) and state.lower() != "published")
    ):
        return {
            "visibility": "restricted",
            "resource_type": "article",
            "draft": True,
            "grants": [],
        }

    is_internal = (
        article.get("visibility") in {"internal", "restricted", "private"}
        or article.get("audience") in {"internal", "restricted", "private"}
        or article.get("is_internal") is True
        or article.get("restricted") is True
    )
    if not is_internal:
        return {
            "visibility": "public",
            "resource_type": "article",
            "archived": False,
            "grants": [
                {
                    "type": "public",
                    "role": "viewer",
                    "active": True,
                    "origin": "direct",
                }
            ],
        }

    # Internal Help Center article: restrict to expanded active teammates.
    grants: list[dict[str, object]] = []
    seen_emails: set[str] = set()
    allowed_ids = article.get("allowed_admin_ids")
    if isinstance(allowed_ids, list):
        for raw_id in allowed_ids:
            aid = str(raw_id) if isinstance(raw_id, str | int) and str(raw_id) else None
            if aid is None:
                continue
            admin = admins_by_id.get(aid)
            if admin is None:
                continue
            grant = _admin_grant(admin, origin="direct")
            if grant is not None:
                email_key = str(grant["email"]).casefold()
                if email_key not in seen_emails:
                    seen_emails.add(email_key)
                    grants.append(grant)
        return {
            "visibility": "restricted",
            "resource_type": "article",
            "archived": False,
            "grants": grants,
        }

    # Workspace-internal article: expand all active workspace admins with seats.
    for admin in admins_by_id.values():
        grant = _admin_grant(admin, origin="direct")
        if grant is not None:
            email_key = str(grant["email"]).casefold()
            if email_key not in seen_emails:
                seen_emails.add(email_key)
                grants.append(grant)
    return {
        "visibility": "restricted",
        "resource_type": "article",
        "archived": False,
        "grants": grants,
    }


def build_team_inbox_acl_payload(
    *,
    resource_type: str,
    team_id: str | None,
    admin_assignee_id: str | None,
    teams_by_id: Mapping[str, Mapping[str, Any]],
    admins_by_id: Mapping[str, Mapping[str, Any]],
    extra_admin_ids: Sequence[str] = (),
) -> dict[str, object]:
    """Build a fail-closed raw ACL payload for a conversation, ticket, or note.

    Access rules:

    * **Team-inbox assigned** (``team_id`` set): requires ``team_id`` to exist
      in ``teams_by_id``. If the team is missing or has non-list ``admin_ids``,
      marks ``unexpanded=True`` and emits an unexpanded ``type="team"`` entry
      so :func:`map_acl` fails closed to ``frozenset()`` (INV-2). Otherwise
      expands the team's ``admin_ids`` (plus ``admin_assignee_id`` /
      ``extra_admin_ids`` if present in ``admins_by_id``) into active ``user``
      grants; any unresolvable admin ID is omitted (strict under-sharing).
    * **Directly assigned to a teammate** (``team_id`` unset,
      ``admin_assignee_id`` set): requires ``admin_assignee_id`` to exist in
      ``admins_by_id``; if missing, marks ``unexpanded=True`` (fail closed).
    * **Unassigned inbox** (both ``team_id`` and ``admin_assignee_id`` unset):
      expands active workspace teammates with inbox seats from ``admins_by_id``
      (never ``tenant``); if ``admins_by_id`` is empty, yields empty grants
      (fail closed).
    """
    grants: list[dict[str, object]] = []
    seen_emails: set[str] = set()

    def _add_admin_id(aid: str, *, origin: str) -> bool:
        admin = admins_by_id.get(aid)
        if admin is None:
            return False
        grant = _admin_grant(admin, origin=origin)
        if grant is None:
            return False
        email_key = str(grant["email"]).casefold()
        if email_key not in seen_emails:
            seen_emails.add(email_key)
            grants.append(grant)
        return True

    if team_id is not None:
        team = teams_by_id.get(team_id)
        if team is None:
            # Unexpanded team inbox ⇒ fail closed (never widen to workspace).
            return {
                "visibility": "restricted",
                "resource_type": resource_type,
                "unexpanded": True,
                "grants": [
                    {
                        "type": "team",
                        "role": "teammate",
                        "team_id": team_id,
                        "active": True,
                        "origin": "direct",
                    }
                ],
            }
        raw_member_ids = team.get("admin_ids")
        if not isinstance(raw_member_ids, list):
            return {
                "visibility": "restricted",
                "resource_type": resource_type,
                "unexpanded": True,
                "grants": [
                    {
                        "type": "team",
                        "role": "teammate",
                        "team_id": team_id,
                        "active": True,
                        "origin": "direct",
                    }
                ],
            }
        for raw_id in raw_member_ids:
            aid = str(raw_id) if isinstance(raw_id, str | int) and str(raw_id) else None
            if aid is not None:
                _add_admin_id(aid, origin="direct")
        if admin_assignee_id is not None:
            _add_admin_id(admin_assignee_id, origin="direct")
        for extra_id in extra_admin_ids:
            _add_admin_id(extra_id, origin="direct")
        return {
            "visibility": "restricted",
            "resource_type": resource_type,
            "archived": False,
            "grants": grants,
        }

    if admin_assignee_id is not None:
        resolved = _add_admin_id(admin_assignee_id, origin="direct")
        if not resolved:
            # Assigned teammate could not be expanded ⇒ fail closed.
            return {
                "visibility": "restricted",
                "resource_type": resource_type,
                "unexpanded": True,
                "grants": [],
            }
        for extra_id in extra_admin_ids:
            _add_admin_id(extra_id, origin="direct")
        return {
            "visibility": "restricted",
            "resource_type": resource_type,
            "archived": False,
            "grants": grants,
        }

    # Unassigned inbox: active workspace inbox teammates only (never tenant).
    for admin in admins_by_id.values():
        grant = _admin_grant(admin, origin="direct")
        if grant is not None:
            email_key = str(grant["email"]).casefold()
            if email_key not in seen_emails:
                seen_emails.add(email_key)
                grants.append(grant)
    return {
        "visibility": "restricted",
        "resource_type": resource_type,
        "archived": False,
        "grants": grants,
    }


__all__ = (
    "CONTENT_READ_ROLES",
    "VALID_RESOURCE_TYPES",
    "VALID_VISIBILITIES",
    "build_article_acl_payload",
    "build_team_inbox_acl_payload",
    "map_acl",
)

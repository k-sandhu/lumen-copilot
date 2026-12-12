"""Linear team ACL mapper — pure, fail-closed (ADR-0019 §2, issue #1150).

Implements the Linear team visibility and membership ACL rules over the frozen
:class:`~app.connectors.base.AclMappingContext` (the framework's attested
identity snapshot). Pure: no I/O, no clock reads, no module state —
deterministic and unit-testable with zero mocks.

Canonical raw ACL shape::

    {
        "private": bool,        # MUST be an explicit bool; missing/non-bool ⇒ deny
        "archived": bool,       # truthy ⇒ deny
        "direct_only": bool,    # optional inheritance-reduction flag
        "grants": [
            {
                "type": "user" | "public" | ...,
                "role": "owner" | "admin" | "member" | "viewer",
                "email": "alice@acme.test",   # required when type == "user"
                "active": True,               # MUST be explicit True
                "origin": "direct" | "inherited",
            },
            ...
        ],
    }

Fail-closed guarantees (INV-2 / ADR-0019 §2):

* Missing or non-bool ``private`` flag ⇒ deny (never default to public).
* Archived team (``archived`` truthy) ⇒ deny.
* When ``private`` is ``True``, ``type="public"`` grants are **rejected** even
  if present — private teams admit ONLY explicit active attested ``user``
  members.
* Any revoked/inactive entry (``active is not True``, or ``revoked`` /
  ``deleted`` / ``archived`` truthy) ⇒ deny.
* Any ``expiresAt`` key present (future, past, empty, or null) ⇒ deny (v1
  models no time-boxed grants).
* Any ``scope`` or ``view`` key present (metadata-only grant) ⇒ deny.
* Unknown role or principal type (including ``domain`` and unexpanded
  ``group``) ⇒ deny.
* When ``direct_only=True``, only entries whose ``origin == "direct"`` are
  considered; inherited or unprovably-direct entries are ignored.
* Multi-team projects use :func:`intersect_team_acls` so a project spanning a
  public team and a private team never leaks to non-members of the private team.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.connectors.base import AclMappingContext

# The Linear content-read roles admitted by v1. Any other role fails closed.
CONTENT_READ_ROLES = frozenset({"owner", "admin", "member", "viewer"})


def _map_grant(
    grant: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    is_private: bool,
) -> str | None:
    """Map ONE Linear ACL grant entry to a Lumen principal, or ``None`` (deny)."""
    if grant.get("active") is not True:
        return None
    if grant.get("revoked") or grant.get("deleted") or grant.get("archived"):
        return None
    # Key presence (not truthiness): any time-boxed or metadata-scoped grant
    # fails closed in v1.
    if "expiresAt" in grant:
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
        # Private teams NEVER admit the tenant-wide principal.
        if is_private:
            return None
        return ctx.tenant_principal
    # domain (no verified workspace<->tenant binding), group (unexpanded), and
    # any unknown/future type ⇒ deny.
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a Linear team/item raw ACL payload to a Lumen principal set.

    Pure and fail-closed: anything missing, malformed, archived, private without
    attested active members, or unmappable returns ``frozenset()``.
    """
    is_private = raw.get("private")
    if not isinstance(is_private, bool):
        return frozenset()
    if raw.get("archived"):
        return frozenset()
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()
    direct_only = raw.get("direct_only") is True
    principals: set[str] = set()
    for grant in grants:
        if not isinstance(grant, Mapping):
            continue
        if direct_only and grant.get("origin") != "direct":
            continue
        principal = _map_grant(grant, ctx, is_private=is_private)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


def build_team_acl_payload(
    team: Mapping[str, Any],
    members: Sequence[Mapping[str, Any]],
) -> dict[str, object]:
    """Convert a Linear GraphQL team object + member list into a raw ACL dict.

    * An archived team or one missing an explicit boolean ``private`` flag
      produces a fail-closed empty payload.
    * A public team (``private=False``) emits a single ``public`` grant
      (which :func:`map_acl` maps to ``tenant``).
    * A private team (``private=True``) emits one ``user`` grant per member
      carrying their ``email`` and ``active`` flag (which :func:`map_acl`
      intersects with attested tenant users — non-members are denied).
    """
    is_private = team.get("private")
    archived = bool(team.get("archivedAt"))
    if not isinstance(is_private, bool) or archived:
        return {"private": True, "archived": True, "grants": []}
    if not is_private:
        return {
            "private": False,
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
    grants: list[dict[str, object]] = []
    for member in members:
        email = member.get("email")
        if not isinstance(email, str) or not email:
            continue
        active = member.get("active") is True
        role = "admin" if member.get("admin") is True else "member"
        grants.append(
            {
                "type": "user",
                "email": email,
                "role": role,
                "active": active,
                "origin": "direct",
            }
        )
    return {"private": True, "archived": False, "grants": grants}


def intersect_team_acls(
    acls: Sequence[frozenset[str]],
    *,
    tenant_principal: str = "tenant",
) -> frozenset[str]:
    """Intersect mapped principal sets across a project's teams (fail closed).

    ``tenant`` represents the universal set of tenant users:

    * ``{tenant} ∩ {tenant} = {tenant}``
    * ``{tenant} ∩ S = S`` (a private team always narrows a public team)
    * ``S1 ∩ S2 = S1 & S2`` (only members of *both* private teams)
    * Empty input ⇒ ``frozenset()`` (fail closed).
    """
    if not acls:
        return frozenset()
    current = acls[0]
    for nxt in acls[1:]:
        cur_public = tenant_principal in current
        nxt_public = tenant_principal in nxt
        if cur_public and nxt_public:
            current = frozenset({tenant_principal})
        elif cur_public:
            current = nxt
        elif nxt_public:
            continue
        else:
            current = current & nxt
    return current


__all__ = (
    "CONTENT_READ_ROLES",
    "build_team_acl_payload",
    "intersect_team_acls",
    "map_acl",
)

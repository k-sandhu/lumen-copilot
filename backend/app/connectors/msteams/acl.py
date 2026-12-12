"""Pure, fail-closed Microsoft Teams ACL mapper (ADR-0019 §2, Issue #1149).

Microsoft Teams channels enforce two distinct membership models:

1. **Standard channel (``membership_type == "standard"``)** — inherits access
   from the enclosing team's membership (``team_members``). If an explicit
   ``channel_members`` list is also supplied and non-empty, access is narrowed
   by intersecting ``team_members`` with ``channel_members`` (never widened).
   An explicit org-wide public entry (``type == "anyone"``) in ``team_members``
   maps to ``ctx.tenant_principal`` (``tenant``) for standard channels only.
2. **Private or shared channel (``membership_type in {"private", "shared"}``)**
   — direct-only membership (**inheritance reduction**): ``team_members`` is
   strictly ignored so team owners, non-member teammates, or org-wide public
   team visibility can **never** leak into a private or shared channel (INV-2).
   Only attested direct users in ``channel_members`` are admitted; ``anyone``,
   groups, domains, unattested users, revoked/expiring/metadata-only entries,
   and unknown types/roles all fail closed to nobody.

Fail-closed rules (ADR-0019 §2):

* Missing or unknown ``membership_type``, missing ``team_members`` or
  ``channel_members`` lists, or ``incomplete=True`` returns ``frozenset()``.
* Unexpanded Entra/M365 groups (``type == "group"``) and domain-restricted
  entries (``type == "domain"``) grant nobody in v1 (deliberate under-sharing).
* Any entry carrying ``deleted``/``removed`` truthy, or key presence of
  ``expirationTime`` or ``view`` (metadata-only / time-boxed grants are not
  modelled in v1) denies that entry.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Channel membership types modelled by Microsoft Graph Teams API.
STANDARD_MEMBERSHIP_TYPE = "standard"
DIRECT_ONLY_MEMBERSHIP_TYPES = frozenset({"private", "shared"})
KNOWN_MEMBERSHIP_TYPES = frozenset({"standard", "private", "shared"})

# Microsoft Graph conversationMember roles that confer channel content read
# access. Note that Graph represents regular team/channel members with an empty
# ``roles: []`` list, owners with ``["owner"]``, and explicit channel guests
# with ``["guest"]``. Anything outside this set denies the entry (fail closed).
MEMBER_READ_ROLES = frozenset({"owner", "member", "guest"})

# Microsoft Graph @odata.type for Entra ID user conversation members.
_AAD_USER_ODATA_TYPE = "#microsoft.graph.aadUserConversationMember"


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry carries a revoked, time-boxed, or metadata-only state.

    Tests **key presence** for ``expirationTime`` and ``view`` (ADR-0019 §2):
    v1 models neither time-boxed grants nor metadata-only views, so an explicit
    ``null`` or empty value is still an unmodelled state that denies.
    """
    if entry.get("deleted") or entry.get("removed"):
        return True
    if "expirationTime" in entry:
        return True
    return "view" in entry


def _roles_admitted(entry: Mapping[str, object]) -> bool:
    """Validate Graph ``roles`` (list) and optional singular ``role`` field."""
    if "role" in entry:
        raw_role = entry.get("role")
        if not isinstance(raw_role, str) or raw_role not in MEMBER_READ_ROLES:
            return False
    if "roles" in entry:
        raw_roles = entry.get("roles")
        if not isinstance(raw_roles, list):
            return False
        for role in raw_roles:
            if not isinstance(role, str) or role not in MEMBER_READ_ROLES:
                return False
    return True


def _map_member_entry(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    allow_public: bool,
) -> str | None:
    """Map ONE Microsoft Teams member entry to a Lumen principal, or ``None``."""
    if _entry_disqualified(entry):
        return None
    if not _roles_admitted(entry):
        return None

    odata_type = entry.get("@odata.type")
    explicit_type = entry.get("type")

    # Classify entry kind fail-closed.
    if explicit_type == "anyone":
        if odata_type is not None:
            return None
        return ctx.tenant_principal if allow_public else None

    is_aad_user = (
        explicit_type == "user" and (odata_type is None or odata_type == _AAD_USER_ODATA_TYPE)
    ) or (explicit_type is None and odata_type == _AAD_USER_ODATA_TYPE)

    if is_aad_user:
        email = entry.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)

    # group (unexpanded in v1), domain (no verified binding in v1), bots,
    # federated/external non-AAD types, and any unknown/missing type ⇒ deny.
    return None


def _map_member_list(
    members: list[object],
    ctx: AclMappingContext,
    *,
    allow_public: bool,
) -> frozenset[str]:
    principals: set[str] = set()
    for entry in members:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_member_entry(entry, ctx, allow_public=allow_public)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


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
    """Map Microsoft Teams team + channel membership payload → Lumen principals.

    Expected ``raw`` shape::

        {
            "membership_type": "standard" | "private" | "shared",
            "team_members": [
                {
                    "@odata.type": "#microsoft.graph.aadUserConversationMember",
                    "email": "alice@acme.test",
                    "roles": ["owner"],
                },
                ...
            ],
            "channel_members": [...],
        }

    ``membership_type``, ``team_members`` (list), and ``channel_members`` (list)
    MUST all be present; omitting any or marking ``incomplete=True`` fails
    closed to ``frozenset()``.
    """
    if raw.get("incomplete") is True:
        return frozenset()

    membership_type = raw.get("membership_type")
    if not isinstance(membership_type, str) or membership_type not in KNOWN_MEMBERSHIP_TYPES:
        return frozenset()

    team_members = raw.get("team_members")
    channel_members = raw.get("channel_members")
    if not isinstance(team_members, list) or not isinstance(channel_members, list):
        return frozenset()

    if membership_type in DIRECT_ONLY_MEMBERSHIP_TYPES:
        # Private / shared channels enforce strict direct-only membership:
        # inherited team_members are ignored and public/anyone is never valid.
        return _map_member_list(channel_members, ctx, allow_public=False)

    # Standard channel: inherits from team_members; if explicit channel_members
    # are supplied, intersect to narrow (never widen).
    team_principals = _map_member_list(team_members, ctx, allow_public=True)
    if not team_principals:
        return frozenset()

    if channel_members:
        channel_principals = _map_member_list(channel_members, ctx, allow_public=False)
        return _intersect_principals(
            team_principals,
            channel_principals,
            tenant_principal=ctx.tenant_principal,
        )

    return team_principals


__all__ = (
    "DIRECT_ONLY_MEMBERSHIP_TYPES",
    "KNOWN_MEMBERSHIP_TYPES",
    "MEMBER_READ_ROLES",
    "STANDARD_MEMBERSHIP_TYPE",
    "map_acl",
)

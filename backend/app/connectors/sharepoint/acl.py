"""Pure, fail-closed SharePoint Online effective-read ACL mapper (Issue #956, ADR-0019 §2).

Mirrors Microsoft Graph SharePoint ``permission`` resources
(``GET /v1.0/drives/{drive_id}/items/{item_id}/permissions``) into Lumen
principals (``user:<uuid>``, ``group:<uuid>`` for SCIM-synced external Entra
groups, and ``tenant`` for unguarded anonymous links only).

SharePoint inheritance & broken-inheritance model:

1. **Inheriting item (``has_unique_permissions`` is falsy and
   ``inherited_permissions_disabled`` is falsy)** — Microsoft Graph returns the
   item's effective permission entries (both direct grants and entries carrying
   ``inheritedFrom`` from ancestor folders, document library, or site). All
   valid content-read entries in ``permissions`` are mapped.
2. **Unique permissions / broken inheritance
   (``has_unique_permissions=True`` or ``inherited_permissions_disabled=True``)**
   — direct-only reduction (INV-2): any entry marked inherited
   (``inherited is True``, non-``None`` ``inheritedFrom``, or malformed
   ``inherited`` flag) is strictly ignored so site/library members who lost
   access when inheritance broke can **never** see the item.

Fail-closed rules (ADR-0019 §2, INV-2):

* Missing or non-list ``permissions``, ``incomplete=True``, or item-level
  ``deleted``/``removed`` returns ``frozenset()``.
* Any entry with ``deleted``/``removed`` truthy, ``hasPassword=True``, key
  presence of ``expirationDateTime`` or ``expirationTime`` (v1 does not model
  time-boxed grants), or key presence of ``view`` (metadata-only views never
  grant content read) denies that entry.
* ``roles`` must be a non-empty list of strings where **every** role
  (case-folded) is in :data:`CONTENT_READ_ROLES`. SharePoint ``sp.limited
  access`` (traversal-only metadata permission) and unknown/future roles deny
  the entry.
* Sharing links (``link``):
  - ``scope == "anonymous"`` with ``type`` in :data:`LINK_READ_TYPES` (and no
    password/expiry) maps to ``ctx.tenant_principal`` (``tenant``) — every
    tenant member including guests could read it at the source.
  - ``scope == "organization"`` denies (equivalent to a domain share — a Lumen
    tenant may contain external guests outside the SharePoint org).
  - ``scope == "users"`` (specific people) maps **only** the explicitly listed
    recipients in ``grantedToIdentitiesV2`` / ``grantedToIdentities``.
  - Unknown ``link.scope`` or ``link.type`` fails closed.
* Identity grants (``grantedToV2`` / ``grantedTo`` / ``grantedToIdentitiesV2``
  / ``grantedToIdentities``):
  - ``user`` / ``siteUser`` → ``user:<uuid>`` iff ``email`` matches an
    **attested** tenant user in ``ctx``; unattested emails map to nothing.
  - ``group`` (Entra ID group) → ``group:<uuid>`` iff synced and active in
    ``ctx`` (ADR-0043 §6); unmapped/stale Entra groups fail closed to nothing.
  - ``siteGroup`` (SharePoint-local group), ``application``, ``device``, and
    any unknown principal kind fail closed to nothing.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# SharePoint / Microsoft Graph permission roles conferring document content
# read access (case-folded). Deliberately excludes ``sp.limited access``
# (SharePoint traversal-only metadata permission), write-only/upload roles, and
# any unknown future roles (fail closed).
CONTENT_READ_ROLES = frozenset(
    {
        "read",
        "write",
        "owner",
        "sp.read",
        "sp.contribute",
        "sp.edit",
        "sp.design",
        "sp.full control",
    }
)

# Sharing link types that allow reading document contents (excludes upload /
# file-request / unknown types).
LINK_READ_TYPES = frozenset({"view", "edit"})


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry carries revoked, password-gated, expiring, or metadata state.

    Tests **key presence** for ``expirationDateTime``, ``expirationTime``, and
    ``view`` (ADR-0019 §2): v1 models neither time-boxed grants nor metadata
    views, so even an explicit ``null``/empty value fails closed.
    """
    if entry.get("deleted") or entry.get("removed"):
        return True
    if entry.get("hasPassword") is True:
        return True
    if "expirationDateTime" in entry or "expirationTime" in entry:
        return True
    return "view" in entry


def _is_direct(entry: Mapping[str, object]) -> bool:
    """True iff an entry is provably direct (not inherited from site/library/folder).

    Used under broken inheritance (``has_unique_permissions=True`` or
    ``inherited_permissions_disabled=True``). Any non-``None`` ``inheritedFrom``
    reference or non-``False`` ``inherited`` flag marks the entry as inherited
    (or unprovable) and excludes it fail-closed.
    """
    if "inherited" in entry:
        inherited_flag = entry.get("inherited")
        if inherited_flag is not False:
            return False
    if "inheritedFrom" in entry and entry.get("inheritedFrom") is not None:
        return False
    return True


def _roles_admitted(entry: Mapping[str, object]) -> bool:
    """Validate Graph ``roles`` (non-empty list of known content-read roles)."""
    raw_roles = entry.get("roles")
    if not isinstance(raw_roles, list) or not raw_roles:
        return False
    for role in raw_roles:
        if not isinstance(role, str) or role.strip().casefold() not in CONTENT_READ_ROLES:
            return False
    return True


def _map_identity_set(
    identity_set: Mapping[str, object],
    ctx: AclMappingContext,
) -> frozenset[str]:
    """Map ONE Graph ``sharePointIdentitySet`` / ``identitySet`` → Lumen principals."""
    if _entry_disqualified(identity_set):
        return frozenset()

    principals: set[str] = set()

    # Check user / siteUser grants (attested tenant emails only).
    for user_key in ("user", "siteUser"):
        user_obj = identity_set.get(user_key)
        if user_obj is None:
            continue
        if not isinstance(user_obj, Mapping):
            return frozenset()
        if _entry_disqualified(user_obj):
            continue
        email = user_obj.get("email")
        if isinstance(email, str) and email.strip():
            resolved = ctx.principal_for_email(email.strip())
            if resolved is not None:
                principals.add(resolved)

    # Check Entra ID group grants (SCIM-synced external groups only, ADR-0043 §6).
    # Unmapped/stale Entra groups return None (fail closed).
    group_obj = identity_set.get("group")
    if isinstance(group_obj, Mapping) and not _entry_disqualified(group_obj):
        raw_id = group_obj.get("id")
        raw_email = group_obj.get("email")
        resolved_group = ctx.principal_for_external_group(
            external_id=raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None,
            email=raw_email.strip() if isinstance(raw_email, str) and raw_email.strip() else None,
        )
        if resolved_group is not None:
            principals.add(resolved_group)

    # SharePoint-local ``siteGroup``, ``application``, ``device``, and any
    # unknown identity kinds deliberately map to nothing (fail closed).
    return frozenset(principals)


def _collect_identity_sets(entry: Mapping[str, object]) -> list[Mapping[str, object]] | None:
    """Collect identitySet mappings from Graph v2/v1 fields; ``None`` if malformed."""
    sets: list[Mapping[str, object]] = []

    if "grantedToV2" in entry and entry["grantedToV2"] is not None:
        val = entry["grantedToV2"]
        if not isinstance(val, Mapping):
            return None
        sets.append(val)
    elif "grantedTo" in entry and entry["grantedTo"] is not None:
        val = entry["grantedTo"]
        if not isinstance(val, Mapping):
            return None
        sets.append(val)

    if "grantedToIdentitiesV2" in entry and entry["grantedToIdentitiesV2"] is not None:
        identities = entry["grantedToIdentitiesV2"]
        if not isinstance(identities, list):
            return None
        for item in identities:
            if not isinstance(item, Mapping):
                return None
            sets.append(item)
    elif "grantedToIdentities" in entry and entry["grantedToIdentities"] is not None:
        identities = entry["grantedToIdentities"]
        if not isinstance(identities, list):
            return None
        for item in identities:
            if not isinstance(item, Mapping):
                return None
            sets.append(item)

    return sets


def _map_permission_entry(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    reduce_to_direct: bool,
) -> frozenset[str]:
    """Map ONE Graph SharePoint permission entry → Lumen principal set."""
    if reduce_to_direct and not _is_direct(entry):
        return frozenset()
    if _entry_disqualified(entry):
        return frozenset()
    if not _roles_admitted(entry):
        return frozenset()

    # Sharing link entry.
    if "link" in entry and entry["link"] is not None:
        link = entry["link"]
        if not isinstance(link, Mapping):
            return frozenset()
        link_type = link.get("type")
        if not isinstance(link_type, str) or link_type.casefold() not in LINK_READ_TYPES:
            return frozenset()
        scope = link.get("scope")
        if scope == "anonymous":
            # Unguarded anonymous link (no password, no expiry): every tenant
            # member (including guests) could read it at SharePoint.
            return frozenset({ctx.tenant_principal})
        if scope == "users":
            # Specific-people sharing link: admit ONLY explicitly listed users.
            sets = _collect_identity_sets(entry)
            if not sets:
                return frozenset()
            found: set[str] = set()
            for id_set in sets:
                found |= _map_identity_set(id_set, ctx)
            return frozenset(found)
        # ``scope == "organization"`` (domain-equivalent — fails closed because
        # tenant may contain outside guests) and any unknown scope ⇒ deny.
        return frozenset()

    # Direct / inherited identity permission entry (non-link).
    sets = _collect_identity_sets(entry)
    if not sets:
        return frozenset()
    principals: set[str] = set()
    for id_set in sets:
        principals |= _map_identity_set(id_set, ctx)
    return frozenset(principals)


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a SharePoint driveItem's Graph permission payload → Lumen principals.

    Expected ``raw`` shape::

        {
            "permissions": [
                {
                    "id": "perm-1",
                    "roles": ["read"],
                    "grantedToV2": {"user": {"email": "alice@acme.test"}},
                    "inheritedFrom": {"driveId": "drv-1", "id": "root"},  # if inherited
                },
                ...
            ],
            "has_unique_permissions": False,          # True => broken inheritance (direct only)
            "inherited_permissions_disabled": False,  # alias for broken inheritance
            "incomplete": False,                      # True => fail closed to nobody
        }

    Missing ``permissions`` or ``incomplete=True`` fails closed to
    ``frozenset()``. Unknown principals, unexpanded SharePoint ``siteGroup``
    entries, organization-scoped links, expiring/password-gated links, and
    ``sp.limited access`` entries never widen access.
    """
    if raw.get("incomplete") is True:
        return frozenset()
    if raw.get("deleted") or raw.get("removed"):
        return frozenset()

    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()

    reduce_to_direct = (
        raw.get("has_unique_permissions") is True
        or raw.get("inherited_permissions_disabled") is True
    )

    principals: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        principals |= _map_permission_entry(entry, ctx, reduce_to_direct=reduce_to_direct)
    return frozenset(principals)


__all__ = ("CONTENT_READ_ROLES", "LINK_READ_TYPES", "map_acl")

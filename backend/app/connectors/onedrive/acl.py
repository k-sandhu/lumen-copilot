"""Pure, fail-closed Microsoft OneDrive ACL mapper (ADR-0019 §2, Issue #955).

Maps a OneDrive ``driveItem`` effective permission list
(``GET /v1.0/drives/{drive_id}/items/{item_id}/permissions``) to Lumen
principals over the frozen :class:`~app.connectors.base.AclMappingContext`.

An entry is admitted only when **all** of these hold:

* not ``deleted``, ``revoked``, or ``@removed``;
* **no ``expirationDateTime`` / ``expirationTime`` key at all** — v1 does not
  model time-boxed shares (no ``acl_expires_at``), so any key presence (future,
  past, null, or empty) denies the entry and a mirror can never outlive a
  temporal grant;
* **no ``view`` key at all** — metadata-only views never grant content access;
* not password-protected (``hasPassword`` truthy denies);
* ``roles`` is a non-empty list whose entries all belong to
  :data:`CONTENT_READ_ROLES` (``owner``, ``write``, ``read``); any unknown or
  future role denies the entry (fail closed);
* identity / link classification:
  - ``user`` / ``siteUser`` → ``user:<uuid>`` **iff** ``email`` matches an
    **attested** tenant user (unattested/unknown ⇒ nothing);
  - ``group`` / ``siteGroup`` → ``group:<uuid>`` **iff** matched to an active,
    non-stale SCIM-synced external group in ``ctx`` (ADR-0043 §6); unmapped or
    unexpanded groups ⇒ nothing (fail closed);
  - ``link.scope == "anonymous"`` (with ``link.type`` in ``{"view", "edit"}``)
    → ``ctx.tenant_principal`` (``tenant``; every tenant member is a strict
    subset of an anonymous public link);
  - ``link.scope == "organization"`` → **denied** in v1 (equivalent to a domain
    share; a Lumen tenant may contain external guests outside the M365 org
    domain, so emitting ``tenant`` would escalate);
  - ``link.scope == "users"`` → admits only explicit identities listed on that
    permission's ``grantedToIdentitiesV2`` / ``grantedToIdentities`` /
    ``grantedToV2`` / ``grantedTo`` fields;
  - ``application`` / ``device`` / ``invitation`` / unknown types ⇒ nothing.

**Inheritance reduction:** when ``inheritedPermissionsDisabled`` (or
``hasUniquePermissions``) is ``True``, only entries **provably direct**
(``inherited: False`` or explicit ``inheritedFrom: None``) are considered;
inherited entries or entries lacking proof of directness are ignored (fail
closed).

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Standard Microsoft Graph v1.0 OneDrive permission roles conferring content
# read access. Anything outside this set denies the entry (unknown ⇒ deny).
CONTENT_READ_ROLES = frozenset({"owner", "write", "read"})

# Sharing link types conferring file content read access. Embed/review/unknown
# link types fail closed.
LINK_READ_TYPES = frozenset({"view", "edit"})


def _is_provably_direct(entry: Mapping[str, object]) -> bool:
    """True iff ``entry`` provably represents a direct (non-inherited) grant.

    Used only when inheritance reduction is active
    (``inheritedPermissionsDisabled=True`` / ``hasUniquePermissions=True``).
    An entry carrying a non-null ``inheritedFrom`` reference, ``inherited=True``,
    or omitting directness proof altogether is treated as NOT provably direct
    and ignored (fail closed).
    """
    if entry.get("inherited") is True:
        return False
    if entry.get("inherited") is False:
        return True
    if "inheritedFrom" in entry and entry.get("inheritedFrom") is None:
        return True
    return False


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry carries a revoked, expiring, password, or view state.

    Tests **key presence** for ``expirationDateTime``, ``expirationTime``, and
    ``view`` (ADR-0019 §2): an explicit ``null`` or empty string is still an
    unmodelled state that fails closed.
    """
    if entry.get("deleted") or entry.get("revoked") or "@removed" in entry:
        return True
    if "expirationDateTime" in entry or "expirationTime" in entry:
        return True
    if "view" in entry:
        return True
    return bool(entry.get("hasPassword"))


def _roles_admitted(entry: Mapping[str, object]) -> bool:
    """True iff ``roles`` is a non-empty list of known content-read roles."""
    roles = entry.get("roles")
    if not isinstance(roles, list) or not roles:
        return False
    return all(isinstance(role, str) and role in CONTENT_READ_ROLES for role in roles)


def _map_identity_set(identity_set: Mapping[str, object], ctx: AclMappingContext) -> set[str]:
    """Map one Graph ``sharePointIdentitySet`` / ``identitySet`` → principals."""
    principals: set[str] = set()

    for user_key in ("user", "siteUser"):
        user_obj = identity_set.get(user_key)
        if isinstance(user_obj, Mapping):
            email = user_obj.get("email")
            if isinstance(email, str) and email:
                principal = ctx.principal_for_email(email)
                if principal is not None:
                    principals.add(principal)

    for group_key in ("group", "siteGroup"):
        group_obj = identity_set.get(group_key)
        if isinstance(group_obj, Mapping):
            ext_id = group_obj.get("id") or group_obj.get("externalId")
            email = group_obj.get("email")
            principal = ctx.principal_for_external_group(
                external_id=ext_id if isinstance(ext_id, str) and ext_id else None,
                email=email if isinstance(email, str) and email else None,
            )
            if principal is not None:
                principals.add(principal)

    # application / device / unknown identity keys map to nothing (fail closed).
    return principals


def _collect_granted_identities(entry: Mapping[str, object], ctx: AclMappingContext) -> set[str]:
    """Extract all admitted user/group principals from an entry's identity fields."""
    principals: set[str] = set()

    # Single-identity fields: prefer v2 when present, fall back to legacy v1.
    single = entry.get("grantedToV2")
    if not isinstance(single, Mapping):
        single = entry.get("grantedTo")
    if isinstance(single, Mapping):
        principals |= _map_identity_set(single, ctx)

    # Multi-identity lists: prefer v2 when present, fall back to legacy v1.
    identities = entry.get("grantedToIdentitiesV2")
    if not isinstance(identities, list):
        identities = entry.get("grantedToIdentities")
    if isinstance(identities, list):
        for item in identities:
            if isinstance(item, Mapping):
                principals |= _map_identity_set(item, ctx)

    return principals


def _map_entry(entry: Mapping[str, object], ctx: AclMappingContext) -> set[str]:
    """Map ONE OneDrive Graph permission entry to zero or more Lumen principals."""
    if _entry_disqualified(entry):
        return set()
    if not _roles_admitted(entry):
        return set()

    link = entry.get("link")
    if link is not None:
        if not isinstance(link, Mapping):
            return set()
        link_type = link.get("type")
        if not isinstance(link_type, str) or link_type not in LINK_READ_TYPES:
            return set()
        scope = link.get("scope")
        if scope == "anonymous":
            # Anonymous public link: every tenant member is a strict subset.
            return {ctx.tenant_principal}
        if scope == "users":
            # Specific-people sharing link: admit only listed identities.
            return _collect_granted_identities(entry, ctx)
        # scope == "organization" (domain/org-scoped without verified tenant
        # guest exclusion) or any unknown/future scope ⇒ deny (fail closed).
        return set()

    return _collect_granted_identities(entry, ctx)


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a OneDrive item's effective permission payload → Lumen principals.

    Expected ``raw`` shape::

        {
            "permissions": [<Graph Permission dict>, ...],
            "inheritedPermissionsDisabled": bool,  # optional (default False)
        }

    Missing/malformed ``permissions`` or ``incomplete=True`` fails closed to
    ``frozenset()``.
    """
    if raw.get("incomplete") is True:
        return frozenset()

    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()

    reduce_to_direct = (
        raw.get("inheritedPermissionsDisabled") is True or raw.get("hasUniquePermissions") is True
    )
    principals: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if reduce_to_direct and not _is_provably_direct(entry):
            continue
        principals |= _map_entry(entry, ctx)
    return frozenset(principals)


__all__ = ("CONTENT_READ_ROLES", "LINK_READ_TYPES", "map_acl")

"""Pure, fail-closed Jira Cloud ACL mapper (issue #1128, ADR-0019 §2).

Maps a Jira issue's effective read audience — the **intersection** of its
project's ``BROWSE_PROJECTS`` permission grants and (when present) its
issue-level security scheme level members — into Lumen's mirrored principal
vocabulary (``user:<uuid>`` and ``tenant``).

Pure and deterministic: no I/O, no clock reads, no module state.

Effective-read rules (all fail closed):

1. ``raw["grants"]`` must be a list of project permission entries; missing or
   malformed ⇒ ``frozenset()`` (admits nobody).
2. Each project grant is admitted only when:
   * not ``deleted`` and ``active`` is not ``False``;
   * ``expirationTime`` key is **absent** (v1 models no time-boxed grants);
   * ``view`` key is **absent** (metadata-only views never grant content access);
   * ``permission`` ∈ :data:`BROWSE_PERMISSIONS` (``BROWSE_PROJECTS``);
   * when ``inheritedPermissionsDisabled=True``, ``inherited`` is explicitly
     ``False`` (direct-only reduction; missing/True ⇒ ignored);
   * ``type`` maps:
     - ``"user"`` → ``user:<uuid>`` iff ``emailAddress`` matches an **attested**
       tenant user in ``ctx``;
     - ``"anyone"`` → ``ctx.tenant_principal`` (public/anonymous browse);
     - ``"group"``, ``"projectRole"``, ``"applicationRole"``, ``"domain"``, or
       any unknown type ⇒ deny (fail closed per INV-2 / ADR-0019 §2).
3. If ``raw`` carries a non-``None`` ``issue_security`` restriction:
   * it must be a mapping with a ``members`` list; any malformed/unresolved
     restriction ⇒ ``frozenset()`` (fail closed);
   * ``members`` are mapped with the same entry rules (no ``permission`` key
     required, since security-level membership gates issue visibility);
   * the final principal set is the **intersection** of project browse
     principals and issue-security principals (with ``tenant`` acting as the
     identity element over tenant principals). If either side is empty, nobody
     is admitted.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Project permissions that grant issue content visibility in Jira Cloud.
BROWSE_PERMISSIONS = frozenset({"BROWSE_PROJECTS"})


def _is_direct(entry: Mapping[str, object]) -> bool:
    """True iff the entry explicitly proves direct (non-inherited) assignment."""
    return entry.get("inherited") is False


def _map_entry(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    require_browse_permission: bool,
) -> str | None:
    """Map ONE Jira grant/security-member entry to a Lumen principal, or ``None``."""
    if entry.get("deleted"):
        return None
    if entry.get("active") is False:
        return None
    if "expirationTime" in entry:
        return None
    if "view" in entry:
        return None
    if require_browse_permission:
        permission = entry.get("permission")
        if not isinstance(permission, str) or permission not in BROWSE_PERMISSIONS:
            return None
    entry_type = entry.get("type")
    if entry_type == "user":
        email = entry.get("emailAddress")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)
    if entry_type == "anyone":
        return ctx.tenant_principal
    # Unexpanded groups, unexpanded project roles, application roles, domain
    # shares, and unknown/future holder types fail closed in v1.
    return None


def _map_entries(
    entries: list[object],
    ctx: AclMappingContext,
    *,
    require_browse_permission: bool,
    reduce_to_direct: bool,
) -> frozenset[str]:
    principals: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if reduce_to_direct and not _is_direct(entry):
            continue
        principal = _map_entry(
            entry,
            ctx,
            require_browse_permission=require_browse_permission,
        )
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


def _intersect_principals(
    project_principals: frozenset[str],
    security_principals: frozenset[str],
    tenant_principal: str,
) -> frozenset[str]:
    """Intersect project-browse and issue-security principal sets.

    ``tenant_principal`` admits every user in the tenant, so:
    * if both sets contain ``tenant_principal``, every principal in either set
      is admitted by both (preserving set-inclusion monotonicity when a grant
      is dropped);
    * if only one side contains ``tenant_principal``, the other side's exact
      set is admitted;
    * otherwise only the exact set intersection is admitted.
    """
    if not project_principals or not security_principals:
        return frozenset()
    project_public = tenant_principal in project_principals
    security_public = tenant_principal in security_principals
    if project_public and security_public:
        return project_principals | security_principals
    if project_public:
        return security_principals
    if security_public:
        return project_principals
    return project_principals & security_principals


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a Jira issue's raw project + issue-security ACL to Lumen principals."""
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()

    reduce_to_direct = raw.get("inheritedPermissionsDisabled") is True
    project_principals = _map_entries(
        grants,
        ctx,
        require_browse_permission=True,
        reduce_to_direct=reduce_to_direct,
    )
    if not project_principals:
        return frozenset()

    if "issue_security" in raw and raw["issue_security"] is not None:
        security = raw["issue_security"]
        if not isinstance(security, Mapping):
            return frozenset()
        members = security.get("members")
        if not isinstance(members, list):
            return frozenset()
        security_principals = _map_entries(
            members,
            ctx,
            require_browse_permission=False,
            reduce_to_direct=reduce_to_direct,
        )
        return _intersect_principals(
            project_principals,
            security_principals,
            ctx.tenant_principal,
        )

    return project_principals


__all__ = ("BROWSE_PERMISSIONS", "map_acl")

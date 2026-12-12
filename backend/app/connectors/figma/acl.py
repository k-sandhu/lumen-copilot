"""Pure, fail-closed Figma team/project/file ACL mapper (ADR-0019 §2, Issue #1162).

Implements the Figma content-read ACL mirroring rules over the frozen
:class:`~app.connectors.base.AclMappingContext` (the framework's attested
identity snapshot). Pure: no I/O, no clock reads, no module state, never
mutates inputs.

Canonical raw ACL shape::

    {
        "permissions": [
            {
                "type": "user" | "anyone" | "team" | "group" | "org" | "domain" | ...,
                "role": "owner" | "admin" | "editor" | "viewer" | "commenter",
                "email": "alice@acme.test",        # required when type == "user"
                "origin": "direct" | "inherited",
            },
            ...
        ],
        "direct_only": False,                      # True for invite-only / reduced inheritance
    }

Fail-closed guarantees (INV-2 / ADR-0019 §2):

* Missing or non-list ``permissions`` ⇒ ``frozenset()`` (fail closed).
* Any revoked/deleted/inactive entry (``deleted`` truthy, ``revoked`` truthy,
  or ``active`` present and not ``True``) ⇒ deny that entry.
* Any ``expirationTime`` or ``expires_at`` key present (future, past, empty, or
  ``None``) ⇒ deny (v1 models no time-boxed grants).
* Any ``view`` key present (e.g. ``view="metadata"`` or ``"prototype_only"``)
  ⇒ deny (metadata-only views never grant content read access).
* ``role`` must be in :data:`CONTENT_READ_ROLES`; anything else (including
  ``billing``, ``none``, ``prototype_only``, or unknown roles) ⇒ deny.
* When ``direct_only=True`` (or ``inherited_permissions_disabled=True``), only
  entries explicitly proving ``origin == "direct"`` are considered; inherited
  team/project grants and link-public ``anyone`` grants are ignored.
* ``type == "user"`` ⇒ ``ctx.principal_for_email(email)`` (attested tenant
  user only; unattested emails map to nothing).
* ``type == "anyone"`` (explicit public link access, when not ``direct_only``)
  ⇒ ``ctx.tenant_principal`` (every tenant member can read the file at the
  source regardless of email domain — the subset proof holds).
* ``type == "team"`` (unexpanded Figma team), ``type == "group"`` (unexpanded
  group), ``type == "org"`` (org-wide grant without verified Figma-org↔Lumen
  binding), ``type == "domain"`` (domain-restricted share without verified
  binding), and any unknown type ⇒ deny.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.connectors.base import AclMappingContext

# Figma roles that grant file content read access. Anything outside this set
# fails closed (INV-2).
CONTENT_READ_ROLES = frozenset({"owner", "admin", "editor", "viewer", "commenter"})

# Project/file team_access values indicating inherited team membership is
# disabled (invite-only / direct members only).
_DIRECT_ONLY_TEAM_ACCESS = frozenset({"invite_only", "none", "disabled"})

# Link-access values representing genuinely public ("anyone with link") read.
_PUBLIC_LINK_ACCESS = frozenset({"view", "edit"})

# Link-access values scoped to the Figma organization (denied in v1 — no
# verified org<->tenant binding; tenant may contain external guests).
_ORG_LINK_ACCESS = frozenset({"org_view", "org_edit"})


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry is revoked, inactive, time-boxed, or metadata-only.

    Tests **key presence** for ``expirationTime``, ``expires_at``, and ``view``
    (ADR-0019 §2): v1 models neither time-boxed grants nor metadata-only views,
    so an explicit ``None`` or empty string is still an unmodelled state that
    denies.
    """
    if entry.get("deleted") or entry.get("revoked"):
        return True
    if "active" in entry and entry.get("active") is not True:
        return True
    if "expirationTime" in entry or "expires_at" in entry:
        return True
    return "view" in entry


def _map_entry(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    direct_only: bool,
) -> str | None:
    """Map ONE normalized Figma ACL entry to a Lumen principal, or ``None``."""
    if direct_only and entry.get("origin") != "direct":
        return None
    if _entry_disqualified(entry):
        return None

    role = entry.get("role")
    if not isinstance(role, str) or role not in CONTENT_READ_ROLES:
        return None

    entry_type = entry.get("type")
    if entry_type == "user":
        email = entry.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)
    if entry_type == "anyone":
        # Invite-only / direct-only items never widen to the tenant principal.
        if direct_only:
            return None
        return ctx.tenant_principal
    # Unexpanded teams ("team"), groups ("group"), org-wide grants ("org"),
    # domain shares ("domain"), and any unknown/future type ⇒ fail closed.
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a Figma raw ACL payload → Lumen principal set (pure, fail-closed).

    Missing or non-list ``permissions`` fails closed to ``frozenset()``.
    """
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()

    direct_only = (
        raw.get("direct_only") is True or raw.get("inherited_permissions_disabled") is True
    )
    principals: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_entry(entry, ctx, direct_only=direct_only)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


def _normalize_entries(
    raw_entries: object,
    *,
    origin: str,
) -> list[dict[str, object]]:
    """Normalize provider member/permission records into canonical ACL entries."""
    if not isinstance(raw_entries, list):
        return []
    out: list[dict[str, object]] = []
    for item in raw_entries:
        if not isinstance(item, Mapping):
            continue
        raw_type = item.get("type")
        if isinstance(raw_type, str) and raw_type:
            entry_type = raw_type
        elif isinstance(item.get("email"), str) and item.get("email"):
            entry_type = "user"
        else:
            entry_type = "unknown"

        entry: dict[str, object] = {
            "type": entry_type,
            "role": item.get("role"),
            "origin": item.get("origin") if isinstance(item.get("origin"), str) else origin,
        }
        if isinstance(item.get("email"), str):
            entry["email"] = item["email"]
        if isinstance(item.get("domain"), str):
            entry["domain"] = item["domain"]
        for flag in ("deleted", "revoked", "active", "expirationTime", "expires_at", "view"):
            if flag in item:
                entry[flag] = item[flag]
        out.append(entry)
    return out


def _is_direct_only(container: Mapping[str, Any] | None) -> bool:
    if not isinstance(container, Mapping):
        return False
    if container.get("direct_only") is True:
        return True
    if container.get("inherited_permissions_disabled") is True:
        return True
    team_access = container.get("team_access")
    return isinstance(team_access, str) and team_access in _DIRECT_ONLY_TEAM_ACCESS


def _append_access_flags(
    grants: list[dict[str, object]],
    container: Mapping[str, Any],
    *,
    origin: str,
) -> None:
    """Translate Figma ``link_access`` / ``org_access`` / ``team_access`` flags."""
    org_access = container.get("org_access")
    if isinstance(org_access, str) and org_access and org_access != "none":
        grants.append({"type": "org", "role": "viewer", "origin": origin})

    team_access = container.get("team_access")
    if isinstance(team_access, str) and team_access in _ORG_LINK_ACCESS:
        grants.append({"type": "org", "role": "viewer", "origin": origin})

    link_access = container.get("link_access")
    if isinstance(link_access, str):
        if link_access in _PUBLIC_LINK_ACCESS:
            grants.append({"type": "anyone", "role": "viewer", "origin": origin})
        elif link_access in _ORG_LINK_ACCESS:
            grants.append({"type": "org", "role": "viewer", "origin": origin})


def build_file_acl_payload(
    team_permissions: Mapping[str, Any] | None,
    project_permissions: Mapping[str, Any] | None,
    file_metadata: Mapping[str, Any] | None = None,
) -> dict[str, object]:
    """Compose team, project, and file permission metadata into a canonical ACL dict.

    * Missing/malformed ``project_permissions`` fails closed to an empty
      ``direct_only`` payload so no document is ever ingested with unknown
      rights.
    * Team members are emitted with ``origin="inherited"`` (or an unexpanded
      ``type="team"`` sentinel when ``unexpanded=True``).
    * Project members are emitted with ``origin="direct"`` unless the file
      itself disables inheritance (``file_direct_only``), in which case project
      members become ``origin="inherited"`` and only file-level members remain
      ``origin="direct"``.
    """
    if not isinstance(project_permissions, Mapping):
        return {"permissions": [], "direct_only": True}

    project_direct_only = _is_direct_only(project_permissions)
    file_direct_only = _is_direct_only(file_metadata)
    direct_only = project_direct_only or file_direct_only

    grants: list[dict[str, object]] = []

    if isinstance(team_permissions, Mapping):
        if team_permissions.get("unexpanded") is True:
            grants.append({"type": "team", "role": "viewer", "origin": "inherited"})
        else:
            raw_team = team_permissions.get("permissions")
            if raw_team is None:
                raw_team = team_permissions.get("members")
            grants.extend(_normalize_entries(raw_team, origin="inherited"))
        _append_access_flags(grants, team_permissions, origin="inherited")

    proj_origin = "inherited" if file_direct_only else "direct"
    raw_project = project_permissions.get("permissions")
    if raw_project is None:
        raw_project = project_permissions.get("members")
    grants.extend(_normalize_entries(raw_project, origin=proj_origin))
    _append_access_flags(grants, project_permissions, origin=proj_origin)

    if isinstance(file_metadata, Mapping):
        raw_file = file_metadata.get("permissions")
        if raw_file is None:
            raw_file = file_metadata.get("members")
        grants.extend(_normalize_entries(raw_file, origin="direct"))
        _append_access_flags(grants, file_metadata, origin="direct")

    return {"permissions": grants, "direct_only": direct_only}


__all__ = ("CONTENT_READ_ROLES", "build_file_acl_payload", "map_acl")

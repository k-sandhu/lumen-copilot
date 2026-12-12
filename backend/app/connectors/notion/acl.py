"""The Notion effective-read ACL mapper — pure, fail-closed (issue #1129, ADR-0019 §2).

Implements strict, fail-closed ACL mirroring over the frozen
:class:`~app.connectors.base.AclMappingContext` (the framework's attested-identity
snapshot). Pure: no I/O, no clock reads, no module state — deterministic and
unit-testable with zero mocks.

Notion API capability boundary (explicit fail-closed posture):
--------------------------------------------------------------
Notion's standard public REST API (``2022-06-28``) does **not** return a complete
per-page sharing list for workspace-level OAuth integration tokens. A workspace
token can read any page shared with the integration, which may be a restricted
private or teamspace page that not every Lumen tenant member is allowed to see.

Consequently, this mapper **never** widens workspace-only or permission-less
pages to the tenant-wide principal:

* ``archived=True`` or ``in_trash=True`` ⇒ **deny all** (``frozenset()``), even
  if permissions or a public URL were previously present.
* Missing or malformed ``permissions`` ⇒ **deny all** (``frozenset()``).
* Empty ``permissions`` (the standard case when Notion's workspace token cannot
  prove granular per-page ACLs and the page is not published to the web) ⇒
  **deny all** (``frozenset()``), surfaced via ``unmapped_acl_count`` so admins
  see unmapped volume without risking privilege escalation (``INV-2``).

An individual permission entry is admitted only when **all** of these hold:

* not ``revoked`` and not ``deleted``;
* **no ``expiration_time`` and no ``expires_at`` key present** — v1 does not
  model time-boxed shares, so key presence (future, past, null, or empty)
  denies the entry;
* **no ``view`` key present** — metadata-only views never grant content access;
* ``role`` ∈ :data:`CONTENT_READ_ROLES` (Notion's content-read levels:
  ``full_access``, ``can_edit``, ``can_edit_content``, ``can_comment``,
  ``can_read``);
* when ``inherited_permissions_disabled=True`` (restricted page breaking parent
  inheritance), only entries explicitly marked ``inherited: False`` are
  considered — inherited or unlabelled entries fail closed;
* ``type`` maps:
  - ``person`` / ``user`` → ``user:<uuid>`` **iff** the email matches an
    **attested** tenant user (unattested/unknown/missing ⇒ nothing);
  - ``public`` / ``anyone`` (e.g. a non-archived page published to the web via
    ``public_url``) → the tenant-wide principal (every tenant member is a strict
    subset of the public audience);
  - ``workspace`` / ``domain`` / ``teamspace`` / ``group`` / ``bot`` / anything
    unknown ⇒ **deny** in v1 (no verified workspace↔tenant domain binding and no
    SCIM/teamspace group expansion).
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Notion's content-read permission levels (unknown/future roles fail closed).
CONTENT_READ_ROLES = frozenset(
    {
        "full_access",
        "can_edit",
        "can_edit_content",
        "can_comment",
        "can_read",
    }
)


def _extract_email(entry: Mapping[str, object]) -> str | None:
    """Extract an email string from a flat or Notion-nested person entry."""
    direct = entry.get("email")
    if isinstance(direct, str) and direct:
        return direct
    person = entry.get("person")
    if isinstance(person, Mapping):
        nested = person.get("email")
        if isinstance(nested, str) and nested:
            return nested
    return None


def _is_direct(entry: Mapping[str, object]) -> bool:
    """True iff the entry provably marks itself direct (``inherited is False``)."""
    return entry.get("inherited") is False


def _map_entry(entry: Mapping[str, object], ctx: AclMappingContext) -> str | None:
    """Map ONE Notion permission entry to a Lumen principal, or ``None`` (deny)."""
    if entry.get("revoked") or entry.get("deleted"):
        return None
    # Key presence (not truthiness) for temporal shares and view restrictions:
    # an unmodelled field state always fails closed (ADR-0019 §2).
    if "expiration_time" in entry or "expires_at" in entry:
        return None
    if "view" in entry:
        return None

    role = entry.get("role")
    if not isinstance(role, str) or role not in CONTENT_READ_ROLES:
        return None

    entry_type = entry.get("type")
    if entry_type in {"person", "user"}:
        email = _extract_email(entry)
        if email is None:
            return None
        return ctx.principal_for_email(email)
    if entry_type in {"public", "anyone"}:
        return ctx.tenant_principal
    # workspace, domain, teamspace, group, bot, and any unknown type => deny.
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a Notion page's raw ACL payload to a Lumen principal set (fail closed).

    Expected shape::

        {
            "archived": bool,                        # optional; True => deny all
            "in_trash": bool,                        # optional; True => deny all
            "inherited_permissions_disabled": bool,  # optional; True => direct only
            "permissions": [<entry>, ...],           # required list; absent => deny all
        }
    """
    if raw.get("archived") is True or raw.get("in_trash") is True:
        return frozenset()

    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()

    reduce_to_direct = raw.get("inherited_permissions_disabled") is True
    principals: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if reduce_to_direct and not _is_direct(entry):
            continue
        principal = _map_entry(entry, ctx)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


__all__ = ("CONTENT_READ_ROLES", "map_acl")

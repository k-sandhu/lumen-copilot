"""Pure, fail-closed Dropbox Business ACL mapper (issue #1156, ADR-0019 §2).

Maps a Dropbox shared folder's or file's normalized member/owner allow-list
onto Lumen principals over the frozen :class:`~app.connectors.base.AclMappingContext`
(attested tenant identities only). Pure: no I/O, no clock reads, no module
state — deterministic and unit-testable with zero mocks.

Effective-read rules (fail closed by default; never escalates beyond source
allow-list, INV-2):

* ``raw`` carrying ``no_access=True`` or ``traverse_only=True`` grants nobody
  (``frozenset()``).
* ``raw["permissions"]`` must be a list; an absent or malformed payload grants
  nobody (``frozenset()``).
* Each permission entry is admitted only when **all** hold:
  * not ``deleted``, not ``revoked``, not ``is_deleted``, and ``active`` is not
    ``False``;
  * **no ``expirationTime``, ``expires_at``, or ``expires`` key** — v1 models no
    time-boxed grants, so key presence (future, past, null, or empty) fails
    closed;
  * **no ``view`` key** (metadata-only views never grant content read);
  * **no ``require_password`` or ``link_password`` key** (password-protected
    links fail closed);
  * ``role`` (or nested Dropbox ``access_type[".tag"]``) is in
    :data:`CONTENT_READ_ROLES` (``owner``, ``editor``, ``viewer``,
    ``viewer_no_comment``);
  * when ``inherited_permissions_disabled=True`` or ``direct_only=True``, only
    entries explicitly proving direct membership (``inherited is False`` or
    ``is_inherited is False``) are considered; inherited or unlabelled entries
    fail closed;
  * ``type`` maps:
    - ``"user"`` → ``user:<uuid>`` **iff** the email matches an **attested**
      tenant user in ``ctx`` (unattested/unknown/missing ⇒ nothing);
    - ``"anyone"`` (explicit unrestricted public audience, never a Dropbox
      shared/public link) → ``ctx.tenant_principal`` (``"tenant"``);
    - ``"group"`` (unexpanded Dropbox Business group), ``"public_link"`` /
      ``"shared_link"`` (Dropbox shared links), ``"team"`` / ``"domain"`` (no
      verified workspace↔tenant domain binding in v1), ``"invitee"`` (unaccepted
      pending invite), or any unknown type ⇒ **deny** (fail closed per INV-2).
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Dropbox shared-folder / file access levels granting content read access.
# Anything outside this set — including unknown/future access levels — denies.
CONTENT_READ_ROLES = frozenset({"owner", "editor", "viewer", "viewer_no_comment"})


def _is_direct(entry: Mapping[str, object]) -> bool:
    """True iff ``entry`` provably marks itself a direct (non-inherited) grant."""
    if "inherited" in entry:
        return entry.get("inherited") is False
    if "is_inherited" in entry:
        return entry.get("is_inherited") is False
    return False


def _extract_role(entry: Mapping[str, object]) -> str | None:
    """Extract normalized role or Dropbox ``access_type[".tag"]``."""
    role = entry.get("role")
    if isinstance(role, str) and role:
        return role
    access_type = entry.get("access_type")
    if isinstance(access_type, Mapping):
        tag = access_type.get(".tag")
        if isinstance(tag, str) and tag:
            return tag
    return None


def _extract_email(entry: Mapping[str, object]) -> str | None:
    """Extract email from flat or Dropbox-nested ``user`` object."""
    direct = entry.get("email")
    if isinstance(direct, str) and direct:
        return direct
    user = entry.get("user")
    if isinstance(user, Mapping):
        nested = user.get("email")
        if isinstance(nested, str) and nested:
            return nested
    return None


def _map_entry(entry: Mapping[str, object], ctx: AclMappingContext) -> str | None:
    """Map ONE normalized Dropbox permission entry to a Lumen principal, or ``None``."""
    if (
        entry.get("deleted")
        or entry.get("revoked")
        or entry.get("is_deleted")
        or entry.get("active") is False
        or entry.get("no_access") is True
        or entry.get("traverse_only") is True
    ):
        return None

    # Key-presence checks: v1 models neither expiring grants, metadata-only
    # views, nor password-gated links, so carrying those keys fails closed.
    if "expirationTime" in entry or "expires_at" in entry or "expires" in entry:
        return None
    if "view" in entry:
        return None
    if "require_password" in entry or "link_password" in entry:
        return None

    role = _extract_role(entry)
    if role is None or role not in CONTENT_READ_ROLES:
        return None

    entry_type = entry.get("type")
    if entry_type == "user":
        email = _extract_email(entry)
        if email is None:
            return None
        return ctx.principal_for_email(email)

    if entry_type == "anyone":
        if entry.get("is_public_link") is True or entry.get("shared_link") is True:
            return None
        return ctx.tenant_principal

    # Unexpanded Dropbox groups (`group`), Dropbox shared/public links
    # (`public_link` / `shared_link`), team/domain shares (`team` / `domain`),
    # unaccepted `invitee` entries, and any unknown type fail closed (INV-2).
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a normalized Dropbox shared-folder / file ACL payload to Lumen principals.

    Expected shape::

        {
            "permissions": [<entry>, ...],           # required list; absent => deny all
            "inherited_permissions_disabled": bool,  # optional; True => direct only
            "direct_only": bool,                     # optional alias for direct-only reduction
            "no_access": bool,                       # optional; True => deny all
            "traverse_only": bool,                   # optional; True => deny all
        }
    """
    if raw.get("no_access") is True or raw.get("traverse_only") is True:
        return frozenset()

    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()

    reduce_to_direct = (
        raw.get("inherited_permissions_disabled") is True or raw.get("direct_only") is True
    )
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

"""Pure, fail-closed Salesforce ACL mapper (ADR-0019 §2, Issue #1152).

Mirrors Salesforce object/record sharing rules (Record Owner, explicit
``*Share`` rows, ``UserRecordAccess`` evaluations, and Public Knowledge Base
visibility) onto Lumen's v1 principal vocabulary (``user:<uuid>`` and
``tenant``):

* **Explicit users** (``principal_type == "user"`` — Record Owner, direct
  ``UserRecordAccess`` with ``HasReadAccess=True``, or ``*Share`` rows naming a
  ``005`` UserId resolved to an active Salesforce user) map to ``user:<uuid>``
  **only** when the user's email matches an **attested** tenant user in
  :class:`~app.connectors.base.AclMappingContext`. Unattested, inactive, or
  unknown emails map to nothing (fail closed).
* **Public Knowledge Base** (``principal_type == "public"`` — e.g. an Online
  ``Knowledge__kav`` article published with ``IsVisibleInPkb=True``) maps to
  ``ctx.tenant_principal`` because every tenant member (including guests) can
  read it at the source regardless of email domain (subset proof holds).
* **Unexpanded organizational principals** — Salesforce Public Groups/Queues
  (``group``, ``queue``), Roles & Role-and-Subordinates (``role``,
  ``role_and_subordinates``), Territories (``territory``), Portal/Experience
  Cloud domain shares (``domain``), and any unknown principal type — **deny**
  in v1 (deliberate under-sharing per INV-2).
* **Private / direct-only records** (``inherited_disabled=True``, e.g.
  ``Note.IsPrivate=True`` or Private OWD with inheritance reduction) admit
  **only** entries explicitly marked ``direct=True``; inherited entries
  (``ImplicitParent``, ``ImplicitChild``, ``Rule``, etc.) are ignored.
* **Disqualified entries** — ``deleted`` truthy, ``active`` not ``True``,
  ``has_read_access`` not ``True``, **any** ``expirationTime`` / ``expires_at``
  key present, **any** ``view`` key present, unknown ``access_level``, or
  ``incomplete=True`` — fail closed to deny.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Salesforce record access levels that confer content read access. Anything
# outside this set (``None``, ``Transfer``, unknown future levels) denies the
# entry (fail closed).
READ_ACCESS_LEVELS = frozenset({"Read", "Edit", "All", "Owner"})


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when a grant carries a revoked, inactive, time-boxed, or metadata state.

    Tests **key presence** for ``expirationTime`` / ``expires_at`` and ``view``
    (ADR-0019 §2): v1 models neither time-boxed grants nor metadata-only views,
    so even a ``null`` or empty value is an unmodelled state that denies.
    """
    if entry.get("deleted"):
        return True
    if "active" in entry and entry.get("active") is not True:
        return True
    if "has_read_access" in entry and entry.get("has_read_access") is not True:
        return True
    if "expirationTime" in entry or "expires_at" in entry:
        return True
    return "view" in entry


def _map_grant_entry(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    inherited_disabled: bool,
) -> str | None:
    """Map ONE normalized Salesforce grant entry to a Lumen principal, or ``None``."""
    if _entry_disqualified(entry):
        return None

    access_level = entry.get("access_level")
    if not isinstance(access_level, str) or access_level not in READ_ACCESS_LEVELS:
        return None

    if inherited_disabled and entry.get("direct") is not True:
        return None

    principal_type = entry.get("principal_type")
    if principal_type == "user":
        email = entry.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)
    if principal_type == "public":
        # Public Knowledge Base / unauthenticated public visibility: every
        # tenant member (including guests) can read it at the source.
        return ctx.tenant_principal
    # Unexpanded Salesforce groups/queues, roles, role_and_subordinates,
    # territories, domain/portal shares, and unknown principal types ⇒ deny.
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map normalized Salesforce owner + share/UserRecordAccess grants → principals.

    Expected ``raw`` shape::

        {
            "grants": [
                {
                    "principal_type": "user",
                    "email": "alice@acme.test",
                    "access_level": "Owner",
                    "row_cause": "Owner",
                    "direct": True,
                },
                ...
            ],
            "inherited_disabled": False,
            "incomplete": False,
        }

    ``grants`` MUST be present and a ``list``; omitting it or setting
    ``incomplete=True`` fails closed to ``frozenset()``.
    """
    if raw.get("incomplete") is True:
        return frozenset()

    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()

    inherited_disabled = raw.get("inherited_disabled", False)
    if not isinstance(inherited_disabled, bool):
        return frozenset()

    principals: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_grant_entry(entry, ctx, inherited_disabled=inherited_disabled)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


__all__ = ("READ_ACCESS_LEVELS", "map_acl")

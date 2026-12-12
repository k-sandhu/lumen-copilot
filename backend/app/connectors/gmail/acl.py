"""Pure, fail-closed Gmail mailbox ACL mapper (ADR-0019 §2, Issue #1147).

Gmail mailboxes are strictly per-user private corpora: every synced thread and
attachment belongs exclusively to the authenticated mailbox owner (verified via
``GET /gmail/v1/users/me/profile``). Message headers (``From``, ``To``, ``Cc``,
``Bcc``) are **never** access grants — an external sender, forwarded header, or
spoofed address must never expose a user's mailbox to another principal (INV-2).

:func:`build_mailbox_owner_acl` constructs the canonical raw ACL payload used
by :class:`~app.connectors.gmail.connector.GmailConnector` during every sync:
a single ``direct_only=True`` ``owner`` grant for the authenticated mailbox
email. If that email is not attested in the tenant's :class:`AclMappingContext`,
:func:`map_acl` fails closed to ``frozenset()`` (zero principals — nobody,
including the connecting admin, may retrieve the thread until attested).

:func:`map_acl` implements the full ADR-0019 §2 effective-read deny-by-default
contract over the frozen :class:`~app.connectors.base.AclMappingContext`:

* Missing or non-list ``grants`` ⇒ ``frozenset()`` (fail closed).
* Any entry carrying ``deleted`` (truthy), ``expirationTime`` (key present,
  even ``None`` or ``""``), or ``view`` (key present, e.g. ``view="metadata"``)
  ⇒ deny that entry.
* ``role`` must be in :data:`CONTENT_READ_ROLES` (``owner`` or ``reader``);
  anything else ⇒ deny.
* When ``direct_only=True`` (always set for personal Gmail mailboxes), only
  entries explicitly proving ``origin == "direct"`` are admitted — inherited
  or unproven entries are ignored.
* ``type`` in ``{"owner", "user"}`` ⇒ ``ctx.principal_for_email(email)``
  (attested tenant user only; unattested ⇒ deny).
* ``type == "anyone"`` ⇒ ``ctx.tenant_principal`` (only when not restricted
  to direct mailbox-owner mode; personal Gmail syncs never emit ``anyone``).
* ``delegate``, ``group``, ``domain``, and any unknown ``type`` ⇒ deny
  (unexpanded / no verified domain binding in v1 — under-sharing is the safe
  failure direction).

Pure over :class:`~app.connectors.base.AclMappingContext`: no I/O, no clock
reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Roles that grant content read access to a Gmail mailbox item. Anything
# outside this set (e.g. metadata-only, send-as, unknown future role) denies.
CONTENT_READ_ROLES = frozenset({"owner", "reader"})


def build_mailbox_owner_acl(owner_email: str) -> dict[str, object]:
    """Construct the strict mailbox-owner raw ACL payload for a Gmail thread.

    Every document produced by :class:`GmailConnector` passes this payload
    through :func:`map_acl`, guaranteeing ``acl_enforced`` threads admit only
    the authenticated mailbox owner's attested Lumen principal (or nobody if
    unattested — fail closed, INV-2).
    """
    if not isinstance(owner_email, str) or not owner_email.strip():
        return {"grants": [], "direct_only": True}
    return {
        "grants": [
            {
                "type": "owner",
                "role": "owner",
                "email": owner_email.strip(),
                "origin": "direct",
            }
        ],
        "direct_only": True,
    }


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry is revoked, time-boxed, or metadata-only.

    Tests **key presence** for ``expirationTime`` and ``view`` (ADR-0019 §2):
    v1 models neither time-boxed grants nor metadata-only views, so an explicit
    ``None`` or empty string is still an unmodelled state that denies.
    """
    if entry.get("deleted"):
        return True
    if "expirationTime" in entry:
        return True
    return "view" in entry


def _map_grant(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    direct_only: bool,
) -> str | None:
    """Map ONE Gmail ACL grant entry to a Lumen principal, or ``None`` (deny)."""
    if direct_only and entry.get("origin") != "direct":
        return None
    if _entry_disqualified(entry):
        return None

    role = entry.get("role")
    if not isinstance(role, str) or role not in CONTENT_READ_ROLES:
        return None

    kind = entry.get("type")
    if kind in {"owner", "user"}:
        email = entry.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)
    if kind == "anyone" and not direct_only:
        return ctx.tenant_principal
    # delegate (unmodeled delegation in v1), group (unexpanded in v1),
    # domain (no verified workspace<->tenant domain binding), and any unknown
    # type ⇒ deny.
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a Gmail ACL payload → Lumen principal set (pure, fail-closed).

    Expected ``raw`` shape::

        {
            "grants": [
                {
                    "type": "owner",
                    "role": "owner",
                    "email": "alice@acme.test",
                    "origin": "direct",
                }
            ],
            "direct_only": True,
        }

    Omitting ``grants`` or supplying a non-list fails closed to ``frozenset()``.
    """
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()

    direct_only = raw.get("direct_only") is True
    principals: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_grant(entry, ctx, direct_only=direct_only)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


__all__ = ("CONTENT_READ_ROLES", "build_mailbox_owner_acl", "map_acl")

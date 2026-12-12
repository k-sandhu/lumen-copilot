"""Pure, fail-closed Outlook Mail & Calendar ACL mapper (ADR-0019 §2, Issue #957).

Delegated Outlook mailboxes and calendars are strictly per-user private corpora:
every synced message and calendar event belongs exclusively to the authenticated
delegated principal (verified via ``GET /v1.0/me``). Mail headers (``from``,
``toRecipients``, ``ccRecipients``, ``bccRecipients``) and calendar participants
(``organizer``, ``attendees``) are **never** access grants — another user in the
same tenant must never read a colleague's private mailbox or calendar items via
their delegated connection (INV-1 / INV-2).

:func:`build_delegated_owner_acl` constructs the canonical raw ACL payload used
by :class:`~app.connectors.outlook.connector.OutlookConnector` during every sync:
a single ``direct_only=True`` ``owner`` grant for the authenticated Entra ID
account email. If that email is not attested in the tenant's
:class:`AclMappingContext`, :func:`map_acl` fails closed to ``frozenset()``
(zero principals — nobody may retrieve the item until attested).

:func:`map_acl` implements the full ADR-0019 §2 effective-read deny-by-default
contract over the frozen :class:`~app.connectors.base.AclMappingContext`:

* Missing/non-list ``grants`` or ``incomplete=True`` ⇒ ``frozenset()``.
* Optional ``sensitivity`` must be in :data:`KNOWN_SENSITIVITIES`
  (``normal``, ``personal``, ``private``, ``confidential``); an unknown value
  fails closed to ``frozenset()``. ``private`` / ``confidential`` items force
  ``direct_only=True`` (inheritance reduction).
* Any entry carrying ``deleted``/``removed`` (truthy), ``expirationTime`` (key
  present, even ``None`` or ``""``), or ``view`` (key present, e.g.
  ``view="metadata"`` / ``view="freeBusy"``) ⇒ deny that entry.
* ``role`` must be in :data:`CONTENT_READ_ROLES` (``owner`` or ``reader``);
  anything else (e.g. ``freeBusy``, ``limitedRead``, ``sendAs``) ⇒ deny.
* When ``direct_only=True`` (always set for delegated Outlook mailboxes and
  calendars), only entries explicitly proving ``origin == "direct"`` are
  admitted and ``anyone`` is denied.
* ``type`` in ``{"owner", "user"}`` ⇒ ``ctx.principal_for_email(email)``
  (attested tenant user only; unattested ⇒ deny).
* ``type == "anyone"`` ⇒ ``ctx.tenant_principal`` (only when ``not direct_only``;
  delegated Outlook syncs never emit ``anyone``).
* ``delegate``, ``group``, ``domain``, ``room``, and any unknown ``type`` ⇒
  deny (under-sharing is the safe failure direction).

Pure over :class:`~app.connectors.base.AclMappingContext`: no I/O, no clock
reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Roles that grant full content read access to an Outlook mail/calendar item.
# Anything outside this set (freeBusy, limitedRead, sendAs, none, unknown) denies.
CONTENT_READ_ROLES = frozenset({"owner", "reader"})

# Modelled Microsoft Graph item sensitivity values. Anything else fails closed.
KNOWN_SENSITIVITIES = frozenset({"normal", "personal", "private", "confidential"})

# Sensitivity levels that force strict direct-only ownership (inheritance reduction).
PRIVATE_SENSITIVITIES = frozenset({"private", "confidential"})


def build_delegated_owner_acl(
    owner_email: str,
    *,
    sensitivity: str | None = None,
) -> dict[str, object]:
    """Construct the strict delegated-owner raw ACL payload for an Outlook item.

    Every mail message and calendar event emitted by :class:`OutlookConnector`
    passes this payload through :func:`map_acl`, guaranteeing ``acl_enforced``
    items admit only the authenticated delegated user's attested Lumen principal
    (or nobody if unattested — fail closed, INV-2).
    """
    if not isinstance(owner_email, str) or not owner_email.strip():
        return {"grants": [], "direct_only": True}
    payload: dict[str, object] = {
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
    if sensitivity is not None:
        payload["sensitivity"] = sensitivity
    return payload


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry is revoked, time-boxed, or metadata/free-busy-only.

    Tests **key presence** for ``expirationTime`` and ``view`` (ADR-0019 §2):
    v1 models neither time-boxed grants nor metadata-only views, so an explicit
    ``None`` or empty string is still an unmodelled state that denies.
    """
    if entry.get("deleted") or entry.get("removed"):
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
    """Map ONE Outlook ACL grant entry to a Lumen principal, or ``None`` (deny)."""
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
    # delegate (mailbox/calendar delegates not expanded in v1), group (unexpanded),
    # domain (no verified binding), room/resource, and any unknown type ⇒ deny.
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map an Outlook ACL payload → Lumen principal set (pure, fail-closed).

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
            "sensitivity": "normal",  # optional
        }

    Omitting ``grants``, supplying a non-list, passing ``incomplete=True``, or
    supplying an unknown ``sensitivity`` fails closed to ``frozenset()``.
    """
    if raw.get("incomplete") is True:
        return frozenset()

    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()

    raw_sensitivity = raw.get("sensitivity")
    sensitivity = "normal" if raw_sensitivity is None else raw_sensitivity
    if not isinstance(sensitivity, str) or sensitivity.casefold() not in KNOWN_SENSITIVITIES:
        return frozenset()

    direct_only = (raw.get("direct_only") is True) or (
        sensitivity.casefold() in PRIVATE_SENSITIVITIES
    )
    principals: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_grant(entry, ctx, direct_only=direct_only)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


__all__ = (
    "CONTENT_READ_ROLES",
    "KNOWN_SENSITIVITIES",
    "PRIVATE_SENSITIVITIES",
    "build_delegated_owner_acl",
    "map_acl",
)

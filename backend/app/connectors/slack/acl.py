"""The Slack channel ACL mapper — pure, fail-closed (ADR-0019 §2, #1125).

Maps a Slack channel's visibility and member grant list onto Lumen principals
over the frozen :class:`~app.connectors.base.AclMappingContext` (the
framework's attested-identity snapshot). Pure: no I/O, no clock reads, no
module state — deterministic and unit-testable with zero mocks.

Channel semantics:

* **Public channel** (``channel_type == "public"`` and ``is_private is False``):
  accepts workspace-wide ``type="public"`` grants (→ ``ctx.tenant_principal``)
  as well as active, attested ``type="user"`` grants (→ ``user:<uuid>``).
* **Private channel** (``channel_type == "private"`` or ``is_private is True``):
  enforces direct-member-only reduction — ``type="public"`` and inherited
  entries are **strictly ignored**; only direct (``inherited is False``),
  active, non-bot, attested channel members are admitted.
* **Fail-closed on every unmodelled or missing state (INV-2):**
  * missing or unknown ``channel_type``, missing or non-list ``grants`` ⇒
    ``frozenset()``;
  * ``deleted`` truthy or ``is_bot`` truthy ⇒ deny entry;
  * **any ``expirationTime`` key present** (future, past, empty, or null) ⇒
    deny entry (v1 models no time-boxed grants);
  * **any ``view`` key present** (e.g. ``metadata``) ⇒ deny entry;
  * ``role`` outside :data:`CONTENT_READ_ROLES` ⇒ deny entry;
  * ``usergroup`` / ``group`` (unexpanded), ``domain`` (no verified workspace
    domain binding in v1), or any unknown ``type`` ⇒ deny entry;
  * unattested or unknown email ⇒ deny entry (never escalates).
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Roles permitted to read Slack channel messages/files. Anything outside this
# closed set fails closed.
CONTENT_READ_ROLES = frozenset({"owner", "admin", "member", "reader"})

_CHANNEL_TYPES = frozenset({"public", "private"})


def _is_direct_grant(entry: Mapping[str, object]) -> bool:
    """True iff ``entry`` explicitly marks direct channel membership."""
    return entry.get("inherited") is False


def _map_grant(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    allow_public: bool,
    direct_only: bool,
) -> str | None:
    """Map ONE normalized Slack ACL grant to a Lumen principal, or ``None``."""
    if entry.get("deleted"):
        return None
    if entry.get("is_bot") is True:
        return None
    # Key presence (not truthiness) — an unmodelled field state always denies.
    if "expirationTime" in entry:
        return None
    if "view" in entry:
        return None
    role = entry.get("role")
    if not isinstance(role, str) or role not in CONTENT_READ_ROLES:
        return None

    grant_type = entry.get("type")
    if grant_type == "public":
        if not allow_public or direct_only:
            return None
        return ctx.tenant_principal
    if grant_type == "user":
        if direct_only and not _is_direct_grant(entry):
            return None
        email = entry.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)

    # usergroup / group / domain / any unknown type ⇒ deny in v1.
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a Slack channel ACL payload to a Lumen principal set (fail-closed).

    Expected ``raw`` shape::

        {
            "channel_type": "public" | "private",
            "is_private": bool,
            "grants": [
                {"type": "public", "role": "member"},
                {
                    "type": "user",
                    "role": "member",
                    "email": "alice@acme.test",
                    "deleted": False,
                    "is_bot": False,
                    "inherited": False,
                },
            ],
        }
    """
    channel_type = raw.get("channel_type")
    if not isinstance(channel_type, str) or channel_type not in _CHANNEL_TYPES:
        return frozenset()
    is_private_raw = raw.get("is_private")
    if not isinstance(is_private_raw, bool):
        return frozenset()
    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()

    # Private always wins if either channel_type=="private" or is_private is True.
    direct_only = is_private_raw or channel_type == "private"
    allow_public = (not direct_only) and channel_type == "public"

    principals: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_grant(
            entry,
            ctx,
            allow_public=allow_public,
            direct_only=direct_only,
        )
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


__all__ = ("CONTENT_READ_ROLES", "map_acl")

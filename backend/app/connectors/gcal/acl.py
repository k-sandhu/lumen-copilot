"""Pure, fail-closed Google Calendar ACL mapper (ADR-0019 §2, Issue #1148).

Maps a Google Calendar event's effective read audience — the enclosing
calendar's ACL rules combined with the event's visibility, organizer, and
explicit attendees — onto Lumen principals (``user:<uuid>`` / ``tenant``) over
the frozen :class:`~app.connectors.base.AclMappingContext`.

Effective-read semantics (fail-closed, INV-2):

* ``calendar_acl`` MUST be present as a list of calendar ACL rules (omitting it
  fails closed to ``frozenset()``).
* ``visibility`` defaults to ``"default"`` when omitted; accepted values are
  ``{"default", "public", "private", "confidential"}``. Any unmodelled
  visibility value fails closed to ``frozenset()``.
* **Private / confidential events** (``visibility in {"private", "confidential"}``)
  perform **inheritance reduction**: inherited calendar ACL rules (``reader``,
  ``writer``, public ``default``, ``domain``, ``group``) are ignored. Only
  explicit calendar **owner** user rules (``role="owner"``) and explicit event
  **organizer** / **attendees** (excluding conference-room resources) are
  admitted.
* **Default / public events** (``visibility in {"default", "public"}``) admit
  calendar content-read rules (``role in {"owner", "writer", "reader"}``) plus
  explicit event organizer and attendees:
  - ``scope.type == "user"`` → ``user:<uuid>`` **iff** the email matches an
    **attested** tenant user (unattested/unknown ⇒ drop);
  - ``scope.type == "default"`` (public calendar) → ``tenant`` (every tenant
    member can read non-private events on a public calendar regardless of email
    domain; the subset proof holds even for guest members);
  - ``scope.type == "domain"`` ⇒ deny in v1 (no verified domain binding);
  - ``scope.type == "group"`` ⇒ deny in v1 (unexpanded group);
  - ``role == "freeBusyReader"`` (metadata-only) or any unknown role/type ⇒
    deny that entry.
* **Disqualified entries** (ADR-0019 §2): any entry (calendar rule, scope,
  organizer, or attendee) carrying ``deleted=True``, an ``expirationTime`` key
  (any value, including ``None``), or a ``view`` key (e.g. ``view="metadata"``)
  is denied.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Calendar ACL roles that grant full event-detail read access (not free/busy).
# ``freeBusyReader``, ``none``, and any unknown future role deny the entry.
CALENDAR_READ_ROLES = frozenset({"owner", "writer", "reader"})

# Roles accepted on explicit organizer/attendee entries when an explicit
# ``role`` field is present.
EVENT_PARTICIPANT_ROLES = frozenset({"owner", "organizer", "attendee", "writer", "reader"})

# Modelled Google Calendar event visibility values. Anything else fails closed.
KNOWN_VISIBILITIES = frozenset({"default", "public", "private", "confidential"})

# Visibility values that hide event details from inherited calendar readers.
PRIVATE_VISIBILITIES = frozenset({"private", "confidential"})


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry carries a revoked, time-boxed, or metadata-only state.

    Tests **key presence** for ``expirationTime`` and ``view`` (ADR-0019 §2):
    v1 models neither time-boxed grants nor metadata-only views, so an explicit
    ``null`` or empty value is still an unmodelled state that denies.
    """
    if entry.get("deleted"):
        return True
    if "expirationTime" in entry:
        return True
    return "view" in entry


def _map_calendar_rule(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    owner_only: bool,
) -> str | None:
    """Map ONE Google Calendar ACL rule to a Lumen principal, or ``None``."""
    if _entry_disqualified(entry):
        return None
    role = entry.get("role")
    if not isinstance(role, str) or role not in CALENDAR_READ_ROLES:
        return None
    if owner_only and role != "owner":
        return None

    scope = entry.get("scope")
    if not isinstance(scope, Mapping):
        return None
    if _entry_disqualified(scope):
        return None

    scope_type = scope.get("type")
    if scope_type == "user":
        email = scope.get("value")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)
    if scope_type == "default":
        if owner_only:
            return None
        # Public Google Calendar: every tenant member can read non-private
        # events at the source regardless of email domain (subset proof holds).
        return ctx.tenant_principal
    # domain (no verified domain binding in v1), group (unexpanded in v1), and
    # any unknown scope type ⇒ deny.
    return None


def _map_participant(entry: object, ctx: AclMappingContext) -> str | None:
    """Map ONE explicit event organizer or attendee to a Lumen principal."""
    if not isinstance(entry, Mapping):
        return None
    if _entry_disqualified(entry):
        return None
    if entry.get("resource") is True:
        # Conference rooms / calendar resources are never user principals.
        return None
    entry_type = entry.get("type")
    if entry_type is not None and entry_type != "user":
        return None
    role = entry.get("role")
    if role is not None and (not isinstance(role, str) or role not in EVENT_PARTICIPANT_ROLES):
        return None
    email = entry.get("email")
    if not isinstance(email, str) or not email:
        return None
    return ctx.principal_for_email(email)


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map Google Calendar ACL rules + event visibility/attendees → principals.

    Expected ``raw`` shape::

        {
            "calendar_acl": [
                {"scope": {"type": "user", "value": "alice@acme.test"}, "role": "owner"},
                {"scope": {"type": "default"}, "role": "reader"},
            ],
            "visibility": "default" | "public" | "private" | "confidential",
            "organizer": {"email": "alice@acme.test"},  # optional
            "attendees": [
                {"email": "bob@acme.test", "responseStatus": "accepted"},
            ],
        }

    ``calendar_acl`` MUST be present and a list; omitting it fails closed to
    ``frozenset()``. Unknown ``visibility`` or non-list ``attendees`` also fails
    closed to ``frozenset()``.
    """
    calendar_acl = raw.get("calendar_acl")
    if not isinstance(calendar_acl, list):
        return frozenset()

    visibility = raw.get("visibility", "default")
    if visibility is None:
        visibility = "default"
    if not isinstance(visibility, str) or visibility not in KNOWN_VISIBILITIES:
        return frozenset()

    attendees = raw.get("attendees", [])
    if attendees is None:
        attendees = []
    if not isinstance(attendees, list):
        return frozenset()

    organizer = raw.get("organizer")
    if organizer is not None and not isinstance(organizer, Mapping):
        return frozenset()

    is_private = visibility in PRIVATE_VISIBILITIES
    principals: set[str] = set()

    for rule in calendar_acl:
        if not isinstance(rule, Mapping):
            continue
        principal = _map_calendar_rule(rule, ctx, owner_only=is_private)
        if principal is not None:
            principals.add(principal)

    if organizer is not None:
        org_principal = _map_participant(organizer, ctx)
        if org_principal is not None:
            principals.add(org_principal)

    for attendee in attendees:
        att_principal = _map_participant(attendee, ctx)
        if att_principal is not None:
            principals.add(att_principal)

    return frozenset(principals)


__all__ = (
    "CALENDAR_READ_ROLES",
    "EVENT_PARTICIPANT_ROLES",
    "KNOWN_VISIBILITIES",
    "PRIVATE_VISIBILITIES",
    "map_acl",
)

"""Pure, fail-closed ServiceNow ACL mapper (ADR-0019 §2, Issue #1158).

Models ServiceNow's read-access semantics across the three supported record
types while enforcing INV-2's fail-closed guarantee:

* **Knowledge Base articles (``kb_knowledge``)** — access derives from
  article-level and KB-base-level ``can_read_user_criteria`` /
  ``cannot_read_user_criteria`` (plus explicit KB authors/owners/managers when
  applicable). When an article defines its own ``can_read_user_criteria``,
  ``direct_only=True`` suppresses inherited KB-base grants so a restricted
  article never leaks via its parent knowledge base. Published articles in a
  knowledge base with no ``can_read`` or ``cannot_read`` criteria emit an
  explicit ``public`` grant that maps to the tenant principal (``tenant``).
* **Incidents (``incident``)** — read access mirrors explicit attested record
  participants (``caller``, ``assigned_to``, ``opened_by``, ``watch_list``).
  ``assignment_group`` and ServiceNow ``role`` entries are unexpanded in v1 and
  map to nothing (deliberate under-sharing). Incidents NEVER admit ``public``
  grants.
* **Change Requests (``change_request``)** — read access mirrors explicit
  attested record participants (``requested_by``, ``assigned_to``,
  ``opened_by``, ``watch_list``). ``assignment_group`` and ServiceNow ``role``
  entries fail closed to nothing. Change requests NEVER admit ``public``
  grants.

Fail-closed guarantees (ADR-0019 §2 / INV-2):

* Inactive/retired records (``active is not True``) grant nobody.
* Unexpanded groups, roles, domains/companies/departments/locations, scripted
  or ``advanced`` user criteria, and ``match_all`` criteria with unexpanded
  conditions (``unexpanded_required_criteria=True``) grant nobody.
* Any active ``cannot_read`` entry:
  * naming a specific user removes that user principal AND strips ``tenant``
    (v1 principal vocabulary cannot express ``tenant \\ {user}`` — fail closed);
  * naming a group, role, domain, scripted/advanced criteria, or unknown type
    fails closed to ``frozenset()`` (we cannot prove who is excluded).
* Any entry carrying ``deleted``/``revoked``/``archived``, ``active is not True``,
  any expiration key (``expiration_time`` / ``expirationTime`` / ``expires_at``),
  or any metadata-only marker (``view`` / ``scope``) is denied.
* Unknown record types, roles, subject types, or missing/malformed payloads
  return ``frozenset()``.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from app.connectors.base import AclMappingContext

RECORD_TYPES = frozenset({"kb_knowledge", "incident", "change_request"})

KB_READ_ROLES = frozenset({"reader", "author", "kb_owner", "kb_manager"})
INCIDENT_READ_ROLES = frozenset({"caller", "assigned_to", "opened_by", "watch_list"})
CHANGE_READ_ROLES = frozenset({"requested_by", "assigned_to", "opened_by", "watch_list"})

CONTENT_READ_ROLES = frozenset(
    {
        "reader",
        "author",
        "kb_owner",
        "kb_manager",
        "caller",
        "assigned_to",
        "requested_by",
        "opened_by",
        "watch_list",
    }
)

_ROLES_BY_RECORD_TYPE = MappingProxyType(
    {
        "kb_knowledge": KB_READ_ROLES,
        "incident": INCIDENT_READ_ROLES,
        "change_request": CHANGE_READ_ROLES,
    }
)

# Only published KB articles with explicitly unrestricted user criteria may map
# to the tenant-wide principal. Incidents and change requests NEVER map public.
_PUBLIC_ALLOWED_RECORD_TYPES = frozenset({"kb_knowledge"})


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when a grant carries a revoked, inactive, expiring, or metadata-only state.

    Tests **key presence** for expiry and metadata-view keys (ADR-0019 §2): v1
    models neither time-boxed grants nor metadata-only views, so even a null or
    empty value on those keys is treated as unmodelled and denied.
    """
    if entry.get("active") is not True:
        return True
    if entry.get("deleted") or entry.get("revoked") or entry.get("archived"):
        return True
    if "expiration_time" in entry or "expirationTime" in entry or "expires_at" in entry:
        return True
    return "view" in entry or "scope" in entry


def _map_grant(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    record_type: str,
    allowed_roles: frozenset[str],
    direct_only: bool,
) -> str | None:
    """Map ONE positive ServiceNow read-grant entry to a Lumen principal, or ``None``."""
    if direct_only and entry.get("origin") != "direct":
        return None
    if _entry_disqualified(entry):
        return None

    role = entry.get("role")
    if not isinstance(role, str) or role not in allowed_roles:
        return None

    subject_type = entry.get("type")
    if subject_type == "user":
        email = entry.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)
    if subject_type == "public":
        if record_type not in _PUBLIC_ALLOWED_RECORD_TYPES:
            return None
        return ctx.tenant_principal
    # group, role, domain, company, department, location, criteria_advanced,
    # criteria_unexpanded, and any unknown subject type ⇒ deny (fail closed).
    return None


def _apply_cannot_read(
    allowed: set[str],
    cannot_read: list[object],
    ctx: AclMappingContext,
) -> frozenset[str]:
    """Apply ServiceNow ``cannot_read_user_criteria`` deny rules (fail closed)."""
    if not allowed:
        return frozenset()

    remaining = set(allowed)
    for entry in cannot_read:
        if not isinstance(entry, Mapping):
            return frozenset()
        active = entry.get("active")
        if active is False:
            continue
        if active is not True:
            return frozenset()

        deny_type = entry.get("type")
        if deny_type == "user":
            email = entry.get("email")
            if not isinstance(email, str) or not email:
                return frozenset()
            # Cannot express "all tenant users except X" in v1's principal set.
            remaining.discard(ctx.tenant_principal)
            principal = ctx.principal_for_email(email)
            if principal is not None:
                remaining.discard(principal)
            if not remaining:
                return frozenset()
            continue

        # Any active non-user deny rule (group, role, domain, company,
        # department, location, advanced/scripted criteria, public, or unknown)
        # cannot be evaluated without group/org expansion ⇒ fail closed.
        return frozenset()

    return frozenset(remaining)


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map ServiceNow record ACL metadata → mirrored Lumen principals (fail closed).

    Expected ``raw`` shape::

        {
            "record_type": "kb_knowledge" | "incident" | "change_request",
            "active": True,
            "direct_only": False,
            "unexpanded_required_criteria": False,
            "grants": [
                {
                    "type": "user",
                    "role": "reader",
                    "email": "alice@acme.test",
                    "active": True,
                    "origin": "direct",
                },
                ...
            ],
            "cannot_read": [],
        }

    Missing/malformed required fields, inactive records, unexpanded mandatory
    criteria, or unexpanded ``cannot_read`` rules fail closed to ``frozenset()``.
    """
    record_type = raw.get("record_type")
    if not isinstance(record_type, str) or record_type not in RECORD_TYPES:
        return frozenset()

    if raw.get("active") is not True:
        return frozenset()

    unexpanded = raw.get("unexpanded_required_criteria", False)
    if not isinstance(unexpanded, bool) or unexpanded:
        return frozenset()

    direct_only = raw.get("direct_only", False)
    if not isinstance(direct_only, bool):
        return frozenset()

    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()

    cannot_read = raw.get("cannot_read", [])
    if not isinstance(cannot_read, list):
        return frozenset()

    allowed_roles = _ROLES_BY_RECORD_TYPE[record_type]
    principals: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_grant(
            entry,
            ctx,
            record_type=record_type,
            allowed_roles=allowed_roles,
            direct_only=direct_only,
        )
        if principal is not None:
            principals.add(principal)

    if not principals:
        return frozenset()

    if cannot_read:
        return _apply_cannot_read(principals, cannot_read, ctx)

    return frozenset(principals)


__all__ = (
    "CHANGE_READ_ROLES",
    "CONTENT_READ_ROLES",
    "INCIDENT_READ_ROLES",
    "KB_READ_ROLES",
    "RECORD_TYPES",
    "map_acl",
)

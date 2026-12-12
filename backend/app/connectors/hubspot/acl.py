"""Pure, fail-closed HubSpot ACL mapper (Issue #1154, ADR-0019 §2).

Maps a HubSpot CRM object (company, deal, ticket, engagement) or Knowledge Base
article's effective read audience — owner, shared users, expanded team
membership, and public KB visibility — into Lumen's mirrored principal
vocabulary (``user:<uuid>`` and ``tenant``).

Pure and deterministic over the frozen :class:`~app.connectors.base.AclMappingContext`:
no I/O, no clock reads, no module state, never mutates inputs.

Effective-read rules (all fail closed per INV-2 / ADR-0019 §2):

1. ``raw["grants"]`` must be a list of grant mappings; missing or malformed ⇒
   ``frozenset()`` (admits nobody).
2. Top-level ``archived=True`` or ``deleted=True`` ⇒ ``frozenset()`` (archived
   or deleted HubSpot objects grant access to nobody).
3. When ``owner_only=True`` or ``inheritedPermissionsDisabled=True`` (HubSpot
   "Owned only" CRM permission scope), only explicitly direct entries
   (``inherited is False``) are considered; team/inherited grants are ignored.
4. Each grant entry is admitted only when:
   * not ``deleted``, not ``archived``, and ``active`` is not ``False``;
   * ``expirationTime`` key is **absent** (v1 models no time-boxed grants);
   * ``view`` key is **absent** (metadata-only views never grant content access);
   * ``role`` ∈ :data:`READ_ROLES`;
   * ``type`` maps:
     - ``"owner"`` / ``"user"`` → ``user:<uuid>`` iff ``email`` (or
       ``emailAddress``) matches an **attested** tenant user in ``ctx``;
       unmapped/missing/unattested owner fails closed to nothing;
     - ``"team"`` → expands **only** when ``resolved is True`` and ``members``
       is a list of member mappings (each subject to the same active/deleted/
       archived/expiry/view checks and attested-email resolution); an unmapped
       or unresolved team (``resolved is not True``) fails closed to nothing;
     - ``"public"`` / ``"anyone"`` → ``ctx.tenant_principal`` (published public
       Knowledge Base article — subset proof holds for every tenant member);
     - ``"group"`` (unexpanded), ``"domain"`` (no verified domain binding in
       v1), or any unknown type ⇒ deny (fail closed).
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# HubSpot grant roles that confer content read access. Anything outside this
# set (e.g. billing_only, metadata_only, unknown future roles) denies the entry.
READ_ROLES = frozenset({"owner", "team_member", "read", "write", "viewer", "editor"})


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry is revoked, archived, inactive, expiring, or metadata-only.

    Tests **key presence** for ``expirationTime`` and ``view`` (ADR-0019 §2):
    v1 models neither time-boxed grants nor metadata-only views, so an explicit
    ``null`` or empty value is still an unmodelled state that denies.
    """
    if entry.get("deleted"):
        return True
    if entry.get("archived"):
        return True
    if entry.get("active") is False:
        return True
    if "expirationTime" in entry:
        return True
    return "view" in entry


def _is_direct(entry: Mapping[str, object]) -> bool:
    """True iff the entry explicitly proves direct (non-inherited) assignment."""
    return entry.get("inherited") is False


def _resolve_email(entry: Mapping[str, object], ctx: AclMappingContext) -> str | None:
    email = entry.get("email")
    if not isinstance(email, str) or not email:
        email = entry.get("emailAddress")
    if not isinstance(email, str) or not email:
        return None
    return ctx.principal_for_email(email)


def _map_team_entry(entry: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Expand a resolved HubSpot team grant into attested member principals.

    Unmapped/unresolved teams (``resolved is not True``) or malformed member
    lists fail closed to ``frozenset()`` per INV-2.
    """
    if entry.get("resolved") is not True:
        return frozenset()
    members = entry.get("members")
    if not isinstance(members, list):
        return frozenset()
    principals: set[str] = set()
    for member in members:
        if not isinstance(member, Mapping):
            continue
        if _entry_disqualified(member):
            continue
        principal = _resolve_email(member, ctx)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


def _map_grant(entry: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map ONE HubSpot grant entry into zero or more Lumen principals."""
    if _entry_disqualified(entry):
        return frozenset()

    role = entry.get("role")
    if not isinstance(role, str) or role not in READ_ROLES:
        return frozenset()

    entry_type = entry.get("type")
    if entry_type in {"owner", "user"}:
        principal = _resolve_email(entry, ctx)
        return frozenset({principal}) if principal is not None else frozenset()

    if entry_type == "team":
        return _map_team_entry(entry, ctx)

    if entry_type in {"public", "anyone"}:
        # Published public HubSpot Knowledge Base article: every tenant member
        # can read it at the source regardless of email domain (subset proof).
        return frozenset({ctx.tenant_principal})

    # Unexpanded groups, domain-restricted shares (no verified domain binding
    # in v1), and any unknown/future grant types fail closed.
    return frozenset()


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a HubSpot record's owner/team/KB ACL payload to Lumen principals."""
    if raw.get("archived") is True or raw.get("deleted") is True:
        return frozenset()

    grants = raw.get("grants")
    if not isinstance(grants, list):
        return frozenset()

    reduce_to_direct = (
        raw.get("owner_only") is True or raw.get("inheritedPermissionsDisabled") is True
    )

    principals: set[str] = set()
    for entry in grants:
        if not isinstance(entry, Mapping):
            continue
        if reduce_to_direct and not _is_direct(entry):
            continue
        principals.update(_map_grant(entry, ctx))
    return frozenset(principals)


__all__ = ("READ_ROLES", "map_acl")

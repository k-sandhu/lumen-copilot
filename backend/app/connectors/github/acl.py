"""GitHub repository ACL mapper — pure, fail-closed (issue #1126, ADR-0019 §2).

Maps a repository's normalized collaborator + team permission payload onto
Lumen principals over the frozen :class:`~app.connectors.base.AclMappingContext`
(attested tenant identities only). Pure: no I/O, no clock reads, no module
state — deterministic and unit-testable with zero mocks.

Rules (fail closed by default; never escalates beyond source allow-list):

* ``raw`` must carry a ``permissions`` list; an absent or malformed payload
  grants nobody (``frozenset()``).
* Each entry is admitted only when **all** hold:
  * not ``revoked`` and not ``deleted``;
  * ``pull`` is not explicitly ``False``;
  * **no ``expires_at`` / ``expirationTime`` key** at all — v1 models no
    time-boxed grants, so any expiring entry fails closed (key presence);
  * **no ``view`` key** at all (e.g. ``view=metadata`` never grants content
    read — key presence);
  * ``role`` is in :data:`CONTENT_READ_ROLES` (``pull``, ``read``, ``triage``,
    ``push``, ``write``, ``maintain``, ``admin``);
  * ``type`` maps:
    * ``"user"`` → ``user:<uuid>`` iff ``email`` matches an **attested** tenant
      user in ``ctx`` (unattested/unknown ⇒ nothing);
    * ``"anyone"`` → ``ctx.tenant_principal`` (``"tenant"``) **only** when the
      repository is NOT marked ``private=True`` (private repos fail closed
      even on a contradictory wildcard entry);
    * ``"team"`` / ``"group"`` / ``"domain"`` / anything unknown ⇒ deny
      (unexpanded teams and org domains fail closed until verified SCIM/domain
      mapping exists — ADR-0019 §2, ADR-0022).
* **Direct-only reduction:** when ``raw.get("direct_only") is True``, only
  entries with ``inherited is False`` (provably direct repository
  collaborators) are admitted; org/team-inherited entries or entries missing
  the flag are ignored (fail closed).
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# GitHub repository roles that grant content-read (`pull`) access. Anything
# else — including unknown/future custom roles — fails closed.
CONTENT_READ_ROLES = frozenset({"pull", "read", "triage", "push", "write", "maintain", "admin"})


def _is_direct(entry: Mapping[str, object]) -> bool:
    """True iff ``entry`` provably marks itself a direct collaborator grant."""
    return entry.get("inherited") is False


def _map_entry(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    is_private: bool,
) -> str | None:
    """Map ONE normalized GitHub permission entry to a Lumen principal, or None."""
    if entry.get("revoked") or entry.get("deleted"):
        return None
    if entry.get("pull") is False:
        return None
    # Key-presence checks: v1 models neither expiring grants nor metadata-only
    # views, so carrying those keys at all (even null/empty) fails closed.
    if "expires_at" in entry or "expirationTime" in entry:
        return None
    if "view" in entry:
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
        if is_private:
            return None
        return ctx.tenant_principal
    # Unexpanded org teams (`team`/`group`), org domain shares (`domain`), and
    # any unknown/future type fail closed (ADR-0019 §2 / ADR-0022).
    return None


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a normalized GitHub repository permission payload to Lumen principals.

    Expected shape::

        {
            "permissions": [<entry>, ...],
            "private": bool,        # optional; True forbids "anyone" wildcard
            "direct_only": bool,    # optional; True admits inherited=False only
        }
    """
    permissions = raw.get("permissions")
    if not isinstance(permissions, list):
        return frozenset()
    is_private = raw.get("private") is True
    reduce_to_direct = raw.get("direct_only") is True
    principals: set[str] = set()
    for entry in permissions:
        if not isinstance(entry, Mapping):
            continue
        if reduce_to_direct and not _is_direct(entry):
            continue
        principal = _map_entry(entry, ctx, is_private=is_private)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


__all__ = ("CONTENT_READ_ROLES", "map_acl")

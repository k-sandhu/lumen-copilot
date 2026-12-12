"""Validate new deny lists and interpret legacy entries by distribution name.

The deny list crosses two seams. ``PATCH /admin/sandbox-policy`` stores it, and since
#509 the backend forwards it to the runner on EVERY execute request so the runner can
refuse a denied distribution anywhere in the RESOLVED dependency tree. The runner
validates each entry as a ``PackageRequirement`` (whitespace-stripped, 1..300
characters) and caps the list at 200 entries — and refuses the whole request if any
entry fails. The admin write used to store entries verbatim, so one blank row, one
over-long entry or a 201st entry was accepted there and then 422'd every code run in
the tenant, with a diagnostic that pointed at the runner rather than the policy row.

So both seams share this module:

* :func:`validate_denied_packages` accepts only bare distribution names (#938).
* :func:`runner_deny_list` is the run seam, for rows stored before that check
  existed. A parseable legacy requirement denies its distribution at all versions.
  Blank and duplicate entries lose no denial when removed. Any other dropped entry
  marks the list incomplete, so the caller must not install packages against it.

The limits mirror ``sandbox_runner/lumen_sandbox_runner/models.py``; a backend test
reads that file and fails if they drift apart.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

#: The runner's ``PackageRequirement`` ``max_length`` (after stripping whitespace).
DENIED_PACKAGE_MAX_CHARS = 300
#: The runner's ``ExecuteRequest.denied_packages`` ``max_length``.
DENIED_PACKAGES_MAX_ENTRIES = 200


class DenyListError(ValueError):
    """A deny list the admin write cannot accept."""


def validate_denied_packages(values: Iterable[str]) -> tuple[str, ...]:
    """Return stripped, bare distribution names within the runner's wire limits."""
    entries: list[str] = []
    for raw in values:
        value = raw.strip()
        if not value:
            raise DenyListError("denied_packages entries must not be blank.")
        if len(value) > DENIED_PACKAGE_MAX_CHARS:
            raise DenyListError(
                f"denied_packages entries must be at most {DENIED_PACKAGE_MAX_CHARS} characters."
            )
        try:
            name = Requirement(value).name
        except InvalidRequirement:
            name = None
        if name != value:
            raise DenyListError(
                "denied_packages entries must be bare distribution names, such as 'urllib3'. "
                "Remove version specifiers, extras, environment markers, and URLs."
            )
        entries.append(value)
    if len(entries) > DENIED_PACKAGES_MAX_ENTRIES:
        raise DenyListError(
            f"denied_packages may contain at most {DENIED_PACKAGES_MAX_ENTRIES} entries."
        )
    return tuple(entries)


@dataclass(frozen=True)
class RunnerDenyList:
    """What may be sent to the runner, and what had to be left out."""

    entries: tuple[str, ...]
    #: All recognisable denied names, including those beyond the wire limits.
    names: frozenset[str]
    skipped: dict[str, int] = field(default_factory=dict)

    @property
    def has_unknown_name(self) -> bool:
        """True when no distribution could be identified for a legacy entry."""
        return "invalid_name" in self.skipped

    @property
    def incomplete(self) -> bool:
        """True when the runner cannot enforce every denial in the stored list."""
        return self.has_unknown_name or "too_long" in self.skipped or "over_limit" in self.skipped


def runner_deny_list(values: Iterable[str]) -> RunnerDenyList:
    """Build the bounded wire list and the full set of known denied names."""
    entries: list[str] = []
    names: set[str] = set()
    seen: set[str] = set()
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for raw in values:
        value = raw.strip()
        if not value:
            skip("blank")
            continue
        try:
            name = Requirement(value).name
        except InvalidRequirement:
            skip("invalid_name")
            continue
        key = canonicalize_name(name)
        names.add(key)
        if len(value) > DENIED_PACKAGE_MAX_CHARS:
            skip("too_long")
            continue
        if key in seen:
            skip("duplicate")
            continue
        if len(entries) >= DENIED_PACKAGES_MAX_ENTRIES:
            skip("over_limit")
            continue
        seen.add(key)
        entries.append(value if name == value else key)
    return RunnerDenyList(entries=tuple(entries), names=frozenset(names), skipped=skipped)

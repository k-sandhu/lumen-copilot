"""The tenant package deny list's grammar — the sandbox runner's, in one place (#565).

The deny list crosses two seams. ``PATCH /admin/sandbox-policy`` stores it, and since
#509 the backend forwards it to the runner on EVERY execute request so the runner can
refuse a denied distribution anywhere in the RESOLVED dependency tree. The runner
validates each entry as a ``PackageRequirement`` (whitespace-stripped, 1..300
characters) and caps the list at 200 entries — and refuses the whole request if any
entry fails. The admin write used to store entries verbatim, so one blank row, one
over-long entry or a 201st entry was accepted there and then 422'd every code run in
the tenant, with a diagnostic that pointed at the runner rather than the policy row.

So both seams share this module:

* :func:`validate_denied_packages` is the admin write. It refuses — never silently
  repairs — anything the runner would refuse, so the admin hears about it at once.
* :func:`runner_deny_list` is the run seam, for rows stored before that check
  existed. It forwards only what the runner can accept and reports what it skipped.
  Dropping a blank or a canonical duplicate loses no denial; dropping a real entry
  (over-long, or past the count cap) DOES, so the result is marked ``incomplete`` and
  the caller must not install packages against it (deny-wins, #509).

The limits mirror ``sandbox_runner/lumen_sandbox_runner/models.py``; a backend test
reads that file and fails if they drift apart.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from packaging.utils import canonicalize_name

#: The runner's ``PackageRequirement`` ``max_length`` (after stripping whitespace).
DENIED_PACKAGE_MAX_CHARS = 300
#: The runner's ``ExecuteRequest.denied_packages`` ``max_length``.
DENIED_PACKAGES_MAX_ENTRIES = 200


class DenyListError(ValueError):
    """A deny list the sandbox runner would refuse; the message names the field."""


def validate_denied_packages(values: Iterable[str]) -> tuple[str, ...]:
    """Return the entries stripped, or refuse a list the runner would reject.

    Refuses rather than repairs: a blank row is almost certainly a UI or scripting
    slip, and an admin who typed 201 entries should be told which limit they hit,
    not shown a stored list different from the one they submitted.
    """
    entries: list[str] = []
    for raw in values:
        value = raw.strip()
        if not value:
            raise DenyListError("denied_packages entries must not be blank.")
        if len(value) > DENIED_PACKAGE_MAX_CHARS:
            raise DenyListError(
                f"denied_packages entries must be at most {DENIED_PACKAGE_MAX_CHARS} characters."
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
    #: Count per reason: ``blank``, ``duplicate``, ``too_long``, ``over_limit``.
    skipped: dict[str, int] = field(default_factory=dict)

    @property
    def incomplete(self) -> bool:
        """True when a REAL entry was dropped, so the runner cannot enforce the list."""
        return bool(self.skipped.get("too_long") or self.skipped.get("over_limit"))


def runner_deny_list(values: Iterable[str]) -> RunnerDenyList:
    """Sanitise a stored deny list into one the runner accepts (never a 422).

    Blank entries and canonical duplicates (``URLLib3`` after ``urllib3``) are
    dropped: they deny nothing the rest of the list does not. Entries over the length
    limit, and entries past the count cap, are dropped too — but that loses a real
    denial, which ``incomplete`` reports so the caller can fail closed.
    """
    entries: list[str] = []
    seen: set[str] = set()
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for raw in values:
        value = raw.strip()
        if not value:
            skip("blank")
            continue
        if len(value) > DENIED_PACKAGE_MAX_CHARS:
            skip("too_long")
            continue
        key = canonicalize_name(value)
        if key in seen:
            skip("duplicate")
            continue
        if len(entries) >= DENIED_PACKAGES_MAX_ENTRIES:
            skip("over_limit")
            continue
        seen.add(key)
        entries.append(value)
    return RunnerDenyList(entries=tuple(entries), skipped=skipped)

"""The tenant deny list has ONE grammar: what the sandbox runner accepts (#565).

`PATCH /admin/sandbox-policy` stored `denied_packages` verbatim, while the runner
validates every entry on EVERY execute request (strip, 1..300 chars, at most 200
entries). A blank row, a 301-character entry or a 201st entry was accepted by the
admin API and then 422'd every code run in the tenant — a tenant-wide outage with a
diagnostic ("the sandbox runner refused the request") that pointed nowhere near the
policy row. These pin both halves: the admin write refuses what the runner would,
and a legacy row that predates that check never turns into a 422 on every run.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.sandbox.deny_list import (
    DENIED_PACKAGE_MAX_CHARS,
    DENIED_PACKAGES_MAX_ENTRIES,
    DenyListError,
    runner_deny_list,
    validate_denied_packages,
)

_RUNNER_MODELS = (
    Path(__file__).resolve().parents[2] / "sandbox_runner" / "lumen_sandbox_runner" / "models.py"
)


def _runner_limits() -> tuple[int, int]:
    """Read the runner's own wire limits from its source — the backend cannot import it."""
    tree = ast.parse(_RUNNER_MODELS.read_text(encoding="utf-8"))
    entry_max = entries_max = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "StringConstraints":
            for kw in node.keywords:
                if kw.arg == "max_length":
                    entry_max = ast.literal_eval(kw.value)
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "denied_packages"
            and isinstance(node.value, ast.Call)
        ):
            for kw in node.value.keywords:
                if kw.arg == "max_length":
                    entries_max = ast.literal_eval(kw.value)
    assert entry_max is not None and entries_max is not None
    return entry_max, entries_max


@pytest.mark.skipif(not _RUNNER_MODELS.exists(), reason="runner source not in this checkout")
def test_the_backend_limits_are_the_runners_limits() -> None:
    """A drift guard: if the runner's wire constraint moves, this must move with it."""
    assert _runner_limits() == (DENIED_PACKAGE_MAX_CHARS, DENIED_PACKAGES_MAX_ENTRIES)


# --- the admin write: refuse anything the runner would refuse ------------------


@pytest.mark.parametrize(
    "values",
    [
        [""],
        ["   "],
        ["urllib3", "\t"],
        ["x" * (DENIED_PACKAGE_MAX_CHARS + 1)],
        [f"pkg{i}" for i in range(DENIED_PACKAGES_MAX_ENTRIES + 1)],
    ],
    ids=["empty", "whitespace", "blank-row", "too-long", "too-many"],
)
def test_the_admin_write_refuses_what_the_runner_would_refuse(values: list[str]) -> None:
    with pytest.raises(DenyListError, match="denied_packages"):
        validate_denied_packages(values)


def test_the_admin_write_accepts_the_runners_boundaries_and_strips() -> None:
    at_limit = ["x" * DENIED_PACKAGE_MAX_CHARS] + [
        f"pkg{i}" for i in range(DENIED_PACKAGES_MAX_ENTRIES - 1)
    ]
    assert validate_denied_packages(at_limit) == tuple(at_limit)
    assert validate_denied_packages(["  urllib3 "]) == ("urllib3",)
    assert validate_denied_packages([]) == ()


# --- the run seam: a legacy row is sanitised, never forwarded to 422 ------------


def test_a_clean_list_is_forwarded_unchanged() -> None:
    result = runner_deny_list(("urllib3", "requests"))

    assert result.entries == ("urllib3", "requests")
    assert not result.incomplete
    assert not result.skipped


def test_blank_and_duplicate_entries_are_dropped_without_loss() -> None:
    """Blank rows and canonical duplicates carry no denial, so dropping them loses
    nothing — the list is still complete."""
    result = runner_deny_list(("urllib3", "  ", "", "URLLib3", " urllib3 ", "my_pkg", "My.Pkg"))

    assert result.entries == ("urllib3", "my_pkg")
    assert not result.incomplete
    assert result.skipped == {"blank": 2, "duplicate": 3}


def test_an_over_long_or_over_count_entry_is_skipped_and_the_list_marked_incomplete() -> None:
    too_long = "x" * (DENIED_PACKAGE_MAX_CHARS + 1)
    many = tuple(f"pkg{i}" for i in range(DENIED_PACKAGES_MAX_ENTRIES + 5))

    result = runner_deny_list((too_long, *many))

    assert len(result.entries) == DENIED_PACKAGES_MAX_ENTRIES
    assert all(len(value) <= DENIED_PACKAGE_MAX_CHARS for value in result.entries)
    assert result.entries == many[:DENIED_PACKAGES_MAX_ENTRIES]
    assert result.incomplete, "dropping a real entry must never read as a complete list"
    assert result.skipped == {"too_long": 1, "over_limit": 5}

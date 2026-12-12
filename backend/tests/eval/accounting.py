"""Versioned benchmark accounting with explicit coverage and attempt identity."""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Literal, TypedDict

CaseStatus = Literal["unrun", "completed", "refused", "timed_out", "failed"]
_STATUSES = ("unrun", "completed", "refused", "timed_out", "failed")


def fingerprint(value: object) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ManifestCase:
    case_id: str
    task: str
    fingerprint: str

    def __post_init__(self) -> None:
        if not all(value.strip() for value in (self.case_id, self.task, self.fingerprint)):
            raise ValueError("manifest case ID, task and fingerprint must be nonempty")


@dataclass(frozen=True, slots=True)
class RunManifest:
    cases: tuple[ManifestCase, ...]
    mode: str

    def __post_init__(self) -> None:
        if not self.cases or not self.mode.strip():
            raise ValueError("manifest requires a run mode and at least one case")
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case ID in manifest")

    @property
    def digest(self) -> str:
        return fingerprint(asdict(self))


@dataclass(frozen=True, slots=True)
class CaseResult:
    case_id: str
    status: CaseStatus
    successful: bool | None = False

    def __post_init__(self) -> None:
        if self.status not in _STATUSES:
            raise ValueError("unknown case status")
        if self.successful is not False and self.status not in {"completed", "refused"}:
            raise ValueError(f"{self.status} case cannot be successful")


class Rate(TypedDict):
    numerator: int
    denominator: int
    value: float | None
    confidence_interval_95: tuple[float, float] | None


def rate(numerator: int, denominator: int, *, binary_cases: bool = False) -> Rate:
    """Give Wilson intervals for binary case-level metrics with eligible cases."""
    if not 0 <= numerator <= denominator:
        raise ValueError("invalid rate counts")
    value = numerator / denominator if denominator else None
    interval = None
    if value is not None and binary_cases:
        z = 1.959963984540054
        weight = 1 + z**2 / denominator
        center = (value + z**2 / (2 * denominator)) / weight
        radius = (
            z / weight * math.sqrt(value * (1 - value) / denominator + z**2 / (4 * denominator**2))
        )
        interval = max(0.0, center - radius), min(1.0, center + radius)
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": value,
        "confidence_interval_95": interval,
    }


class Counts(TypedDict):
    requested: int
    attempted: int
    completed: int
    refused: int
    timed_out: int
    failed: int
    unrun: int
    successful: int
    ungraded: int
    complete_coverage: bool
    coverage: Rate
    success: Rate


class CaseEntry(TypedDict):
    case_id: str
    status: CaseStatus
    successful: bool | None


class AccountingReport(TypedDict):
    schema_version: Literal[1]
    manifest_fingerprint: str
    mode: str
    overall: Counts
    per_task: dict[str, Counts]
    cases: list[CaseEntry]


def _counts(results: list[CaseResult]) -> Counts:
    counts = {status: sum(item.status == status for item in results) for status in _STATUSES}
    attempted = len(results) - counts["unrun"]
    successful = sum(item.successful is True for item in results)
    ungraded = sum(item.successful is None for item in results)
    return {
        "requested": len(results),
        "attempted": attempted,
        "completed": counts["completed"],
        "refused": counts["refused"],
        "timed_out": counts["timed_out"],
        "failed": counts["failed"],
        "unrun": counts["unrun"],
        "successful": successful,
        "ungraded": ungraded,
        "complete_coverage": attempted == len(results),
        "coverage": rate(attempted, len(results)),
        "success": rate(successful, attempted, binary_cases=True)
        if not ungraded
        else {
            "numerator": successful,
            "denominator": attempted,
            "value": None,
            "confidence_interval_95": None,
        },
    }


def reconcile(manifest: RunManifest, observations: Iterable[CaseResult]) -> AccountingReport:
    """Align observations with the requested cases, preserving unrun cases."""
    known = {case.case_id for case in manifest.cases}
    seen: dict[str, CaseResult] = {}
    for result in observations:
        if result.case_id not in known:
            raise ValueError(f"unknown case ID {result.case_id}")
        if result.case_id in seen:
            raise ValueError(f"duplicate case observation {result.case_id}")
        seen[result.case_id] = result
    groups: dict[str, list[CaseResult]] = defaultdict(list)
    ordered: list[CaseResult] = []
    for case in manifest.cases:
        result = seen.get(case.case_id, CaseResult(case.case_id, "unrun"))
        ordered.append(result)
        groups[case.task].append(result)
    return {
        "schema_version": 1,
        "manifest_fingerprint": manifest.digest,
        "mode": manifest.mode,
        "overall": _counts(ordered),
        "per_task": {task: _counts(group) for task, group in sorted(groups.items())},
        "cases": [
            {"case_id": item.case_id, "status": item.status, "successful": item.successful}
            for item in ordered
        ],
    }


def compare_runs(baseline: AccountingReport, candidate: AccountingReport) -> dict[str, object]:
    """Compare only matched attempts on the same frozen benchmark."""
    if (
        baseline["manifest_fingerprint"] != candidate["manifest_fingerprint"]
        or baseline["mode"] != candidate["mode"]
        or baseline["schema_version"] != candidate["schema_version"]
    ):
        raise ValueError("cannot compare different manifests or run modes")
    before = {item["case_id"]: item for item in baseline["cases"] if item["status"] != "unrun"}
    after = {item["case_id"]: item for item in candidate["cases"] if item["status"] != "unrun"}
    if before.keys() != after.keys():
        raise ValueError("cannot compare runs with different attempted case IDs")
    if baseline["overall"]["ungraded"] or candidate["overall"]["ungraded"]:
        raise ValueError("cannot compare runs with ungraded attempts")
    gained = sum(
        not item["successful"] and after[qid]["successful"] is True for qid, item in before.items()
    )
    lost = sum(
        item["successful"] is True and not after[qid]["successful"] for qid, item in before.items()
    )
    return {
        "compared_attempts": len(before),
        "complete_coverage": baseline["overall"]["complete_coverage"],
        "gained": gained,
        "lost": lost,
        "success_delta": (gained - lost) / len(before) if before else None,
    }

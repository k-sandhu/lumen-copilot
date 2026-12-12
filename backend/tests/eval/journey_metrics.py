"""Reduce private, content-free journey traces to comparable measurements."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import mean, variance
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints, model_validator

Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
Measure = Annotated[FiniteFloat, Field(ge=0)]
Counter = Annotated[int, Field(ge=0)]
PositiveMeasure = Annotated[FiniteFloat, Field(gt=0)]
Status = Literal["completed", "failed", "timed_out", "cancelled"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Plan(Record):
    case_id: Identifier
    attempt_id: Identifier
    required: list[Identifier] = Field(min_length=1)


class Sample(Record):
    attempt_id: Identifier
    status: Status
    elapsed_ms: Measure
    phases_ms: dict[Identifier, Measure | None] = Field(default_factory=dict)
    checks: dict[Identifier, bool] = Field(default_factory=dict)
    documents: Counter = 0
    source_bytes: Counter = 0
    tokens: Counter | None = None
    billed_usd: Measure | None = None


class Trace(Record):
    schema_version: Literal[1]
    workload: Identifier
    source: Literal["browser_fixture", "ingestion_fixture"]
    run_id: Identifier | None = None
    wall_ms: PositiveMeasure
    cpu_ms: Measure | None = None
    peak_python_heap_bytes: Counter | None = None
    cleanup_verified: bool | None = None
    integrity_verified: bool | None = None
    planned: list[Plan] = Field(min_length=1)
    samples: list[Sample]

    @model_validator(mode="after")
    def reconcile(self) -> Self:
        ids = {item.attempt_id for item in self.planned}
        actual = {item.attempt_id for item in self.samples}
        if len(ids) != len(self.planned) or len(actual) != len(self.samples):
            raise ValueError("duplicate attempt ID")
        if not actual <= ids:
            raise ValueError("unknown attempt ID")
        return self


def _quantiles(values: list[float]) -> dict[str, int | float | None]:
    ordered = sorted(values)
    return {
        "n": len(ordered),
        **{
            f"p{label}": ordered[math.ceil(len(ordered) * label / 100) - 1] if ordered else None
            for label in (50, 95, 99)
        },
    }


def _passes(plan: Plan, observation: Sample) -> bool:
    return observation.status == "completed" and all(
        observation.checks.get(requirement) is True for requirement in plan.required
    )


def _unknown_sum(values: list[float | int | None]) -> float | int | None:
    return (
        None
        if not values or any(value is None for value in values)
        else sum(value for value in values if value is not None)
    )


def summarize(trace: Trace) -> dict[str, object]:
    """Compute usable latencies and keep every attempted outcome in the counts."""
    plans = {item.attempt_id: item for item in trace.planned}
    attempted = len(trace.samples)
    groups: dict[str, list[Sample]] = {case: [] for case in {p.case_id for p in trace.planned}}
    for item in trace.samples:
        groups[plans[item.attempt_id].case_id].append(item)
    cases: dict[str, object] = {}
    passed: list[Sample] = []
    for case, observations in sorted(groups.items()):
        successes = [item for item in observations if _passes(plans[item.attempt_id], item)]
        passed.extend(successes)
        phases: dict[str, list[float]] = defaultdict(list)
        for item in successes:
            for phase, elapsed in item.phases_ms.items():
                observed = phases[phase]
                if elapsed is not None:
                    observed.append(elapsed)
        cases[case] = {
            "requested": sum(item.case_id == case for item in trace.planned),
            "attempted": len(observations),
            "successful": len(successes),
            "failed": len(observations) - len(successes),
            "timeouts": sum(item.status == "timed_out" for item in observations),
            "latency": _quantiles([item.elapsed_ms for item in successes]),
            "phases": {phase: _quantiles(values) for phase, values in sorted(phases.items())},
        }
    spend = _unknown_sum([item.billed_usd for item in trace.samples])
    wall_minutes = trace.wall_ms / 60_000
    successful = len(passed)
    timeouts = sum(item.status == "timed_out" for item in trace.samples)
    return {
        "schema_version": 1,
        "workload": trace.workload,
        "source": trace.source,
        "run_id": trace.run_id,
        "cleanup_verified": trace.cleanup_verified,
        "integrity_verified": trace.integrity_verified,
        "wall_ms": trace.wall_ms,
        "cpu_ms": trace.cpu_ms,
        "peak_python_heap_bytes": trace.peak_python_heap_bytes,
        "requested": len(trace.planned),
        "attempted": attempted,
        "unrun": len(trace.planned) - attempted,
        "successful": successful,
        "failed": attempted - successful,
        "success_rate": successful / attempted if attempted else None,
        "timeouts": timeouts,
        "timeout_rate": timeouts / attempted if attempted else None,
        "successful_tasks_per_minute": successful / wall_minutes,
        "searchable_documents_per_minute": sum(item.documents for item in passed) / wall_minutes
        if trace.source == "ingestion_fixture"
        else None,
        "source_bytes": sum(item.source_bytes for item in trace.samples),
        "queue_ms": _quantiles(
            [
                elapsed
                for item in trace.samples
                if (elapsed := item.phases_ms.get("application.queue")) is not None
            ]
        ),
        "tokens": _unknown_sum([item.tokens for item in trace.samples]),
        "unpriced_attempts": sum(item.billed_usd is None for item in trace.samples),
        "billed_usd": spend,
        "billed_usd_per_success": spend / successful if spend is not None and successful else None,
        "journeys": cases,
    }


def _paired_delta(values: list[float]) -> dict[str, int | float | None]:
    return {
        "n": len(values),
        "mean": mean(values) if values else None,
        "sample_variance": variance(values) if len(values) > 1 else None,
    }


def _measurement_delta(before: object, after: object) -> float | None:
    if isinstance(before, int | float) and isinstance(after, int | float):
        return after - before
    return None


def compare(baseline: Trace, candidate: Trace) -> dict[str, object]:
    """Only paired usable results can support a speed comparison."""
    if (baseline.workload, baseline.source, baseline.planned) != (
        candidate.workload,
        candidate.source,
        candidate.planned,
    ):
        raise ValueError("comparison requires identical workload and planned attempts")
    a = {item.attempt_id: item for item in baseline.samples}
    b = {item.attempt_id: item for item in candidate.samples}
    if a.keys() != b.keys():
        raise ValueError("comparison requires identical attempted cases")
    deltas: list[float] = []
    losses: list[str] = []
    by_journey: dict[str, list[float]] = {p.case_id: [] for p in baseline.planned}
    for plan in baseline.planned:
        key = plan.attempt_id
        if key not in a or not _passes(plan, a[key]):
            continue
        if _passes(plan, b[key]):
            delta = b[key].elapsed_ms - a[key].elapsed_ms
            deltas.append(delta)
            by_journey[plan.case_id].append(delta)
        else:
            losses.append(key)
    coverage = len(a) == len(baseline.planned)
    before, after = summarize(baseline), summarize(candidate)
    return {
        "workload": baseline.workload,
        "paired_attempts": len(a),
        "complete_coverage": coverage,
        "lost_successes": losses,
        "latency_delta_ms": _paired_delta(deltas),
        "by_journey": {case: _paired_delta(values) for case, values in sorted(by_journey.items())},
        "resource_delta": {
            key: _measurement_delta(before[key], after[key])
            for key in (
                "successful_tasks_per_minute",
                "searchable_documents_per_minute",
                "cpu_ms",
                "peak_python_heap_bytes",
                "timeout_rate",
                "tokens",
                "billed_usd_per_success",
            )
        },
        "qualifies": (
            coverage
            and baseline.cleanup_verified is True
            and candidate.cleanup_verified is True
            and baseline.integrity_verified is True
            and candidate.integrity_verified is True
            and not losses
            and bool(deltas)
            and mean(deltas) < 0
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", nargs="?", type=Path)
    args = parser.parse_args()
    baseline = Trace.model_validate_json(args.baseline.read_bytes())
    result = (
        compare(baseline, Trace.model_validate_json(args.candidate.read_bytes()))
        if args.candidate
        else summarize(baseline)
    )
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()

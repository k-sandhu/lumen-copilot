"""Contract checks for the on-demand comparison report (#950)."""

from __future__ import annotations

import pytest


def _record(samples: list[dict[str, object]]) -> dict[str, object]:
    return {
        "schema_version": 1,
        "workload": "synthetic-browser-v1",
        "source": "browser_fixture",
        "wall_ms": 1000,
        "cleanup_verified": True,
        "integrity_verified": True,
        "planned": [
            {"case_id": "send", "attempt_id": f"a-{row}", "required": ["evidence", "access"]}
            for row in range(3)
        ],
        "samples": samples,
    }


def _sample(row: int, elapsed: int, **changes: object) -> dict[str, object]:
    return {
        "attempt_id": f"a-{row}",
        "status": "completed",
        "elapsed_ms": elapsed,
        "phases_ms": {"browser.first_visible": elapsed},
        "checks": {"evidence": True, "access": True},
        "billed_usd": 0.02,
        "tokens": 15,
        **changes,
    }


def test_invalid_cost_and_failed_attempts_never_improve_success() -> None:
    from tests.eval.journey_metrics import Trace, summarize

    raw = _record(
        [
            _sample(0, 100),
            _sample(1, 30, status="timed_out", billed_usd=None),
        ]
    )
    result = summarize(Trace.model_validate(raw))
    assert result["attempted"] == 2
    assert result["successful"] == 1
    assert result["unrun"] == 1
    assert result["success_rate"] == 0.5
    assert result["timeouts"] == 1
    assert result["billed_usd_per_success"] is None
    assert result["unpriced_attempts"] == 1
    assert result["journeys"]["send"]["latency"] == {"n": 1, "p50": 100, "p95": 100, "p99": 100}
    assert result["journeys"]["send"]["failed"] == 1


def test_paired_comparison_checks_quality_before_speed() -> None:
    from tests.eval.journey_metrics import Trace, compare

    baseline = Trace.model_validate(_record([_sample(0, 100), _sample(1, 120), _sample(2, 80)]))
    fast = Trace.model_validate(_record([_sample(0, 80), _sample(1, 100), _sample(2, 70)]))
    result = compare(baseline, fast)
    assert result["qualifies"] is True
    assert result["paired_attempts"] == 3
    assert result["latency_delta_ms"]["n"] == 3
    assert result["latency_delta_ms"]["sample_variance"] > 0
    assert result["by_journey"]["send"]["n"] == 3
    assert result["resource_delta"]["billed_usd_per_success"] == 0
    assert result["resource_delta"]["cpu_ms"] is None

    bad = Trace.model_validate(
        _record(
            [
                _sample(0, 50, checks={"evidence": False, "access": True}),
                _sample(1, 100),
                _sample(2, 60, checks={"evidence": True, "access": False}),
            ]
        )
    )
    assert compare(baseline, bad)["qualifies"] is False
    with pytest.raises(ValueError, match="attempted"):
        compare(baseline, Trace.model_validate(_record([_sample(0, 90)])))


def test_trace_rejects_duplicates_unknown_attempts_and_nonfinite_numbers() -> None:
    from pydantic import ValidationError

    from tests.eval.journey_metrics import Trace

    with pytest.raises(ValidationError, match="duplicate"):
        Trace.model_validate(_record([_sample(0, 100), _sample(0, 110)]))
    with pytest.raises(ValidationError, match="unknown"):
        Trace.model_validate(_record([_sample(4, 100)]))
    with pytest.raises(ValidationError):
        Trace.model_validate(_record([_sample(0, 100, billed_usd=float("nan"))]))

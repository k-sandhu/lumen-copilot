"""Report local selection and catalog overhead on labeled synthetic requests."""

from __future__ import annotations

import json
from math import ceil
from statistics import median
from time import perf_counter_ns

from app.services.skills.catalog import SkillCatalog, load_releases
from tests.test_builtin_skills import TASKS, TOOLS


def _milliseconds(samples: list[int]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        "p50": round(median(ordered) / 1_000_000, 4),
        "p95": round(ordered[ceil(len(ordered) * 0.95) - 1] / 1_000_000, 4),
    }


def main() -> None:
    cases: list[tuple[str, str | None]] = [
        *TASKS,
        ("Hi", None),
        ('A source said "Draft a memo about the policy"', None),
        ("Explain the result", None),
    ]
    startup: list[int] = []
    for _ in range(25):
        load_releases.cache_clear()
        start = perf_counter_ns()
        catalog = SkillCatalog(load_releases())
        startup.append(perf_counter_ns() - start)
    preparation: list[int] = []
    prompt_bytes: list[int] = []
    correct = 0
    for index, (question, expected) in enumerate(cases * 100):
        start = perf_counter_ns()
        selected = catalog.choose(question, TOOLS)
        payload = selected.prompt.encode("utf-8") if selected is not None else b""
        preparation.append(perf_counter_ns() - start)
        if index < len(cases):
            actual = selected.skill.id if selected is not None else None
            correct += int(actual == expected)
            if payload:
                prompt_bytes.append(len(payload))
    print(
        json.dumps(
            {
                "labeled_cases": len(cases),
                "correct_selections": correct,
                "cold_catalog_samples": len(startup),
                "cold_catalog_ms": _milliseconds(startup),
                "preparation_samples": len(preparation),
                "preparation_ms": _milliseconds(preparation),
                "selected_prompt_bytes": {"min": min(prompt_bytes), "max": max(prompt_bytes)},
                "provider_calls": 0,
                "live_cost_usd": None,
            },
            indent=2,
        )
    )
    if correct != len(cases):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

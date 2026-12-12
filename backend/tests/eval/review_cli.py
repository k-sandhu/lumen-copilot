"""Export a frozen evaluation, collect blinded assessments, and report its results."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Literal, cast

from pydantic import TypeAdapter, ValidationError

from tests.eval.accounting import (
    AccountingReport,
    CaseResult,
    ManifestCase,
    RunManifest,
    compare_runs,
    fingerprint,
    rate,
    reconcile,
)
from tests.eval.claim_review import (
    Adjudication,
    Assessment,
    BlindPacket,
    Capture,
    HoldoutCase,
    Nonempty,
    Record,
    ReviewManifest,
    blind_packet,
    packet_digest,
    retrieval_scores,
    score,
    validate_assessment,
    validate_capture,
)

Split = Literal["tuning", "holdout"]


class CaptureRun(Record):
    schema_version: Literal[1]
    sample: Nonempty
    split: Split
    manifest_fingerprint: Nonempty
    captures: tuple[Capture, ...]


def _freeze(manifest: ReviewManifest, split: Split) -> RunManifest:
    return RunManifest(
        tuple(
            ManifestCase(
                case.case_id,
                case.task,
                fingerprint((manifest.rubric_version, case.model_dump(mode="json"))),
            )
            for case in manifest.cases
            if case.split == split
        ),
        mode=f"claim_review_{split}",
    )


def _candidate_definition(
    manifest: ReviewManifest, split: Split, case_id: str | None
) -> dict[str, object]:
    frozen = _freeze(manifest, split)
    selected = [
        case
        for case in manifest.cases
        if case.split == split and (case_id is None or case.case_id == case_id)
    ]
    if not selected:
        raise ValueError("unknown case in the selected split")
    return {
        "schema_version": 1,
        "manifest_fingerprint": frozen.digest,
        "split": split,
        "cases": [
            {
                "case_id": case.case_id,
                "question": case.question,
                "passages": [
                    passage.model_dump(mode="json")
                    for passage in case.passages
                    if passage.passage_id in case.grants
                ],
            }
            for case in selected
        ],
    }


def _inputs(
    manifest: ReviewManifest, run: CaptureRun
) -> tuple[RunManifest, dict[str, HoldoutCase], dict[str, Capture]]:
    frozen = _freeze(manifest, run.split)
    if frozen.digest != run.manifest_fingerprint:
        raise ValueError("capture manifest fingerprint does not match the frozen selection")
    cases = {case.case_id: case for case in manifest.cases if case.split == run.split}
    captures: dict[str, Capture] = {}
    for item in run.captures:
        if item.case_id not in cases or item.case_id in captures:
            raise ValueError("duplicate or unknown capture case ID")
        captures[item.case_id] = item
    return frozen, cases, captures


def _packets(
    cases: dict[str, HoldoutCase], captures: dict[str, Capture], key: bytes, sample: str
) -> dict[str, BlindPacket]:
    packets = {}
    for case_id, capture in captures.items():
        if capture.status in {"completed", "refused"}:
            try:
                packets[case_id] = blind_packet(cases[case_id], capture, key=key, sample=sample)
            except ValueError:
                # No evidence leaves an invalid capture. The report counts the failure.
                continue
    return packets


def _review_index[T: (Assessment, Adjudication)](
    items: tuple[T, ...], packets: dict[str, BlindPacket]
) -> dict[str, T]:
    known = {packet.packet_id: packet for packet in packets.values()}
    indexed: dict[str, T] = {}
    for item in items:
        assessment = item.assessment if isinstance(item, Adjudication) else item
        if assessment.packet_id not in known or assessment.packet_id in indexed:
            raise ValueError("duplicate or unknown assessment packet")
        validate_assessment(known[assessment.packet_id], assessment)
        indexed[assessment.packet_id] = item
    return indexed


def _report(
    frozen: RunManifest,
    cases: dict[str, HoldoutCase],
    captures: dict[str, Capture],
    packets: dict[str, BlindPacket],
    reviews: tuple[dict[str, Assessment], dict[str, Assessment]],
    adjudications: dict[str, Adjudication],
) -> dict[str, object]:
    results: list[CaseResult] = []
    scores: dict[str, list[tuple[int, int]]] = defaultdict(list)
    retrieval: list[tuple[tuple[int, int], float]] = []
    disagreements: list[dict[str, object]] = []
    agreed = reviewed = integrity_failures = 0
    for case_id, capture in captures.items():
        if capture.status == "unrun":
            continue
        case = cases[case_id]
        try:
            validate_capture(case, capture)
        except ValueError:
            integrity_failures += 1
            results.append(CaseResult(case_id, "failed"))
            continue
        observed = retrieval_scores(case, capture)
        if observed is not None:
            retrieval.append(observed)
        if capture.status in {"timed_out", "failed"}:
            results.append(CaseResult(case_id, capture.status))
            continue
        packet = packets.get(case_id)
        if packet is None:
            results.append(CaseResult(case_id, "failed"))
            continue
        first = reviews[0].get(packet.packet_id)
        second = reviews[1].get(packet.packet_id)
        final = adjudications.get(packet.packet_id)
        if first is None or second is None or final is None:
            results.append(CaseResult(case_id, capture.status, None))
            continue
        grade = score(case, capture, packet, (first, second), final)
        results.append(CaseResult(case_id, grade.status, grade.successful))
        for metric, measure in grade.metrics.items():
            if metric != "retrieval_recall_at_10":
                scores[metric].append(measure)
        reviewed += 1
        agreed += grade.agreed
        if grade.disagreements:
            disagreements.append({"case_id": case_id, "examples": grade.disagreements})
    ledger = reconcile(frozen, results)
    metrics = {}
    for metric in (
        "claim_support",
        "completeness",
        "citation_precision",
        "citation_recall",
        "refusal_accuracy",
    ):
        measures = scores[metric]
        metrics[metric] = rate(
            sum(value[0] for value in measures),
            sum(value[1] for value in measures),
            binary_cases=metric == "refusal_accuracy",
        )
    return {
        "report_schema_version": 1,
        "accounting": ledger,
        "metrics": metrics,
        "retrieval": {
            "recall_at_10": rate(
                sum(item[0][0] for item in retrieval), sum(item[0][1] for item in retrieval)
            ),
            "mrr_at_10": {
                "cases": len(retrieval),
                "value": sum(item[1] for item in retrieval) / len(retrieval) if retrieval else None,
            },
        },
        "review": {
            "graded_attempts": reviewed,
            "ungraded_attempts": ledger["overall"]["ungraded"],
            "agreement": rate(agreed, reviewed, binary_cases=True),
            "disagreements": disagreements,
            "integrity_failures": integrity_failures,
            "automated_judge_calibration": "unmeasured",
        },
    }


def _write(path: Path, value: object) -> None:
    # Exclusive creation keeps accidental reruns from replacing a frozen export.
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def _accounting(path: Path) -> AccountingReport:
    # Inputs are the existing versioned reports, not arbitrary run observations.
    report = json.loads(path.read_text(encoding="utf-8"))
    return cast(AccountingReport, report["accounting"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("freeze", help="export candidate-facing cases without labels")
    freeze.add_argument("manifest", type=Path)
    freeze.add_argument("output", type=Path)
    freeze.add_argument("--split", choices=("holdout", "tuning"), default="holdout")
    freeze.add_argument("--case", help="export only one case for an isolated candidate context")
    packets = commands.add_parser("packets", help="export blinded packets for independent review")
    report = commands.add_parser("report", help="score a capture with optional review files")
    for command in (packets, report):
        command.add_argument("manifest", type=Path)
        command.add_argument("run", type=Path)
        command.add_argument("key", type=Path, help="local file holding the private review key")
        command.add_argument("output", type=Path)
    report.add_argument("--reviews", nargs=2, type=Path, metavar=("FIRST", "SECOND"))
    report.add_argument("--adjudications", type=Path)
    compare = commands.add_parser("compare", help="compare matched attempts in two reports")
    compare.add_argument("baseline", type=Path)
    compare.add_argument("candidate", type=Path)
    compare.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "compare":
            _write(
                args.output, compare_runs(_accounting(args.baseline), _accounting(args.candidate))
            )
            return 0
        manifest = ReviewManifest.model_validate_json(args.manifest.read_bytes())
        if args.command == "freeze":
            _write(args.output, _candidate_definition(manifest, args.split, args.case))
            return 0
        run = CaptureRun.model_validate_json(args.run.read_bytes())
        frozen, cases, captures = _inputs(manifest, run)
        key = args.key.read_bytes()
        if not key:
            raise ValueError("review key file is empty")
        blind = _packets(cases, captures, key, run.sample)
        if args.command == "packets":
            _write(
                args.output,
                [
                    {"packet": item.model_dump(mode="json"), "digest": packet_digest(item)}
                    for item in sorted(blind.values(), key=lambda item: item.packet_id)
                ],
            )
            return 0
        first: dict[str, Assessment] = {}
        second: dict[str, Assessment] = {}
        final: dict[str, Adjudication] = {}
        if args.reviews:
            adapter = TypeAdapter(tuple[Assessment, ...])
            first = _review_index(adapter.validate_json(args.reviews[0].read_bytes()), blind)
            second = _review_index(adapter.validate_json(args.reviews[1].read_bytes()), blind)
        if args.adjudications:
            adapter_final = TypeAdapter(tuple[Adjudication, ...])
            final = _review_index(
                adapter_final.validate_json(args.adjudications.read_bytes()), blind
            )
        _write(args.output, _report(frozen, cases, captures, blind, (first, second), final))
    except ValidationError as exc:
        parser.error(f"invalid evaluation artifact ({exc.error_count()} schema error(s))")
    except (KeyError, TypeError):
        parser.error("invalid evaluation report schema")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

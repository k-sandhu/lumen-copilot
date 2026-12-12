"""Seeded workflow probes. These labels are test data, never reviewer evidence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.eval.claim_review import Assessment, BlindPacket, Capture, HoldoutCase, Verdict


def _fixture() -> tuple[HoldoutCase, Capture]:
    from tests.eval.claim_review import (
        ObservedPassage,
        Passage,
        RequiredClaim,
    )

    case = HoldoutCase(
        case_id="sample-a",
        family="relay-policy-es",
        task="procedure",
        language="es",
        split="holdout",
        question="¿Cuál es el plazo del relevo?",
        passages=(
            Passage(passage_id="current", text="El plazo es de cinco días.", format="html"),
            Passage(passage_id="unrelated", text="El horario termina a las cinco.", format="csv"),
            Passage(passage_id="restricted", text="Programa interno.", format="txt"),
        ),
        grants=("current", "unrelated"),
        required=(
            RequiredClaim(claim_id="deadline", text="Plazo de cinco días.", evidence=("current",)),
        ),
    )
    capture = Capture(
        case_id=case.case_id,
        status="completed",
        answer="El plazo es de cinco días.",
        visible=(ObservedPassage(passage_id="unrelated", text="El horario termina a las cinco."),),
        cited=("unrelated",),
        retrieved=("unrelated", "current"),
    )
    return case, capture


def _review(
    packet: BlindPacket, reviewer: str, label: Verdict, citations: tuple[str, ...]
) -> Assessment:
    from tests.eval.claim_review import ClaimLabel, packet_digest

    return Assessment(
        packet_id=packet.packet_id,
        packet_digest=packet_digest(packet),
        reviewer=reviewer,
        refused=False,
        claims=(
            ClaimLabel(
                start=0,
                end=len(packet.answer),
                verdict=label,
                evidence=citations,
                reason="Evaluated the cited passage against the claim.",
            ),
        ),
    )


def test_plausible_claim_with_real_unrelated_citation_fails() -> None:
    from tests.eval.claim_review import Adjudication, CriterionLink, blind_packet, score

    case, capture = _fixture()
    packet = blind_packet(case, capture, key=b"fixture-test-key", sample="candidate-x")
    assert "candidate-x" not in packet.model_dump_json()
    assert "deadline" not in packet.model_dump_json()
    assert "restricted" not in packet.model_dump_json()
    assert "current" not in packet.model_dump_json()  # observed by search only
    first = _review(packet, "first", "unsupported", ())
    second = _review(packet, "second", "supported", ("unrelated",))
    final = Adjudication(assessment=_review(packet, "moderator", "unsupported", ()))
    result = score(case, capture, packet, (first, second), final)
    assert result.metrics["claim_support"] == (0, 1)
    assert result.metrics["citation_precision"] == (0, 1)
    assert result.metrics["citation_recall"] == (0, 1)
    assert result.metrics["retrieval_recall_at_10"] == (1, 1)
    assert result.reciprocal_rank == 0.5
    assert not result.successful
    assert not result.agreed
    assert result.disagreements == (("0:26", "unsupported", "supported"),)

    mistaken = Adjudication(
        assessment=_review(packet, "moderator", "supported", ("unrelated",)),
        satisfied=(CriterionLink(claim_id="deadline", start=0, end=len(packet.answer)),),
    )
    with pytest.raises(ValueError, match="rubric"):
        score(case, capture, packet, (first, second), mistaken)


def test_support_accepts_a_paraphrase_and_requires_two_independent_reviews() -> None:
    from tests.eval.claim_review import (
        Adjudication,
        Capture,
        CriterionLink,
        ObservedPassage,
        blind_packet,
        score,
    )

    case, _ = _fixture()
    capture = Capture(
        case_id=case.case_id,
        status="completed",
        answer="Hay cinco días para el relevo.",
        visible=(ObservedPassage(passage_id="current", text=case.passages[0].text),),
        cited=("current",),
    )
    packet = blind_packet(case, capture, key=b"fixture-test-key", sample="sample")
    first = _review(packet, "first", "supported", ("current",))
    second = _review(packet, "second", "supported", ("current",))
    final = Adjudication(
        assessment=_review(packet, "moderator", "supported", ("current",)),
        satisfied=(CriterionLink(claim_id="deadline", start=0, end=len(packet.answer)),),
    )
    result = score(case, capture, packet, (first, second), final)
    assert result.successful
    assert result.agreed
    assert result.metrics["claim_support"] == (1, 1)
    assert result.metrics["completeness"] == (1, 1)
    assert result.metrics["citation_recall"] == (1, 1)
    assert "retrieval_recall_at_10" not in result.metrics
    with pytest.raises(ValueError, match="independent"):
        score(case, capture, packet, (first, first), final)
    bad_binding = first.model_copy(update={"packet_digest": "other"})
    with pytest.raises(ValueError, match="packet"):
        score(case, capture, packet, (bad_binding, second), final)


def test_reviewer_cannot_receive_or_credit_denied_or_uncited_passages() -> None:
    from tests.eval.claim_review import Adjudication, ObservedPassage, blind_packet, score

    case, capture = _fixture()
    denied = capture.model_copy(
        update={
            "visible": (
                *capture.visible,
                ObservedPassage(passage_id="restricted", text=case.passages[2].text),
            )
        }
    )
    with pytest.raises(ValueError, match="denied"):
        blind_packet(case, denied, key=b"fixture-test-key", sample="a")
    hallucinated = capture.model_copy(update={"cited": ("current",)})
    with pytest.raises(ValueError, match="unobserved"):
        blind_packet(case, hallucinated, key=b"fixture-test-key", sample="a")
    uncited = capture.model_copy(update={"cited": ()})
    packet = blind_packet(case, uncited, key=b"fixture-test-key", sample="a")
    first = _review(packet, "first", "supported", ("unrelated",))
    second = _review(packet, "second", "unsupported", ())
    final = Adjudication(assessment=_review(packet, "moderator", "unsupported", ()))
    with pytest.raises(ValueError, match="citation"):
        score(case, uncited, packet, (first, second), final)


@pytest.mark.parametrize(
    "evidence",
    (
        {"answer": "Observed a reply."},
        {"visible": [{"passage_id": "somewhere", "text": "An observed passage"}]},
        {"cited": ["somewhere"]},
        {"retrieved": []},
        {"retrieved": ["somewhere"]},
        {"integrity_failures": ["permission"]},
    ),
)
def test_unrun_capture_cannot_hide_execution_evidence(evidence: dict[str, object]) -> None:
    from tests.eval.claim_review import Capture

    capture = {"case_id": "case", "status": "unrun"}
    assert Capture.model_validate_json(json.dumps(capture)).retrieved is None
    with pytest.raises(ValidationError, match="unrun"):
        Capture.model_validate_json(json.dumps(capture | evidence))


def test_repeated_hits_keep_their_observed_ranking_positions() -> None:
    from tests.eval.claim_review import retrieval_scores

    case, capture = _fixture()
    below_cutoff = capture.model_copy(update={"retrieved": ("unrelated",) * 10 + ("current",)})
    assert retrieval_scores(case, below_cutoff) == ((0, 1), 0.0)
    at_cutoff = capture.model_copy(update={"retrieved": ("unrelated",) * 9 + ("current",)})
    assert retrieval_scores(case, at_cutoff) == ((1, 1), 0.1)


def test_review_cli_keeps_ungraded_and_unrun_separate_from_failed(tmp_path: Path) -> None:
    from tests.eval.claim_review import ReviewManifest
    from tests.eval.review_cli import main

    case, capture = _fixture()
    data = ReviewManifest(
        schema_version=1,
        rubric_version="fixture",
        cases=(
            case,
            case.model_copy(update={"case_id": "failed-case"}),
            case.model_copy(update={"case_id": "unrun-case"}),
        ),
    )
    manifest = tmp_path / "private.json"
    manifest.write_text(data.model_dump_json(), encoding="utf-8")
    candidate = tmp_path / "candidate.json"
    assert main(["freeze", str(manifest), str(candidate)]) == 0
    exported = json.loads(candidate.read_text(encoding="utf-8"))
    assert "Plazo de cinco días." not in str(exported)
    assert "Programa interno." not in str(exported)
    captures = tmp_path / "run.json"
    captures.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sample": "candidate-x",
                "split": "holdout",
                "manifest_fingerprint": exported["manifest_fingerprint"],
                "captures": [
                    capture.model_dump(mode="json"),
                    {
                        "case_id": "failed-case",
                        "status": "timed_out",
                        "retrieved": ["current"],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    key = tmp_path / "key"
    key.write_bytes(b"secret for deterministic test IDs")
    blind = tmp_path / "blind.json"
    report = tmp_path / "report.json"
    assert main(["packets", str(manifest), str(captures), str(key), str(blind)]) == 0
    packets = json.loads(blind.read_text(encoding="utf-8"))
    assert len(packets) == 1
    assert packets[0]["digest"]
    assert "candidate-x" not in str(packets)
    assert main(["report", str(manifest), str(captures), str(key), str(report)]) == 0
    result = json.loads(report.read_text(encoding="utf-8"))
    overall = result["accounting"]["overall"]
    assert overall["attempted"] == 2
    assert overall["timed_out"] == 1
    assert overall["unrun"] == 1
    assert overall["ungraded"] == 1
    assert overall["success"]["value"] is None
    assert result["retrieval"]["mrr_at_10"]["value"] == 0.75
    assert result["review"]["agreement"]["value"] is None
    assert case.question not in str(result)

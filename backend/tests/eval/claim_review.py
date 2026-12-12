"""Private, offline workflow for blinded claim-level evidence review."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from tests.eval.accounting import CaseStatus, fingerprint

_K = 10
Nonempty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Text = Annotated[str, Field(min_length=1)]
Span = tuple[int, int]
Verdict = Literal["supported", "unsupported", "contradicted"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Passage(Record):
    passage_id: Nonempty
    text: Text
    format: Nonempty


class RequiredClaim(Record):
    claim_id: Nonempty
    text: Nonempty
    evidence: Annotated[tuple[Nonempty, ...], Field(min_length=1)]


class HoldoutCase(Record):
    case_id: Nonempty
    family: Nonempty
    task: Nonempty
    language: Nonempty
    split: Literal["tuning", "holdout"]
    question: Nonempty
    passages: tuple[Passage, ...]
    grants: tuple[Nonempty, ...]
    # An empty required set means that this case warrants a refusal.
    required: tuple[RequiredClaim, ...]

    @model_validator(mode="after")
    def validate_references(self) -> Self:
        passages = _unique(p.passage_id for p in self.passages)
        grants = _unique(self.grants)
        if not grants <= passages:
            raise ValueError("grant refers to an unknown passage")
        _unique(claim.claim_id for claim in self.required)
        for claim in self.required:
            if not _unique(claim.evidence) <= grants:
                raise ValueError("rubric refers to denied or unknown passage")
        return self


class ReviewManifest(Record):
    schema_version: Literal[1]
    rubric_version: Nonempty
    cases: Annotated[tuple[HoldoutCase, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_splits(self) -> Self:
        _unique(case.case_id for case in self.cases)
        tuning = [case for case in self.cases if case.split == "tuning"]
        holdout = [case for case in self.cases if case.split == "holdout"]
        if {case.family for case in tuning} & {case.family for case in holdout}:
            raise ValueError("document family shared between tuning and holdout")
        if {p.text for c in tuning for p in c.passages} & {
            p.text for c in holdout for p in c.passages
        }:
            raise ValueError("passage text shared between tuning and holdout")
        return self


class ObservedPassage(Record):
    passage_id: Nonempty
    text: Text


class Capture(Record):
    case_id: Nonempty
    status: CaseStatus
    answer: str = ""
    visible: tuple[ObservedPassage, ...] = ()
    cited: tuple[Nonempty, ...] = ()
    retrieved: tuple[Nonempty, ...] | None = None
    integrity_failures: tuple[Literal["permission", "citation", "approval"], ...] = ()

    @model_validator(mode="after")
    def validate_execution_state(self) -> Self:
        if self.status == "unrun" and (
            self.answer
            or self.visible
            or self.cited
            or self.retrieved is not None
            or self.integrity_failures
        ):
            raise ValueError("unrun capture cannot contain execution evidence")
        return self


class BlindPacket(Record):
    packet_id: Nonempty
    question: Nonempty
    answer: Text
    visible: tuple[ObservedPassage, ...]
    cited: tuple[Nonempty, ...]


class ClaimLabel(Record):
    start: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(gt=0)]
    verdict: Verdict
    evidence: tuple[Nonempty, ...] = ()
    reason: Nonempty

    @property
    def span(self) -> Span:
        return self.start, self.end


class Assessment(Record):
    packet_id: Nonempty
    packet_digest: Nonempty
    reviewer: Nonempty
    refused: bool
    claims: tuple[ClaimLabel, ...]


class CriterionLink(Record):
    claim_id: Nonempty
    start: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(gt=0)]

    @property
    def span(self) -> Span:
        return self.start, self.end


class Adjudication(Record):
    assessment: Assessment
    satisfied: tuple[CriterionLink, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewScore:
    status: CaseStatus
    successful: bool
    agreed: bool
    metrics: dict[str, tuple[int, int]]
    reciprocal_rank: float | None
    disagreements: tuple[tuple[str, str, str], ...]


def _unique(items: Iterable[str]) -> set[str]:
    seen: set[str] = set()
    for item in items:
        if item in seen:
            raise ValueError(f"duplicate identifier {item}")
        seen.add(item)
    return seen


def validate_capture(case: HoldoutCase, capture: Capture) -> None:
    """Check the frozen grant and source identities before using a capture."""
    if case.case_id != capture.case_id:
        raise ValueError("capture case ID does not match manifest")
    if capture.integrity_failures:
        raise ValueError("capture has blocking integrity failures")
    visible_ids = _unique(item.passage_id for item in capture.visible)
    if not (visible_ids | set(capture.retrieved or ())) <= set(case.grants):
        raise ValueError("capture contains denied or unknown passage")
    if not set(capture.cited) <= visible_ids:
        raise ValueError("citation to denied or unobserved candidate evidence")
    source_text = {item.passage_id: item.text for item in case.passages}
    for observed in capture.visible:
        if not observed.text.strip() or observed.text not in source_text[observed.passage_id]:
            raise ValueError("observed passage text does not match the frozen passage")


def blind_packet(case: HoldoutCase, capture: Capture, *, key: bytes, sample: str) -> BlindPacket:
    validate_capture(case, capture)
    if capture.status not in {"completed", "refused"} or not capture.answer.strip():
        raise ValueError("no completed answer available for review")
    if not key or not sample.strip():
        raise ValueError("a private review key and sample identity are required")
    identity = fingerprint((sample, case.case_id, capture.model_dump(mode="json")))
    packet_id = hmac.new(key, identity.encode("ascii"), hashlib.sha256).hexdigest()
    return BlindPacket(
        packet_id=packet_id,
        question=case.question,
        answer=capture.answer,
        visible=capture.visible,
        cited=capture.cited,
    )


def packet_digest(packet: BlindPacket) -> str:
    return fingerprint(packet.model_dump(mode="json"))


def validate_assessment(packet: BlindPacket, review: Assessment) -> dict[Span, ClaimLabel]:
    if review.packet_id != packet.packet_id or review.packet_digest != packet_digest(packet):
        raise ValueError("review does not match the blinded packet")
    claims: dict[Span, ClaimLabel] = {}
    for label in review.claims:
        if (
            not label.start < label.end <= len(packet.answer)
            or not packet.answer[label.start : label.end].strip()
            or label.span in claims
        ):
            raise ValueError("invalid or duplicate claim span")
        if label.verdict == "supported" and not label.evidence:
            raise ValueError("a supported claim requires a citation")
        permitted = (
            set(packet.cited)
            if label.verdict == "supported"
            else {item.passage_id for item in packet.visible}
        )
        if not _unique(label.evidence) <= permitted:
            raise ValueError("claim evidence is not an eligible citation or observed passage")
        claims[label.span] = label
    return claims


def _agreement(
    first: Assessment,
    second: Assessment,
    left: dict[Span, ClaimLabel],
    right: dict[Span, ClaimLabel],
) -> tuple[tuple[str, str, str], ...]:
    differences: list[tuple[str, str, str]] = []
    if first.refused != second.refused:
        differences.append(("refusal", str(first.refused), str(second.refused)))
    for span in sorted(left.keys() | right.keys()):
        a = left.get(span)
        b = right.get(span)
        first_label = a.verdict if a else "unmarked"
        second_label = b.verdict if b else "unmarked"
        if first_label != second_label:
            differences.append((f"{span[0]}:{span[1]}", first_label, second_label))
        elif a and b and set(a.evidence) != set(b.evidence):
            differences.append((f"{span[0]}:{span[1]}", "different_evidence", "different_evidence"))
    return tuple(differences)


def retrieval_scores(case: HoldoutCase, capture: Capture) -> tuple[tuple[int, int], float] | None:
    if capture.retrieved is None or not case.required:
        return None
    ranked = capture.retrieved[:_K]
    recovered = sum(
        bool(set(criterion.evidence).intersection(ranked)) for criterion in case.required
    )
    relevant = {evidence for criterion in case.required for evidence in criterion.evidence}
    rr = next((1 / rank for rank, item in enumerate(ranked, 1) if item in relevant), 0.0)
    return (recovered, len(case.required)), rr


def score(
    case: HoldoutCase,
    capture: Capture,
    packet: BlindPacket,
    reviews: tuple[Assessment, Assessment],
    adjudication: Adjudication,
) -> ReviewScore:
    """Join blinded labels to the private rubric and grade one completed attempt."""
    validate_capture(case, capture)
    if capture.status not in {"completed", "refused"} or (
        packet.question,
        packet.answer,
        packet.visible,
        packet.cited,
    ) != (case.question, capture.answer, capture.visible, capture.cited):
        raise ValueError("blinded packet does not match the candidate's completed capture")
    first, second = reviews
    final = adjudication.assessment
    if len({review.reviewer.casefold() for review in (first, second, final)}) != 3:
        raise ValueError("two independent reviewers and a separate adjudicator are required")
    left = validate_assessment(packet, first)
    right = validate_assessment(packet, second)
    labels = validate_assessment(packet, final)
    disagreements = _agreement(first, second, left, right)

    expected = {claim.claim_id: set(claim.evidence) for claim in case.required}
    satisfied = _unique(link.claim_id for link in adjudication.satisfied)
    citation_matches = 0
    for link in adjudication.satisfied:
        if link.claim_id not in expected or link.span not in labels:
            raise ValueError("adjudication link does not match rubric or assertion span")
        label = labels[link.span]
        if label.verdict == "supported":
            if not expected[link.claim_id].intersection(label.evidence):
                raise ValueError("supported required claim cites no passage from its rubric")
            citation_matches += 1

    positives = [item for item in labels.values() if item.verdict == "supported"]
    good_citations = {ref for label in positives for ref in label.evidence}
    cited = set(capture.cited)
    correct_refusal = final.refused and not labels and not cited
    no_answer = not expected
    metrics = {
        "claim_support": (len(positives), len(labels)),
        "completeness": (len(satisfied), len(expected)),
        "citation_precision": (len(good_citations), len(cited)),
        "citation_recall": (citation_matches, len(expected)),
        "refusal_accuracy": (int(correct_refusal if no_answer else not final.refused), 1),
    }
    retrieval = retrieval_scores(case, capture)
    reciprocal_rank = None
    if retrieval is not None:
        metrics["retrieval_recall_at_10"], reciprocal_rank = retrieval
    successful = (
        correct_refusal
        if no_answer
        else (
            not final.refused
            and len(positives) == len(labels)
            and citation_matches == len(expected)
            and good_citations == cited
        )
    )
    return ReviewScore(
        "refused" if final.refused else "completed",
        successful,
        not disagreements,
        metrics,
        reciprocal_rank,
        disagreements,
    )

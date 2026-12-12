"""Live benchmark runner — upload the corpus, ask the bank, score the answers (#430).

Drives the REAL stack over HTTP end-to-end: login → collection → multipart
uploads (including the deliberate disallowed-format rejections) → wait for
Celery ingestion (parse → chunk → embed → index) → then, per question, score

* **retrieval** via ``GET /search`` — was a gold document in the top-k
  (hit@5 / hit@10 / MRR@10, answerable questions only); and
* **grounded answering** via the chat API — fact recall (which
  ``answer_facts`` the streamed answer contains), citation-file correctness
  (INV-3 at file granularity), and honest-refusal behaviour on the
  unanswerable slice (refusal + zero citations = correct; a cited confident
  answer = hallucination).

Results land under ``corpus/_results/<run-id>/`` (git-ignored): a per-question
CSV, a summary markdown, and the aggregate JSON. The runner is idempotent per
stack: files already uploaded (matched by filename) are reused, so a re-run
after a partial failure continues rather than re-ingesting.

Usage (bench stack per compose.bench.yml; from ``backend/``):

    uv run --extra dev python -m tests.eval.benchmark.run_live \
        --api http://localhost:47281 --email bench@lumen.test \
        --password lumen-bench-local [--skip-chat] [--only bm-001,bm-002]

This is test tooling driving a server over HTTP — the sync httpx client and
polling loops are deliberate; nothing here runs on the app's event loop.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx

from tests.eval.accounting import (
    AccountingReport,
    CaseResult,
    CaseStatus,
    ManifestCase,
    RunManifest,
    fingerprint,
    rate,
    reconcile,
)
from tests.eval.benchmark.bank import BenchmarkQuestion, load_questions, normalize
from tests.eval.benchmark.client import ApiClient
from tests.eval.benchmark.manifest import CORPUS, benchmark_corpus, corpus_dir
from tests.eval.metrics import is_refusal

_POLL_SECONDS = 3.0
_INGEST_TIMEOUT_SECONDS = 45 * 60  # free-tier embedding of ~19 MB of text is slow
_ANSWER_TIMEOUT_SECONDS = 180.0
_SEARCH_K = 10


@dataclass(slots=True)
class UploadOutcome:
    """What happened to one corpus file at the upload/ingestion stage."""

    file_id: str
    filename: str
    expected: str  # "ok" | "rejected_type"
    status: str  # "ready" | "failed" | "rejected:<code>" | "timeout" | "unexpected:<code>"
    document_id: str | None = None


@dataclass(slots=True)
class QuestionOutcome:
    """Scores for one question against the live stack."""

    qid: str
    category: str
    difficulty: bool | str
    answerable: bool
    retrieval_rank: int | None = None  # 1-based rank of the first gold doc in /search
    facts_found: int = 0
    facts_total: int = 0
    cited_gold_file: bool = False
    cited_anything: bool = False
    refused: bool = False
    answer_chars: int = 0
    error: str = ""
    answer_preview: str = ""
    status: CaseStatus = "unrun"
    retrieval_status: CaseStatus = "unrun"
    answer_status: CaseStatus = "unrun"


@dataclass(slots=True)
class RunState:
    """Eval-run state around the shared :class:`ApiClient` (#441 extraction)."""

    api: ApiClient
    collection_id: str = ""
    doc_ids: dict[str, str] = field(default_factory=dict)  # file_id -> document_id
    uploads: list[UploadOutcome] = field(default_factory=list)


def _upload_corpus(state: RunState) -> None:
    # The measured slice plus the deliberate negative-format entries (uploaded
    # on purpose to prove the 415 path). Pack-only and rolling entries are NOT
    # uploaded: extra documents are extra retrieval competitors, and a rolling
    # file's bytes can change between runs, so including them would make the
    # scored result neither comparable nor reproducible.
    measured = list(benchmark_corpus()) + [e for e in CORPUS if e.expected_ingest != "ok"]
    # Collection-scoped: a same-named document elsewhere in the profile is not
    # ours to reuse or report on.
    existing = state.api.existing_documents(collection_id=state.collection_id)
    for entry in measured:
        prior = existing.get(entry.filename)
        if prior is not None and entry.expected_ingest == "ok":
            state.doc_ids[entry.file_id] = str(prior["id"])
            state.uploads.append(
                UploadOutcome(
                    entry.file_id,
                    entry.filename,
                    entry.expected_ingest,
                    str(prior["status"]),
                    str(prior["id"]),
                )
            )
            print(f"[reuse ] {entry.file_id}: already uploaded (status={prior['status']})")
            continue
        # Bytes (not a handle) so a 401-refresh replay can re-send the body.
        payload = (corpus_dir() / entry.filename).read_bytes()
        response = state.api.upload_document(
            collection_id=state.collection_id,
            filename=entry.filename,
            data=payload,
            mime_type=entry.mime_type,
        )
        if entry.expected_ingest == "rejected_type":
            outcome = (
                f"rejected:{response.status_code}"
                if response.status_code == 415
                else f"unexpected:{response.status_code}"
            )
            state.uploads.append(
                UploadOutcome(entry.file_id, entry.filename, entry.expected_ingest, outcome)
            )
            print(f"[negatv] {entry.file_id}: {outcome} (415 expected)")
            continue
        if response.status_code != 201:
            state.uploads.append(
                UploadOutcome(
                    entry.file_id,
                    entry.filename,
                    entry.expected_ingest,
                    f"unexpected:{response.status_code}",
                )
            )
            print(
                f"[FAILED] {entry.file_id}: upload -> {response.status_code} "
                f"{response.text[:120]}"
            )
            continue
        document_id = str(response.json()["id"])
        state.doc_ids[entry.file_id] = document_id
        state.uploads.append(
            UploadOutcome(
                entry.file_id, entry.filename, entry.expected_ingest, "pending", document_id
            )
        )
        print(f"[upload] {entry.file_id}: document {document_id}")


def _wait_for_ingestion(state: RunState) -> None:
    # Keyed by document id, not filename: waiting on a filename can be satisfied
    # by a DIFFERENT row with the same name (an older copy, or one from another
    # collection), which would mark this run's upload ready when it is not.
    pending = {
        u.document_id: u for u in state.uploads if u.expected == "ok" and u.document_id is not None
    }
    outcomes = state.api.wait_for_documents(
        {d for d in pending if d is not None},
        collection_id=state.collection_id,
        timeout_seconds=_INGEST_TIMEOUT_SECONDS,
    )
    for document_id, status in outcomes.items():
        pending[document_id].status = status
        if status == "timeout":
            print(
                f"[timout] {pending[document_id].file_id}: "
                f"not ready after {_INGEST_TIMEOUT_SECONDS}s"
            )


def _gold_document_ids(state: RunState, question: BenchmarkQuestion) -> set[str]:
    return {state.doc_ids[fid] for fid in question.source_files if fid in state.doc_ids}


def _score_retrieval(state: RunState, question: BenchmarkQuestion) -> int | None:
    # Scoped to the benchmark collection. Unscoped, the rank depends on every
    # document the authenticated user happens to own, so a run against a
    # non-fresh profile silently measures a different corpus than the one this
    # run uploaded — and reports it as the benchmark result.
    response = state.api.request(
        "GET",
        "/api/v1/search",
        params={
            "q": question.question,
            "limit": str(_SEARCH_K),
            "collection_id": state.collection_id,
        },
    )
    response.raise_for_status()
    gold = _gold_document_ids(state, question)
    results = response.json()["results"]
    if not isinstance(results, list):
        raise ValueError("invalid search results")
    for rank, result in enumerate(results[:_SEARCH_K], start=1):
        if str(result.get("document_id")) in gold:
            return rank
    return None


def _ask_chat(
    state: RunState, question: BenchmarkQuestion, model: str
) -> tuple[str, list[dict[str, object]]]:
    """One chat session per question; return (answer_text, citations)."""
    created = state.api.request(
        "POST",
        "/api/v1/chat/sessions",
        json={"title": f"bench {question.qid}", "model": model},
    )
    created.raise_for_status()
    session_id = created.json()["id"]
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("missing chat session ID")
    # Same scoping for generation: `collection_ids` restricts retrieval to the
    # benchmark collection, so citations and refusals are graded against the
    # uploaded corpus rather than whatever else is in the profile.
    sent = state.api.request(
        "POST",
        f"/api/v1/chat/sessions/{session_id}/messages",
        json={
            "content": question.question,
            "model": model,
            "collection_ids": [state.collection_id],
        },
    )
    sent.raise_for_status()

    deadline = time.monotonic() + _ANSWER_TIMEOUT_SECONDS
    path = f"/api/v1/chat/sessions/{session_id}/messages"
    while (remaining := deadline - time.monotonic()) > 0:
        listing = state.api.request("GET", path, timeout=min(60.0, remaining))
        listing.raise_for_status()
        if time.monotonic() >= deadline:
            break
        assistant = [m for m in listing.json()["items"] if m["role"] == "assistant"]
        if assistant:
            final = assistant[-1]
            text = final.get("content")
            citations = final.get("citations")
            if (
                not isinstance(text, str)
                or not text.strip()
                or final.get("finish_reason") in {"cancelled", "ask_user", "length"}
                or not isinstance(citations, list)
                or any(not isinstance(citation, dict) for citation in citations)
            ):
                raise ValueError("chat did not persist a usable complete answer")
            return text, citations
        time.sleep(max(0.0, min(_POLL_SECONDS, deadline - time.monotonic())))
    raise TimeoutError("no persisted answer before deadline")


def _failure(exc: Exception) -> CaseStatus:
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return "timed_out"
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {408, 504}:
        return "timed_out"
    return "failed"


def _score_question(
    state: RunState, question: BenchmarkQuestion, *, model: str, skip_chat: bool
) -> QuestionOutcome:
    outcome = QuestionOutcome(
        qid=question.qid,
        category=question.category,
        difficulty=question.difficulty,
        answerable=question.answerable,
        facts_total=len(question.answer_facts),
    )
    try:
        if question.answerable:
            outcome.retrieval_rank = _score_retrieval(state, question)
            outcome.retrieval_status = "completed"
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, TimeoutError) as exc:
        outcome.status = outcome.retrieval_status = _failure(exc)
        outcome.error = f"search: {type(exc).__name__}"
        return outcome
    if skip_chat:
        outcome.status = outcome.retrieval_status
        return outcome
    try:
        answer, citations = _ask_chat(state, question, model)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, TimeoutError) as exc:
        outcome.status = outcome.answer_status = _failure(exc)
        outcome.error = f"chat: {type(exc).__name__}"
        return outcome
    outcome.answer_chars = len(answer)
    outcome.answer_preview = " ".join(answer.split())[:160]
    if not answer:
        outcome.error = "no answer before timeout"
        outcome.status = outcome.answer_status = "timed_out"
        return outcome
    normalized_answer = normalize(answer)
    outcome.refused = is_refusal(answer)
    outcome.status = outcome.answer_status = "refused" if outcome.refused else "completed"
    outcome.facts_found = sum(
        1 for fact in question.answer_facts if normalize(fact) in normalized_answer
    )
    outcome.cited_anything = bool(citations)
    gold = _gold_document_ids(state, question)
    outcome.cited_gold_file = any(
        not c.get("redacted") and str(c.get("document_id")) in gold for c in citations
    )
    return outcome


def _make_manifest(questions: Sequence[BenchmarkQuestion], *, skip_chat: bool) -> RunManifest:
    return RunManifest(
        tuple(
            ManifestCase(question.qid, question.category, fingerprint(asdict(question)))
            for question in questions
        ),
        mode="retrieval_only" if skip_chat else "answer_structural",
    )


def _structural_success(outcome: QuestionOutcome, *, skip_chat: bool) -> bool:
    if skip_chat:
        return outcome.status == "completed" and outcome.retrieval_rank is not None
    if not outcome.answerable:
        return outcome.status == "refused" and not outcome.cited_anything
    return (
        outcome.status == "completed"
        and outcome.facts_found == outcome.facts_total > 0
        and outcome.cited_gold_file
    )


def _aggregate(
    outcomes: list[QuestionOutcome],
    questions: Sequence[BenchmarkQuestion],
    *,
    skip_chat: bool,
    manifest: RunManifest | None = None,
) -> dict[str, object]:
    answerable = [o for o in outcomes if o.answerable and not o.error]
    unanswerable = [o for o in outcomes if not o.answerable and not o.error]

    def ratio(num: int, den: int) -> float:
        return round(num / den, 3) if den else 0.0

    with_rank = [o for o in answerable if o.retrieval_rank is not None]
    summary: dict[str, object] = {
        "questions": len(outcomes),
        "errors": sum(1 for o in outcomes if o.error),
        "retrieval_hit@5": ratio(
            sum(1 for o in with_rank if (o.retrieval_rank or 99) <= 5), len(answerable)
        ),
        "retrieval_hit@10": ratio(len(with_rank), len(answerable)),
        "retrieval_mrr@10": round(
            sum(1 / (o.retrieval_rank or 10**9) for o in with_rank) / len(answerable), 3
        )
        if answerable
        else 0.0,
        "answer_fact_recall": ratio(
            sum(o.facts_found for o in answerable), sum(o.facts_total for o in answerable)
        ),
        "answer_all_facts": ratio(
            sum(1 for o in answerable if o.facts_total and o.facts_found == o.facts_total),
            len(answerable),
        ),
        "citation_gold_file": ratio(
            sum(1 for o in answerable if o.cited_gold_file), len(answerable)
        ),
        "wrong_refusals": ratio(sum(1 for o in answerable if o.refused), len(answerable)),
        "refusal_accuracy": ratio(
            sum(1 for o in unanswerable if o.refused and not o.cited_anything),
            len(unanswerable),
        ),
        "hallucinated_unanswerable": ratio(
            sum(1 for o in unanswerable if not o.refused), len(unanswerable)
        ),
    }
    per_category: dict[str, dict[str, float]] = {}
    by_cat: dict[str, list[QuestionOutcome]] = defaultdict(list)
    for o in outcomes:
        if not o.error:
            by_cat[o.category].append(o)
    for category, items in sorted(by_cat.items()):
        cat_answerable = [o for o in items if o.answerable]
        if cat_answerable:
            per_category[category] = {
                "n": len(cat_answerable),
                "hit@10": ratio(
                    sum(1 for o in cat_answerable if o.retrieval_rank is not None),
                    len(cat_answerable),
                ),
                "fact_recall": ratio(
                    sum(o.facts_found for o in cat_answerable),
                    sum(o.facts_total for o in cat_answerable),
                ),
                "cited_gold": ratio(
                    sum(1 for o in cat_answerable if o.cited_gold_file), len(cat_answerable)
                ),
            }
        else:
            per_category[category] = {
                "n": len(items),
                "refusal_accuracy": ratio(
                    sum(1 for o in items if o.refused and not o.cited_anything), len(items)
                ),
            }
    summary["per_category"] = per_category
    if manifest is None:
        manifest = _make_manifest(questions, skip_chat=skip_chat)
    summary["report_schema_version"] = 2
    summary["semantic_grading"] = "unmeasured"
    summary["answer_evidence"] = "structural_citation_coverage_and_literal_fact_matching"
    summary["accounting"] = reconcile(
        manifest,
        (
            CaseResult(o.qid, o.status, _structural_success(o, skip_chat=skip_chat))
            for o in outcomes
        ),
    )
    searched = [item for item in outcomes if item.retrieval_status == "completed"]
    ranks = [item.retrieval_rank for item in searched if item.retrieval_rank is not None]
    summary["retrieval_stage"] = {
        "hit_at_5": rate(sum(rank <= 5 for rank in ranks), len(searched), binary_cases=True),
        "hit_at_10": rate(len(ranks), len(searched), binary_cases=True),
        "mrr_at_10": sum(1 / rank for rank in ranks) / len(searched) if searched else None,
        "attempted": sum(item.retrieval_status != "unrun" for item in outcomes),
        "completed": len(searched),
        "timed_out": sum(item.retrieval_status == "timed_out" for item in outcomes),
        "failed": sum(item.retrieval_status == "failed" for item in outcomes),
    }
    return summary


def _write_reports(
    run_dir: Path,
    uploads: list[UploadOutcome],
    outcomes: list[QuestionOutcome],
    summary: dict[str, object],
    *,
    model: str,
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "questions.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "qid",
                "category",
                "answerable",
                "retrieval_rank",
                "facts_found",
                "facts_total",
                "cited_gold_file",
                "cited_anything",
                "refused",
                "answer_chars",
                "error",
                "answer_preview",
                "status",
                "retrieval_status",
                "answer_status",
            ]
        )
        for o in outcomes:
            writer.writerow(
                [
                    o.qid,
                    o.category,
                    o.answerable,
                    o.retrieval_rank,
                    o.facts_found,
                    o.facts_total,
                    o.cited_gold_file,
                    o.cited_anything,
                    o.refused,
                    o.answer_chars,
                    o.error,
                    o.answer_preview,
                    o.status,
                    o.retrieval_status,
                    o.answer_status,
                ]
            )
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    lines = [
        "# Live benchmark run",
        "",
        f"- generation model: `{model}`",
        f"- questions: {summary['questions']} ({summary['errors']} errored)",
        "",
        "## Uploads",
        "",
        "| outcome | count |",
        "|---|---|",
    ]
    counts: dict[str, int] = defaultdict(int)
    for upload in uploads:
        counts[upload.status] += 1
    for status, count in sorted(counts.items()):
        lines.append(f"| {status} | {count} |")
    accounting = cast(AccountingReport, summary["accounting"])
    lines += [
        "",
        f"## Attempt accounting ({accounting['mode']})",
        "",
        "| Task | Requested | Attempted | Unrun | Completed | Refused | Timed out | Failed"
        " | Successful | Success on attempts |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for task, stats in [("Overall", accounting["overall"]), *accounting["per_task"].items()]:
        success = stats["success"]["value"]
        display = f"{success:.1%}" if success is not None else "unmeasured"
        lines.append(
            f"| {task} | {stats['requested']} | {stats['attempted']} | {stats['unrun']}"
            f" | {stats['completed']} | {stats['refused']} | {stats['timed_out']}"
            f" | {stats['failed']} | {stats['successful']} | {display} |"
        )
    lines += [
        "",
        "## Structural diagnostics",
        "",
        "| metric | value |",
        "|---|---|",
    ]
    for key, value in summary.items():
        if key not in {"per_category", "accounting", "retrieval_stage"}:
            lines.append(f"| {key} | {value} |")
    lines += ["", "## Per category", ""]
    per_category = summary["per_category"]
    assert isinstance(per_category, dict)
    for category, stats in per_category.items():
        lines.append(f"- **{category}**: {json.dumps(stats)}")
    (run_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _prepare_corpus(state: RunState, *, collection: str, skip_upload: bool) -> None:
    state.api.login()
    state.collection_id = state.api.ensure_collection(collection)
    print(f"collection: {state.collection_id}")
    entries = [*benchmark_corpus(), *(e for e in CORPUS if e.expected_ingest != "ok")]
    present = state.api.existing_documents(collection_id=state.collection_id)
    strays = sorted(set(present) - {entry.filename for entry in entries})
    if strays:
        raise ValueError(f"collection holds {len(strays)} files outside the benchmark slice")
    if skip_upload:
        for entry in entries:
            if entry.filename in present:
                state.doc_ids[entry.file_id] = str(present[entry.filename]["id"])
        return
    _upload_corpus(state)
    _wait_for_ingestion(state)
    counts: dict[str, int] = defaultdict(int)
    for upload in state.uploads:
        counts[upload.status] += 1
    print(f"\ningestion: {dict(counts)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the live RAG benchmark over HTTP.")
    parser.add_argument("--api", default="http://localhost:47281")
    parser.add_argument("--email", default="bench@lumen.test")
    parser.add_argument("--password", default="lumen-bench-local")
    parser.add_argument("--model", default="openrouter/tencent/hy3:free")
    parser.add_argument("--collection", default="RAG benchmark corpus")
    parser.add_argument("--only", help="comma-separated qids (default: whole bank)")
    parser.add_argument("--skip-chat", action="store_true", help="retrieval metrics only")
    parser.add_argument("--skip-upload", action="store_true", help="assume corpus is ingested")
    args = parser.parse_args(argv)

    questions = load_questions()
    if args.only is not None:
        ids = [token.strip() for token in args.only.split(",")]
        wanted = set(ids)
        if "" in wanted or len(ids) != len(wanted) or wanted - {q.qid for q in questions}:
            parser.error("--only requires a non-empty list of unique, known question IDs")
        questions = tuple(q for q in questions if q.qid in wanted)
    manifest = _make_manifest(questions, skip_chat=args.skip_chat)
    outcomes: list[QuestionOutcome] = []
    run_status = "completed"
    exit_code = 0
    with httpx.Client(timeout=httpx.Timeout(60.0, read=300.0)) as client:
        state = RunState(api=ApiClient(client, args.api, args.email, args.password))
        try:
            _prepare_corpus(state, collection=args.collection, skip_upload=args.skip_upload)
        except (httpx.HTTPError, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            run_status, exit_code = "setup_failed", 2
            print(f"benchmark setup failed ({type(exc).__name__})", file=sys.stderr)
        except KeyboardInterrupt:
            run_status, exit_code = "interrupted", 130
        else:
            for index, question in enumerate(questions, start=1):
                try:
                    outcome = _score_question(
                        state, question, model=args.model, skip_chat=args.skip_chat
                    )
                except KeyboardInterrupt:
                    outcomes.append(
                        QuestionOutcome(
                            question.qid,
                            question.category,
                            question.difficulty,
                            question.answerable,
                            status="failed",
                            error="interrupted",
                        )
                    )
                    run_status, exit_code = "interrupted", 130
                    break
                outcomes.append(outcome)
                print(f"[{index:>3}/{len(questions)}] {question.qid} {outcome.status}")

    summary = _aggregate(outcomes, questions, skip_chat=args.skip_chat, manifest=manifest)
    summary["run_status"] = run_status
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    run_dir = corpus_dir() / "_results" / run_id
    _write_reports(run_dir, state.uploads, outcomes, summary, model=args.model)
    print(f"\nreports -> {run_dir}")
    print(json.dumps({k: v for k, v in summary.items() if k != "per_category"}, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

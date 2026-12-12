"""Acceptance tests for spec 0032's fixed-denominator reports."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import httpx
import pytest

from tests.eval.accounting import AccountingReport
from tests.eval.benchmark import run_live
from tests.eval.benchmark.bank import load_questions
from tests.eval.benchmark.client import ApiClient


def test_reconcile_counts_every_requested_case_and_freezes_comparison() -> None:
    from tests.eval.accounting import (
        CaseResult,
        ManifestCase,
        RunManifest,
        compare_runs,
        reconcile,
    )

    manifest = RunManifest(
        tuple(
            ManifestCase(qid, task, qid)
            for qid, task in (
                ("ok", "lookup"),
                ("time", "lookup"),
                ("ref", "refuse"),
                ("fail", "refuse"),
                ("not-run", "refuse"),
            )
        ),
        "answer",
    )
    results = (
        CaseResult("ok", "completed", True),
        CaseResult("time", "timed_out"),
        CaseResult("ref", "refused", True),
        CaseResult("fail", "failed"),
    )
    base = reconcile(manifest, results)
    candidate = reconcile(manifest, (CaseResult("ok", "timed_out"), *results[1:]))
    assert base["overall"]["requested"] == 5
    assert base["overall"]["attempted"] == 4
    assert base["overall"]["completed"] == 1
    assert base["overall"]["refused"] == 1
    assert base["overall"]["timed_out"] == 1
    assert base["overall"]["failed"] == 1
    assert base["overall"]["unrun"] == 1
    assert base["overall"]["successful"] == 2
    assert base["overall"]["coverage"]["value"] == 0.8
    assert base["overall"]["complete_coverage"] is False
    assert base["overall"]["success"]["value"] == 0.5
    assert base["per_task"]["lookup"]["success"]["value"] == 0.5
    assert base["per_task"]["refuse"]["success"]["value"] == 0.5
    assert base["cases"][-1] == {"case_id": "not-run", "status": "unrun", "successful": False}
    assert compare_runs(base, candidate)["success_delta"] == -0.25
    changed = reconcile(RunManifest(manifest.cases[1:], "answer"), results[1:])
    with pytest.raises(ValueError, match="manifest"):
        compare_runs(base, changed)
    omitted = reconcile(manifest, (results[0], results[2], results[3]))
    with pytest.raises(ValueError, match="attempted"):
        compare_runs(base, omitted)
    assert reconcile(manifest, ())["overall"]["success"]["value"] is None
    with pytest.raises(ValueError, match="duplicate"):
        reconcile(manifest, (*results, results[0]))
    with pytest.raises(ValueError, match="unknown"):
        reconcile(manifest, (*results, CaseResult("other", "failed")))
    with pytest.raises(ValueError, match="cannot"):
        CaseResult("time", "timed_out", True)


def test_live_search_timeout_is_an_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    question = next(q for q in load_questions() if q.answerable)

    def timed_out(*args: object) -> None:
        raise TimeoutError("search deadline")

    monkeypatch.setattr(run_live, "_score_retrieval", timed_out)
    with httpx.Client() as client:
        state = run_live.RunState(api=ApiClient(client, "http://fake", "", ""))
        outcome = run_live._score_question(state, question, model="fake", skip_chat=False)
    assert outcome.status == outcome.retrieval_status == "timed_out"
    assert outcome.answer_status == "unrun"


def test_live_timeout_keeps_the_retrieval_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    question = next(q for q in load_questions() if q.answerable)
    monkeypatch.setattr(run_live, "_score_retrieval", lambda *_args: 1)

    def timed_out(*_args: object) -> None:
        raise httpx.ReadTimeout("simulated deadline")

    monkeypatch.setattr(run_live, "_ask_chat", timed_out)
    with httpx.Client() as client:
        state = run_live.RunState(api=ApiClient(client, "http://fake", "", ""))
        outcome = run_live._score_question(state, question, model="fake", skip_chat=False)
    summary = run_live._aggregate([outcome], [question], skip_chat=False)
    assert summary["errors"] == 1
    stage = summary["retrieval_stage"]
    assert isinstance(stage, dict) and stage["hit_at_10"]["value"] == 1
    overall = cast(AccountingReport, summary["accounting"])["overall"]
    assert overall["timed_out"] == 1
    assert overall["success"]["value"] == 0
    assert summary["semantic_grading"] == "unmeasured"


def test_live_only_rejects_unknown_empty_and_duplicate_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_login(_api: ApiClient) -> None:
        pytest.fail("invalid selection reached API setup")

    monkeypatch.setattr(ApiClient, "login", unexpected_login)
    for selection in ("unknown", ", ", "bm-001,bm-001"):
        with pytest.raises(SystemExit) as error:
            run_live.main(["--only", selection])
        assert error.value.code == 2


def test_live_http_error_cannot_earn_refusal_credit() -> None:
    question = next(q for q in load_questions() if not q.answerable)

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, request=request)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        state = run_live.RunState(api=ApiClient(client, "http://fake", "", ""))
        outcome = run_live._score_question(state, question, model="fake", skip_chat=False)
    summary = run_live._aggregate([outcome], [question], skip_chat=False)
    overall = cast(AccountingReport, summary["accounting"])["overall"]
    assert overall["failed"] == 1
    assert overall["refused"] == 0
    assert overall["successful"] == 0


def test_main_records_every_unrun_case_after_setup_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def deny(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, request=request)

    client = httpx.Client(transport=httpx.MockTransport(deny))
    monkeypatch.setattr(httpx, "Client", lambda **_kwargs: client)
    monkeypatch.setattr(run_live, "corpus_dir", lambda: tmp_path)
    assert run_live.main(["--only", "bm-001", "--skip-upload"]) == 2
    (path,) = (tmp_path / "_results").glob("*/summary.json")
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["run_status"] == "setup_failed"
    overall = report["accounting"]["overall"]
    assert overall["attempted"] == 0
    assert overall["unrun"] == 1
    assert overall["success"]["value"] is None
    assert client.is_closed

# Blinded claim review

This is the offline evaluation workflow for [spec 0032](../../../docs/specs/0032-evaluation-integrity.md).
It uses existing Python dependencies and makes no model or network calls.
Use [the rehearsal manifest](fixtures/claim_review_rehearsal.json) to check
the tooling with invented sources. It includes dated and contradictory
policies, no-answer requests, different grants, four languages and text
representations of four source formats. Its tuning case has a separate source
family. The rehearsal probes scoring behavior. A real holdout requires new
private cases and independent human review.

## Freeze and capture

Run these commands from `backend/`. Place the private manifest and all run
artifacts outside the checkout and keep the candidate export with the evaluator.

```text
uv run --locked --extra dev python -m tests.eval.review_cli freeze PRIVATE.json CANDIDATE.json
uv run --locked --extra dev python -m tests.eval.review_cli packets PRIVATE.json CAPTURE.json REVIEW.key BLIND.json
uv run --locked --extra dev python -m tests.eval.review_cli report PRIVATE.json CAPTURE.json REVIEW.key REPORT.json --reviews FIRST.json SECOND.json --adjudications FINAL.json
uv run --locked --extra dev python -m tests.eval.review_cli compare BASELINE.json REPORT.json COMPARISON.json
```

Use `freeze --split tuning` for the tuning set. Each case defines a stable
question, source family, task category, language and split. A passage stores
its stable ID, exact source text and source format. Grants list the passage
IDs that this principal can see. The private rubric enumerates required claims
and their acceptable evidence alternatives. An empty list of required claims
means the expected behavior is refusal.

Use `freeze --case CASE_ID` to produce a single-case export. Give the candidate
only the question and granted corpus for its case. Start
each case in an isolated context, especially when the manifest repeats the
same question with different grants. Candidate inputs exclude required claims,
reference labels and observations from other cases. The export carries a
manifest fingerprint that must be copied into the capture envelope.

`CAPTURE.json` has `schema_version: 1`, a private `sample` identity, the
`split`, the `manifest_fingerprint` and a `captures` array. One capture
records the following fields:

- `case_id` and `status` of `completed`, `refused`, `failed`,
  `timed_out` or `unrun`. Omitted case IDs are reconciled as unrun. An explicit
  unrun capture carries no execution evidence.
- `answer` contains the final observed answer exactly as shown. For
  `visible`, record `{"passage_id": "...", "text": "..."}` for the exact
  excerpt the candidate saw. Passage IDs must be drawn from the frozen corpus.
  Supply `cited` as a list of the passage IDs the answer actually cites.
- `retrieved` is the independently observed ranked list of passage IDs.
  Omit it if retrieval was unobserved. An empty list records an observed
  search that returned no passages. List repeated hits in their original
  positions. Retrieval can still be observed when generation fails.
- `integrity_failures` optionally records observed `permission`,
  `citation` or `approval` failures. Any of them blocks a case.

A grader packet is unavailable for failed, invalid or unobserved captures.
The grader cannot add context or replace captured snippets with search results.
The evaluator should inspect the capture adapter before trusting the run.

## Review and adjudicate

Generate a random local review key once per evaluation batch and reuse it when
exporting or reporting that batch. Keep it private. The packet export contains
an opaque case response ID, its digest, the question, answer, candidate-visible
passages and the citations. It omits the candidate ID and the expected claims.

Give the packets independently to two humans. Each returns a JSON array of
assessments with `packet_id`, `packet_digest` (the exported `digest`), their
own stable `reviewer` identifier, a Boolean `refused`, and `claims`. Mark
every factual assertion in the answer, even if outside the requested scope.
Give each claim zero-based `start` and exclusive `end` character offsets
in the exact answer text (Unicode code points), a `verdict` of
`supported`, `unsupported` or `contradicted`, a list of `evidence` IDs
and a brief `reason`. A supported claim needs an attached citation that
entails that claim. A valid source identity alone does not establish support.
Pay particular attention to paraphrases, negation, actor attribution,
effective dates and unsupported assertions mixed into refusals.

The adjudicator uses a separate identity. Their file contains an array of
objects with a final `assessment` in the same format and a `satisfied`
array mapping each expressed required `claim_id` to its answer span using
`start` and `end`. They can mark a required assertion present yet unsupported
when it lacks suitable evidence. The evaluation coordinator is responsible
for confirming reviewer independence and maintaining blinding.

The aggregate report supplies claim-support and citation counts, refusal
accuracy, retrieval recall and mean reciprocal rank at 10, and exact
case-level agreement on labels and evidence. Disagreement examples show
spans and opposing labels without quoting answer content. The report gives
95% Wilson intervals for binary case-level rates. Review-based measures are
conditional on adjudicated answers. Unreviewed completed attempts leave the
overall semantic score null. Report packing and fixture tests provide no
independent human results or estimate of automated judge calibration.

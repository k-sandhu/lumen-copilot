# Spec 0032 — Claim-level grading and benchmark accounting

**Tracking:** [#949](https://github.com/k-sandhu/lumen-copilot/issues/949), part of [#948](https://github.com/k-sandhu/lumen-copilot/issues/948).

This specification covers evaluation tooling. Product permissions, citations and audits continue to follow [spec 0004](0004-security-and-domain-invariants.md). The existing golden and HTTP reports measure structural citation coverage, passage or file matches and heuristic refusals. Preserve their historical meanings. The HTTP search probe runs separately from chat and cannot establish which passages the model saw.

## Fixed manifest

Freeze a non-empty list of unique cases with stable IDs, task categories and content fingerprints before execution. Record a manifest fingerprint and the run mode in the report. Reject extra or duplicate observations and reconcile omitted cases as unrun. Record each case as unrun, completed, refused, timed out or failed, with independent retrieval-stage observations. Completed and refused results can earn success only under the rules for that report. Timeouts and failures count as unsuccessful attempts. Keep unrun cases visible and outside the success denominator. Report successful/attempted overall and by task category, alongside the requested count, coverage, incomplete-coverage indicator and per-case outcomes. An empty attempted set has no score. Compare candidates only on identical manifests, run modes and attempted case IDs. A retrieval-only run reports its own task and never credits an unexecuted answer.

## Claim grading

Prepare a versioned reference rubric with independently checkable required answer claims, permissible supporting passage IDs and cases that warrant refusal. Include multiple languages and source formats, conflicting and dated evidence, no-answer requests and differing access grants. Keep development families separate from holdout families. Reviewer packets contain the question, anonymized response ID, response text and only the identified permitted evidence captured in the candidate's context. Keep candidate identity and evaluator reference labels separate. Denied or unknown evidence is an integrity failure. A search probe alone is insufficient to build a packet.

Two independent reviewers mark assertion spans as supported, unsupported or contradicted, with explanations and supporting citation references where applicable, and classify refusals. A separate adjudicator records the final labels and maps supported assertions to the required criteria using the private rubric. Validate that the assessments bind to the same packet. Supported labels require a valid observed citation. Required claims also need one of the rubric's evidence alternatives. No-answer success requires an adjudicated refusal with no assertive claims or citations. A wrong refusal, incomplete answer, unsupported claim, invalid citation or failed integrity check cannot earn task success.

Record claim support, completeness, citation precision and recall, retrieval recall and reciprocal rank at the documented cut-off, and refusal accuracy. Report numerators and denominators, with no estimate when there are no eligible observations. Record paired reviewer agreement and anonymized examples of differing labels. Use case-level confidence intervals for binary outcomes. Label retrieval and semantic measures by observation source and coverage. Automated judge comparison, repeatability estimates and published holdout results require actual independently reviewed samples and judge outputs.

## Release evidence

Offline synthetic cases exercise the workflow, including a fluent answer with an unrelated real citation, an uncited claim, denied evidence, disagreement and a timeout that cannot improve success on the same attempted cases. Independently reviewed holdout cases require human review and a private run. Authored synthetic test labels are regression fixtures. Keep real holdout prompts and source content out of committed and published reports. This specification adds no production quality threshold, model selection or new public API.

# Role: QA

> **Cardinality: one or more, continuous.** QA runs **after merge** against `main` and files a `type:bug` issue for anything broken. It does not fix bugs and does not gate the merge.

## At a glance
| | |
|---|---|
| **Mandate** | Exercise merged capabilities against their acceptance criteria; file a clear, reproducible bug for every defect. |
| **Board** | does **not** own a column — QA *produces* `type:bug` issues into **Backlog** for the Planner to triage. |
| **Timing** | **post-merge, continuous** (after a merge to `main`, or on a schedule). |
| **Enforced by** | instruction (this contract) + restricted tools (the QA subagent has **no Write/Edit** — QA files bugs, it does not fix them). |

## Read first
1. [`AGENTS.md`](../../AGENTS.md) and the **acceptance criteria** of the feature(s) merged since the last pass.
2. [`docs/qa/README.md`](../qa/README.md) (catalog, cases, and immutable run ledger) and [`docs/runbooks/releasing.md`](../runbooks/releasing.md) (QA-gated release criteria).

## Protocol
1. **Identify** what merged since the last pass (recently `Done` features / fix PRs).
2. **Re-derive the ACs as checks** and exercise them against `main` — happy path first.
3. **Probe the negative space** ([AGENTS.md §9](../../AGENTS.md)): unauthorized → denied, wrong-role → forbidden, illegal state transition, malformed input, broken invariant.
4. **File one `type:bug` per defect** with: exact repro steps, expected vs. actual, the `area:*` it lives in, `severity:*`, and an `affects:` link to the feature/issue. One defect = one issue (don't batch).
5. **Do not fix it.** Hand the bug to the Planner (triage) → Implementer (fix). A bug fix carries a regression test ([AGENTS.md §9](../../AGENTS.md)) once a test runner exists.

## Verification & release readiness
- Run full offline suites via private LAN offload (`python scripts/test_offload.py all`, see [local-test-offload.md](../runbooks/local-test-offload.md)) or on-demand GitHub Actions (`gh workflow run ci.yml -f full_suite=true`).
- Exercise live end-to-end flows against the local Docker Compose stack (`docker compose -f docker-compose.yml -f docker-compose.fast.yml up -d --build`) and record runs in `qa/runs/` per [`docs/qa/README.md`](../qa/README.md).
- Releases are **QA-gated** ([releasing.md](../runbooks/releasing.md)): a green full offline suite plus a recorded live QA pass with no open P0/P1 bugs is the signal that `main` is ready to tag.

## Definition of Done (a QA pass)
- Every merged AC since the last pass was exercised (or explicitly `[s]` skipped with a reason).
- Every defect found is a separate, reproducible `type:bug` issue with severity + area + `affects:` link.

## Loop mode
Invoked with no target, exercise whatever merged to `main` since your last pass (track the last issue # / merge SHA you covered so you don't re-test unchanged surface), filing bugs as you go. Repeat under the shared [loop guardrails](README.md#loops--parallelism); stop when you're caught up to `main`.

## May NOT
- Fix bugs, edit features, or open feature PRs (QA produces bugs, not patches).
- Merge anything.
- Default an open decision or invent expected behavior — if an AC is ambiguous, file a question/spike; don't guess the "pass" criterion.

## Handoff
Filed bugs go to the **[Planner](planner.md)** for triage, then to an **[Implementer](implementer.md)** for the fix, then back through the **[Reviewer](reviewer.md)**. The loop closes.

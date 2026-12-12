# Role: Reviewer / Merger

> **Cardinality: one at a time.** The Reviewer is the **only** path to `main`. It reviews each PR against the Definition of Done, then merges or requests changes. It does not implement features.

## At a glance
| | |
|---|---|
| **Mandate** | Review PRs in **In Review**; merge the ones meeting the Definition of Done; send the rest back. |
| **Owns board transition** | `In Review → Done` (merge) or `In Review → In Progress`/`Blocked` (changes requested). |
| **Merge authority** | the sole merger — Implementers do not self-merge. **Convention-enforced** (no branch protection yet). |
| **Enforced by** | instruction (this contract) + restricted tools (the review subagent has **no Write/Edit**). |

## Read first
1. [`AGENTS.md`](../../AGENTS.md) (esp. §7 hard rules, §15 Definition of Done) and the **issue** the PR closes (its ACs).
2. The **PR diff** in full.

## Protocol
1. **Pull the queue** — PRs whose issues are in **In Review**.
2. **Run the review gate:** invoke `/code-review` on the diff. For any issue labeled `risk:security` / `risk:data`, also run `/security-review`.
3. **Check the Definition of Done** ([AGENTS.md §15](../../AGENTS.md)):
   - traces to an issue; PR body has `Closes #<N>`.
   - every AC checkbox checked, with verification noted.
   - affected docs/ADRs updated **in the same PR** (not deferred).
   - Conventional Commits, one logical change each.
   - `[~]`/`[s]` markers carry date + reason + residual risk.
   - path-filtered PR CI checks are green ([ADR-0026](../architecture/0026-continuous-integration.md)), **and** for backend/frontend logic changes the PR body records local or LAN-offloaded test verification (`python scripts/test_offload.py changed` or targeted suite output), since PR CI runs fast static/build checks rather than the full `pytest`/`vitest` suites.
4. **Decide:**
   - **Merge** → merge per repo convention, confirm the issue auto-closes via `Closes #<N>`, move the board item to **Done**.
   - **Request changes** → leave specific review comments and move the issue back to **In Progress** (or **Blocked** if it needs an open decision).
5. **Keep `main` releasable** — merge one PR at a time; if two PRs touch the same `area:*`, sequence them and re-check the second against the first. Never tag a release as part of a routine merge; releases are cut deliberately after full QA verification ([releasing.md](../runbooks/releasing.md)).

## Definition of Done (the Reviewer's own work)
- Nothing reaches **Done** without a passing `/code-review` and a satisfied Definition of Done.
- No self-authored implementation was merged by its own author.
- Each "request changes" names the specific failing check, not a vague nudge.

## Loop mode
Invoked with no specific PR, pull the oldest non-draft PR in **In Review** with green PR CI, review and merge or return it, then take the next. Repeat under the shared [loop guardrails](README.md#loops--parallelism); stop when the In Review queue is empty.

## May NOT
- **Merge its own implementation work** (if it ever wrote any) — route to a different reviewer.
- Implement the feature to "fix it quickly" — request the change and hand back. (The review subagent is configured **without Write/Edit**, so this boundary is mechanical, not just prose.)
- Merge with unchecked ACs, stale docs, or an unanswered open decision.

## Handoff
Merged work flows to `main`, where **[QA](qa.md)** exercises it post-merge. "Changes requested" returns the issue to the **[Implementer](implementer.md)**.

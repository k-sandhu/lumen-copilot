# Spec 0046 — Workspace navigation and editing

[Issue #1011](https://github.com/k-sandhu/lumen-copilot/issues/1011) evolves the existing workspace shell in place. The shell follows the route, design and access boundaries in [ADR 0007](../architecture/0007-adopt-wireframe-ia-and-design-system.md) and [ADR 0008](../architecture/0008-conflict-free-parallel-delivery.md). The existing wire contracts apply.

## Shell and navigation

- The shell keeps the existing entry at Home and keeps all three [Home layouts](0037-home.md), their account preference, and the exact links to conversations, documents and other features. Navigation and commands resolve from the existing feature discovery and permission gates. The audit route keeps its independent guard.
- Wide screens use an expanded rail or a compact icon rail. Icons retain accessible destination names and show their names on hover or keyboard focus. The current destination remains visible in either rail state. The shell's topology, color and type use the active appearance tokens.
- Narrow screens use a single main pane. The navigation button opens a named modal with a visible close control. Tab stays inside the modal, Escape or the backdrop closes it, and dismissal returns focus to its opener. Following a link closes the modal and focuses the destination main region. Browser Back and Forward close transient navigation and place focus on the destination.
- Ctrl+K and Command+K open the existing command palette. Its input is focused, arrows and Enter operate its results, Tab stays in the modal, and Escape restores the opener. Route commands focus the destination main region even when the destination is already open. The palette and mobile navigation are mutually exclusive. An open Tasks sheet keeps keyboard focus until dismissal. If a resize would turn the Tasks pane into a sheet while a shell modal is open, the pane waits until dismissal and preserves its draft. Typed queries and open UI state live in memory and clear with the account.

## Conversation and editor

- Keep the chat's current lightweight entry, composer, exact URL, active stream and in-memory conversation while moving between its available panes. An opt-in Tasks control opens the existing authorized Tasks editor beside the conversation at wide widths. Narrow screens open the editor in a single sheet while preserving the conversation and task draft. Closing the sheet returns focus to its control. A saved task uses the same scoped wire and explicit conflict recovery as the standalone editor.
- Load the editor on first use. Preserve its draft when switching pane visibility or widths while the scope is unchanged. Close the editor and clear its state on a prior account's logout, account change or resource denial.
- Use the existing workspace panel controls for resizing, hiding, restoring and resetting. Existing screens and deep links remain available independently of the side-by-side view. Task writes run through the existing Tasks editor and permission checks.
- On a principal transition clear current conversation and stream IDs, viewer, context panels, model override, drafts and transient command state before the next account can see them. Cancel prior work and guard late session-create results. An explicit fresh visit to a protected link still receives its normal access check. Login, logout and in-place account switches must not reopen a prior account's chat.

## Files and audit

- In narrow layouts, file name, readiness and legitimate actions fit the viewport and stay discoverable without horizontal table scrolling. Ready files can open, failed files show a usable explanation, and work still underway describes what users are waiting for. Keep server status and action rules and use the same list query at every size.
- Audit retains filtering, pagination, provenance and existing permission messaging. Combine empty feedback into one clear region and avoid rendering redundant summary cards with no usable values. Initial loading and transient errors have accessible feedback and recovery.

## Verification and rollout

Use exact-build synthetic fixtures for a paired [journey benchmark](../runbooks/visual-qa.md) before and after. Check cold and warm entry, first useful action, search, typing, streaming, pane switches and memory over repeated use. Record viewport, sample counts, failures, request counts where relevant and the timing median and tail. Check light, dark, reduced motion, text zoom, keyboard and accessible labels at desktop and narrow widths. Run the owner/member/denied paths, stale direct links, reload, Back and Forward, and an account switch with an open or in-flight pane. Close the fixture contexts after use.

The shell, chat isolation, file layout and audit rendering are separate changes so a screen can revert independently. The standalone Tasks path remains usable alongside the optional layout.

### Production browser evidence

Production Chromium builds at baseline `ccae0e73` and candidate `fad9ebdf`
both completed all 18 existing journey observations and closed their browser
contexts. The fixtures used local responses and one synthetic stream per
conversation. One observation per viewport and journey supports a descriptive
comparison.

| Journey | 1280 × 800 baseline → candidate | 390 × 844 baseline → candidate |
| --- | ---: | ---: |
| Cold entry through a usable composer | 1,002 → 877 ms | 873 → 657 ms |
| Warm entry through a usable composer | 125 → 110 ms | 460 → 305 ms |
| Search through the first usable result | 98 → 75 ms | 82 → 117 ms |
| Send through the first visible token | 256 → 196 ms | 206 → 265 ms |
| Send through final answer render | 473 → 377 ms | 416 → 479 ms |
| Typing a 17-character draft, p50 / p95 | 58 / 97 → 98 / 103 ms | 133 / 142 → 107 / 190 ms |
| Citation pane open and return, p50 / p95 | 121 / 141 → 84 / 107 ms | 104 / 122 → 106 / 120 ms |
| Heap change after repeated pane switches | +351 → +353 KiB | +267 → +280 KiB |

Setting `LUMEN_WORKSPACE_DIAGNOSTICS=1` alongside the existing journey
benchmark writes `workspace-diagnostics.json`. It records six typing and
eight pane cycles per viewport and measures retained JavaScript heap after
a collection before and after the pane cycle. At these sample sizes p95 and
p99 both select the largest observation. The report includes slower narrow
search and stream observations alongside faster entries.

The production walkthrough covered the Tasks pane during an active stream,
split-to-sheet reflow with preserved drafts and restored focus, light and
dark mode, reduced motion, and 200% root text size. It checked all Home
layouts, exact links and permission gates at 354, 390 and 1440 pixels, then
verified file actions without horizontal scrolling. The audit checks included
member, security and admin fixtures at desktop and mobile widths.

The keyboard follow-up exercised palette dismissal, the command for the
current route, and resizing with the palette open. The Tasks sheet resumed
with its draft and retained a single task detail read across the transition.
A component regression switched accounts between a session creation's final
abort check and its success callbacks and verified that neither the callback
nor the query cache received the prior account's session.

The existing Aurora appearance and the token interfaces used by the open
[Pacific theme change](https://github.com/k-sandhu/lumen-copilot/pull/1009)
were reviewed together. Production playback exercised the shipped appearance.

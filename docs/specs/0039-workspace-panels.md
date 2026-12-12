# Spec 0039 — Workspace panel layout

[Issue #1032](https://github.com/k-sandhu/lumen-copilot/issues/1032) gives each existing workspace information panel the same size and visibility controls. The shared controls carry forward into the shell rollout in [#1011](https://github.com/k-sandhu/lumen-copilot/issues/1011) and use the current [design system](../architecture/0007-adopt-wireframe-ia-and-design-system.md).

## Controls

- The panel has named width and height handles and a visibility control. Resize each dimension independently with a pointer, touch or a keyboard. Width moves with the inline edge and language direction. Height moves with the lower edge. Each handle follows the [ARIA window splitter pattern](https://www.w3.org/WAI/ARIA/apg/patterns/windowsplitter/) for focus, orientation, range and controlled-panel semantics.
- Use the relevant arrow keys to move the handle in steps, Shift for a larger step, and Home and End to reach the current bounds. Enter hides the panel and focuses the visible Show button. Escape cancels an active drag. A cancelled gesture rolls back without saving. Reset for a panel restores both dimensions and visibility. The command palette also offers **Reset panel layouts** to clear all saved panel layouts for the current account on this device.
- Hiding preserves the mounted content, unsaved edits, stream, selection and scroll. The panel content is removed from the tab order and accessibility tree. A named Show button occupies its place and retains focus. Existing route openers and modal close behavior remain available. Auth gates, required decisions, errors that prevent use, and confirmation dialogs remain reachable independently of saved layout.
- Clamp to the available parent and viewport. Use the existing single-column or sheet presentation on narrow screens and keep every pane usable with the same controls. A viewport reduction constrains display until room is available again. Saved wide sizes never apply to a narrow view. Layout follows light and dark themes, RTL direction, zoom and reduced motion.

## Account and data boundaries

Save only finite dimensions and hidden state, keyed by the verified tenant and account, workspace, stable panel identifier and narrow or wide size class. These are local presentation settings on the current device. Account changes invalidate any active gesture and clear the visible layout before loading the next account's settings. No filename, input, URL, answer, saved selection, credential or server result enters layout storage. The access and API contracts are unchanged.

## Inventory

| Workspace | Information panels and controls |
| --- | --- |
| Shell | Primary navigation rail. Keep appearance, account, and the command launcher available. |
| Home | Recent chats, My uploads, New files, and Team workspace Spaces section. |
| Assistant | History, citation and web-source inspectors, context and artifacts. Keep the conversation and composer mounted. |
| Search | Filters, saved and recent searches, and the document preview drawer. |
| Spaces | Spaces organizer, upload and document list, document drawer, and direct-file preview. |
| Artifacts | Artifact list and preview, including in Assistant. |
| Scheduled work | Schedule details and run metadata, output, transcript, source and artifact inspectors. Keep status and escalation controls reachable. |
| Assistants | Assistant library and editable sections, assistant test panel. Keep form actions reachable. |
| Sources and MCP servers | Connected source list, server list and server detail. |
| Settings and administration | Account settings sections, admin tabs and audit detail. Access denial stays at the screen level. |
| Hubs | No shipped Hub surface to convert in this checkout. Use the same controls when that workspace lands. |

## Verification

Test both axes, direction-sensitive keys, lost or cancelled gestures, hide and restore focus, scroll and unsaved editing, reset, malformed persistence, viewport clamping, scope changes, and a required sign-in or permission state. Use 390, 1280 and 1440 CSS pixels and browser 200% zoom. Exercise light and dark appearance, reduced motion, keyboard and touch. Compare drag frames and chat stream subscriptions on synthetic fixtures in Chromium.

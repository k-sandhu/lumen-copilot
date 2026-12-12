# Assistants frontend

The library, editor and test/debug surfaces implement the frozen assistants
contract. Server state lives in the slice's TanStack queries; Start chat creates
an assistant-bound session, opens it in the shared chat store with the assistant's
knowledge modes, and navigates to the chat route. Failed starts remain on the
originating card with an actionable error.

Start availability has one status policy, `startAvailability` in
`model/presentation.ts` (#600), mirroring the server rule that only a `published`
assistant can start a session. A `draft` or `disabled` card renders Start chat
disabled — no request can fire — with the visible reason linked through
`aria-describedby`; a draft's Edit link reads "Edit & publish". If the server still
rejects a start with `assistant_not_published` (the listed status went stale), the
library is refetched so the card shows the real status and reason.

## Loading boundaries (#531)

The editor imports `ModelPicker` and the library imports `useChatStore` from
`@/features/chat/controls`, the documented lightweight public chat entry point.
They do not reach into chat's internal folders or import the full chat barrel.
Model selection stays local to the editor; Start chat uses the same singleton
as the chat workspace. Chat/Markdown/preview modules remain available behind the
actual chat or preview loading path.

Measured production JavaScript static closure of Assistants (same build config,
shared chunks included, sum of each chunk's raw and gzip bytes):

|                                                   |    Before |   After |
| ------------------------------------------------- | --------: | ------: |
| Raw bytes                                         | 1,284,414 | 792,269 |
| Gzip bytes                                        |   346,762 | 211,901 |
| Heavy Markdown/ChatView modules in static closure |       285 |       0 |

This removes 492,145 raw bytes and 134,861 gzip bytes from the route's static
JavaScript dependencies; these are build sizes, not a measured network timing.
`route-loading.test.ts` builds production output and walks transitive static
imports. It also requires picker/store modules and deferred chat/Markdown/preview
output so passing cannot mean deleting functionality. The production-browser
regression checks that library/editor navigation requests no Markdown script,
model choice stays local, and Start chat then fetches the renderer and opens the
assistant session with its original model.

## Editor and server-head sync (#587)

The editor form is local state seeded from the assistant head, so a change to
the head made outside the form (a rollback from the version panel, which
re-applies an older version's config to the head) must reach it. The
`useRollbackAssistant` mutation cancels any in-flight detail read before it
runs, invalidates every `assistantKeys.all` view (library, detail, versions,
assistant pickers), and settles only after that refetch, so the editor's detail
cache already holds the new head when the confirm dialog closes.

The editor compares the head's config (`formConfigKey`, the PATCH body it would
produce) with the config its local edits started from:

- no unsaved edits: the form reloads from the new head and announces it in a
  polite live region;
- unsaved edits: an alert blocks Save and Publish until the user picks
  **Load the latest version** (discard edits) or **Keep my edits** (only the
  fields they changed are re-applied on top of the new head);
- the editor's own save echoing back is recognised and never raises a conflict.

Save and the PATCH before Publish send the loaded `updated_at` as
`expectedUpdatedAt` (#920). If the server returns `assistant_head_conflict`
(409), the editor preserves the local draft and pauses both actions. Either
recovery choice fetches the latest head first. The next save uses that head's
revision, and a failed reload keeps the draft and both recovery choices available.

## Deleting an assistant (#601)

The editor ends with a **Delete assistant** section (`DeleteAssistant`) that
uses the existing `DELETE /assistants/{id}`. The server is the enforcement: a
caller who isn't the owner or a tenant admin gets 404 (INV-1/INV-5). The
section mirrors that rule and renders nothing for anyone else. A backup owner
does not get deletion.

- A **never-published draft** (`version == null`, status `draft`) can be
  deleted. Runs, schedules and chats all require a published assistant, so
  such a draft has no versions and no dependents. The shared `ConfirmDialog`
  names the assistant and says the deletion is permanent. Escape and Cancel are
  safe. While the request is pending the buttons are disabled and a ref guard
  stops a double submit. Errors (404, 401, 403, others) stay in the dialog,
  and the confirm button retries. On success the editor is replaced by the
  library (`replace`, so Back does not land on a 404). The library list and
  assistant pickers are refetched, and the deleted head is not re-read.
- A **published or disabled** assistant shows the action disabled, with the
  reason: its version history is an immutable audit record (ADR-0011 §1), and
  an admin can disable it instead. The contract says DELETE preserves that
  history, but the database cascades `assistant_versions`, `runs` and
  `schedules` on delete (#933). Until that is reconciled, the UI does not offer a path
  whose effect on the history it can't describe accurately.

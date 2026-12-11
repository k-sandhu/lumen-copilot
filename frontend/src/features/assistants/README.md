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

The server has no optimistic-concurrency precondition on `PATCH
/assistants/{id}` yet, so two editors in different tabs/browsers that never
refetch can still overwrite each other (last write wins).

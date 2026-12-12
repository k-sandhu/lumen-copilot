# Spec 0042 — Personal tasks and shared lists

[Issue #1000](https://github.com/k-sandhu/lumen-copilot/issues/1000) implements
the team assignment decision of December 11. A person can write down a task,
choose who can see it, assign responsibility, set a due date and mark it done.
The HTTP contract in `contracts/openapi.yaml` uses the normal authenticated
`/api/v1` prefix. No new streaming events are needed.

## Access model

* A list has one immutable owner. Choose **Personal** (the form default) or **Team** at
  creation. A personal list never becomes shared, even after an erroneous
  invitation or assignment. Always send the explicit kind to the API.
  There is no automatic copying between lists.
* The owner adds an existing teammate by exact account email in a team list.
  This is a deliberate in-app grant to the whole list, including earlier tasks.
  Show that scope and the address for confirmation before submitting. No email
  is sent. Resolve the address within the authenticated tenant only, using the
  same normalization as login. Omit directory search and external invitations.
* The owner and current list members can see all tasks and the list roster
  (account ID and email only). The owner is included in the roster. Limit the
  roster to 100 including the owner. No general administrator or security
  override. Confirm the caller and all referenced accounts are still in the
  same tenant on each request. Tenant membership alone grants no list access.
* The owner may create, assign, edit, complete and reopen any task. By default
  assign a new task to its creator. Members may create tasks for themselves
  and edit, complete or reopen tasks currently assigned to them. Only the owner
  may reassign, add members or remove members. Assignment targets must already
  be on this list. No unassigned state.
* Removing a member revokes access, reassigns their tasks to the owner and
  increments those task revisions in the same transaction, including completed
  tasks. The owner cannot be removed. Serialize writes on the scoped list
  before checking access and expected versions. A stale request may never
  silently undo a later edit or win back access. Use tenant-scoped tables with
  forced RLS and indexed list and assignment lookups per [spec 0004](0004-security-and-domain-invariants.md).
* List name, title and optional notes are plain text. Trim leading and
  trailing whitespace. Reject blank names and titles. Render no HTML, embeds
  or link previews. Reject null bytes in text. Due dates must be valid
  calendar dates in YYYY-MM-DD format. Reject numeric timestamps. A
  completed task records its server completion timestamp. Reopen clears it.
  An omitted field on edit keeps its value. Empty notes clear them and
  a null due date removes it. New tasks default to empty notes and no date.
  A repeated done state preserves the original time.
* These are internal, user-directed T1 writes. Each successful operation and
  its content-free audit event share a transaction. Use the standard durable
  denial path for protected actions. Do not log task text or email addresses.
  Tasks confer no access to files, conversations, tools, agents or run results.
  Show a link to the existing personal runs view. Linked source references,
  task-specific run links, agent execution, schedule
  creation and its separate explicit confirmation belong to [#1002](https://github.com/k-sandhu/lumen-copilot/issues/1002).

## Reads, conflicts and privacy

List and task indexes use an opaque bounded cursor bound to the requesting
tenant, user, list where applicable and filters. Page by descending creation
time then ID, applying current access and filters before the limit. Return
the next cursor only when more results exist. Default 20, maximum 100. No
global counts. List detail includes the roster. List summaries omit it.
Task detail is a direct scoped read, including records outside the first page.
All successful responses have `Cache-Control: private, no-store`. Bypass the
browser cache on reads, including when an earlier read returned a denial.

Use a monotonically increasing integer revision starting at 1. Membership
changes require the list revision and increment it. Task edits require the
task revision and increment it. Additions of distinct tasks are independent.
Return the current representation after every successful write. Use the
shared problem response for these failures, with no private field echo.

| Response | When |
|---|---|
| 401 | Missing or expired authentication |
| 404 | Unknown, wrong parent, invisible, revoked or foreign resource, unknown invitee or nonmember assignee |
| 403 | Visible resource but insufficient list role for the operation |
| 409 | Stale version, duplicate member, personal list invite, owner removal or roster full |
| 422 | Invalid input, empty patch, malformed cursor or invalid pagination |

Check permission before version or lookup of an invitee or assignment target.
A conflict requires a fresh read and deliberate
resubmission. The client preserves the unsaved draft for comparison while the
user remains authorized. Never retry a mutation automatically.

## Workspace and verification

The additive audit vocabulary includes `task_list.index`, `task_list.read`,
`task_list.create`, `task_list.invite`, `task_list.revoke`, `task.index`,
`task.read`, `task.create` and `task.update`. Use the existing `permission.denied`
event for refused resource access and the standard request correlation fields.
The audit filter includes these event types via the generated enum. A failed
audit write rolls back the entire operation.

Use `/tasks`, `/tasks/:listId` and `/tasks/:listId/:taskId`. Distinguish
personal and team lists in text, show who is responsible, allow filtering by
assignee (mine or everyone) and status, and keep completed work reachable.
Provide a quick keyboard entry path, visible focus, compact single-pane mobile
navigation and adjustable, restorable detail panes. Hide owner-only controls
from members. Explain an empty list and offer an action. Give loading,
retry, stale-edit and unavailable states their own accessible feedback.
Clear prior content immediately on account or list change and after a denial.
On a task denial, hide the parent list and roster until a fresh read confirms
access. Suppress each denied list in cached pages for this account until that
specific list is authorized again. A missing task may belong to another list.
Recheck on focus and before writes. Never persist task text in browser storage.

Exercise concurrent edits, reassignment versus revocation, wrong-list IDs,
role changes, cross-tenant reads and writes, redacted audit and domain rollback
at the API boundary. Verify deep links, account switches, long text, keyboard
and mobile layouts in both themes. Time paged interaction with a large list
and round-trip creation, completion, revocation and denial in an isolated
environment. Tear down all synthetic identities and data.

# Auth — login, session & bearer wiring (`features/auth`)

The frontend auth slice (issue #48), built against the **frozen** `/auth` contract
(`contracts/openapi.yaml` 0.1.0) and spec 0004 §2.3 (app-managed identity:
short-lived access JWT + rotating httpOnly refresh cookie). It builds in parallel
with the backend (ADR-0006) — conform to the contract, mock the responses in dev
and tests.

## Where the pieces live

Transport (the `api/` boundary — the only backend caller):

- [`api/token.ts`](../../api/token.ts) — the access token holder. **In memory
  only**, never `localStorage`/`sessionStorage` (least-exposure, spec 0004): a
  reload drops it and the app silently refreshes from the httpOnly cookie. The
  refresh token is never visible to JS.
- [`api/auth.ts`](../../api/auth.ts) — typed `login` / `refresh` / `getCurrentUser`
  / `logout` and `installAuthRefresh()` (wires the silent-refresh handler into the
  client). `login`/`refresh` use `skipAuth` so they carry no stale bearer and never
  recurse into the refresh loop.
- [`api/client.ts`](../../api/client.ts) — every request gets `credentials:
'include'` (so the refresh cookie rides along) and, when a token is held,
  `Authorization: Bearer …`. On a **401** it performs **one** silent refresh via the
  registered handler, then retries the original request once; a failed refresh
  surfaces the 401 so the guard routes to login.
- [`api/ws.ts`](../../api/ws.ts) — the WebSocket handshake can't set headers, so the
  bearer token is appended as `?access_token=…` (resolved at connect time, so a
  refreshed token is used on reconnect).

Feature (`features/auth`):

- `model/authStore.ts` — coarse session status (`unknown` | `authenticated` |
  `unauthenticated`) in Zustand. `model/PrincipalLifecycle.tsx` observes the token
  holder and cancels queries, wipes credentials, resets principal-scoped UI state
  (`lib/principalScopedState` — e.g. chat composer drafts, in memory and in
  sessionStorage, #381), and clears both query/mutation caches before updating
  status on login, failed refresh, and logout. The user
  _object_ is server state and lives in TanStack Query, not here.
- `model/queries.ts` — `useCurrentUser` (`GET /auth/me`), `useLogin`, `useLogout`.
- `model/useBootstrapSession.ts` — one boot-time silent refresh so a reload keeps
  the session; until it resolves the guard shows a loading state (no login flash).
  A failed boot refresh wipes principal-scoped UI state (`lib/principalScopedState`)
  before transitioning to unauthenticated (#903).
- `components/LoginScreen.tsx` — email+password → `POST /auth/login`. Bad creds show
  a **single generic** message (AC-4: no account-existence disclosure).
- `components/RouteGuard.tsx` — unauthenticated → login; authenticated → children;
  bootstrapping → loading. Also scrubs `/c/:sessionId` chat routes back to `/` on
  logout, principal switches, and unauthenticated loads so the next user on the
  same tab never lands on the previous user's conversation (#903).
- `components/CurrentUserMenu.tsx` — current user + sign out, in the shell header.
- `model/capabilities.ts` — the typed frontend capability policy (#356, #363): each
  `Capability` (`admin.access` → `admin`, `audit.view` → `admin`/`security`,
  `members.read` → `admin`, mirroring the backend `require_roles` gates) maps to
  the roles that may *discover* a surface. Unknown, missing, or malformed roles
  hold no capability (least privilege, no flash). Progressive disclosure only —
  the backend 403 (INV-5) stays the enforcement.
- `components/RequireCapability.tsx` — route-level gate: principal loading →
  neutral "Checking access…"; `/auth/me` error → fail-closed alert + Retry; wrong
  role → one forbidden page (single focused `h1`, safe copy, link home, nothing
  echoed from the URL); allowed → children. The gated screen and its queries do
  not mount until the role is known. The shell rail and ⌘K palette hide
  capability-gated items through the same policy (`routes/shell/navModel.ts`).

## Invariant honored

INV-4 (spec 0004): no access without a valid, unexpired token — a 401 triggers
refresh-then-retry, and a failed refresh ends in the login screen. The negative
paths (bad creds → generic error, expired token → refresh+retry, failed refresh →
login) are covered in `authClient.test.ts`, `auth.test.ts`, `LoginScreen.test.tsx`,
and `RouteGuard.test.tsx`.

## Credential fields and local lifecycle (#580)

Credential inputs use explicit browser semantics:

- Login email uses `type="email"`, `name="email"`, and `autocomplete="username"`;
  the login password uses `name="password"` and `autocomplete="current-password"`.
- Provider/MCP credentials use domain-specific names and `SecretInput` with
  `autocomplete="new-password"`. Base URL and MCP endpoint use `type="url"`,
  URL input mode, no spellcheck, and no automatic capitalization.
- Reveal is an accessible, non-submit button with an announced pressed state.
  Every reset blanks the input property, reflected default and `value` attributes,
  and restores password masking, including manager-style DOM writes that never
  dispatched a React input event. Cleanup uses refs to the application-rendered
  controls, including detached controls. It does not keep a draft history,
  observe foreign DOM nodes, or search arbitrary attributes/text for secrets.
- Credential drafts start blank and stay in component state/ephemeral request
  holders. TanStack MutationCache receives only an opaque submission number;
  passwords, provider keys, and MCP tokens never enter persisted stores, browser
  storage, URLs, logs, or errors. Read responses contain only masked hints and
  never seed an input with an existing key.
- Forms clear on submission success/failure, cancel where offered, unmount,
  identity change, and logout; detached controls are blanked too. Untouched
  optional secrets are omitted from requests. These forms use local React state
  and refs rather than a separate form-state library; their resets clear the
  drafts (including adjacent email/name/URL fields on settlement) as well as the
  DOM and ephemeral submission holders. Authored field names, autocomplete and
  accessibility semantics survive cleanup. Reveal never uses the clipboard.

Logout clears the local bearer, credential holders, principal-scoped UI state,
and both caches synchronously
before best-effort server revocation with the captured outgoing bearer. A
subsequent login in the same tab loads fresh account data. Ordinary refresh keeps
the same account's cache. Queued credential variables are discarded on a local
boundary and active credential requests receive an abort signal. Abort is
transport cleanup, not rollback of work already accepted and audited by the
server.

Standards-correct hints and `autocomplete="off"` cannot force a nonstandard
password manager to reclassify fields or erase its private vault. On shared or
managed browsers, use separate browser profiles and the manager's site exclusions
where needed. Application cleanup guarantees blank values/defaults and cleared
React drafts, refs, ephemeral request holders and auth/query state at the
documented boundaries. It covers the attributes/text the application renders;
these forms render no plaintext-secret copies outside their input values/defaults.
It cannot clear copies a third-party script makes in its own DOM nodes or in
attributes the application did not render, even when those attributes are added
to an application-owned form. Such copies may survive logout or form removal,
including a detached span or a `data-manager-copy` attribute created before
cleanup. A script can also inject values again after a reset. Those external
copies and the manager's vault are outside #580's scope; they are not evidence
of an application-owned draft surviving cleanup.

This regression covers sequential A → logout → B in one tab/browser context.
Concurrent multi-tab/multi-principal session isolation is tracked separately in
[#646](https://github.com/k-sandhu/lumen-copilot/issues/646) /
[#647](https://github.com/k-sandhu/lumen-copilot/pull/647).

## Wiring it up at the wire-up with the live BE (#19)

This slice is contract-true today against mocks. At BE integration, confirm the
refresh cookie is set on login, that `POST /auth/refresh` mints from it, and that
the WS endpoint accepts `?access_token=…`.

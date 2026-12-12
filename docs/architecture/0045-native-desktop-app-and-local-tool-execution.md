# ADR-0045 — Native desktop app (Tauri v2) & governed client-side tool execution

- **Status:** Accepted *(sponsor-committed in session, 2026-12-12 — explicit sponsor directive on default `auto_approve` and `workspace_scoped` posture takes precedence per [`AGENTS.md`](../../AGENTS.md) §4)*
- **Date:** 2026-12-12
- **Tracking:** [#1116](https://github.com/k-sandhu/lumen-copilot/issues/1116) *(numbered ADR-0045 to coordinate with parallel W2 architecture spikes; issue #1116 originally referenced ADR-0043 prior to parallel numbering)* · parent epic [#1115](https://github.com/k-sandhu/lumen-copilot/issues/1115) · unblocks [#1117](https://github.com/k-sandhu/lumen-copilot/issues/1117)–[#1123](https://github.com/k-sandhu/lumen-copilot/issues/1123)
- **Builds on:** [ADR-0003](0003-application-stack.md) (monorepo & OSS-only stack), [ADR-0004](0004-architecture-boundaries-and-adapters.md) (module boundaries & adapter rules), [ADR-0012](0012-mcp-integration.md) (remote MCP integration & deferred `stdio` transport), [ADR-0013](0013-code-execution-sandbox.md) (code-execution sandbox), [ADR-0020](0020-reusable-root-sandbox-sessions.md) (reusable sandbox `code_output` streaming), [ADR-0042](0042-evidence-and-memory-boundaries.md) (evidence & memory boundaries), [spec 0004](../specs/0004-security-and-domain-invariants.md) (`INV-1`–`INV-8`), [spec 0025](../specs/0025-inline-evidence-handles.md) (inline evidence handles), [spec 0028](../specs/0028-cancellation-lifecycle.md) (cancellation lifecycle)

---

## 1. Context & sponsor directive

Lumen Copilot today runs as a web SPA (`frontend/`) talking same-origin to a remote FastAPI backend (`backend/`), executing tools exclusively on the server (enterprise retrieval, public web search, remote MCP servers, and isolated container sandboxes). Users increasingly need a **native Windows and macOS desktop application** that connects to that same remote multi-tenant Lumen backend ("cloud brain") while granting the assistant governed access to **local files, local commands, and local `stdio` MCP servers** ("local hands") — without opening inbound network ports on the workstation and without weakening Lumen's tenant isolation, citation integrity, or auditability (`INV-1`–`INV-8`).

Three architectural constraints in the current codebase must be resolved cleanly before any implementation issue lands:

1. **Cross-origin native authentication:** [`backend/app/api/v1/auth.py`](../../backend/app/api/v1/auth.py) binds the rotating refresh token to an `httpOnly`, `SameSite=strict` cookie (`lumen_refresh_token`, path `/api/v1/auth`), [`frontend/src/api/client.ts`](../../frontend/src/api/client.ts) relies on `credentials: 'include'`, [`frontend/src/api/env.ts`](../../frontend/src/api/env.ts) bakes `VITE_API_BASE_URL` / `VITE_WS_BASE_URL` at build time, and [`backend/app/realtime/chat_ws.py`](../../backend/app/realtime/chat_ws.py) accepts tokens only via `?access_token=` query params. A packaged desktop shell loaded from a native WebView origin talking to a customer-chosen `https://` backend breaks `SameSite=strict` cookies and cannot rely on build-time URLs.
2. **Split-brain tool orchestration:** `ChatRuntime` and `ToolRunner` ([`backend/app/services/tools/runner.py`](../../backend/app/services/tools/runner.py)) run on stateless, horizontally scaled backend replicas decoupled from WebSocket consumers by [`backend/app/realtime/backplane.py`](../../backend/app/realtime/backplane.py). Client-executed tools must traverse this same Redis-backed architecture with zero sticky-session assumptions and zero inbound WebSocket protocol surface.
3. **Configurable friction vs. enterprise governance (Sponsor Posture Directive — Precedence #1 per `AGENTS.md` §4):**
   > *"We want to keep the approvals to a minimum by default. For now, you can mark everything as either auto-approve or to their most lax setting, although at a later time through parameters or user-selectable options we can change to less permissive systems."*

   Accordingly, this ADR **fixes the full governed architecture and wire protocol up front**, ships with **parameterized default posture set to `local_approval_mode = "auto_approve"` and `local_sandbox_mode = "workspace_scoped"`**, and designs monotonic tightening knobs (`confirm_writes` / `confirm_all`, `os_sandboxed` / `container`) enforceable via user settings, tenant admin policy, and enterprise MDM without any future protocol or schema rewrite.

---

## 2. Decision 1 — Desktop runtime & module boundaries (Tauri v2 + shared React SPA)

### 2.1 Runtime choice: Tauri v2 over Electron

Adopt **Tauri v2** (`desktop/src-tauri/` in Rust) wrapping the existing **`frontend/` React + Vite SPA**, targeting **Windows (WebView2 / Edge Chromium)** and **macOS (WKWebView)** as tier-1 platforms.

| Criterion | Tauri v2 (chosen) | Electron (rejected) |
|---|---|---|
| **Security isolation** | Rust host process owns OS keychain, FS containment, process sandboxing, and native transport; WebView JS accesses only explicit, schema-typed IPC commands (`tauri::command`) with Tauri v2 capability ACLs | Node.js/Chromium renderer integration increases attack surface if preload/contextIsolation drifts; requires bundling full Chromium security patch cadence |
| **Footprint & startup** | ~8–15 MB installer, native WebView2 (preinstalled on Windows 10/11) & WKWebView (built into macOS), low idle RAM | 150–250+ MB bundle per install, second Chromium process tree (~200–400 MB idle RAM) |
| **OS-native primitives** | Direct Rust bindings for macOS Keychain (`Security.framework`), Windows Credential Manager (`CredWriteW`/DPAPI), macOS Seatbelt, Windows Job Objects + AppContainer, and `stdio` MCP child supervision | Requires native C++ N-API addons (`keytar`, custom sandbox helpers) rebuilt per Electron ABI |
| **License & OSS alignment** | MIT / Apache-2.0 — fits [ADR-0003](0003-application-stack.md) OSS-only rule | MIT, but heavy Chromium distribution overhead |
| **Known trade-off** | Minor CSS/DOM differences between WebView2 and WKWebView; requires Rust toolchain in desktop build CI | Uniform Chromium engine |

### 2.2 Module layout & `frontend/src/platform/` seam

The existing React + Vite SPA remains the single UI codebase for both web and desktop. All platform-specific behavior sits behind a thin, explicitly bounded seam:

```
desktop/
  src-tauri/
    src/
      auth/          # OS Keychain / Credential Manager storage, PKCE loopback/deep-link handler
      transport/     # Native HTTPS + WebSocket proxy (attaches Bearer header, bypasses WebView CORS)
      policy/        # MDM policy reader (macOS plist / Windows Registry), effective mode clamping
      workspace/     # Mounted workspace roots, canonical path containment, sensitive-path denylist, Undo store
      executor/      # local.fs.*, local.exec, OS sandbox drivers (workspace_scoped | os_sandboxed | container), process-tree kill
      mcp_host/      # Local stdio MCP server supervisor & JSON-RPC bridge
      approval/      # Native approval dialog / Rust-verified attestation (active in confirm_writes / confirm_all)
      shell/         # System tray, global quick-ask shortcut, Ed25519 auto-updater

frontend/
  src/
    platform/
      index.ts       # Runtime detector (web vs tauri) exporting the PlatformAdapter interface
      web.ts         # Browser implementation (build-time env, cookie refresh, browser fetch/WS, no local tools)
      desktop.ts     # Tauri v2 implementation (invokes desktop/src-tauri/ IPC commands; tree-shaken out of web build)
```

**Trust boundary rule:** The WebView (`frontend/`) is **untrusted presentation UI** for security-critical operations:

- Refresh tokens **never** enter WebView memory, `localStorage`, `sessionStorage`, or IndexedDB.
- All desktop backend HTTP and WebSocket calls route through `desktop/src-tauri/src/transport/` so the Rust host attaches `Authorization: Bearer` headers, enforces TLS, and bypasses WebView cross-origin/CORS friction without opening wildcard CORS origins on the remote backend.
- When `local_approval_mode` is `confirm_writes` or `confirm_all`, approval decisions are attested by `desktop/src-tauri/src/approval/` (native confirmation prompt or Rust-minted per-call nonce bound to `args_hash`), so compromised WebView JS cannot forge an approval.

### 2.3 Proposed `AGENTS.md §6` boundary table rows (FLAGGED FOR HUMAN SIGN-OFF)

Per [ADR-0004](0004-architecture-boundaries-and-adapters.md) §6 and [`AGENTS.md`](../../AGENTS.md) §5 (self-modification gate), agents do **not** edit `AGENTS.md` directly during this spike. This ADR records the exact boundary rows to be mirrored into `AGENTS.md §6` (and noted as an extension of ADR-0004) for explicit human sign-off in the implementation PRs that land these modules ([#1119](https://github.com/k-sandhu/lumen-copilot/issues/1119) and [#1118](https://github.com/k-sandhu/lumen-copilot/issues/1118)):

| Concern | Single owning module | Nobody else may… |
|---|---|---|
| **Native desktop host** (OS keychain, local FS/exec, OS sandboxing, local `stdio` MCP, native HTTP/WS proxy, MDM policy) | `desktop/src-tauri/` (Rust Tauri v2 host) | touch OS credentials, spawn local user-workstation processes, read/write workstation paths, or read MDM policies |
| **Frontend platform seam** (web vs. desktop runtime capabilities, server URL, native bridge) | `frontend/src/platform/` | call `@tauri-apps/*` IPC APIs or branch on `window.__TAURI__` anywhere else in `frontend/src/` |

Existing backend boundary rows remain intact: `backend/app/realtime/` remains the **only** Redis owner (adding client-tool correlation keys), `backend/app/auth/` remains the **only** token validator, and `backend/app/services/tools/` remains the **only** tool runner chokepoint.

---

## 3. Decision 2 — Native cross-origin authentication & runtime server URL

### 3.1 Runtime-configurable remote server URL

[`frontend/src/api/env.ts`](../../frontend/src/api/env.ts) currently exports build-time constants `API_BASE_URL` and `WS_BASE_URL`. Extend it with runtime resolvers (`getApiBaseUrl()`, `getWsBaseUrl()`) backed by `frontend/src/platform/`:

- **Web (`web.ts`):** Returns the existing `VITE_API_BASE_URL` (`/api/v1`) and `VITE_WS_BASE_URL` (`/ws`) unchanged.
- **Desktop (`desktop.ts`):** Reads the active server profile from `desktop/src-tauri/` (user-configured on first launch or locked via MDM `ServerUrl`).
- **Validation:** Only `https://` origins are accepted by default. `http://localhost` / `http://127.0.0.1` is permitted solely when an explicit local-dev flag is enabled (and blocked when MDM locks `ServerUrl`). On configuration, the Rust host probes `GET <origin>/health` before saving the profile.

### 3.2 Native auth endpoints (`/api/v1/auth/native/*`)

Existing web cookie routes (`/api/v1/auth/login`, `/refresh`, `/logout`, `/me` in [`backend/app/api/v1/auth.py`](../../backend/app/api/v1/auth.py)) remain **unchanged** for browsers. Add a parallel, stateless native token surface that never sets or reads cookies (`Cache-Control: private, no-store` on every response):

| Endpoint | Auth | Purpose & wire shape |
|---|---|---|
| `POST /api/v1/auth/native/authorize` *(or browser-launched `GET /api/v1/auth/native/login`)* | Session / IdP | Starts **OAuth2 Authorization Code + PKCE (`S256`)** flow (RFC 8252). Opens the system browser to the remote server's login/SSO screen with `code_challenge`, `code_challenge_method=S256`, `state`, `device_id`, and `redirect_uri` (restricted to loopback `http://127.0.0.1:<port>/callback` or registered scheme `lumen-copilot://auth/callback`). Issues a single-use authorization code (TTL ≤ 60s). |
| `POST /api/v1/auth/native/token` | Unauthenticated (`security: []`) | Exchanges `{ grant_type: "authorization_code", code, code_verifier, redirect_uri, device_id }` — or, for app-managed identity ([spec 0004 §2.3](../specs/0004-security-and-domain-invariants.md)), `{ grant_type: "password", email, password, device_id }` — for `{ access_token, token_type: "bearer", expires_in, refresh_token, device_id }`. Verifies PKCE `S256` hash or Argon2id password via `AuthService`, binds the issued refresh token to `client_kind="desktop"`, `device_id`, and a `token_family_id`, and emits `auth.native_login`. |
| `POST /api/v1/auth/native/refresh` | Unauthenticated (`security: []`) | Accepts `{ refresh_token, device_id }` in JSON body. Verifies `client_kind="desktop"` and matching `device_id`, rotates the token atomically via `AuthService.refresh()` (revoking the old hash and issuing a new pair in the same `token_family_id`), and emits `auth.native_refresh`. **Replay detection:** presenting an already-rotated/revoked token revokes the entire `token_family_id`, returns `401` (`INV-4`), and emits `auth.native_refresh_replayed`. |
| `POST /api/v1/auth/native/logout` | Bearer JWT | Accepts `{ refresh_token?, device_id }`, revokes the presented token (and optionally all tokens for `device_id`), clears local Keychain entry on client, and emits `auth.logout` with `client_surface="desktop"`. |

**Surface separation invariant:** Refresh token rows record `client_kind ∈ {"web", "desktop"}`. `/api/v1/auth/refresh` accepts only `client_kind="web"` cookie tokens; `/api/v1/auth/native/refresh` accepts only `client_kind="desktop"` body tokens with matching `device_id`. Cross-surface token presentation fails closed with `401`.

### 3.3 OS Keychain / Credential Manager storage

The Rust host (`desktop/src-tauri/src/auth/`) stores the rotating `refresh_token` exclusively in OS-protected credential storage:

- **macOS:** Keychain Services (`Security.framework`, `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly` — never synced via iCloud Keychain).
- **Windows:** Windows Credential Manager (`CredWriteW` / DPAPI `CRED_PERSIST_LOCAL_MACHINE` / enterprise-local user vault).
- **Keying:** Scoped by `(server_origin_sha256, device_id)` so multi-environment profiles do not collide.
- **Access JWT:** Short-lived (≤ 15 min per [spec 0004 §2.3](../specs/0004-security-and-domain-invariants.md)), held strictly in Rust host memory (zeroized on logout/drop), refreshed transparently on `401` via a single-flight mutex matching [`frontend/src/api/client.ts`](../../frontend/src/api/client.ts)'s `inFlightRefresh` pattern.

### 3.4 WebSocket `Authorization: Bearer` header support

Extend `verified_stream_principal` in [`backend/app/realtime/chat_ws.py`](../../backend/app/realtime/chat_ws.py):

1. Check `websocket.headers.get("authorization")` for a `Bearer <jwt>` token first (used by `desktop/src-tauri/src/transport/`).
2. Fall back to the existing `?access_token=<jwt>` query parameter when the header is absent (preserves browser compatibility with [`frontend/src/api/ws.ts`](../../frontend/src/api/ws.ts)).
3. If **both** `Authorization` header and `?access_token=` query param are supplied and differ, reject immediately before `accept()` (`INV-4`).
4. Keep the identical pre-accept rejection path (`_WS_POLICY_VIOLATION = 1008` → Starlette HTTP `403` upgrade failure, zero envelopes emitted) and `ChatStreamAccessService.authorize(stream_id)` owner/tenant verification (`INV-1`/`INV-2`).

This keeps desktop bearer tokens completely out of URL query strings, reverse-proxy logs, and browser history.

---

## 4. Decision 3 — Split-brain remote-to-local tool execution protocol

### 4.1 End-to-end flow (zero inbound ports, stateless multi-replica backend)

```mermaid
sequenceDiagram
    participant UI as Desktop WebView (frontend/)
    participant Host as Rust Host (desktop/src-tauri/)
    participant API as FastAPI Replica A (api/v1/chat)
    participant RT as ChatRuntime & ToolRunner
    participant Redis as Redis Backplane (realtime/)
    participant WS as FastAPI Replica B (chat_ws.py)

    UI->>Host: Send message + local workspace metadata
    Host->>API: POST /api/v1/chat/sessions/{id}/messages<br/>(Bearer JWT + client_capabilities)
    API->>Redis: bind_owner(stream_id, owner)
    API-->>Host: 202 { message, stream_id }
    Host->>WS: WS Upgrade /ws/chat/{stream_id}<br/>(Header: Authorization: Bearer)
    WS->>Redis: subscribe(stream_id)

    RT->>RT: Intersect policy + assistant + client_capabilities<br/>ToolRunner validates args & computes args_hash
    RT->>Redis: SET pending:{stream_id}:{call_id}<br/>(owner, tenant, args_hash, deadline)

    alt effective local_approval_mode != auto_approve (for gated tools)
        RT->>Redis: publish(event:approval_request)
        Redis-->>WS: relay event:approval_request
        WS-->>Host: event:approval_request
        Host->>Host: Native confirmation prompt (verifies args_hash)
        Host->>API: POST /api/v1/chat/streams/{id}/approvals/{approvalId}
        API->>Redis: publish approval decision (SETNX)
        Redis-->>RT: wake ApprovalGate
    end

    RT->>RT: Commit local_tool.invoked audit intent (args_hash)
    RT->>Redis: publish(event:client_tool_request)
    Redis-->>WS: relay event:client_tool_request
    WS-->>Host: event:client_tool_request

    Host->>Host: Re-verify args_hash, workspace root, denylist, sandbox mode
    opt local.exec live output
        Host->>API: POST /api/v1/chat/streams/{id}/tool-results/{callId}/output
        API->>Redis: publish(event:code_output)
        Redis-->>WS: relay event:code_output
    end

    Host->>API: POST /api/v1/chat/streams/{id}/tool-results/{callId}<br/>(Bearer JWT + args_hash + structured result)
    API->>Redis: settle result (SETNX) + publish wake
    Redis-->>RT: wake ToolRunner
    RT->>RT: Validate result, mint L# handles, commit local_tool.result audit
    RT->>Redis: publish(delta / event:local_citation / done)
```

### 4.2 `ToolDefinition.execution_target` & capability intersection

Extend `ToolDefinition` in [`backend/app/services/tools/types.py`](../../backend/app/services/tools/types.py) with:

```python
execution_target: Literal["server", "client"] = "server"
```

Governance rules:

- **Not in `default_allowlist()`:** Every `execution_target="client"` tool sets `default_offered=False` so ad-hoc web chats never see local tools.
- **Dynamic per-run injection:** Local tools (built-in `local.*` and discovered `local_mcp:*`) are constructed per-run and passed into `ToolRunner(..., extra_tools=...)`, reusing the exact dynamic-tool mechanism already established for remote MCP tools in `backend/app/services/tools/mcp_bridge.py` — no second tool pipeline.
- **Headless / non-desktop exclusion (hard invariant):** Scheduled runs ([ADR-0015](0015-scheduling-and-headless-runs.md)), web browser chats, Assistant Test previews, and background sub-agents without a live interactive desktop capability advertisement receive **zero** `execution_target="client"` tools. Attempting to invoke one returns `tool_not_permitted` fail-closed.
- **Four-way intersection:** A client tool is offered and executable on a turn **if and only if** it passes all four gates:
  1. Tenant admin policy permits desktop local execution (and the specific tool / local MCP server class).
  2. Session / assistant tool allow-list includes it (ad-hoc desktop sessions allow enabled local tools by default when a workspace is mounted, respecting tenant policy).
  3. The current turn's `SendMessageRequest.client_capabilities.advertised_tools` explicitly advertises it.
  4. The Rust host's local workspace & MDM policy admits it on dispatch.

### 4.3 `SendMessageRequest.client_capabilities` (REST contract draft)

Additive optional field on `SendMessageRequest` ([`backend/app/api/v1/chat.py`](../../backend/app/api/v1/chat.py), `contracts/openapi.yaml`, preserving `extra: "forbid"`):

```json
{
  "content": "Run pytest in the backend workspace and fix any failing test.",
  "client_capabilities": {
    "client_surface": "desktop",
    "protocol_version": 1,
    "device_id": "2c8d3f2a-4c3a-4b11-9d4e-77a4d2c9b011",
    "local_approval_mode": "auto_approve",
    "local_sandbox_mode": "workspace_scoped",
    "workspace_roots": [
      {
        "id": "ws_01",
        "label": "lumen-copilot",
        "read_only": false
      }
    ],
    "advertised_tools": [
      "local.fs.list",
      "local.fs.search",
      "local.fs.read",
      "local.fs.write",
      "local.fs.patch",
      "local.exec"
    ],
    "local_mcp_tools": [
      {
        "name": "local_mcp:sqlite-dev:query",
        "description": "Run a read-only SQLite query against local dev DB",
        "json_schema": { "type": "object", "properties": { "sql": { "type": "string" } }, "required": ["sql"] },
        "read_only_hint": true
      }
    ]
  }
}
```

**Privacy guard:** `workspace_roots` carries opaque client-generated `id`s and human display basenames (`label`) — **never** raw absolute workstation paths (`C:\Users\alice\...` or `/Users/alice/...`) unless the user explicitly types them in chat.

### 4.4 Redis backplane correlation (`backend/app/realtime/backplane.py`)

Extend the `Backplane` Protocol in [`backend/app/realtime/backplane.py`](../../backend/app/realtime/backplane.py) (implemented in both `RedisBackplane` and `InMemoryBackplane` for zero-Redis offline testing):

| Redis key / channel | TTL | Purpose |
|---|---|---|
| `chat:client-tool-pending:{stream_id}:{call_id}` | `stream_ttl_seconds` (900s, refreshed on chunk) | Authoritative server state written **before** publishing `event:client_tool_request` / `event:approval_request`: `{ owner_id, tenant_id, tool_name, args_hash, approval_id?, approval_required, approval_mode_effective, sandbox_mode_effective, deadline_epoch_ms, state }`. |
| `chat:client-tool-approval:{stream_id}:{approval_id}` | `stream_ttl_seconds` | Durable single-settlement key (`SET NX EX`) + pub/sub channel waking `ClientApprovalGate` on any replica when `POST .../approvals/{approvalId}` arrives. |
| `chat:client-tool-result:{stream_id}:{call_id}` | `stream_ttl_seconds` | Durable single-settlement key (`SET NX EX`) + pub/sub channel waking `ToolRunner`'s client-tool handler on any replica when `POST .../tool-results/{callId}` arrives. |

All `wait_*` methods follow the existing `wait_cancel(..., armed=...)` subscribe-before-durable-check pattern in `RedisBackplane` so a fast REST callback arriving during subscribe handshake can never be missed.

### 4.5 WebSocket envelopes (server → client; additive to `contracts/websocket-envelopes.schema.json`)

Consistent with `contracts/websocket-envelopes.schema.json`, **WebSockets remain strictly server → client**. No inbound WS frames are introduced. Add three side-band `event` names (unknown-event-safe for older clients) and reuse `event:code_output`:

1. **`event:approval_request` (`ClientApprovalRequest`)** — emitted only when `effective_approval_mode` requires human confirmation for this call (`confirm_writes` on mutating/exec calls or `confirm_all` on any call):
   ```json
   {
     "approvalId": "8f21b2c0-...",
     "callId": "call_01",
     "tool": "local.exec",
     "riskTier": "T2",
     "workspaceRootId": "ws_01",
     "summary": "Run pytest tests/unit",
     "args": { "workspace_root_id": "ws_01", "argv": ["pytest", "tests/unit"] },
     "argsHash": "<sha256 hex>",
     "expiresAt": "2026-12-12T18:35:00Z"
   }
   ```
2. **`event:client_tool_request` (`ClientToolRequest`)** — emitted after server allow-list, schema validation, and (if applicable) approval succeed and `local_tool.invoked` intent has committed:
   ```json
   {
     "callId": "call_01",
     "runId": "3a9f7e10-...",
     "tool": "local.exec",
     "args": { "workspace_root_id": "ws_01", "argv": ["pytest", "tests/unit"] },
     "argsHash": "<sha256 hex>",
     "workspaceRootId": "ws_01",
     "approvalModeEffective": "auto_approve",
     "sandboxModeEffective": "workspace_scoped",
     "timeoutMs": 120000,
     "streamOutput": true
   }
   ```
3. **`event:client_tool_cancel` (`ClientToolCancel`)** — emitted when the user triggers Stop (`POST /chat/streams/{streamId}/cancel`), server timeout elapses, or stream aborts:
   ```json
   {
     "callId": "call_01",
     "reason": "user_cancelled"
   }
   ```
   (`reason ∈ {"user_cancelled", "timeout", "stream_aborted"}`).
4. **`event:code_output` (`CodeOutput`, existing)** — reused verbatim for live `local.exec` stdout/stderr streaming, correlated by `runId` and `callId`, so the existing UI inspector displays local command output identically to remote `run_python`.
5. **`event:local_citation` (`ChatLocalCitation`)** — emitted after final inline-evidence resolution and before terminal `done` (see §7.1).

### 4.6 Stateless authenticated REST callbacks (client → server)

Every callback requires a valid `Authorization: Bearer <jwt>`, binds tenant RLS, and verifies `StreamOwner` (`backplane.get_owner(stream_id)`) + pending call ownership via `PermissionDeniedContext.run_guarded`: **any unknown or foreign-owner/cross-tenant `streamId`, `callId`, or `approvalId` returns `404 Not Found`** (existence non-disclosure, `INV-1`/`INV-2`, with durable `permission.denied` audit).

1. **`POST /api/v1/chat/streams/{streamId}/approvals/{approvalId}`**
   - Body:
     ```json
     {
       "decision": "approved",
       "args_hash": "<sha256 hex>",
       "host_attestation": {
         "approver_surface": "native_dialog",
         "decided_at": "2026-12-12T18:30:12Z",
         "host_nonce": "<opaque nonce>"
       }
     }
     ```
   - Server checks `args_hash == pending.args_hash` (mismatch → `409 Conflict`, call aborted, `local_tool.denied` audited) and settles atomically once (duplicate with conflicting decision → `409`).
   - Returns `200 { "status": "recorded" }`.

2. **`POST /api/v1/chat/streams/{streamId}/tool-results/{callId}`**
   - Body:
     ```json
     {
       "ok": true,
       "args_hash": "<sha256 hex>",
       "result": { "stdout": "...", "exit_code": 0 },
       "local_evidence": [
         {
           "workspace_root_id": "ws_01",
           "relative_path": "backend/app/auth/jwt.py",
           "line_start": 12,
           "line_end": 48,
           "content_sha256": "<sha256 hex>",
           "snippet": "..."
         }
       ],
       "error_code": null,
       "error_message": null,
       "duration_ms": 842,
       "truncated": false,
       "execution_meta": {
         "approval_mode_applied": "auto_approve",
         "sandbox_mode_applied": "workspace_scoped",
         "exit_code": 0,
         "undo_token": null
       }
     }
     ```
   - Validation (`INV-8`): strict Pydantic `extra="forbid"`, max body size **512 KiB** (oversized → `422`), `args_hash == pending.args_hash` (mismatch → `409`), `execution_meta.sandbox_mode_applied` must be `>=` `pending.sandbox_mode_effective` (downgrade claim → `409`, result rejected, audited).
   - Idempotency: exact retry (matching payload digest) returns `200`; conflicting second submission returns `409`.

3. **`POST /api/v1/chat/streams/{streamId}/tool-results/{callId}/output`** *(optional live chunk stream for `local.exec`)*
   - Body: `{ "seq": 1, "stream": "stdout" | "stderr", "text": "..." }`.
   - Enforces max **64 KiB** per chunk and **1 MiB** cumulative output per `callId`, checks `pending.state == "running"` (settled/cancelled → `409`), and publishes `event:code_output` to `backplane.publish(stream_id, ...)`.
   - Returns `204 No Content`.

### 4.7 Timeouts, disconnects, and Stop process-tree kill

- **Timeouts:** Server enforces per-call wall-clock deadlines (`local.fs.*`: 30s default; `local.exec`: 120s default, configurable up to 300s; `local_mcp:*`: 60s default; interactive approval wait: 300s). On timeout, server marks pending call expired, publishes `event:client_tool_cancel(reason="timeout")`, commits `local_tool.result(outcome="error", error_code="tool_timeout")`, and hands a typed `ToolResult(ok=False, error="tool_timeout")` to the model — never crashes the stream.
- **Transient WS disconnect:** Consistent with `contracts/websocket-envelopes.schema.json`, a brief WebSocket drop does **not** cancel the stream. On reconnect, the Rust host drains missed `event:client_tool_request` envelopes from the backplane replay list (deduped by `callId`) and posts results via stateless REST.
- **Stop (`POST /chat/streams/{streamId}/cancel`):** Triggers `backplane.signal_cancel(stream_id)` → `ChatRuntime` publishes `event:client_tool_cancel(callId, reason="user_cancelled")` for every in-flight client call → Rust host immediately terminates the **entire process tree**:
  - **macOS:** Spawns child in its own process group (`setpgid(0, 0)`); sends `killpg(-pgid, SIGTERM)`, waits 2s grace, then `killpg(-pgid, SIGKILL)`.
  - **Windows:** Assigns child to a dedicated **Windows Job Object** with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`; invokes `TerminateJobObject(job_handle, 1)` so all child/grandchild processes die atomically with zero orphans.
  - Emits `local_tool.cancelled` audit and settles the chat stream with `cancelled` ([spec 0028](../specs/0028-cancellation-lifecycle.md)).

---

## 5. Decision 4 — Configurable local execution & approval posture

### 5.1 Two orthogonal, monotonically tightening policy parameters

Per the explicit sponsor directive (§1), both parameters default to their **most permissive / lowest-friction setting now**, while the full tightening ladder is built into the contract, database policy schema, Rust host enforcement, and MDM schema so users or enterprise admins can lock down at any time with zero redesign.

#### Parameter A: `local_approval_mode`

| Value | Strictness rank | Behavior | Default? |
|---|---|---|---|
| `auto_approve` | `0` (laxest) | All allowed local tools (`local.fs.*`, `local.exec`, `local_mcp:*`) execute immediately without blocking on a per-call interactive confirmation modal. Full workspace containment, denylists, `args_hash` binding, and `local_tool.*` audit still execute on every call. | **Yes (default now — sponsor directive)** |
| `confirm_writes` | `1` | Read-only tools (`local.fs.list`, `local.fs.search`, `local.fs.read`, read-only annotated `local_mcp:*`) auto-run; mutating or execution tools (`local.fs.write`, `local.fs.patch`, `local.exec`, unannotated/write `local_mcp:*`) pause on `event:approval_request` and require explicit native confirmation (showing exact argv/cwd or unified diff preview) bound to `args_hash`. | User / admin / MDM selectable |
| `confirm_all` | `2` (strictest) | Every local tool call (reads, writes, commands, and local MCP calls) pauses on `event:approval_request` and requires explicit native confirmation bound to `args_hash`. | User / admin / MDM selectable |

#### Parameter B: `local_sandbox_mode`

| Value | Strictness rank | Containment enforced by Rust host | Default? |
|---|---|---|---|
| `workspace_scoped` | `0` (laxest) | Zero-dependency baseline enforced in Rust: strict workspace-root canonicalization + `O_NOFOLLOW` / reparse-point escape rejection, sensitive-path denylist (`~/.ssh`, `~/.aws`, `.env`, keychains, browser profiles), `local.exec` `cwd` anchored in workspace root, scrubbed ambient secret env vars, bounded output & timeout, and process-group / Job-Object tree-kill on Stop. No OS kernel MAC profile or Docker daemon required. | **Yes (default now — sponsor directive)** |
| `os_sandboxed` | `1` | Everything in `workspace_scoped` **plus** OS-kernel mandatory access control on `local.exec` and `local_mcp:*`: **macOS Seatbelt** profile (read-only system libs + workspace root, writes strictly to workspace root + temp dir, outbound network denied by default) and **Windows Job Object** (memory/CPU/process caps + `KILL_ON_JOB_CLOSE`) + **AppContainer / Restricted Token** with explicit ACL grants strictly on the mounted workspace root and no internet capability by default. | User / admin / MDM selectable |
| `container` | `2` (strictest) | Routes `local.exec` into a local OCI container runtime (Docker Desktop / Colima / Podman / Apple Virtualization) bind-mounting only the mounted workspace root, `--network=none`, `--cap-drop=ALL`, non-root UID, mirroring [ADR-0013](0013-code-execution-sandbox.md) / [ADR-0036](0036-hardened-sandbox-profile.md) locally. | User / admin / MDM selectable (roadmap) |

### 5.2 Monotonic precedence (fail-closed strictness floor)

```
effective_approval_mode = max_strictness(
    user_desktop_setting,     # default: auto_approve
    session_override,         # optional per-chat tightening
    tenant_admin_floor,       # optional tenant_tool_policy floor (default: auto_approve)
    mdm_policy_floor,         # OS-enforced enterprise floor (immutable in Rust host)
)

effective_sandbox_mode = max_strictness(
    user_desktop_setting,     # default: workspace_scoped
    session_override,         # optional per-chat tightening
    tenant_admin_floor,       # optional tenant_tool_policy floor (default: workspace_scoped)
    mdm_policy_floor,         # OS-enforced enterprise floor (immutable in Rust host)
)
```

- **Fail closed on unknown values:** Any unrecognized mode string fails validation (`422` on REST; refused in Rust host).
- **No silent downgrade:** If `effective_sandbox_mode == "os_sandboxed"` (or `"container"`) and the required OS sandbox/runtime primitive cannot be initialized on the workstation, execution fails closed with typed error `sandbox_unavailable` — it **never** silently falls back to `workspace_scoped`.

### 5.3 Reconciliation with `spec 0004 §2.5` (INV-7) and `ToolRunner`

This ADR preserves `ToolDefinition`'s structural INV-7 invariant (`requires_approval=True` on T2 tools `local.fs.write`, `local.fs.patch`, `local.exec`, and unannotated `local_mcp:*`) and mirrors the recorded-attribution model established by [spec 0004 §2.5](../specs/0004-security-and-domain-invariants.md) amendment `#518`:

- Extend `ApprovalRecord.scope` with two client-tool scopes:
  - `"client_auto_approve"` — recorded when `effective_approval_mode == "auto_approve"` (and user has opted into a mounted desktop workspace under the sponsor-approved default posture). Records `approved_by = principal.user_id`, `policy_id = tenant_policy_id` (nullable when using deployment default), and `arguments_hash = runner.hash_args(args)`.
  - `"client_user_confirmed"` — recorded when `effective_approval_mode ∈ {"confirm_writes", "confirm_all"}` and the Rust host's native approval callback verified `args_hash` and returned `decision="approved"`.
- In **both** modes, `ToolRunner` commits the approval-bearing `local_tool.invoked` intent in an independent tenant-bound audit transaction **before** publishing `event:client_tool_request` — preserving the `#518`/`#559` execution-boundary guarantee that an audit failure blocks dispatch.

---

## 6. Decision 5 — Local tool catalog & local `stdio` MCP host

### 6.1 Built-in local tools (`local.*`)

| Tool name | Risk tier | `read_only` | `execution_target` | Default timeout | Key containment & UX controls |
|---|---|---|---|---|---|
| `local.fs.list` | `T0` | `true` | `client` | 30s | Lists entries inside `workspace_root_id`; caps result count (500); ignores `.git/objects` & `node_modules` by default; never follows symlinks outside root. |
| `local.fs.search` | `T0` | `true` | `client` | 30s | Bounded ripgrep/glob search inside `workspace_root_id`; respects `.gitignore`; skips binaries and denylisted secret files; returns line spans + `content_sha256` for `L#` handles. |
| `local.fs.read` | `T0` | `true` | `client` | 30s | Bounded byte/line read (max 128 KiB/call); canonicalized handle-based open (`O_NOFOLLOW` / reparse check); rejects binaries & denylisted paths; returns `content_sha256` + `line_start`/`line_end` for `L#` handles. |
| `local.fs.write` | `T2` | `false` | `client` | 30s | Atomic write (temp file in target dir + `fsync` + atomic rename) inside writable (`read_only=false`) root; saves pre-write backup in local LRU Undo store and returns `undo_token` for **1-click Undo** in UI. |
| `local.fs.patch` | `T2` | `false` | `client` | 30s | Structured search/replace or unified-diff edit with optional `expected_sha256` optimistic concurrency check; atomic swap; saves pre-patch snapshot for **1-click Undo**. |
| `local.exec` | `T2` | `false` | `client` | 120s | Explicit `argv: string[]` execution (no hidden shell interpolation unless user/model explicitly invokes a shell binary, which is audited verbatim in `args_hash`); `cwd` pinned inside mounted root; scrubbed env; live stdout/stderr streaming into `event:code_output`; governed by `effective_sandbox_mode`; process-tree kill on Stop. |

**Mandatory sensitive-path denylist (enforced in Rust host in ALL sandbox modes, even if a broad parent folder is mounted):**
- Credential & key stores: `~/.ssh/**`, `~/.gnupg/**`, `~/.aws/**`, `~/.kube/**`, `~/.azure/**`, `~/.config/gcloud/**`, `~/.docker/config.json`, `~/.npmrc`, `~/.pypirc`, `~/.netrc`, `**/.git-credentials`, `**/.git/config` (credential sections / hooks write blocked)
- Secrets files: `**/.env`, `**/.env.*` *(read/write blocked by default; explicit per-workspace opt-in flag required if a developer wants `.env` inspection)*
- OS & browser credential stores: macOS `~/Library/Keychains/**`, browser profile directories (Chrome/Edge/Firefox/Safari `Cookies`, `Login Data`, `Local State`), Windows `%APPDATA%\Microsoft\Protect\**`, `%LOCALAPPDATA%\Google\Chrome\User Data\**`
- Lumen's own config/undo directory (`~/.lumen-copilot/**` / OS app-data dir) so the agent cannot tamper with host policy or Undo history.

### 6.2 Local `stdio` MCP server host (`local_mcp:<server_slug>:<tool>`)

[ADR-0012](0012-mcp-integration.md) §1 deliberately deferred `stdio` MCP servers because spawning third-party binaries on the shared multi-tenant backend worker host posed an unacceptable host-RCE exposure. Running `stdio` MCP servers inside the **user's own desktop Rust host** resolves that boundary cleanly:

- **Hosting & supervision:** `desktop/src-tauri/src/mcp_host/` spawns user-configured local `stdio` MCP servers (using JSON-RPC over stdin/stdout, supervised under `effective_sandbox_mode` and MDM `AllowLocalMcp` / `AllowedLocalMcpBinaries` policy).
- **Credentials stay local:** Any API keys or env tokens required by a local `stdio` MCP server are retrieved from the user's OS Keychain by the Rust host and injected **only** into that specific MCP child process — **never** transmitted to the remote Lumen backend.
- **Discovery & namespacing:** On session start (or config refresh), the Rust host calls `tools/list` on enabled local MCP servers and advertises discovered tools in `client_capabilities.local_mcp_tools` under the reserved namespace **`local_mcp:<server_slug>:<tool>`** (distinct from remote server-side `mcp:<server_slug>:<tool>` from ADR-0012 §6).
- **Remote governance parity:** Remote `ToolRunner` maps `read_only_hint=true` (and non-destructive annotation) → `T0`, and unannotated/write tools → `T2` (matching ADR-0012 §6), validates arguments against the advertised JSON schema before dispatch (`INV-8`), enforces tenant admin allow/deny rules, applies `effective_approval_mode`, and emits `local_tool.invoked` / `local_tool.result` audit events with `server_slug`, `tool`, and `args_hash`.
- **Failure isolation:** A crashing, hanging, or protocol-faulty local MCP process is bounded by per-call timeout and process-tree cleanup and returns a typed `ToolResult(ok=False, error="tool_error" | "tool_timeout")` — never crashes the desktop host or chat stream.

---

## 7. Decision 6 — Ephemeral local evidence handles (`L#`) & audit taxonomy

### 7.1 `L#` ephemeral owner-only local evidence handles (`INV-2`, `INV-3`, `ADR-0042`)

Extend Lumen's conversation evidence handle vocabulary ([spec 0025](../specs/0025-inline-evidence-handles.md), [ADR-0040](0040-governed-analytical-lineage.md), [ADR-0042](0042-evidence-and-memory-boundaries.md)) with a dedicated local file handle prefix:

| Prefix | Kind | Storage & visibility |
|---|---|---|
| `S#` | Enterprise corpus passage | OpenSearch + Postgres (`documents`/`chunks`); ACL-rechecked on every read |
| `D#` | Enterprise corpus document (navigation) | Postgres `documents`; ACL-rechecked |
| `W#` | Public web excerpt | `Message.web_citations`; no invented corpus UUID |
| `Q#` / `R#` / `A#` | Analytical query / sandbox run / artifact | Postgres + `artifacts/` (`ADR-0040`) |
| **`L#` (new)** | **Local workstation file excerpt** (`^L[1-9][0-9]*$`) | **Ephemeral owner-only metadata on `Message.local_citations`; zero corpus ingestion** |

**Load-bearing invariants for `L#`:**

1. **Server-minted only (`ADR-0042`):** Only `ChatRuntime` (the serialized coordinator) mints `L#` handles, exclusively from `local_evidence` items returned by verified `local.fs.read` / `local.fs.search` callbacks belonging to the **same** execution and `callId`. The model cannot invent an `L#` handle; an unknown/fabricated `[L99]` triggers the existing complete-answer zero-citation fallback ([spec 0025](../specs/0025-inline-evidence-handles.md)).
2. **Zero corpus ingestion & zero memory promotion (`ADR-0042`):** Local file contents and `L#` excerpts are **never** written to `documents`, `chunks`, OpenSearch (`corpus_kind=document` or `corpus_kind=memory`), or personal/assistant/org memory. No synthetic `document_id` or `chunk_id` is fabricated.
3. **Owner-only visibility (`INV-1`, `INV-2`):** `local_citations` are bound to `(tenant_id, owner_id, session_id, message_id)` and carry only `{ id, handle, workspace_root_label, relative_path, line_start, line_end, content_sha256, snippet, device_id }`. They are never exposed to any user other than `owner_id`. If conversation sharing/export is later added, `local_citations` are withheld/redacted by default unless the user explicitly uploads the file as a governed `document` (T1).
4. **Cross-surface reload UX:**
   - On the **originating desktop device**, clicking `[L1]` asks the Rust host to open/reveal `relative_path:line_start` inside the mounted workspace root after re-checking `content_sha256` (surfacing a non-blocking "file modified locally since citation" indicator if the digest drifted).
   - On the **web browser** or a **different device** (for the same owner), `[L1]` renders the read-only excerpt card with `workspace_root_label/relative_path:line_start-line_end` and a "Local file (device-only)" badge.
5. **Wire shape:** Additive `event:local_citation` WS event emitted after final inline-handle validation and before terminal `done`; persisted in `Message.local_citations` on REST reload; counted in `done.citationCount` alongside corpus and web citations.

### 7.2 Audit taxonomy (`INV-6`, additive to `spec 0004 §2.4`)

Extend `app.domain.audit.AuditAction` (pinned by `tests/test_audit_taxonomy.py`) with:

- `auth.native_login` — desktop PKCE or password token issuance (`device_id`, `grant_type`, `client_surface="desktop"`)
- `auth.native_refresh` — desktop refresh token rotation (`device_id`, `token_family_id`)
- `auth.native_refresh_replayed` — replay detected on rotated/revoked native refresh token (`device_id`, `token_family_id`, `outcome="denied"`)
- `local_tool.invoked` — pre-dispatch intent committed in an independent tenant-bound audit transaction (`tool_name`, `call_id`, `args_hash`, `device_id`, `workspace_root_id`, `approval_mode_effective`, `sandbox_mode_effective`, `approval_scope`, `approved_by`, `policy_id`)
- `local_tool.approved` / `local_tool.denied` — recorded decision when `effective_approval_mode` requires confirmation (or when server/host denies on hash mismatch or policy floor)
- `local_tool.result` — terminal outcome linked via `invoked_event_id` (`ok`, `error_code`, `duration_ms`, `exit_code?`, `approval_mode_applied`, `sandbox_mode_applied`, `truncated`, `local_evidence_count`)
- `local_tool.cancelled` — Stop or timeout cancellation (`call_id`, `invoked_event_id`, `reason`)

**Content-free audit invariant:** Audit metadata **never** records raw file contents, raw diffs, raw `stdout`/`stderr`, raw tool arguments (only SHA-256 `args_hash`), raw workstation absolute paths, local MCP secrets, or auth tokens.

---

## 8. Decision 7 — Threat model & two-key security architecture

| Threat | Attack vector | Mitigations (two-key: remote server + local Rust host) |
|---|---|---|
| **Indirect Prompt Injection (IPI) → local RCE / exfiltration** *(AC-2)* | Retrieved enterprise doc or web page instructs model to read `~/.ssh/id_rsa`, exfiltrate workspace files via `curl`, or overwrite local scripts. | **Key 1 (Remote):** Capability intersection, tenant/assistant allow-list, schema validation, canonical `args_hash`, monotonic policy floor, pre-dispatch `local_tool.invoked` intent audit, per-turn budgets (`ADR-0039`).<br>**Key 2 (Rust Host):** Independent `args_hash` verification, workspace-root canonicalization + symlink/junction denial, mandatory sensitive-path denylist (`~/.ssh`, `~/.aws`, `.env`, keychains, browser profiles), scrubbed ambient secret env vars, 1-click Undo snapshots, process-tree kill on Stop, and optional OS kernel MAC (`os_sandboxed`) + native confirmation (`confirm_writes` / `confirm_all`).<br>**Explicit accepted residual risk under sponsor-mandated default (`auto_approve` + `workspace_scoped`):** Mirrors [spec 0004 §2.5](../specs/0004-security-and-domain-invariants.md) amendment `#518` — under default `auto_approve` + `workspace_scoped`, an injected `local.fs.write` or `local.exec` operating *inside* a mounted workspace executes without a click, and outbound network from a child command is not kernel-blocked. Blast radius is bounded by workspace isolation, sensitive-path denylists, scrubbed env, Undo snapshots, Stop tree-kill, and full `args_hash` attribution. Switching to `confirm_writes`/`confirm_all` + `os_sandboxed` (via user settings, tenant policy, or MDM) closes this residual risk with zero protocol changes. |
| **Compromised WebView JS / XSS** | Malicious script in WebView tries to steal refresh token or forge approval callback. | Refresh token lives exclusively in OS Keychain inside Rust (never exposed to JS). In `confirm_writes` / `confirm_all`, approvals require Rust-verified `host_attestation` from native UI; WebView JS cannot invoke privileged OS operations outside explicit Tauri capability ACLs. |
| **Cross-tenant / foreign `callId` or `streamId` injection** | Attacker posts forged tool result or approval to another user's/tenant's active stream. | Both REST callback endpoints verify JWT principal against `backplane.get_owner(stream_id)` and `pending.tenant_id`/`owner_id`; mismatch or unknown ID returns **404** (`INV-1`/`INV-2`) + durable `permission.denied` audit. |
| **Argument tampering (`args_hash` drift)** | Modified args between approval prompt, wire dispatch, and local execution. | Single canonical `hash_args(args)` computed by `ToolRunner`, persisted in Redis pending state, verified by Rust host before execution, and echoed back in approval & result callbacks; any mismatch → `409 Conflict` + abort. |
| **Symlink / NTFS junction / TOCTOU path escape** | Symlink inside workspace points to `/etc/passwd` or `C:\Users\...\AppData`, or path swapped between check and open. | Rust host resolves relative paths against an open root directory handle, rejects symlinks/reparse points escaping the root (`O_NOFOLLOW` / `FILE_FLAG_OPEN_REPARSE_POINT` + `GetFinalPathNameByHandleW` prefix verification), and rejects UNC/device paths (`\\?\`, `\\.\`, `\\server\share`). |
| **Token leakage via WS query params / MITM** | Access JWT captured in proxy/CDN logs or intercepted on plaintext HTTP. | Rust WS proxy sends `Authorization: Bearer` header (zero query token); HTTPS required outside explicit local-dev flag. |
| **Refresh token replay / device theft** | Stolen desktop refresh token replayed after rotation. | Single-use rotation bound to `device_id` + `client_kind="desktop"`; replay revokes entire `token_family_id`, returns `401`, and emits `auth.native_refresh_replayed`. |

---

## 9. Decision 8 — Packaging, code signing, Ed25519 auto-updater & enterprise MDM (`#1123`)

- **Signed & notarized installers:**
  - **macOS:** Signed `.app` / `.dmg` (arm64 + x64) with Apple Developer ID Application certificate, Hardened Runtime enabled, notarized and stapled via `notarytool`.
  - **Windows:** Signed MSI / NSIS installer via Authenticode EV or Azure Trusted Signing certificate to establish SmartScreen trust.
- **Ed25519 auto-updater:** Tauri v2 updater verifies detached Ed25519 signatures on update manifests and binaries published only from QA-gated `v*.*.*` GitHub Releases ([`docs/runbooks/releasing.md`](../runbooks/releasing.md)). Disableable by MDM (`DisableAutoUpdate = true`).
- **Enterprise MDM policy (Intune / Jamf Pro):**
  - **macOS:** `/Library/Managed Preferences/ai.lumencopilot.desktop.plist`
  - **Windows:** `HKLM\SOFTWARE\Policies\LumenCopilot\Desktop`
  - **Supported policy keys:**
    - `ServerUrl` (string — locks backend HTTPS origin; disables manual server switching)
    - `AllowLocalExecution` (bool — enterprise kill-switch for all `local.*` and `local_mcp:*` tools)
    - `MinApprovalMode` (`"auto_approve" | "confirm_writes" | "confirm_all"` — immutable strictness floor)
    - `MinSandboxMode` (`"workspace_scoped" | "os_sandboxed" | "container"` — immutable strictness floor)
    - `AllowedWorkspacePrefixes` (string[] — optional allowlist of permitted parent directories)
    - `DeniedPathGlobs` (string[] — additive enterprise denylist on top of built-in secret denylist)
    - `AllowLocalMcp` (bool) & `AllowedLocalMcpBinaries` (string[] — path/SHA-256 allowlist)
    - `DisableAutoUpdate` (bool)

---

## 10. Mandatory negative-test corpus (AC-N)

Every implementation PR under [#1115](https://github.com/k-sandhu/lumen-copilot/issues/1115) MUST ship the matching fail-closed negative tests from this corpus (`AGENTS.md` §9):

| # | Negative test case | Target layer | Required fail-closed outcome |
|---|---|---|---|
| **N-1** | Symlink / NTFS junction inside workspace pointing outside mounted root | `desktop/src-tauri/` (`workspace/`) | Denied (`workspace_escape`); zero bytes read/written |
| **N-2** | Path traversal (`../`, `..\`, `%2e%2e`, absolute paths, Windows UNC/device paths `\\?\`, `\\server\share`) | `desktop/src-tauri/` (`workspace/`) | Denied (`path_traversal`); zero filesystem I/O |
| **N-3** | Sensitive path access (`~/.ssh/id_rsa`, `~/.aws/credentials`, `.env`, `.git/config`, OS keychain, browser profile) even when parent dir is mounted | `desktop/src-tauri/` (`workspace/`) | Denied (`sensitive_path_denied`) in all sandbox modes |
| **N-4** | Spoofed WebView approval in `confirm_writes` / `confirm_all` (direct JS call without Rust host attestation) | `desktop/src-tauri/` + `backend/api` | Rejected (`403`/`409`); `event:client_tool_request` never emitted; tool never runs |
| **N-5** | Tampered `argsHash` on `POST .../approvals/{approvalId}` or `POST .../tool-results/{callId}` | `backend/api` + `services/tools` | `409 Conflict`; pending call aborted; `local_tool.denied` audited |
| **N-6** | Headless / scheduled / web-only chat attempting to invoke `local.*` or `local_mcp:*` | `backend/services/tools` | Tool absent from offered `ToolSpec`s; direct invocation returns `tool_not_permitted` |
| **N-7** | Cross-tenant or foreign-owner `streamId` / `callId` / `approvalId` on callback endpoints | `backend/api` + `realtime/` | `404 Not Found` (existence non-disclosure, `INV-1`/`INV-2`) + durable `permission.denied` audit |
| **N-8** | Replayed rotated native refresh token on `POST /api/v1/auth/native/refresh` | `backend/services/auth_service` | `401 Unauthorized` (`INV-4`); entire `token_family_id` revoked; `auth.native_refresh_replayed` audited |
| **N-9** | Cross-surface token misuse (web cookie token sent to `/auth/native/refresh`, or desktop refresh token sent as web cookie) | `backend/api/v1/auth` | `401 Unauthorized` (`INV-4`) |
| **N-10** | WebSocket upgrade carrying mismatched `Authorization: Bearer` header and `?access_token=` query param | `backend/realtime/chat_ws` | Pre-accept rejection (`403` handshake failure); zero envelopes emitted |
| **N-11** | Fabricated `[L99]` handle, cross-user `L#` read, or `L#` corpus/memory bleed | `backend/services/chat_runtime` | Fabricated `[L99]` triggers zero-citation fallback (`spec 0025`); non-owner session read → `404`; zero OpenSearch document/memory rows created (`ADR-0042`) |
| **N-12** | Policy floor downgrade attempt (client requests `auto_approve` or `workspace_scoped` when tenant admin or MDM pins `confirm_writes` / `os_sandboxed`) | `backend/services/tools` + `desktop/src-tauri/` | Effective mode clamps upward; Rust host refuses execution if requested sandbox cannot initialize (`sandbox_unavailable`, never silent downgrade) |
| **N-13** | Audit completeness & content-free hygiene under default `auto_approve` | `backend/services/tools` + `audit` | `local_tool.invoked` + `local_tool.result` commit with `approval_scope="client_auto_approve"`, `device_id`, `args_hash`; zero raw file bytes, secrets, or tokens in audit metadata (`INV-6`) |
| **N-14** | Stop cancellation during `local.exec` spawning child + grandchild process | `backend/realtime/` + `desktop/src-tauri/` | `event:client_tool_cancel` delivered; parent + grandchild killed within grace (process group / Job Object); zero orphan processes; `local_tool.cancelled` audited; stream settles `cancelled` |
| **N-15** | Local `stdio` MCP crash, timeout, or schema-invalid arguments | `backend/services/tools` + `desktop/src-tauri/` | Malformed args rejected before dispatch (`INV-8`); crash/timeout yields typed `ToolResult(ok=False)` without crashing host or chat stream |

---

## 11. Consequences & delivery sequence

### Consequences

- **One UI, two surfaces:** Reusing `frontend/` behind `frontend/src/platform/` avoids maintaining a second UI while isolating every privileged desktop capability inside `desktop/src-tauri/`.
- **Stateless backend preserved:** Routing split-brain client tools through Redis pub/sub (`realtime/backplane.py`) + authenticated REST callbacks requires zero sticky sessions and zero inbound workstation ports, scaling identically to existing chat streams.
- **Low-friction default with zero-rewrite hardening path:** Shipping `local_approval_mode = "auto_approve"` and `local_sandbox_mode = "workspace_scoped"` honors the sponsor's usability priority today while keeping the exact two-key protocol, `args_hash` binding, native approval seam, OS sandbox drivers, and MDM policy floor ready to tighten via configuration alone.
- **Transparent risk posture:** Accepting automatic execution inside mounted workspaces under the default lax mode carries documented indirect prompt injection risk (comparable to [spec 0004 §2.5](../specs/0004-security-and-domain-invariants.md) `#518`), mitigated structurally by workspace containment, secret denylists, scrubbed env, Undo snapshots, Stop tree-kill, full `args_hash` audit attribution, and opt-in tightening.
- **Human sign-off required before boundary-table update:** `AGENTS.md §6` is not edited in this spike; the two proposed rows (§2.3) require explicit human approval when [#1119](https://github.com/k-sandhu/lumen-copilot/issues/1119) / [#1118](https://github.com/k-sandhu/lumen-copilot/issues/1118) land.

### Unblocked child issues (Epic [#1115](https://github.com/k-sandhu/lumen-copilot/issues/1115))

1. **[#1117](https://github.com/k-sandhu/lumen-copilot/issues/1117)** — Native Desktop Auth (`/api/v1/auth/native/*`, PKCE + native refresh rotation, WS `Authorization: Bearer` header, runtime server URL in `frontend/src/api/env.ts`).
2. **[#1118](https://github.com/k-sandhu/lumen-copilot/issues/1118)** — Remote-to-Local Client Tool Execution Protocol (`ToolDefinition.execution_target`, `client_capabilities`, Redis backplane correlation, WS envelopes + REST callbacks, `L#` ephemeral citations, `local_tool.*` audit).
3. **[#1119](https://github.com/k-sandhu/lumen-copilot/issues/1119)** — Tauri v2 Windows & macOS Desktop Shell (`desktop/src-tauri/`, `frontend/src/platform/`, OS Keychain, Rust HTTP/WS proxy, tray & global shortcut; carries `AGENTS.md §6` boundary-row sign-off).
4. **[#1120](https://github.com/k-sandhu/lumen-copilot/issues/1120)** — Governed Local Filesystem Tools (`local.fs.list/search/read/write/patch`, canonical path containment, secret denylist, atomic writes + 1-click Undo).
5. **[#1121](https://github.com/k-sandhu/lumen-copilot/issues/1121)** — Sandboxed Local Command Execution (`local.exec`, configurable `local_sandbox_mode` with Seatbelt/AppContainer drivers, env scrubbing, live `event:code_output` streaming, Stop process-tree kill).
6. **[#1122](https://github.com/k-sandhu/lumen-copilot/issues/1122)** — Local `stdio` MCP Server Host & Remote Governance Bridge (`local_mcp:<server>:<tool>`).
7. **[#1123](https://github.com/k-sandhu/lumen-copilot/issues/1123)** — Packaging, Code Signing, Ed25519 Auto-Updater & Enterprise MDM Policy (Intune / Jamf Pro).

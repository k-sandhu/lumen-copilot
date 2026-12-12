# 44. Configurable Approval Posture & Unified Interactive HITL Approval Protocol

- **Status:** Accepted *(sponsor-committed in session, 2026-12-12; closes spike [#1114](https://github.com/k-sandhu/lumen-copilot/issues/1114))*
- **Date:** 2026-12-12
- **Tracking issue:** [#1114](https://github.com/k-sandhu/lumen-copilot/issues/1114)
- **Unblocks:** [#501](https://github.com/k-sandhu/lumen-copilot/issues/501) (interactive T2 approval), [#1118](https://github.com/k-sandhu/lumen-copilot/issues/1118) (remote-to-local desktop client tool execution), [#297](https://github.com/k-sandhu/lumen-copilot/issues/297) (Actions & Approvals v1)
- **Related:** [spec 0004](../specs/0004-security-and-domain-invariants.md) (§2.4 audit taxonomy, §2.5 read-before-write / INV-7), [spec 0028](../specs/0028-cancellation-lifecycle.md) (Stop cancellation & shared budgets), [ADR-0003](0003-application-stack.md), [ADR-0004](0004-architecture-boundaries-and-adapters.md), [ADR-0006](0006-contract-first-parallel-implementation.md), [ADR-0011](0011-assistant-and-agent-runtime.md), [ADR-0015](0015-scheduling-and-headless-runs.md), [ADR-0016](0016-context-engine-and-cache-first-prompting.md), [ADR-0020](0020-reusable-root-sandbox-sessions.md), [ADR-0034](0034-portable-managed-kubernetes.md), [ADR-0039](0039-task-planning-and-single-lane-workers.md)
- **Deliverable:** This ADR only (including frozen contract drafts and negative-test matrix) — no product code or migrations.

---

## 1. Context

Today Lumen Copilot enforces the policy half of `INV-7` (read-before-write, [spec 0004](../specs/0004-security-and-domain-invariants.md) §2.5) through `ToolRunner` ([runner.py](../../backend/app/services/tools/runner.py)) and `PolicyApprovalGate` ([gate.py](../../backend/app/services/tools/gate.py)), but has **no interactive human-in-the-loop (HITL) approval mechanism**:

1. **Broken middle ground (`#500` / `#501`).** When a tenant admin enables a T2 tool (e.g. `run_python` or an external write MCP tool) and leaves `requires_approval=true`, `PolicyApprovalGate` permanently refuses every call with `approval_required_unavailable`. The only way to run T2 tools today is tenant-wide pre-approval (`enabled=true, requires_approval=false`, amended in `#518`), with no per-invocation review option.
2. **Three converging surfaces need one protocol.** Three upcoming workstreams require tool/action approval semantics:
   - **In-turn Web chat T2/T1 approvals (`#501`)** — pausing mid-turn for an interactive human decision.
   - **Native Desktop local execution (`#1118`)** — governing `execution_target="client"` tools (`local.read`, `local.write`, `local.exec`) on the user's machine.
   - **Actions & Approvals Engine / Inbox (`#297`)** — durable approval requests, audit transitions, and eventual asynchronous inbox review.
   Building separate approval state machines or transports for these three surfaces would fork governance and fracture `INV-6`/`INV-7`.
3. **Explicit Sponsor Directive (Precedence #1 per `AGENTS.md` §4, recorded 2026-12-12):**
   > *"We want to keep the approvals to a minimum by default. For now, you can mark everything as either auto-approve or to their most lax setting, although at a later time through parameters or user-selectable options we can change to less permissive systems."*

We therefore need **one unified approval protocol** that:
- Defaults to **minimum friction (`auto_approve`)** today while keeping **100% of `INV-1` tenancy isolation, `INV-2` permission boundaries, `INV-6` durable pre-dispatch auditability, and explicit tool kill-switches** intact.
- Provides a **first-class, parameter-driven tightening dial (`approval_mode`)** at deployment, tenant, and user/session levels so operators, tenant admins, or individual users can switch immediately to interactive per-invocation approval (`confirm_writes` or `confirm_all`) without code changes.
- Specifies the complete **unified interactive HITL state machine, Redis correlated pause/resume transport, wire contract, audit taxonomy, and fail-closed negative-test suite** so `#501`, `#1118`, and `#297` build on one rock-solid foundation.

---

## 2. Decision — Configurable Approval Posture (`approval_mode`)

### 2.1 The three posture modes

Introduce a single domain enum `ApprovalMode` (ordered strictly by restrictiveness):

| Rank | `approval_mode` | Posture | Behavior |
|---:|---|---|---|
| `0` | **`auto_approve`** *(DEFAULT)* | Minimum friction (sponsor directive) | Enabled **T1** and **T2** server tools (e.g. `write_file`, `run_python`, enabled MCP T2 tools) and enabled **local desktop actions** (`local.read`, `local.write`, `local.exec`) **auto-approve without an interactive prompt**, recording an explicit `approval_scope="policy_auto_approve"` audit trail (`INV-6`). |
| `1` | **`confirm_writes`** | Balanced enterprise (opt-in) | **Interactive per-invocation human approval** required for all **T2+** server/external writes (`run_python`, MCP T2 writes, outbound actions) and mutating/executing local desktop actions (`local.write`, `local.exec`). **T0** reads, **T1** internal writes (`write_file`), and `local.read` run without interactive pause unless narrowed by assistant autonomy (`act_with_approval`) or an explicit per-tool `requires_approval=true` override. |
| `2` | **`confirm_all`** | Strictest regulated (opt-in) | **Interactive per-invocation human approval** required for **all** side-effecting server tools (**T1**, **T2**, **T3**) and **all** local desktop tools (`local.read`, `local.write`, `local.exec`). Only **T0** server read-only tools execute without human confirmation. |

> **T3 boundary (preserved from spec 0004 §2.5):** No T3 (destructive / irreversible external, e.g. bulk external delete or source-permission mutation) tool ships today. Even when `approval_mode="auto_approve"`, **T3 tools are never silently auto-approved** — any future T3 tool requires interactive per-invocation approval (`user_interactive`) plus explicit confirmation unless a separate ADR explicitly widens T3 admission.

### 2.2 Cascading narrowing-only hierarchy

`approval_mode` is configurable at four cascading scopes, combined strictly via a **narrowing-only lattice** (`max_strictness` over the numeric ranks `0 < 1 < 2`):

```text
effective_approval_mode = max_strictness(
    deployment_mode,        # core/config.py: APPROVAL_MODE (default: "auto_approve")
    tenant_mode,            # tenants.approval_mode (nullable => inherit deployment)
    assistant_floor,        # act_with_approval => at least confirm_writes on T1/T2
    user_mode,              # user_preferences.approval_mode (nullable => inherit)
    session_or_turn_mode,   # optional per-session / SendMessageRequest.approval_mode
)
```

**Hard narrowing rules:**
1. **Default state (zero friction today):** `APPROVAL_MODE=auto_approve`, `tenant_mode=None`, `user_mode=None`, `session_or_turn_mode=None` ⇒ `effective_approval_mode = auto_approve`.
2. **A lower scope can ONLY tighten, never loosen.** If a regulated deployment sets `APPROVAL_MODE=confirm_writes`, a tenant admin attempting to PATCH `approval_mode="auto_approve"` receives **`422 Unprocessable Entity`** (`code="approval_mode_less_restrictive_than_floor"`), and a user/session parameter requesting `auto_approve` is rejected (`422`) or fails closed at the boundary. Similarly, a user cannot loosen a tenant admin's `confirm_all` setting.
3. **Hard governance controls are NEVER bypassed by `approval_mode`:**
   - **`tenant_tool_policy.enabled = false`** ALWAYS refuses (`tool_policy_disabled`) even under `auto_approve`.
   - **Per-run tool allow-list (`ToolRunner._allowed`)** ALWAYS refuses off-list tools (`tool_not_permitted`).
   - **Assistant autonomy `suggest` / `draft`** ALWAYS refuses side-effecting writes (`autonomy_denied`, ADR-0011 §3) — an assistant configured only to draft never gains write authority from `auto_approve`.
   - **Deployment kill-switches** (e.g. `SANDBOX_ENABLED=false`) ALWAYS refuse regardless of `approval_mode`.
   - **Tenancy (`INV-1`) and retrieval ACLs (`INV-2`)** are completely orthogonal and unchanged.

### 2.3 Complete tool-admission matrix

For any tool that has already passed registry resolution, per-run allow-list, argument validation, `enabled != false`, and autonomy (`!= suggest/draft`):

| Tool category | `auto_approve` (default) | `confirm_writes` | `confirm_all` |
|---|---|---|---|
| **T0 server read-only** (`search_passages`, `read_document`, `web_search`, etc.) | Allow (no approval record) | Allow (no approval record) | Allow (no approval record) |
| **T1 server reversible write** (`write_file`, etc.) | Auto-approve (`policy_auto_approve` if gated, else T1 allow) | Allow unless `act_with_approval` or per-tool `requires_approval=true` → **Interactive HITL** | **Interactive HITL** (`user_interactive`) |
| **T2 server / external write** (`run_python`, MCP T2 writes, outbound actions) | **Auto-approve** (`policy_auto_approve`, durable pre-dispatch `tool.invoked`) | **Interactive HITL** (`user_interactive`) — unless explicit admin `tenant_preapproval` row (`enabled=true, requires_approval=false`) is permitted by tenant policy | **Interactive HITL** (`user_interactive`) — overrides `tenant_preapproval` |
| **T3 destructive / irreversible external** *(none shipped)* | **Interactive HITL + confirm** (never auto-approved) | **Interactive HITL + confirm** | **Interactive HITL + confirm** |
| **Desktop `local.read`** (`execution_target="client"`, T0/local) | **Auto-approve** (`policy_auto_approve`) | Allow within user-granted local workspace roots | **Interactive HITL** (`user_interactive`) |
| **Desktop `local.write` / `local.exec`** (`execution_target="client"`, T2/local) | **Auto-approve** (`policy_auto_approve`, durable pre-dispatch `tool.invoked`) | **Interactive HITL** (`user_interactive`) | **Interactive HITL** (`user_interactive`) |

*Interaction with `#518` `tenant_tool_policy` rows:*
- Under **`auto_approve`**: If no `tenant_tool_policy` override row exists for an allowed T2 or local tool, or if an override row has `enabled=true`, the gate resolves to `ApprovalDecision.allow(ApprovalRecord(scope="policy_auto_approve", ...))`. Only an explicit `enabled=false` row refuses (`tool_policy_disabled`).
- Under **`confirm_writes`**: Absent override row for T2+ falls back to `requires_approval=true` ⇒ **Interactive HITL** (replacing `#500`'s permanent refusal whenever an interactive surface is attached). An explicit admin pre-approval row (`enabled=true, requires_approval=false`) continues to honor `#518` `tenant_preapproval` for server T2 tools; local `local.write`/`local.exec` still require interactive confirmation unless explicitly pre-approved.
- Under **`confirm_all`**: Every T1/T2/T3 and local tool requires **`user_interactive`** regardless of `tenant_tool_policy.requires_approval`.

---

## 3. Decision — Unified Interactive HITL State Machine & Data Model (AC-1)

When effective `approval_mode` requires human approval (i.e. `confirm_writes` or `confirm_all`, or T3), every surface (Web chat `#501`, Desktop native dialogs `#1118`, and `#297` Inbox) shares **one relational state machine** in `backend/app/db/`.

### 3.1 State machine

```mermaid
stateDiagram-v2
    [*] --> pending: Gate inserts row + emits event:approval_request
    pending --> approved: Owner POST approve (args_hash match, before expires_at)
    pending --> denied: Owner POST deny
    pending --> expired: TTL elapsed (now >= expires_at)
    pending --> cancelled: Stop (spec 0028) or producer abort

    approved --> [*]: Single-use consumed_at stamped -> durable tool.invoked -> execute
    denied --> [*]: ToolResult(ok=False, approval_denied)
    expired --> [*]: ToolResult(ok=False, approval_denied)
    cancelled --> [*]: Stream settles as cancelled (spec 0028)
```

**State machine invariants:**
1. **Exactly four mutually exclusive terminal states:** `approved`, `denied`, `expired`, `cancelled`. Once a row leaves `pending`, no transition out of any terminal state is permitted (attempting to decide a non-`pending` row returns **`409 Conflict`**, INV-8).
2. **Single-use consumption (`consumed_at`):**
   - A REST `approve` transitions `status: pending → approved` atomically (`UPDATE action_approvals SET status='approved', decided_by=:actor, decided_at=now(), decision_reason=:reason WHERE id=:id AND tenant_id=:tenant AND status='pending' AND expires_at > now() RETURNING *`).
   - Before dispatching the tool handler, the producer atomically claims execution once (`UPDATE action_approvals SET consumed_at=now() WHERE id=:id AND tenant_id=:tenant AND status='approved' AND consumed_at IS NULL AND args_hash=:args_hash RETURNING *`).
   - Consequently, an `approval_id` can authorize **at most one** tool invocation, even under HTTP retries, Redis redelivery, or concurrent race conditions.
3. **Canonical `args_hash` binding (`INV-7`):**
   - Computed **once** in `ToolRunner._run_governed` using `hash_args(normalized_arguments)` (SHA-256 hex over sorted-key canonical JSON after `legacy_arguments` + `validate_arguments`).
   - Persisted on `action_approvals.args_hash` and sent to the client inside `event:approval_request.data.argsHash`.
   - The client MUST echo `args_hash` in `POST /api/v1/chat/streams/{streamId}/approvals/{approvalId}`. The endpoint compares the submitted `args_hash` against `action_approvals.args_hash` using constant-time comparison; any mismatch returns **`409 Conflict` (`code="approval_args_mismatch"`)**, leaves the row unapproved, and emits a durable `tool.approval_denied` audit event.
   - Before dispatch, `ToolRunner` independently re-verifies `granted.arguments_hash == args_hash` (extending the existing `#518` guard in `runner.py:584-603`), so a mutated payload or mismatched record can never execute.
4. **TTL bounds:**
   - **In-turn interactive TTL:** `APPROVAL_INTERACTIVE_TTL_SECONDS` (default **`300` seconds / 5 minutes**, valid range `30..900` s).
   - **Wall-clock clamping (`spec 0028`):** The effective expiry of an in-turn approval is `min(now + APPROVAL_INTERACTIVE_TTL_SECONDS, answer_wall_clock_deadline - cleanup_margin)`. An approval wait can never outlive the stream's wall-clock budget or Redis owner binding (`_OWNER_TTL_SECONDS = 900`, already extended to cover `CHAT_ANSWER_WALL_CLOCK_SECONDS + margins` per `spec 0028`).
   - **Budget accounting while paused:** Waiting for human approval consumes **0 model calls, 0 tokens, and $0 billed cost**. On expiry, the producer performs a conditional `pending → expired` update (so a decision arriving at the exact boundary has exactly one winner), publishes `event:approval_resolved(status="expired")`, audits `tool.approval_denied(denied_reason="approval_expired")`, and returns `ToolResult.failure(..., error="approval_denied", denied_reason="approval_expired")` so the model can inform the user gracefully.
   - **Phase 2 (`#297`) Inbox TTL:** Out-of-band `delivery_mode="inbox"` rows support longer admin-configured TTLs (default 24 h, max 7 d) because no API worker coroutine is parked waiting on them.

### 3.2 Relational schema (`action_approvals`)

One tenant-scoped table owned by `backend/app/db/`, subject to the same fail-closed RLS policy (`0059_rls_sentinel` `app.tenant_id` GUC guard, `ENABLE + FORCE ROW LEVEL SECURITY`) as every tenant-scoped table ([spec 0004](../specs/0004-security-and-domain-invariants.md) §2.1):

| Column | Type | Constraints / Notes |
|---|---|---|
| `id` | `uuid` | PK (`approval_id`) |
| `tenant_id` | `uuid` | `NOT NULL`, FK → `tenants.id`, indexed (**INV-1**) |
| `owner_id` | `uuid` | `NOT NULL`, FK → `users.id` — the invoking principal; only this owner may decide in Phase 1 (**INV-2**) |
| `stream_id` | `text` | `NULL` for Phase 2 inbox-only approvals; `NOT NULL` for `delivery_mode='in_turn'`, indexed |
| `session_id` | `uuid` | `NULL`, FK → `chat_sessions.id` |
| `message_id` | `uuid` | `NULL` — pre-minted assistant message id |
| `run_id` | `uuid` | `NULL`, FK → `runs.id` — populated in Phase 2 (`#297`) for escalated headless runs |
| `call_id` | `text` | `NOT NULL` — model tool call id (`ToolCall.id`) |
| `tool_invocation_id` | `uuid` | `NOT NULL` — pre-allocated runner invocation id (`runner.py:413`) |
| `tool_name` | `text` | `NOT NULL` |
| `risk_tier` | `text` | `NOT NULL`, CHECK `IN ('T1', 'T2', 'T3')` |
| `execution_target` | `text` | `NOT NULL`, CHECK `IN ('server', 'client')` (bridges `#1118`) |
| `delivery_mode` | `text` | `NOT NULL`, CHECK `IN ('in_turn', 'inbox')`, default `'in_turn'` (bridges `#297`) |
| `approval_mode` | `text` | `NOT NULL`, CHECK `IN ('auto_approve', 'confirm_writes', 'confirm_all')` |
| `args_hash` | `text` | `NOT NULL`, CHECK `char_length(args_hash) = 64` (canonical SHA-256 hex) |
| `summary` | `text` | `NOT NULL` — bounded human-readable action preview (never raw secrets) |
| `status` | `text` | `NOT NULL`, CHECK `IN ('pending', 'approved', 'denied', 'expired', 'cancelled')` |
| `decided_by` | `uuid` | `NULL`, FK → `users.id` (`ON DELETE SET NULL`) |
| `decided_at` | `timestamptz` | `NULL` |
| `decision_reason` | `text` | `NULL` (bounded ≤ 500 chars) |
| `consumed_at` | `timestamptz` | `NULL` — stamped atomically once by `ToolRunner` before dispatch |
| `expires_at` | `timestamptz` | `NOT NULL` |
| `created_at` | `timestamptz` | `NOT NULL`, default `now()` |

**Indexes:** `(tenant_id, stream_id, status)`, `(tenant_id, owner_id, status, created_at DESC)` (serves `#297` Phase 2 inbox queries directly with zero schema rewrite), and `UNIQUE (tenant_id, tool_invocation_id)` (guarantees at most one approval record per tool invocation).

---

## 4. Decision — Pause/Resume Transport & Multi-Surface Protocol (AC-2)

### 4.1 Transport evaluation: Redis correlated pause/resume vs. turn-boundary `ask_user`

Issue `#501` originally suggested evaluating whether to reuse `spec 0006`'s turn-ending `ask_user` pattern vs. introducing in-turn pause/resume. We evaluated both against `#501`, `#1118` (Desktop local execution), `#297`, `spec 0028` (Stop), and `ADR-0034` (K8s multi-replica):

| Criterion | **Option A: In-Turn Redis Correlated Wait/Resume** *(SELECTED)* | **Option B: Turn-Boundary `ask_user` Continuation** *(REJECTED for tool approvals)* |
|---|---|---|
| **Multi-step agent loop continuity** | Preserves exact conversation turns, LLM prompt-cache prefix (`ADR-0016`), pending sibling tool calls, and reusable sandbox session state (`ADR-0020`). | Tears down the entire turn on every tool approval; forces a brand-new user message + LLM call to re-hydrate context and re-emit or replay the tool call. |
| **Desktop native dialogs (`#1118`)** | Seamless: Desktop receives `event:approval_request`, displays native modal, POSTs decision, receives `event:client_tool_request` in the same stream. | Unusable for multi-step local coding/file workflows — every `local.write` or `local.exec` would end the chat turn and pollute conversation history with synthetic "Approved" user messages. |
| **Tamper-proof `args_hash` execution** | Exact in-memory normalized `call.arguments` stay frozen in the parked `ToolRunner` coroutine; model is never re-invoked between approval and execution. | Re-entering via a new turn risks model drift or requires building a separate durable turn-continuation serializer anyway — more complexity than Redis wait/resume. |
| **K8s multi-replica (`ADR-0034`)** | Any replica serves `POST /api/v1/chat/streams/{streamId}/approvals/{approvalId}`; writes Postgres + publishes Redis wake-up via `realtime/backplane.py` (exact same pattern as `signal_cancel`). | Works across replicas via DB, but still breaks UX and prompt caching. |
| **`spec 0028` Stop cancellation** | Native: producer races `wait_approval_decision` against `wait_cancel` (`FIRST_COMPLETED`); Stop cancels the pending approval and settles cleanly as `cancelled`. | Ambiguous: stream already ended with `done(finishReason="ask_user")`, so Stop cannot cancel a pending approval. |
| **Inbound WebSocket messages** | **None.** WS remains strictly server→client (`ADR-0003 §8`); decisions use authenticated REST. | None. |
| **Phase 2 `#297` Inbox compatibility** | Same `action_approvals` table & decision service; Phase 2 simply adds `delivery_mode="inbox"` without parking a producer coroutine. | Diverges into an ad-hoc chat-message hack incompatible with an async inbox. |

**Decision:** Adopt **Option A — In-Turn Correlated Pause/Resume over the existing Redis Backplane** for interactive tool approvals (`#501` & Desktop `#1118`), retaining `ask_user` (`spec 0006`) exclusively for model-authored clarifying prose questions.

### 4.2 End-to-end correlated flow (Multi-Replica K8s, Web & Desktop)

```mermaid
sequenceDiagram
    autonumber
    participant Client as Web UI / Desktop App
    participant API_B as API Replica B (REST)
    participant PG as PostgreSQL (RLS)
    participant Redis as Redis Backplane (realtime/)
    participant API_A as API Replica A (ToolRunner)

    Note over API_A: Normalize args -> canonical args_hash; approval_mode requires HITL
    API_A->>PG: INSERT action_approvals (pending, args_hash, expires_at) + tool.approval_requested
    API_A->>Redis: subscribe chat:approval-decision:{approvalId} (armed) + publish event:approval_request
    Redis-->>Client: WS event:approval_request (approvalId, tool, args, argsHash, expiresAt)
    Note over API_A: Await FIRST_COMPLETED(wait_decision, wait_cancel, sleep(ttl))

    alt User clicks Approve or Deny (Web card or Desktop native dialog)
        Client->>API_B: POST /api/v1/chat/streams/{streamId}/approvals/{approvalId} (decision, args_hash)
        API_B->>PG: Verify owner/tenant (else 404) & args_hash (else 409); atomic UPDATE + durable audit
        API_B->>Redis: MULTI SETEX + PUBLISH chat:approval-decision:{approvalId}
        API_B-->>Client: 200 OK (approval_id, stream_id, status, decided_at)
        Redis-->>API_A: Wake wait_approval_decision
        API_A->>Redis: publish event:approval_resolved (approvalId, status)
        Redis-->>Client: WS event:approval_resolved
        alt Approved
            API_A->>PG: Atomic UPDATE consumed_at WHERE status='approved' AND consumed_at IS NULL AND args_hash=:h
            API_A->>PG: Durable pre-dispatch tool.invoked (scope=user_interactive, approval_id, approved_by)
            Note over API_A: Execute server handler OR dispatch event:client_tool_request (#1118)
            API_A->>PG: Correlated tool.result + tool_invocations
        else Denied
            Note over API_A: ToolRunner returns ToolResult(ok=False, error=approval_denied)
        end
    else User clicks Stop (spec 0028)
        Client->>API_B: POST /api/v1/chat/streams/{streamId}/cancel
        API_B->>Redis: signal_cancel(streamId)
        Redis-->>API_A: Wake wait_cancel
        API_A->>PG: Atomic UPDATE pending -> cancelled + durable tool.approval_denied
        API_A->>Redis: publish event:approval_resolved (status=cancelled)
        Note over API_A: Standard spec 0028 cancelled settlement (answer.cancelled + cancelled terminal)
    else TTL Expires
        Note over API_A: sleep(ttl) completes first
        API_A->>PG: Atomic UPDATE pending -> expired + durable tool.approval_denied
        API_A->>Redis: publish event:approval_resolved (status=expired)
        Note over API_A: ToolRunner returns ToolResult(ok=False, error=approval_denied, approval_expired)
    end
```

### 4.3 Redis backplane contract (`backend/app/realtime/backplane.py`)

All Redis I/O remains strictly inside `backend/app/realtime/` ([ADR-0004](0004-architecture-boundaries-and-adapters.md)). Mirroring the proven `#574`/`#859` `signal_cancel` / `wait_cancel` design:

- **Key & channel namespace:** `_APPROVAL_DECISION_PREFIX = "chat:approval-decision:"` → key/channel `chat:approval-decision:{approval_id}`.
- **Atomic durable publish (`publish_approval_decision`):** Uses a `MULTI/EXEC` pipeline (`transaction=True`) to `SET` the JSON signal `{status, approval_id, decided_by, args_hash, reason, decided_at}` with `EX = max(ttl_remaining + 60, 120)` and `PUBLISH` the same payload on the same channel. Because the durable key is written before/atomically with `PUBLISH`, a decision that lands while the producer is subscribing is never lost.
- **Race-free waiter (`wait_approval_decision`):**
  1. `SUBSCRIBE` to `chat:approval-decision:{approval_id}` and await Redis subscribe confirmation (`_await_subscribe_confirmed`).
  2. Read durable key (`GET chat:approval-decision:{approval_id}`); if already present, return immediately.
  3. Signal optional `armed` `asyncio.Event`, then await the first pub/sub message up to `timeout_seconds`.
  4. Always clean up the dedicated pub/sub handle via `_close_subscriber` under `cleanup_grace_seconds` (`shield=True`).
- **Authoritative Postgres reconciliation:** Redis is a **low-latency wake-up channel, never the security authority**. Even after waking from Redis, the producer performs the authoritative single-use PostgreSQL `UPDATE ... WHERE status='approved' AND consumed_at IS NULL AND args_hash=:h`. If the Redis pub/sub connection drops mid-wait, the producer falls back to polling PostgreSQL at a bounded interval (e.g., 2 s) until decision, cancel, or TTL expiry — failing closed if the database itself is unreachable.
- **`InMemoryBackplane` parity:** Implements the exact same three methods (`publish_approval_decision`, `get_approval_decision`, `wait_approval_decision`) via per-`approval_id` `asyncio.Event`s so the entire offline test suite exercises real pause/resume/cancel/expiry races without a live Redis server.

### 4.4 Compatibility proofs

1. **WebSocket disconnect & reconnect (`spec 0028`):**
   - Plain WS disconnect drops **only** the subscription — it NEVER cancels or denies a pending approval.
   - Because `event:approval_request` and `event:approval_resolved` flow through `Backplane.publish`, both land in `chat:stream-replay:{stream_id}`. A reconnecting browser tab or Desktop app drains replay: if it sees an `approval_request` without a matching `approval_resolved` (and `now < expiresAt`), it re-renders the active approval card/dialog immediately.
2. **Stop cancellation (`spec 0028`):**
   - While awaiting approval, the producer runs `asyncio.wait([decision_task, cancel_task], timeout=ttl_remaining, return_when=FIRST_COMPLETED)`.
   - If `cancel_task` fires first, the producer cancels `decision_task`, executes conditional `UPDATE action_approvals SET status='cancelled' WHERE status='pending'`, emits durable `tool.approval_denied(denied_reason="approval_cancelled")`, publishes `event:approval_resolved(status="cancelled")`, and unwinds into the standard `spec 0028` cancellation settlement (`answer.cancelled` + `cancelled` terminal).
   - If a user POSTs `approve` *after* Stop won, the conditional DB update affects 0 rows and returns `409 Conflict` (`approval_already_decided`).
3. **Kubernetes multi-replica (`ADR-0034`):**
   - No sticky sessions are required. API Replica A can hold the paused chat stream producer while API Replica B serves `POST /api/v1/chat/streams/{streamId}/approvals/{approvalId}` and API Replica C serves the WS subscriber.
   - During pod rolling drain (SIGTERM), `API` shutdown grace cancels the producer task; the producer transitions any `pending` approval to `cancelled` (or lets TTL expire if killed hard), never leaving a phantom approved execution.
4. **Native Desktop dialogs (`#1118`):**
   - Desktop registers local capabilities (`local.read`, `local.write`, `local.exec`) with `execution_target="client"`.
   - Under default **`auto_approve`**: `ToolRunner` skips interactive wait, commits durable `tool.invoked` with `approval_scope="policy_auto_approve"`, and immediately emits `event:client_tool_request` (`#1118`). Zero popups.
   - Under **`confirm_writes` / `confirm_all`**: `ToolRunner` emits `event:approval_request` (with `executionTarget="client"` and structured `preview` showing target file path / unified diff / exact shell command). Desktop intercepts `event:approval_request`, renders its native OS/Tauri confirmation dialog, and POSTs the decision to `/api/v1/chat/streams/{streamId}/approvals/{approvalId}` with `args_hash`. Only after approval commits does `ToolRunner` emit `event:client_tool_request` to execute locally.
   - **Defense-in-depth on Desktop:** The Desktop client MUST also refuse to execute any `event:client_tool_request` for a tool whose local user-selected posture is stricter than the server's (local client narrowing mirrors server narrowing).
5. **Headless / scheduled runs (`ADR-0015`) & Single-lane workers (`ADR-0039`):**
   - Headless Celery runs and single-lane subagent workers have **no interactive human stream** (`stream_is_interactive=False`).
   - Under default **`auto_approve`**: enabled T1/T2 server tools permitted by the assistant allow-list and tenant policy execute with `approval_scope="policy_auto_approve"` (note: `execution_target="client"` tools are still structurally excluded from headless runs and subagents per `#1118`).
   - Under **`confirm_writes` / `confirm_all`** (when interactive approval is required): `InteractiveApprovalGate` NEVER parks a Celery worker or emits an unanswered request — it **fails closed immediately** with `ApprovalDecision.deny("approval_headless_unavailable", ...)`, which `domain/escalation` (`ADR-0015 §6`) classifies into run status **`escalated`** so the owner is notified in the run inbox.
6. **Relationship to `#297` (Actions & Approvals v1 — Phase 1 → Phase 2):**
   - **Phase 1 (`#501` + `#1118`):** Ships `action_approvals`, `ApprovalService`, `CompositeApprovalGate` (`auto_approve` / `tenant_preapproval` / `user_interactive`), Redis in-turn correlation (`delivery_mode="in_turn"`), inline Web card, and Desktop native dialog.
   - **Phase 2 (`#297`):** Reuses the **exact same** `action_approvals` table, state machine, `args_hash` verifier, and audit actions; adds `GET /api/v1/approvals` (inbox list), `POST /api/v1/approvals/{approvalId}/decision` (out-of-band decision for `delivery_mode="inbox"`), optional admin/delegate approver rules, and run-resume triggers for escalated headless runs. There is **no second approval engine**.

---

## 5. `ToolRunner` & `ApprovalGate` Composition

### 5.1 Single chokepoint preserved (`backend/app/services/tools/`)

`ToolRunner._run_governed` ([runner.py](../../backend/app/services/tools/runner.py)) remains the **only** tool execution chokepoint:

1. **Resolve & allow-list** (unchanged).
2. **Validate & normalize arguments** → compute single canonical `args_hash = hash_args(arguments)` (unchanged).
3. **Autonomy gate** (unchanged: `suggest`/`draft` refuses T1/T2 writes; `act_with_approval` adds an `approval_mode` floor of at least `confirm_writes` for T1 writes).
4. **`CompositeApprovalGate.request(ApprovalRequest)`** (replaces standalone `PolicyApprovalGate` in `chat_composition.py`):
   - Step 4a: Read `tenant_tool_policy` (fail closed `tool_policy_unreadable` on DB error). If `override.enabled is False` ⇒ deny (`tool_policy_disabled`).
   - Step 4b: Compute `effective_approval_mode` via narrowing lattice (§2.2).
   - Step 4c: Consult the §2.3 matrix:
     - **Path 1 — `policy_auto_approve`** (default under `auto_approve` for T1/T2/local): Return `ApprovalDecision.allow(ApprovalRecord(scope="policy_auto_approve", policy_id=override.id if override else None, approved_by=None, approval_mode="auto_approve", arguments_hash=request.arguments_hash))`.
     - **Path 2 — `tenant_preapproval`** (`confirm_writes` with explicit `#518` admin override `enabled=true, requires_approval=false` on T2 server tool): Return existing `ApprovalRecord(scope="tenant_preapproval", ...)`.
     - **Path 3 — `user_interactive`** (`confirm_writes` on un-preapproved T2/local-write, or `confirm_all` on T1+/local, or any T3):
       - If not interactive (headless run / subagent / Assistant Test) ⇒ deny immediately (`approval_headless_unavailable`).
       - Otherwise run the §4.2 correlated wait/resume flow; on approval return `ApprovalDecision.allow(ApprovalRecord(scope="user_interactive", approval_id=row.id, approved_by=row.decided_by, approval_mode=effective_mode, arguments_hash=request.arguments_hash))`; on deny/expiry/cancel return typed `ApprovalDecision.deny(...)`.
5. **Runner `ApprovalRecord` verification** (extends `runner.py:584-603`):
   - For any T2+ or `execution_target="client"` invocation, `ToolRunner` MUST verify:
     - `granted is not None` and `granted.arguments_hash == args_hash`
     - Scope-specific proof:
       - `policy_auto_approve`: `granted.approval_mode == "auto_approve"` and `definition.risk_tier is not RiskTier.T3`
       - `tenant_preapproval`: `isinstance(granted.policy_id, UUID)` and `definition.risk_tier is RiskTier.T2`
       - `user_interactive`: `isinstance(granted.approval_id, UUID)` and `isinstance(granted.approved_by, UUID)` (and atomic `consumed_at` claim succeeded)
   - Any missing/mismatched field fails closed with `APPROVAL_REASON_RECORD_INVALID`.
6. **Durable pre-dispatch `tool.invoked` intent (`INV-6`):**
   - Committed in an independent tenant-bound transaction **before** calling the handler (for **all** recorded scopes — `policy_auto_approve`, `tenant_preapproval`, and `user_interactive`). An audit sink failure aborts execution before any side effect occurs.
7. **Serial execution invariant (`ADR-0016 §5`):**
   - `ToolRunner.is_concurrency_safe` continues to return `False` for all T1/T2/T3, dynamic MCP, and `execution_target="client"` tools. Consequently, gated tools execute serially after any read-only T0 batch, guaranteeing at most **one** active approval prompt per turn and zero overlapping modals or DB session races.

### 5.2 Extended `ApprovalRecord` shape (`backend/app/services/tools/types.py`)

```python
@dataclass(frozen=True, slots=True)
class ApprovalRecord:
    scope: str                       # "policy_auto_approve" | "tenant_preapproval" | "user_interactive"
    policy_id: UUID | None = None    # tenant_tool_policy.id when applicable
    approval_id: UUID | None = None  # action_approvals.id when scope == "user_interactive"
    approved_by: UUID | None = None  # deciding user (user_interactive) or admin (tenant_preapproval); None for policy_auto_approve
    approval_mode: str | None = None # effective ApprovalMode value at decision time
    arguments_hash: str | None = None
```

---

## 6. Exact `contracts/` Schema Additions

Per [ADR-0006](0006-contract-first-parallel-implementation.md), `#501` (Phase 0 contract freeze) applies these exact additive changes to `contracts/websocket-envelopes.schema.json` and `contracts/openapi.yaml` before parallel backend/frontend/desktop implementation.

### 6.1 `contracts/websocket-envelopes.schema.json` additions

1. **Add `approval_request` and `approval_resolved` to `Event.name` description** and to `x-chatStream.lifecycle`:
   ```text
   start(ChatStartData) -> ( delta(ChatTokenDelta) | event:answer_retract | event:step(ChatStep)
     | event:narration(ChatNarration) | event:tool_call(ChatToolCall)
     | event:approval_request(ChatApprovalRequest) | event:approval_resolved(ChatApprovalResolved)
     | event:tool_result(ChatToolResult) | event:citation(ChatCitation)
     | event:web_citation(ChatWebCitation) | event:code_output(CodeOutput)
     | event:code_result(CodeResult) | event:ask_user(ChatAskUser) )*
     -> done(ChatDoneData) | error(Problem) | cancelled(ChatCancelledData)
     -> [ event:suggestions(ChatSuggestions) ]?
   ```
2. **Add `$defs/ChatApprovalRequest` and `$defs/ChatApprovalResolved`:**

```json
"ChatApprovalRequest": {
  "type": "object",
  "additionalProperties": false,
  "description": "`event.data` for name=approval_request (ADR-0044, #501/#1118) — emitted when a tool invocation requires interactive human approval under the active approval_mode. The producer pauses until the owner submits POST /api/v1/chat/streams/{streamId}/approvals/{approvalId}, cancels via Stop, or expiresAt elapses. Replayed on WS reconnect so a refreshed tab or desktop client can resume deciding.",
  "required": [
    "approvalId",
    "callId",
    "tool",
    "riskTier",
    "executionTarget",
    "args",
    "argsHash",
    "summary",
    "expiresAt",
    "approvalMode"
  ],
  "properties": {
    "approvalId": { "type": "string", "format": "uuid" },
    "callId": { "type": "string", "minLength": 1 },
    "tool": { "type": "string", "minLength": 1 },
    "riskTier": { "type": "string", "enum": ["T1", "T2", "T3"] },
    "executionTarget": { "type": "string", "enum": ["server", "client"] },
    "args": {
      "type": "object",
      "description": "Normalized, redacted-of-secrets tool arguments shown to the human reviewer."
    },
    "argsHash": {
      "type": "string",
      "pattern": "^[0-9a-f]{64}$",
      "description": "Canonical SHA-256 hex digest of normalized arguments; MUST be echoed in POST /chat/streams/{streamId}/approvals/{approvalId}."
    },
    "summary": {
      "type": "string",
      "minLength": 1,
      "maxLength": 500,
      "description": "Server-authored human-readable summary of what this invocation will do."
    },
    "preview": {
      "type": "object",
      "additionalProperties": false,
      "description": "Optional structured preview for rich UI/Desktop confirmation dialogs.",
      "properties": {
        "kind": { "type": "string", "enum": ["code", "command", "file_diff", "external_write", "generic"] },
        "title": { "type": "string", "maxLength": 200 },
        "body": { "type": "string", "maxLength": 16000 },
        "targetPath": { "type": "string", "maxLength": 1024 }
      }
    },
    "expiresAt": { "type": "string", "format": "date-time" },
    "approvalMode": { "type": "string", "enum": ["confirm_writes", "confirm_all"] }
  }
},
"ChatApprovalResolved": {
  "type": "object",
  "additionalProperties": false,
  "description": "`event.data` for name=approval_resolved (ADR-0044) — emitted once when a pending ChatApprovalRequest reaches a terminal state so all connected UI/Desktop tabs dismiss the prompt.",
  "required": ["approvalId", "callId", "tool", "status", "resolvedAt"],
  "properties": {
    "approvalId": { "type": "string", "format": "uuid" },
    "callId": { "type": "string", "minLength": 1 },
    "tool": { "type": "string", "minLength": 1 },
    "status": { "type": "string", "enum": ["approved", "denied", "expired", "cancelled"] },
    "resolvedAt": { "type": "string", "format": "date-time" },
    "reason": { "type": ["string", "null"], "maxLength": 500 }
  }
}
```

3. **Add to `x-chatStream.mapping`:**
```json
"event.data[name=approval_request]": "#/$defs/ChatApprovalRequest",
"event.data[name=approval_resolved]": "#/$defs/ChatApprovalResolved"
```

### 6.2 `contracts/openapi.yaml` additions

*(Note: Feature routes in `contracts/openapi.yaml` are mounted by FastAPI under `/api/v1`, so `/chat/streams/{streamId}/approvals/{approvalId}` resolves to `POST /api/v1/chat/streams/{streamId}/approvals/{approvalId}`, matching `/chat/streams/{streamId}/cancel`.)*

```yaml
paths:
  /chat/streams/{streamId}/approvals/{approvalId}:
    parameters:
      - name: streamId
        in: path
        required: true
        schema: { type: string, minLength: 1 }
        description: The `stream_id` returned by `sendMessage` (202).
      - name: approvalId
        in: path
        required: true
        schema: { type: string, format: uuid }
        description: The `approvalId` emitted in `event:approval_request`.
    post:
      operationId: decideChatStreamApproval
      summary: Approve or deny a pending in-turn interactive tool approval (ADR-0044).
      description: >
        Owner- and tenant-checked, single-use decision for a pending tool approval
        within an active chat stream. Unknown, foreign-owner, or cross-tenant
        `streamId`/`approvalId` pairs all return **404** (existence non-disclosure,
        INV-1/INV-2) with a durable `permission.denied` audit record. A mismatched
        `args_hash` or non-pending/expired approval returns **409** (INV-7/INV-8).
      tags: [chat]
      requestBody:
        required: true
        content:
          application/json:
            schema: { $ref: "#/components/schemas/ChatApprovalDecisionRequest" }
      responses:
        "200":
          description: Decision recorded and producer notified.
          content:
            application/json:
              schema: { $ref: "#/components/schemas/ChatApprovalDecisionResponse" }
        "401": { $ref: "#/components/responses/Unauthorized" }
        "404": { $ref: "#/components/responses/NotFound" }
        "409":
          description: >
            Approval already decided/expired/cancelled (`approval_already_decided`,
            `approval_expired`) or `args_hash` does not match the pending call
            (`approval_args_mismatch`).
          content:
            application/problem+json:
              schema: { $ref: "#/components/schemas/Problem" }
        "422": { $ref: "#/components/responses/ValidationError" }

components:
  schemas:
    ApprovalMode:
      type: string
      enum: [auto_approve, confirm_writes, confirm_all]
      description: >
        Configurable approval posture (ADR-0044). Strictly ordered by restrictiveness:
        `auto_approve` (default) < `confirm_writes` < `confirm_all`. Narrower scopes
        may only tighten, never loosen.

    ChatApprovalDecisionRequest:
      type: object
      additionalProperties: false
      required: [decision, args_hash]
      properties:
        decision:
          type: string
          enum: [approve, deny]
        args_hash:
          type: string
          pattern: "^[0-9a-f]{64}$"
          description: Canonical SHA-256 hex digest copied from `event:approval_request.data.argsHash`.
        reason:
          type: [string, "null"]
          maxLength: 500
          description: Optional human note recorded in the approval row and audit trail.

    ChatApprovalDecisionResponse:
      type: object
      additionalProperties: false
      required: [approval_id, stream_id, status, decided_at]
      properties:
        approval_id: { type: string, format: uuid }
        stream_id: { type: string }
        status: { type: string, enum: [approved, denied] }
        decided_at: { type: string, format: date-time }
```

**Additive `approval_mode` parameters on existing schemas (backwards-compatible):**
- **`TenantSettings` / `UpdateTenantSettingsRequest` (`/admin/settings`):**
  - `approval_mode`: `ApprovalMode | null` (admin override; `null` inherits deployment floor; rejected with `422` if less restrictive than `deployment_approval_mode`)
  - `deployment_approval_mode`: `ApprovalMode` (read-only on `GET /admin/settings`)
  - `effective_approval_mode`: `ApprovalMode` (read-only on `GET /admin/settings`)
- **`UserPreferences` / `UpdateUserPreferencesRequest` (`/preferences`):**
  - `approval_mode`: `ApprovalMode | null` (user narrowing preference; `null` inherits tenant effective mode; rejected with `422` if less restrictive than tenant effective mode)
  - `effective_approval_mode`: `ApprovalMode` (read-only on `GET /preferences`)
- **`SendMessageRequest` (`POST /chat/sessions/{sessionId}/messages`):**
  - `approval_mode`: `ApprovalMode | null` (optional per-turn narrowing override; rejected with `422` if less restrictive than user/tenant/deployment effective mode).

---

## 7. Audit Taxonomy & `spec 0004 §2.5` Amendment (AC-3)

### 7.1 Amendment to `spec 0004 §2.5` (`INV-7`)

Under `AGENTS.md §4` (Precedence #1 — explicit sponsor directive), this ADR records an explicit, traceable amendment to [spec 0004](../specs/0004-security-and-domain-invariants.md) §2.5 to be mirrored into `spec 0004` when `#501` lands:

- **`INV-7` recognizes three mutually distinct, non-conflatable `approval_scope` values** (defined in `backend/app/domain/tools.py`):
  1. `APPROVAL_SCOPE_POLICY_AUTO_APPROVE = "policy_auto_approve"` — admitted **only** when `effective_approval_mode == "auto_approve"` (the current default posture) for enabled T1/T2 and local desktop tools (never T3). Carries `approval_mode="auto_approve"`, `approval_policy_id` (explicit row UUID or `null`), `approved_by=None`, and canonical `args_hash`.
  2. `APPROVAL_SCOPE_TENANT_PREAPPROVAL = "tenant_preapproval"` — existing `#518` admin-recorded per-tool pre-approval (`enabled=true, requires_approval=false`). Carries `approval_policy_id`, `approved_by` (authorising admin UUID or `null` if deprovisioned), and canonical `args_hash`.
  3. `APPROVAL_SCOPE_USER_INTERACTIVE = "user_interactive"` — per-invocation human approval via `action_approvals`. Carries `approval_id`, `approved_by` (non-null deciding user UUID), `approval_mode`, and canonical `args_hash`.
- **Pre-dispatch durable intent (`#518` R2) applies uniformly to ALL three scopes:** before any T2+ or `execution_target="client"` handler executes — **including under `policy_auto_approve`** — `ToolRunner` commits `tool.invoked` in an independent tenant-bound durable audit transaction. An audit failure aborts execution before any side effect runs (`INV-6`).

### 7.2 Additive `AuditAction` entries (`backend/app/domain/audit.py`)

Additive to the `spec 0004 §2.4` taxonomy (existing `tool.invoked`, `tool.result`, and reserved `action.*` remain intact; `tests/test_audit_taxonomy.py` updated in `#501`):

| `AuditAction` enum | Wire value | Emitted when | Required metadata (never raw secrets/file bodies) |
|---|---|---|---|
| `TOOL_APPROVAL_REQUESTED` | `tool.approval_requested` | `action_approvals` row inserted (`status=pending`) | `approval_id`, `tool`, `call_id`, `stream_id`, `args_hash`, `risk_tier`, `execution_target`, `approval_mode`, `expires_at` |
| `TOOL_APPROVED` | `tool.approved` | Atomic `pending → approved` in decision endpoint (commits in same tx as row update) | `approval_id`, `tool`, `call_id`, `stream_id`, `args_hash`, `approval_scope="user_interactive"`, `decided_by`, `approval_mode` |
| `TOOL_APPROVAL_DENIED` | `tool.approval_denied` | `pending → denied \| expired \| cancelled`, or tampered `args_hash` rejection | `approval_id`, `tool`, `call_id`, `stream_id`, `args_hash`, `denied_reason`, `outcome="denied"` |
| `APPROVAL_MODE_UPDATED` | `approval_mode.updated` | Admin updates tenant `approval_mode` or user updates preference `approval_mode` (T1 write) | `scope` (`tenant` \| `user`), `previous_mode`, `new_mode`, `effective_mode` |

*(Cross-tenant / non-owner `POST /api/v1/chat/streams/{streamId}/approvals/{approvalId}` 404 rejections emit durable `permission.denied` via `#579`'s `PermissionDeniedContext.run_guarded`, keeping the route registered in the `#579` denial-ownership manifest.)*

### 7.3 Additive `APPROVAL_REASON_*` codes (`backend/app/domain/tools.py`)

All interactive refusals keep stable `ERROR_APPROVAL_DENIED = "approval_denied"` and carry one typed sub-reason:
- `APPROVAL_REASON_USER_DENIED = "approval_user_denied"`
- `APPROVAL_REASON_EXPIRED = "approval_expired"`
- `APPROVAL_REASON_CANCELLED = "approval_cancelled"`
- `APPROVAL_REASON_ARGS_MISMATCH = "approval_args_mismatch"`
- `APPROVAL_REASON_ALREADY_DECIDED = "approval_already_decided"`
- `APPROVAL_REASON_HEADLESS_UNAVAILABLE = "approval_headless_unavailable"`

*(All `detail` strings surfaced to the model remain prompt-injection-safe per `types.py:479-485`: never mention Redis, internal hostnames, or environment variables.)*

---

## 8. Architecture Boundaries & Configuration

### 8.1 No new `AGENTS.md §6` boundary row

This protocol introduces **zero new external systems or datastores**; every component lands inside an existing module owner ([ADR-0004](0004-architecture-boundaries-and-adapters.md)):

| Concern | Existing owning module | Addition |
|---|---|---|
| Redis correlated approval decision pub/sub | `backend/app/realtime/` (`backplane.py`) | `publish_approval_decision`, `get_approval_decision`, `wait_approval_decision` |
| `action_approvals` table & repository | `backend/app/db/` | ORM model + Alembic migration (with `0059_rls_sentinel` RLS) + `ActionApprovalRepository` |
| Approval orchestration & gate | `backend/app/services/tools/` | `CompositeApprovalGate`, `InteractiveApprovalGate`, `ApprovalService`, `ToolRunner` verification |
| Domain enums, scopes & audit actions | `backend/app/domain/` | `ApprovalMode`, `APPROVAL_SCOPE_POLICY_AUTO_APPROVE`, `APPROVAL_SCOPE_USER_INTERACTIVE`, `AuditAction` entries |
| REST decision & posture routes | `backend/app/api/` | `POST /api/v1/chat/streams/{streamId}/approvals/{approvalId}` + settings/preferences fields |
| Configuration | `backend/app/core/config.py` | `APPROVAL_MODE`, `APPROVAL_INTERACTIVE_TTL_SECONDS` |
| Wire schemas | `contracts/` | §6.1 WS events + §6.2 OpenAPI additions |

### 8.2 Configuration (`backend/app/core/config.py`)

```python
approval_mode: Literal["auto_approve", "confirm_writes", "confirm_all"] = Field(
    default="auto_approve",
    alias="APPROVAL_MODE",
)
approval_interactive_ttl_seconds: int = Field(
    default=300,
    ge=30,
    le=900,
    alias="APPROVAL_INTERACTIVE_TTL_SECONDS",
)
```

---

## 9. Mandatory Negative-Test Matrix (AC-N)

Every implementation PR (`#501`, `#1118`, `#297`) MUST ship tests covering the rows below (test-first per `AGENTS.md §9` and [spec 0004](../specs/0004-security-and-domain-invariants.md) §3):

| # | Scenario | Active `approval_mode` | Invariant | Expected fail-closed behavior | Audit requirement |
|---|---|---|---|---|---|
| **N1** | **Tampered `args_hash`** submitted in `POST .../approvals/{id}` | `confirm_writes` / `confirm_all` | `INV-7`, `INV-8` | **`409 Conflict`** (`code="approval_args_mismatch"`); row stays unapproved; handler NEVER executes. | Durable `tool.approval_denied` (`denied_reason="approval_args_mismatch"`). |
| **N2** | **Tampered `ApprovalRecord.arguments_hash`** passed internally to `ToolRunner` | Any (`auto_approve`, `confirm_writes`, `confirm_all`) | `INV-7` | Runner refuses with `approval_denied` (`approval_record_invalid`); handler NEVER executes. | `tool.invoked` + `tool.result` with `outcome=denied`, `denied_reason="approval_record_invalid"`. |
| **N3** | **Cross-tenant approval POST** (Tenant B user posts to Tenant A `streamId`/`approvalId`) | `confirm_writes` / `confirm_all` | `INV-1` | **`404 Not Found`** (never `403` — existence non-disclosure); Tenant A row untouched. | Durable `permission.denied` under Tenant B (`#579` recorder). |
| **N4** | **Same-tenant non-owner approval POST** (User B posts to User A's stream/approval) | `confirm_writes` / `confirm_all` | `INV-2` | **`404 Not Found`** (existence non-disclosure); User A row untouched. | Durable `permission.denied` attributed to User B. |
| **N5** | **Missing or expired JWT** on approval POST | Any | `INV-4` | **`401 Unauthorized`**; no DB lookup. | No tenant-attributed audit row (per spec 0004 §2.4). |
| **N6** | **Expired approval ID** (POST arrives after `expires_at`) | `confirm_writes` / `confirm_all` | `INV-7`, `INV-8` | **`409 Conflict`** (`code="approval_expired"`); producer transitions `pending → expired`, emits `event:approval_resolved(expired)`, returns `ToolResult(ok=False, approval_denied)`. | Durable `tool.approval_denied` (`denied_reason="approval_expired"`). |
| **N7** | **Reused / double-submitted approval ID** (second `approve` after `approved`, `denied`, `expired`, or `cancelled`; or replay across two tool calls) | `confirm_writes` / `confirm_all` | `INV-7`, `INV-8` | Second HTTP POST returns **`409 Conflict`** (`code="approval_already_decided"`); second `consumed_at` claim affects 0 rows; handler runs **at most once**. | Single `tool.approved` + single `tool.invoked` for the one execution. |
| **N8** | **Headless / scheduled run (`ADR-0015`)** encounters an interactively gated tool | `confirm_writes` / `confirm_all` | `INV-7` | Fails closed immediately (**0 s wait**, no hang) with `approval_headless_unavailable`; Celery run transitions to **`escalated`** (`ADR-0015 §6`); handler NEVER executes. | `tool.invoked`/`tool.result` (`outcome=denied`, `denied_reason="approval_headless_unavailable"`) + `run.escalated`. |
| **N9** | **Single-lane subagent (`ADR-0039`)** attempts gated or `execution_target="client"` tool | Any | `INV-7` | Structurally excluded from allow-list (`tool_not_permitted`) or fails closed (`approval_headless_unavailable`). | Audited denial; never emits `event:approval_request`. |
| **N10** | **Attempt to loosen `approval_mode` below floor** (e.g. `APPROVAL_MODE=confirm_writes`, tenant PATCH or user/turn requests `auto_approve`) | `confirm_writes` / `confirm_all` | `INV-5`, `INV-8` | **`422 Unprocessable Entity`** (`approval_mode_less_restrictive_than_floor`); effective mode never loosens. | Non-admin tenant settings write → `403` + `permission.denied`. |
| **N11** | **Stop (`POST /chat/streams/{streamId}/cancel`) while parked on approval** (`spec 0028`) | `confirm_writes` / `confirm_all` | `INV-6`, `INV-8` | Producer wakes immediately, updates `pending → cancelled`, emits `event:approval_resolved(cancelled)`, settles stream with `cancelled` terminal; late approve POST gets `409`; handler NEVER executes. | Durable `tool.approval_denied` (`approval_cancelled`) + single `answer.cancelled`. |
| **N12** | **Audit sink failure during pre-dispatch `tool.invoked` intent** | **ALL** (including `auto_approve`!) | `INV-6` | Exception propagates before handler invocation; tool NEVER executes without durable pre-dispatch intent. | No silent execution gap. |
| **N13** | **Explicitly disabled tool (`tenant_tool_policy.enabled=false`) under `auto_approve`** | `auto_approve` | `INV-7` | Still refused (`tool_policy_disabled`); `auto_approve` never overrides an admin disable switch. | `tool.invoked`/`tool.result` (`outcome=denied`, `denied_reason="tool_policy_disabled"`). |
| **N14** | **Assistant autonomy `suggest`/`draft` under `auto_approve`** | `auto_approve` | `INV-7` | Side-effecting write still refused (`autonomy_denied`); `auto_approve` never escalates autonomy. | `tool.invoked`/`tool.result` (`outcome=denied`, `error="autonomy_denied"`). |
| **N15** | **Cross-replica decision & Redis outage resilience** (`ADR-0034`) | `confirm_writes` / `confirm_all` | `INV-6`, `INV-7` | Producer on Replica A wakes from POST on Replica B via Redis; if Redis pub/sub drops, bounded Postgres reconciliation resolves cleanly without bypassing `args_hash` or `consumed_at`; if Postgres is unreachable, fails closed (`tool_policy_unreadable`). | Complete `tool.approved` + `tool.invoked` + `tool.result` chain. |

---

## 10. Consequences, Accepted Residual Risks & Sequencing

### 10.1 Positive consequences
- **Immediate low-friction UX:** Defaulting `APPROVAL_MODE=auto_approve` honors the sponsor's product direction immediately — users experience zero approval popups for enabled T1/T2 and Desktop local tools while still retaining complete, durable, tamper-evident audit trails (`approval_scope="policy_auto_approve"`).
- **Zero-code enterprise hardening:** Any regulated deployment, tenant admin, or cautious user can flip one parameter (`APPROVAL_MODE` / tenant setting / user preference / per-turn flag) to `confirm_writes` or `confirm_all` and immediately activate full cryptographic `args_hash`-bound HITL governance.
- **One protocol across Web, Desktop, K8s, and Inbox:** Eliminates architectural divergence between `#501`, `#1118`, and `#297`.

### 10.2 Accepted residual risks (explicit disclosure)
- **Prompt-injection execution under default `auto_approve`:** Just as `#518` honestly documented for `tenant_preapproval`, when `effective_approval_mode="auto_approve"`, a prompt-injected tool call against an **enabled, allow-listed** T2 or local desktop tool executes without pausing for human review. Blast radius under `auto_approve` is bounded by:
  1. Per-run tool allow-lists (`ToolRunner._allowed`) and `tenant_tool_policy.enabled=false` kill-switches.
  2. Sandbox containment ([ADR-0013](0013-code-execution-sandbox.md) / [ADR-0020](0020-reusable-root-sandbox-sessions.md) / [ADR-0036](0036-hardened-sandbox-profile.md): gVisor, no network egress, no host mounts, package policy).
  3. Desktop workspace-root restrictions and local allowlists (`#1118`).
  4. Full durable pre-dispatch `tool.invoked` auditability (`approval_scope="policy_auto_approve"`, `args_hash`, `tenant_id`, `actor_id`) so every execution is 100% attributable after the fact.
- **How to remove this residual risk without code changes:** Set `APPROVAL_MODE=confirm_writes` (or `confirm_all`) at deployment, tenant, or user level.
- **Worker concurrency during interactive waits:** Parked interactive coroutines hold lightweight Python `asyncio` tasks (no DB transaction held open during wait — sessions are released before waiting and re-acquired on wake). Bounding wait duration via `APPROVAL_INTERACTIVE_TTL_SECONDS` (default 300 s) and `CHAT_ANSWER_WALL_CLOCK_SECONDS` prevents resource exhaustion.

### 10.3 Reversibility
- **Tightening the default:** Changing the deployment default from `auto_approve` to `confirm_writes` is a **one-line config default change** in `backend/app/core/config.py` (or setting `APPROVAL_MODE=confirm_writes` in deployment Helm/Kustomize overlays per ADR-0034). No schema or wire breaking changes.
- **Retiring `policy_auto_approve`:** Simply removing `auto_approve` from the allowed deployment values leaves `confirm_writes`, `confirm_all`, `action_approvals`, and historical `policy_auto_approve` audit rows completely intact and queryable.

### 10.4 Implementation sequencing
1. **`#501` (Phase 1 — Core Protocol & Web UI):**
   - Contract freeze (`contracts/websocket-envelopes.schema.json` + `contracts/openapi.yaml` per §6).
   - Migration (`action_approvals` + `tenants.approval_mode` + `user_preferences.approval_mode` + RLS).
   - `realtime/backplane.py` decision correlation + `CompositeApprovalGate` + `ToolRunner` verification + audit taxonomy + `spec 0004 §2.5` update + negative tests N1–N15.
   - Web UI inline approval card + Admin/User `approval_mode` controls.
2. **`#1118` (Desktop Client Tool Execution):**
   - Plugs `execution_target="client"` directly into `CompositeApprovalGate` and `event:approval_request` / `event:approval_resolved`; adds native Desktop confirmation dialog for `confirm_writes`/`confirm_all` while running friction-free under `auto_approve`.
3. **`#297` (Phase 2 — Actions & Approvals Inbox):**
   - Adds `delivery_mode="inbox"`, `GET /api/v1/approvals`, out-of-band `POST /api/v1/approvals/{approvalId}/decision`, and headless run resume on top of `action_approvals`.

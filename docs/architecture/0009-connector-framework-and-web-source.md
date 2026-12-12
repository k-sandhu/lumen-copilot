# 9. Connector framework + Web URL source (first connector)

- **Status:** Accepted *(connector type decided by sponsor 2026-06-23; framework design proposed)*
- **Date:** 2026-06-23
- **Builds on:** [ADR-0004](0004-architecture-boundaries-and-adapters.md) (the `connectors/` boundary), [ADR-0006](0006-contract-first-parallel-implementation.md), [ADR-0008](0008-conflict-free-parallel-delivery.md), [spec 0004](../specs/0004-security-and-domain-invariants.md) (ACL mirroring, read-before-write tiers)

## Context

**Sources** is the 7th wireframe surface ([ADR-0007](0007-adopt-wireframe-ia-and-design-system.md)) and the only one not yet built — it needs a **connector framework** (the `backend/app/connectors/<name>/` boundary, [AGENTS.md §6](../../AGENTS.md)). Real third-party connectors (Drive, Slack, Confluence…) each require source-side app registration (OAuth client IDs, scopes, admin consent) and per-source ACL mirroring — a large, per-connector decision.

**Sponsor decision (2026-06-23):** the first connector must be one a user can add **with zero source-side setup** — no app IDs, no OAuth app creation, no credentials. That selects a **Web URL** connector: paste a public link, we ingest it.

## Decision

1. **Connector framework** in `backend/app/connectors/`. A `Connector` protocol — `validate_config(config)`, `sync(source) -> Iterable[FetchedDoc]`, `health(source)` — and an **auto-discovered registry** (the [ADR-0008 §3](0008-conflict-free-parallel-delivery.md) scan pattern, so adding a connector touches only `connectors/<name>/`). Connectors expose **domain types only** ([ADR-0004](0004-architecture-boundaries-and-adapters.md)); they never leak vendor SDK types.

2. **First connector — `web`.** The user provides a public URL:
   - a **single page** → one document; or
   - an **RSS/Atom feed** or **sitemap.xml** → many documents (bounded count).
   The connector fetches over HTTP(S), extracts readable text (HTML → text; plain text; `text/*`), and feeds the **existing ingestion pipeline** (#21: parse → chunk → embed → pgvector). Ingested content is **tenant- and owner-scoped, deny-by-default** — only the adding user (within their tenant) can retrieve it (INV-1/INV-2). Re-sync re-fetches and re-indexes.

3. **SSRF defense is mandatory and load-bearing** (`risk:security`). The server fetches user-supplied URLs, so the connector MUST:
   - allow only `http`/`https` schemes;
   - **resolve the host and reject** loopback, private (RFC-1918), link-local, CGNAT, and cloud-metadata ranges (e.g. `169.254.169.254`), incl. on **every redirect hop** (re-validate after each redirect; do not follow to a blocked target);
   - cap response **size** and **time**, and allowlist content types;
   - **require a `2xx` final status** — a non-2xx response (e.g. a UA-gated `403` *page*) is a failed fetch surfaced as `fetch_failed`, never decoded and ingested as content (#138);
   - send a **descriptive `User-Agent`** (`WEB_USER_AGENT`, version-stamped by default) — a UA-less fetch is rejected by many sites (e.g. Wikimedia) with an error page (#138);
   - apply a per-tenant fetch **rate limit**.
   These checks live in one `connectors/web/fetch.py` chokepoint with explicit negative tests. A bypass is a blocking defect.

4. **Sources data model.** A tenant/owner-scoped `sources` table: `id, tenant_id, owner_id, type, config (jsonb: url, mode), status (pending|syncing|ready|error), last_synced_at, indexed_count, last_error`. Ingested documents link back via `source_id`. Sync runs as a **Celery task** (#21 tasks), never in the request path. Source health is an aggregate of document truth: `ready` is permitted only when every document returned by the completed sync is itself `ready` for its current ingestion attempt. Any Failed or otherwise non-Ready document makes the source `error`; `indexed_count` counts only Ready documents and `last_error` records a content-safe failure summary. Partial success is therefore visible as Error with a non-zero Ready count, never falsely promoted to Ready. Preflight exhaustion before reconciliation preserves the retained Ready count in the fresh terminal transaction (zero for a first source); terminal database redrives carry that count or the unresolved preservation intent if the read failed.

5. **Sources surface (contract, frozen first per [ADR-0006](0006-contract-first-parallel-implementation.md)):**
   - `GET /sources` — connector grid: per-source type, sync health/status, `indexed_count`, permission/owner.
   - `POST /sources` — add a source (`type: web`, `url`); validates + SSRF-checks the URL, enqueues the first sync. If API startup has already proved the embedding/storage/index contract incompatible, it returns a typed **503 before creating the backing collection or source row**. **A write → read-before-write tier** (T1, owner-gated; spec 0004).
   - `POST /sources/{id}/sync` — re-sync. The same failed-startup admission gate returns **503 without changing the existing source status**. A message accepted before a dependency failure is retried with the bounded ingestion backoff policy; exhaustion durably terminalizes the source as `error` with only a stable, content-safe dependency code, never leaves it `pending` forever. A failed terminal update/commit enters an independent finalization retry with the original safe reason/count and capped backoff, without repeating preflight or source work; it is acknowledged only after durable Error or source deletion. Automatic full reconciliation transactionally archives retained rollback chunks before deleting documents, including unchanged web resync and managed full replay (issue #346); the tenant-scoped document lock and revision key preserve exact bytes and idempotency. `DELETE /sources/{id}` — remove (cascades its docs).
   - Every add/sync/delete emits an **audit** event.

**Amendment ([#476](https://github.com/k-sandhu/lumen-copilot/issues/476), 2026-12-10) — one sync run per source: a fenced row lease.** Claiming a source used to be an advisory `status = syncing` write and nothing more, so two workers could run the same source at once (a double enqueue, a retried task overlapping its predecessor, the beat poll racing an on-demand sync). The reviewer's interleaving on PR #474 shows the harm: run A finishes its terminal proof (no stale mirrors), run B commits a cascade stale-stamp and dies, and A then publishes `ready` plus a fresh source-level `acl_synced_at` over B's stamp. Retrieval still denied the stamped rows (the predicate keys on per-document `acl_synced_at`), so nothing leaked. But the health surface reported fresh, and the next run was incremental instead of the full resync that would have restored those rows. **Decision: a fenced lease on the `sources` row** (`sync_lease_id`, `sync_lease_expires_at`, migration 0056; `CONNECTOR_SYNC_LEASE_SECONDS`, default 900):
   - **Claim.** One conditional `UPDATE … RETURNING` takes the lease when it is free or lapsed. It runs in the same transaction that marks the source `syncing`, and the source (cursor, `acl_resync_required`) is read *after* the claim, so the run sees what the previous owner committed.
   - **Concurrent run skips.** A run that finds a live lease **skips deterministically**: it fetches nothing, leaves the status and cursor alone, and emits `source.synced` with `outcome=denied` and `reason=sync_in_progress`. The owner is already syncing the source, and the beat poll catches up on the next interval. The Celery terminal-only redrive also claims first and yields to a live run.
   - **Fence.** Every committing step of the owning run starts with a renew conditioned on its own lease id: each incremental page transaction, the terminal transaction, the full-sync reconcile, a checkpoint before each ingested document, and every `error` write. Under Postgres the renew row-locks the source until the step commits, so no claimer can slip in between the terminal's mirror proof and the health it publishes. A run whose lapsed lease another run took over stops at its next fence and publishes nothing (`sync_lease_lost`).
   - **Liveness & stale-`syncing` recovery ([#898](https://github.com/k-sandhu/lumen-copilot/issues/898)).** A heartbeat renews the lease every third of its length, so a long connector call cannot expire it. A crashed worker blocks the source only until its lease lapses (or an unclaimed `syncing` row ages past `CONNECTOR_SYNC_LEASE_SECONDS`). The lease is released at the end of every run. When a `syncing` source's lease has lapsed, the periodic connector poll beat (`reap_stale_syncs_async` → `reap_stale_sync`) atomically transitions stale `syncing` rows (managed and web) back to `error` with a sanitized `last_error`, clears the dead lease (breaking the dead worker's fence), emits a tenant-scoped `source.synced` (`outcome=error`, `reason=sync_lease_expired`) audit event (INV-6), and enqueues connected managed sources for re-sync; manual `POST /sources/{id}/sync` (`SourcesService.resync`) likewise atomically re-claims a stale `syncing` source (202 Accepted + audit event + enqueue) while keeping active/fresh syncs an idempotent 200 no-op.
   - **Rejected options.** A *Postgres advisory lock* would need a dedicated connection held for a multi-minute sync, cannot be tested on SQLite, and gives no fence. A *Redis lock* adds a second store to a decision about Postgres rows and also has no fence on the DB writes it is meant to order. A bare *generation counter* would fence writes but give no mutual exclusion.
   - **Caveat.** Expiry is compared on the claimer's clock, so the lease must comfortably exceed worker clock skew. Per-document ingestion inside a run keeps its own document-level lease (`ingest.py`) and is not fenced by this one.

6. **Deferred (separate decisions, not this scope):** OAuth/third-party connectors (Drive/Slack/Confluence/etc.) — each needs source-side app registration + per-source ACL mirroring and its own ADR.

## Consequences

- The Sources surface lights up **end-to-end with zero source-side setup**: add a URL → sync → it's searchable and chat-groundable like an upload.
- SSRF — the one real risk of server-side fetch — is handled **once** at the framework boundary, with negative tests, before any second connector exists.
- Future connectors are **additive** via the auto-discovered registry; the `sources` table, sync-health model, and Sources screen are connector-agnostic.
- Delivery follows the M2 shape: serialized prep (this ADR + `/sources` contract + the `sources` migration) → parallel build (web connector BE ‖ Sources screen FE), per [ADR-0008](0008-conflict-free-parallel-delivery.md).

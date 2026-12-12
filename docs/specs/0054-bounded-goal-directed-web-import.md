# Spec 0054 — Bounded, Goal-Directed Web Imports

- **Issue:** [#958](https://github.com/k-sandhu/lumen-copilot/issues/958)
- **Status:** Accepted (v1 static discovery & commit)
- **Builds on:** [ADR-0009](../architecture/0009-connector-framework-and-web-source.md) (web connector + SSRF chokepoint), [Spec 0004](0004-security-and-domain-invariants.md) (INV-1..INV-8)

## 1. Purpose

Enable curators (`member` or `admin`) to supply one or more seed URLs and an optional research goal, preview discovered linked pages and downloadable documents with provenance and relevance scores, and commit only selected items into an authorized Collection/Space without duplicating already-imported URLs on repeat runs.

## 2. Hard Bounds & Egress Controls (INV-1 / INV-8)

Every discovery and commit request enforces explicit, server-capped bounds (requests exceeding deployment ceilings fail closed with `422`):

| Bound | Default | Hard Ceiling (configurable via Settings) |
|---|---|---|
| `seed_urls` | 1–10 URLs | 10 seeds |
| `max_depth` | `1` | `WEB_IMPORT_MAX_DEPTH` (`3`, range `0..5`) |
| `max_pages` | `15` | `WEB_IMPORT_MAX_PAGES` (`50`, range `1..200`) |
| `max_bytes_per_page` | `2 MiB` | `WEB_IMPORT_MAX_BYTES_PER_PAGE` (`5 MiB`) |
| `max_total_bytes` | `10 MiB` | `WEB_IMPORT_MAX_TOTAL_BYTES` (`25 MiB`) |
| `max_redirects` | `5` hops | `5` hops |
| `timeout_seconds` | `15.0s` | `WEB_IMPORT_TIMEOUT_SECONDS` (`15.0s`, max `60.0s`) |

### Mandatory Egress Rules
1. **Schemes:** Only `http` and `https` are allowed (`file:`, `ftp:`, `gopher:`, `data:`, `javascript:` fail closed).
2. **SSRF guard on every hop:** Every seed URL, every discovered link, every `robots.txt` fetch, and every `3xx` redirect target passes through `app.net.egress.resolve_safe_ip_async` + `pin_url_to_ip` (rejecting loopback, RFC-1918 private, link-local / cloud metadata `169.254.169.254`, CGNAT `100.64.0.0/10`, unspecified, reserved, multicast, and IPv4-mapped IPv6). Connections are pinned to the validated IP with original `Host` and TLS SNI preserved.
3. **Domain scope:** Restricted by default to exact seed origins (`same_origin_only=true`). Callers may optionally supply explicit `allowed_domains`; any link or redirect targeting a host outside the allowed set is refused (`domain_not_allowed`) and never followed.
4. **`robots.txt`:** Enabled by default (`respect_robots_txt=true`). `/robots.txt` is fetched through the exact same SSRF-guarded chokepoint. Disallowed paths are recorded in `skipped` (`robots_disallowed`).
5. **File-type allowlist:** `html`, `txt`, `md`, `pdf`, `docx`, `xml` (RSS/Atom/sitemap). Disallowed content types or extensions are skipped before body buffering.
6. **Streaming byte caps:** Both `max_bytes_per_page` and remaining `max_total_bytes` are enforced while streaming response chunks; over-cap responses are aborted immediately.

## 3. Discovery Modes, Deduplication, and Static vs Rendered Pages

- **Goal-directed mode (`goal` provided):** Candidate links are scored deterministically from anchor text, link title, URL path tokens, and file-type affinity before fetching, driving a priority frontier so the most relevant pages/documents are fetched first within the page/byte budget. Fetched items are re-scored on title, URL, and extracted content.
- **Deterministic mode (`goal` omitted):** Breadth-first traversal in link order for reproducible cost/relevance comparison against goal-directed discovery.
- **Deduplication & cycle safety:** URLs are canonicalized (lowercased scheme/host, default ports and fragments stripped, tracking query params `utm_*`/`fbclid`/`gclid` removed, sorted query params). Both pre-fetch URLs and post-redirect `final_url`s are deduplicated so cycles and aliases never loop or emit duplicate items.
- **Static vs rendered pages:** v1 executes bounded static HTML/XML/document fetches (stripping `<script>`, `<style>`, `<noscript>`, `<template>`, `<svg>`, `<iframe>`). Any future browser/JS-rendering worker MUST consume the exact same `WebImportBounds`, domain policy, and egress IP-pinning guard; an exhausted budget or disallowed destination can never be delegated to a rendering worker.
- **Progress, partial failures & cancellation:** Discovery returns structured `items`, `skipped` (with reason codes), `failures` (partial non-seed errors), and `stats` (`fetched_pages`, `total_bytes_fetched`, `budget_exhausted`, `budget_exhausted_reason`, `cancelled`). Cooperative cancellation halts further fetches cleanly.

## 4. API Surface, Permissions & Audit (INV-1..INV-8)

- `POST /api/v1/web-imports/discover` — Requires authenticated `member` or `admin` (`401` unauthenticated, `403` wrong role e.g. `security`). SSRF-blocked seed URLs fail with `422` (`url_blocked`). Audits `web_import.discovered`.
- `POST /api/v1/web-imports/commit` — Requires authenticated `member` or `admin` and verifies caller ownership of the target `collection_id` within the token-bound tenant (cross-tenant or non-owned collection returns `404` with durable `permission.denied` audit via `WebImportService` denial guard). Re-fetches each selected URL through the SSRF guard, stores content in `ObjectStore`, creates or updates existing `Document` rows in-place by canonical `source_path` (repeat sync without duplicates), sets `acl_enforced=False`, enqueues ingestion after commit, and audits `web_import.committed` (+ `document.uploaded` on creates).

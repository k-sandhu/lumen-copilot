# features/audit — audit log + provenance drawer (#86)

The `/audit` surface (ADR-0007 IA, M2 Wave 1). An event table of
retrieval / answer / access-decision / action rows with filters and pagination;
clicking a row opens the design-system **ProvenanceDrawer** showing the
per-candidate allow/exclude ledger and the raw event payload (monospace ids).

## Boundaries

- **Consumes, never edits** the typed `@/api` boundary (`listAuditEvents`,
  frozen contract `GET /audit`, ADR-0004) and the `@/ui` design-system kit
  (`AuditRow`, `ProvenanceDrawer`, `Icon`). No transport lives here.
- **Auto-discovered** (ADR-0008 §3): `route.tsx` (`/audit`) + `nav.ts` are picked
  up by `routes/discovery.ts` via `import.meta.glob` — no central file is edited.

## Shape

```
route.tsx                 → /audit (lazy), auto-discovered
nav.ts                    → nav overlay entry, auto-discovered
index.ts                  → slice public surface
components/
  AuditPage.tsx           → RouteGuard + RequireCapability('audit.view') +
                            PageChrome shell (auth- and role-gated, #363)
  AuditPanel.tsx          → subtitle + KPIs + segmented filter + table + export
                            + pagination + ledger footer + drawer; every state
  AuditFilters.tsx        → actor / event-type / resource / time-window form
  AuditKpis.tsx           → client-side KPI tiles (events / denied / cited)
  AuditSegmented.tsx      → client-side segment filter over the fetched page
  ExportButton.tsx        → client-side CSV export of the visible rows, with
                            pending / success (live region) / error + retry
  LedgerFooter.tsx        → tamper-evident "Append-only ledger" footer
model/
  queries.ts              → TanStack Query over api/audit (cursor pagination)
  presentation.ts         → wire AuditEvent → kit AuditRow / ProvenanceDetail
  filterDraft.ts          → form draft ↔ wire filters (datetime-local → ISO-8601)
  metrics.ts              → client-side KPI/segment/CSV derivation (pure)
```

## Wireframe polish (#121)

The KPIs, the segmented type filter, and the CSV export are all derived
CLIENT-SIDE from the page `useAuditEvents` already returned — **no extra
backend call, no invented data**. KPIs are scoped honestly to "this page" (the
unit the cursor contract serves); the wireframe's "Avg latency" tile is
**omitted** because the frozen `AuditEvent` carries no latency field. The
footer states only what the contract guarantees (append-only), not a retention
SLA the MVP backend doesn't enforce.

### CSV export (#588)

The frozen contract has **no server export endpoint**, so the export serializes
the rows visible on the current page (bounded by the page size, 50) — the
button's accessible description says so. One click → one browser download named
`lumen-audit-YYYY-MM-DD-HH-MM-SS.csv` (UTC, never derived from event content).
The button shows `Exporting…` while pending, a polite live region announces
`Exported N events to <filename>`, and a failure to start the download renders
an alert with Retry. Cells beginning with `= + - @ TAB CR` are prefixed with an
apostrophe so spreadsheets open them as text (CSV/formula injection). The object
URL is revoked once, after the download is handed off (or on unmount). UTF-8, no
BOM. Covered by `ExportButton.test.tsx`, `metrics.test.ts`, and the Playwright
download test `tests/e2e/audit-export.spec.ts`.

## States (frontend/AGENTS.md "every state, not just success")

loading (skeleton rows) · empty (filtered vs. genuinely empty) · error with an
actionable retry · the 403/401 access-denied dead-end messaged without a
pointless retry (spec 0004 INV-5 / INV-4) · success table · selected-row drawer.

**Wrong role (#363).** Only `admin` and `security` can discover the screen: the
rail and the ⌘K palette omit "Audit log" for any other role (and while
`/auth/me` is still loading), and a direct `/audit` deep link renders one
forbidden page — the panel, its KPIs/filters/export/pagination, and every audit
request stay unmounted. The server's 403 (INV-5) remains the enforcement; the
panel's own 403 state still covers a role revoked mid-session.

## Trust invariant

`toProvenanceDetail` preserves **excluded** candidates, so a permission trim is
provable after the fact (mission filter #4 / spec 0004 §2.4).

/**
 * AuditPanel (#86) — the audit-log screen body. An event table of
 * retrieval / answer / access-decision / action rows (design-system `AuditRow`),
 * a filter bar (actor / event-type / resource / time), cursor pagination, and a
 * click-row → `ProvenanceDrawer` showing the per-candidate allow/exclude ledger
 * plus the raw event payload (monospace ids).
 *
 * Every async state is handled (frontend/AGENTS.md "every state, not just
 * success"): loading (skeleton rows), empty (filtered vs. genuinely empty),
 * error (actionable retry; 403/401 messaged distinctly per spec 0004 INV-5/4).
 * The table scrolls independently inside a `min-h-0` flex column so long logs
 * never force a whole-page scroll.
 *
 * Wireframe polish (#121): a subtitle, three CLIENT-SIDE KPI tiles (events /
 * access-denied / answers-cited — each scoped honestly to the fetched page;
 * latency omitted, not faked), a client-side segmented type filter over the
 * page, a client-side CSV export of the visible rows, and a tamper-evident
 * "Append-only ledger" footer. None of this adds a backend call — it derives
 * from the page `useAuditEvents` already returned.
 */
import { useMemo, useState } from 'react';
import { ApiError } from '@/api';
import type { AuditEvent } from '@/api';
import { ScrollArea } from '@/components/ScrollArea';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { AuditRow, ProvenanceDrawer, Icon } from '@/ui';
import { useAuditEvents, type AuditFilters as WireFilters } from '../model/queries';
import { toKitRow, toProvenanceDetail } from '../model/presentation';
import {
  EMPTY_DRAFT,
  draftToFilters,
  isEmptyDraft,
  type AuditFilterDraft,
} from '../model/filterDraft';
import { summarizeEvents, filterBySegment, type AuditSegment } from '../model/metrics';
import { AuditFilters } from './AuditFilters';
import { AuditKpis } from './AuditKpis';
import { AuditSegmented } from './AuditSegmented';
import { ExportButton } from './ExportButton';
import { LedgerFooter } from './LedgerFooter';

const EMPTY_EVENTS: AuditEvent[] = [];

const ALL_SEGMENTS: AuditSegment[] = ['all', 'retrieval', 'answer', 'action', 'access'];

/**
 * Per-segment counts over the fetched page, derived from `filterBySegment` so
 * each badge exactly matches what selecting that segment will show.
 */
function segmentCounts(events: readonly AuditEvent[]): Record<AuditSegment, number> {
  const counts = {} as Record<AuditSegment, number>;
  for (const seg of ALL_SEGMENTS) {
    counts[seg] = filterBySegment(events, seg).length;
  }
  return counts;
}

export function AuditPanel() {
  // Draft = what's in the form; applied = what's driving the query. Apply copies
  // draft → applied and resets pagination, so editing a field doesn't refetch
  // until the user commits it.
  const [draft, setDraft] = useState<AuditFilterDraft>(EMPTY_DRAFT);
  const [applied, setApplied] = useState<AuditFilterDraft>(EMPTY_DRAFT);
  // Cursor stack: each entry is the cursor for a page; lets us page back.
  const [cursorStack, setCursorStack] = useState<(string | undefined)[]>([undefined]);
  const [selected, setSelected] = useState<AuditEvent | null>(null);
  // Client-side narrowing of the fetched page (issue #121); resets per page.
  const [segment, setSegment] = useState<AuditSegment>('all');

  const cursor = cursorStack[cursorStack.length - 1];
  const filters: WireFilters = useMemo(
    () => ({ ...draftToFilters(applied), cursor }),
    [applied, cursor],
  );

  const query = useAuditEvents(filters);
  const hasFilters = !isEmptyDraft(applied);

  const pageEvents = query.data?.items ?? EMPTY_EVENTS;
  const metrics = useMemo(() => summarizeEvents(pageEvents), [pageEvents]);
  const counts = useMemo(() => segmentCounts(pageEvents), [pageEvents]);
  const visibleEvents = useMemo(() => filterBySegment(pageEvents, segment), [pageEvents, segment]);

  const apply = (): void => {
    setApplied(draft);
    setCursorStack([undefined]);
    setSegment('all');
    setSelected(null);
  };
  const clear = (): void => {
    setDraft(EMPTY_DRAFT);
    setApplied(EMPTY_DRAFT);
    setCursorStack([undefined]);
    setSegment('all');
    setSelected(null);
  };
  const nextPage = (): void => {
    const next = query.data?.next_cursor;
    if (next) {
      setCursorStack((s) => [...s, next]);
      setSegment('all');
      setSelected(null);
    }
  };
  const prevPage = (): void => {
    setCursorStack((s) => (s.length > 1 ? s.slice(0, -1) : s));
    setSegment('all');
    setSelected(null);
  };

  const detail = selected ? toProvenanceDetail(selected) : undefined;
  const showSummary = !query.isError && pageEvents.length > 0;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="lc-page-header">
        <div className="lc-page-header__inner">
          <div className="min-w-0">
            <span className="lc-page-header__eyebrow">Compliance &amp; Provenance</span>
            <h1 className="lc-page-header__title">Audit log</h1>
            <p className="lc-page-header__sub">
              Every retrieval, answer, and access decision — provable after the fact.
            </p>
          </div>
          <div className="lc-page-header__actions">
            <ExportButton events={visibleEvents} />
          </div>
        </div>
      </header>

      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 py-4 md:overflow-hidden md:px-6 md:py-5">
        {showSummary && (
          <WorkspacePanel workspace="audit" panel="summary" label="Audit summary">
            <AuditKpis metrics={metrics} loading={false} />
          </WorkspacePanel>
        )}

        <WorkspacePanel workspace="audit" panel="filters" label="Audit filters">
          <AuditFilters
            draft={draft}
            onChange={setDraft}
            onApply={apply}
            onClear={clear}
            fetching={query.isFetching}
          />
        </WorkspacePanel>

        <div className="min-h-[280px] flex-1 md:min-h-0">
          <WorkspacePanel
            workspace="audit"
            panel="events"
            label="Audit events"
            canHide={!query.isError}
            clampParentHeight
            className="lc-workspace-panel--fill"
          >
            <div className="lc-surface-card flex h-full min-h-[280px] flex-col overflow-hidden md:min-h-0">
              <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-border bg-surface-muted/40 px-4 py-2.5">
                <AuditSegmented value={segment} onChange={setSegment} counts={counts} />
                <span className="text-xs text-foreground-muted tabular-nums">
                  {visibleEvents.length} {visibleEvents.length === 1 ? 'event' : 'events'} visible
                </span>
              </div>

              <div className="min-h-0 flex-1">
                <ScrollArea viewportClassName="px-4 py-3">
                  <AuditTableBody
                    query={query}
                    events={visibleEvents}
                    hasFilters={hasFilters}
                    segment={segment}
                    onSelect={setSelected}
                    onClearFilters={clear}
                    onResetSegment={() => setSegment('all')}
                    selectedId={selected?.id ?? null}
                  />
                </ScrollArea>
              </div>

              <div className="shrink-0 border-t border-border bg-surface-muted/30">
                <Pagination
                  canPrev={cursorStack.length > 1}
                  canNext={Boolean(query.data?.next_cursor)}
                  onPrev={prevPage}
                  onNext={nextPage}
                  page={cursorStack.length}
                  count={visibleEvents.length}
                />
                <LedgerFooter shown={visibleEvents.length} />
              </div>
            </div>
          </WorkspacePanel>
        </div>
      </div>

      <ProvenanceDrawer
        open={selected !== null}
        detail={detail}
        onClose={() => setSelected(null)}
      />
    </div>
  );
}

type AuditQueryResult = ReturnType<typeof useAuditEvents>;

function AuditTableBody({
  query,
  events,
  hasFilters,
  segment,
  onSelect,
  onClearFilters,
  onResetSegment,
  selectedId,
}: {
  query: AuditQueryResult;
  /** The page narrowed by the client-side segment filter (issue #121). */
  events: AuditEvent[];
  hasFilters: boolean;
  segment: AuditSegment;
  onSelect: (event: AuditEvent) => void;
  onClearFilters: () => void;
  onResetSegment: () => void;
  selectedId: string | null;
}) {
  if (query.isPending) {
    return (
      <div role="status" aria-live="polite" aria-busy="true" className="space-y-2.5">
        <span className="sr-only">Loading audit events…</span>
        {[0, 1, 2, 3, 4, 5].map((i) => (
          <div
            key={i}
            className="flex items-center gap-3 rounded-[var(--r-md)] border border-border bg-surface p-3.5"
            aria-hidden="true"
          >
            <div className="lc-skeleton" style={{ width: 64 }} />
            <div className="grow space-y-2">
              <div className="lc-skeleton" style={{ width: '42%' }} />
              <div className="lc-skeleton" style={{ width: '68%', height: 10 }} />
            </div>
            <div className="lc-skeleton" style={{ width: 72 }} />
          </div>
        ))}
      </div>
    );
  }

  if (query.isError) {
    return (
      <AuditError
        error={query.error}
        onRetry={() => void query.refetch()}
        busy={query.isFetching}
      />
    );
  }

  const pageEmpty = query.data.items.length === 0;
  if (events.length === 0) {
    // Distinguish three empties: a server-filtered page with nothing, a
    // genuinely empty trail, and a non-empty page narrowed away by the
    // client-side segment chip (issue #121).
    const isSegmentEmpty = !pageEmpty;
    const isFilteredEmpty = pageEmpty && hasFilters;
    const isLedgerEmpty = pageEmpty && !hasFilters;
    const message = isSegmentEmpty
      ? 'No events of this type on this page. Pick another segment or page on.'
      : isFilteredEmpty
        ? 'No events match these filters. Try widening the time window or clearing a filter.'
        : 'Nothing has been recorded yet. Retrieval, answer, and access decisions will appear here.';

    return (
      <div className="overflow-y-auto py-2">
        <div className="lc-empty-hero !py-6">
          <span className="lc-empty-hero__icon" aria-hidden="true">
            <Icon name={isFilteredEmpty || isSegmentEmpty ? 'filter' : 'shield-check'} />
          </span>
          <div>
            <h2 className="lc-empty-hero__title">
              {segment === 'all' ? 'No audit events' : 'No events in this segment'}
            </h2>
            <p className="lc-empty-hero__body">{message}</p>
          </div>
          {isFilteredEmpty ? (
            <div className="lc-empty-hero__actions">
              <button type="button" onClick={onClearFilters} className="lc-btn-secondary">
                Clear filters
              </button>
            </div>
          ) : isSegmentEmpty ? (
            <div className="lc-empty-hero__actions">
              <button type="button" onClick={onResetSegment} className="lc-btn-secondary">
                Show all types
              </button>
            </div>
          ) : null}
          {isLedgerEmpty ? (
            <div className="lc-empty-hero__grid">
              <div className="lc-empty-hero__tile">
                <div className="lc-empty-hero__tile-head">
                  <Icon name="search" />
                  <span>Retrieval provenance</span>
                </div>
                <p>
                  Captures every candidate passage considered, allowed, or excluded at query time.
                </p>
              </div>
              <div className="lc-empty-hero__tile">
                <div className="lc-empty-hero__tile-head">
                  <Icon name="file-text" />
                  <span>Citation lineage</span>
                </div>
                <p>
                  Traces generated responses back to source documents and recorded model payloads.
                </p>
              </div>
              <div className="lc-empty-hero__tile">
                <div className="lc-empty-hero__tile-head">
                  <Icon name="lock" />
                  <span>Access decisions</span>
                </div>
                <p>
                  Preserves permission checks and policy outcomes in a tamper-evident append-only
                  trail.
                </p>
              </div>
            </div>
          ) : null}
        </div>
      </div>
    );
  }

  return (
    <ul aria-label="Audit events" className="space-y-1.5">
      {events.map((event) => (
        <li key={event.id}>
          <AuditRow
            event={toKitRow(event)}
            onSelect={() => onSelect(event)}
            className={
              selectedId === event.id
                ? 'ring-2 ring-accent ring-offset-1 ring-offset-surface'
                : undefined
            }
          />
        </li>
      ))}
    </ul>
  );
}

function AuditError({
  error,
  onRetry,
  busy,
}: {
  error: unknown;
  onRetry: () => void;
  busy: boolean;
}) {
  // Spec 0004: a non-admin/non-security caller gets 403 (INV-5); an
  // expired/missing token gets 401 (INV-4). Both are dead-ends a retry won't
  // fix, so we message them honestly instead of offering a pointless retry.
  const status = error instanceof ApiError ? error.status : 0;
  const forbidden = status === 403 || status === 401;
  const message =
    error instanceof ApiError ? error.displayMessage : 'Could not load the audit log.';

  return (
    <div role="alert" className="space-y-2 px-2 py-6 text-sm">
      <p className="flex items-center gap-2 font-medium text-danger">
        <Icon name="alert-triangle" />
        {forbidden ? 'You don’t have access to the audit log' : 'Couldn’t load the audit log'}
      </p>
      <p className="text-foreground-muted">
        {forbidden ? 'The audit trail is restricted to admin and security roles.' : message}
      </p>
      {!forbidden ? (
        <button
          type="button"
          onClick={onRetry}
          disabled={busy}
          className="rounded-md border border-border bg-surface px-3 py-1.5 hover:bg-surface-muted disabled:opacity-60"
        >
          {busy ? 'Retrying…' : 'Retry'}
        </button>
      ) : null}
    </div>
  );
}

function Pagination({
  canPrev,
  canNext,
  onPrev,
  onNext,
  page,
  count,
}: {
  canPrev: boolean;
  canNext: boolean;
  onPrev: () => void;
  onNext: () => void;
  page: number;
  count: number;
}) {
  return (
    <nav
      aria-label="Audit pagination"
      className="flex shrink-0 items-center justify-between gap-3 px-4 py-2.5 text-xs"
    >
      <span className="font-medium text-foreground-muted tabular-nums">
        Page {page}
        {count > 0 ? ` · ${count} event${count === 1 ? '' : 's'}` : ''}
      </span>
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={onPrev}
          disabled={!canPrev}
          className="lc-btn-secondary !min-h-[30px] !px-3 !text-xs"
        >
          Previous
        </button>
        <button
          type="button"
          onClick={onNext}
          disabled={!canNext}
          className="lc-btn-secondary !min-h-[30px] !px-3 !text-xs"
        >
          Next
        </button>
      </div>
    </nav>
  );
}

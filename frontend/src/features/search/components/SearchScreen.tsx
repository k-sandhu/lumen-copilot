/**
 * SearchScreen (#84, polished #118) — the search feature root. Composes a page
 * head, the composer, a TWO-COLUMN body (filter sidebar left, answer + results
 * right), the optional cited direct answer, the ranked result rows, and the
 * permission-trim notice, and implements every async state (frontend/AGENTS.md
 * "every state, not just success"):
 *
 *   initial  → a prompt to search + the saved-searches list (#385)
 *   loading  → skeleton rows while the search runs
 *   error    → an actionable message with retry (401/422 surfaced distinctly)
 *   empty    → "no results" for a submitted query that matched nothing
 *   success  → direct answer (if any) + trim notice + ranked rows
 *
 * Filters (#118) are backed by the REAL `/search` contract only: a collection
 * scope (`collection_id`), a source-kind scope (`source`, the frozen
 * `ResultSource` enum) AND a content-type scope (`type`) ALL drive the server
 * query. Routing every facet through the server keeps `results`, `direct_answer`
 * and `hidden_count` coherent: a visible direct answer always cites passages that
 * are present in `results` (spec 0004 INV-3) — a client-only type filter could
 * hide a cited row and leave the answer with dropped/literal citations, so it is
 * deliberately not used. No invented connectors.
 *
 * The draft query, the submitted query and the filter state are the only
 * client-side state and live here; the results are server state via `useSearch`
 * (never mirrored into a store). The results pane scrolls independently of the
 * pinned composer (min-h-0 + ScrollArea).
 */
import { useMemo, useRef, useState } from 'react';
import { ApiError } from '@/api';
import type { Collection, ResultSource, SavedSearch, SearchResult } from '@/api';
import { useCurrentUser } from '@/features/auth';
import { ScrollArea } from '@/components/ScrollArea';
import { cn } from '@/lib/cn';
import { Icon } from '@/ui';
import { SOURCE_FILTERS, sourceLabel } from '../model/presentation';
import {
  useCreateSavedSearch,
  useRecentSearches,
  useSearch,
  useSearchCollections,
} from '../model/queries';
import { SearchTypeahead } from './SearchTypeahead';
import { DirectAnswerBlock } from './DirectAnswerBlock';
import { ResultPreviewDrawer } from './ResultPreviewDrawer';
import { validMediaTimeSpan } from '@/lib/mediaTime';
import { SearchResultRow } from './SearchResultRow';
import { SearchFilters, type SearchFilterState } from './SearchFilters';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { SavedSearchesPanel } from './SavedSearchesPanel';
import { TrimNotice } from './TrimNotice';

const STARTER_QUERIES = [
  'PTO and leave policy',
  'Onboarding checklist',
  'Security access policy',
  'Quarterly roadmap',
] as const;

/** The document a clicked result opened (#375), or null while none is open. */
interface OpenPreview {
  documentId: string;
  title: string;
  initialTimeMs?: number;
}

/** Map a transport failure to a user-facing, actionable message. */
function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 401) return 'Your session expired. Sign in again to search.';
    if (error.status === 403) return 'You don’t have permission to run this search.';
    if (
      error.status === 408 ||
      error.status === 504 ||
      error.problem?.code === 'request_timeout' ||
      error.problem?.code === 'search_timeout'
    ) {
      return 'Search timed out before finishing. Please try again or narrow your query.';
    }
    if (error.status === 503 && error.problem?.code === 'llm_unconfigured') {
      return 'Search is temporarily unavailable — the answer service isn’t configured yet. Try again shortly.';
    }
    if (error.status === 503 && error.problem?.code === 'search_unavailable') {
      return 'The search service is temporarily unavailable. Please try again.';
    }
    if (error.status === 422) return 'That query couldn’t be understood. Try rephrasing it.';
    return error.displayMessage || 'Search failed. Please try again.';
  }
  return 'Search failed. Please try again.';
}

export function SearchScreen() {
  const [draft, setDraft] = useState('');
  const [submitted, setSubmitted] = useState('');
  const [filters, setFilters] = useState<SearchFilterState>({});
  const [preview, setPreview] = useState<OpenPreview | null>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);

  // Collection, source AND content-type are ALL server params: routing every
  // facet through `/search` keeps results + direct_answer + hidden_count coherent
  // (the server re-derives the answer over the filtered, permission-trimmed set),
  // so a visible answer's citations always resolve to a row in `results` (INV-3).
  const query = useSearch({
    q: submitted,
    collection_id: filters.collectionId,
    source: filters.source,
    type: filters.type,
  });
  const collections = useSearchCollections();
  const recentSearches = useRecentSearches();
  const me = useCurrentUser();
  const currentUserId = me.data?.id;
  const data = query.data;
  const collectionItems = useMemo(() => collections.data?.items ?? [], [collections.data]);
  const collectionNames = useMemo(
    () => Object.fromEntries(collectionItems.map((c) => [c.id, c.name])),
    [collectionItems],
  );
  const recentItems = useMemo(() => recentSearches.data?.items ?? [], [recentSearches.data]);

  // Applying a saved search (typeahead or the saved list, #385) re-runs `/search`
  // with its query AND its recorded filters (spec 0005 §2).
  const applySaved = (s: SavedSearch) => {
    setDraft(s.query);
    setFilters({
      ...(s.collection_id ? { collectionId: s.collection_id } : {}),
      ...(s.source ? { source: s.source } : {}),
      ...(s.type ? { type: s.type } : {}),
    });
    setSubmitted(s.query.trim());
  };

  const cancelSearch = () => {
    setSubmitted('');
    searchInputRef.current?.focus();
  };

  const runQuery = (q: string) => {
    const next = q.trim();
    setDraft(q);
    if (!next) return;
    if (next === submitted && query.isError) {
      void query.refetch();
    } else {
      setSubmitted(next);
    }
  };

  const resetSearch = () => {
    setDraft('');
    setSubmitted('');
    setFilters({});
    setPreview(null);
    searchInputRef.current?.focus();
  };

  const scopeToSpace = (collectionId: string) => {
    setFilters((current) => ({
      ...current,
      collectionId: current.collectionId === collectionId ? undefined : collectionId,
    }));
    searchInputRef.current?.focus();
  };

  const scopeToSource = (source: ResultSource) => {
    setFilters((current) => ({
      ...current,
      source: current.source === source ? undefined : source,
    }));
    searchInputRef.current?.focus();
  };

  const results = useMemo(() => data?.results ?? [], [data]);

  // Index the server-returned (already type-filtered) results by id so each of
  // the direct answer's citations resolves to a source the user can see.
  const resultsById = useMemo(() => {
    const map = new Map<string, SearchResult>();
    for (const r of results) map.set(r.id, r);
    return map;
  }, [results]);

  const hasQuery = submitted.trim().length > 0;
  const hasFilter = Boolean(filters.collectionId || filters.source || filters.type);
  const activeSpaceName = filters.collectionId ? collectionNames[filters.collectionId] : undefined;
  const isLoading = hasQuery && (query.isLoading || (query.isFetching && !data));
  const isError = hasQuery && !isLoading && query.isError;
  const isEmpty =
    hasQuery && query.isSuccess && (data?.results.length ?? 0) === 0 && !data?.direct_answer;
  const announcement = !hasQuery
    ? 'Ready to search.'
    : isLoading
      ? 'Searching.'
      : isError
        ? errorMessage(query.error)
        : query.isSuccess
          ? `${results.length} ${results.length === 1 ? 'result' : 'results'} for ${submitted}.`
          : '';

  return (
    <div className="flex h-full min-h-0 flex-col bg-[var(--bg)]">
      {/* Page head + pinned composer — stay put while results scroll below. */}
      <header className="lc-page-header">
        <div className="mx-auto w-full max-w-6xl">
          <div className="lc-page-header__inner">
            <div>
              <h1 className="lc-page-header__title">Search</h1>
              <p className="lc-page-header__sub">
                Find answers, passages, and files across your connected sources and uploaded
                documents.
              </p>
            </div>
          </div>

          <div className="mt-3">
            <SearchTypeahead
              inputRef={searchInputRef}
              value={draft}
              onChange={(next) => {
                setDraft(next);
                if (!next.trim()) {
                  setSubmitted('');
                  setFilters({});
                  setPreview(null);
                }
              }}
              onRunQuery={runQuery}
              onApplySaved={applySaved}
              busy={hasQuery && (isLoading || query.isFetching)}
              activeQuery={submitted}
            />
            {!hasQuery && (activeSpaceName || filters.source) ? (
              <div className="mt-2.5 flex flex-wrap items-center gap-2 text-xs text-foreground-muted">
                <span>Active scope:</span>
                {activeSpaceName ? (
                  <span className="inline-flex items-center gap-1.5 rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] px-2.5 py-0.5 font-medium text-[var(--accent-strong)]">
                    <span>{activeSpaceName}</span>
                    <button
                      type="button"
                      aria-label={`Remove ${activeSpaceName} space filter`}
                      onClick={() => setFilters((cur) => ({ ...cur, collectionId: undefined }))}
                      className="rounded-full p-0.5 transition-colors hover:bg-surface/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                    >
                      <Icon name="x" className="h-3 w-3" />
                    </button>
                  </span>
                ) : null}
                {filters.source ? (
                  <span className="inline-flex items-center gap-1.5 rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] px-2.5 py-0.5 font-medium text-[var(--accent-strong)]">
                    <span>{sourceLabel(filters.source)}</span>
                    <button
                      type="button"
                      aria-label={`Remove ${sourceLabel(filters.source)} source filter`}
                      onClick={() => setFilters((cur) => ({ ...cur, source: undefined }))}
                      className="rounded-full p-0.5 transition-colors hover:bg-surface/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                    >
                      <Icon name="x" className="h-3 w-3" />
                    </button>
                  </span>
                ) : null}
              </div>
            ) : null}
          </div>
        </div>
      </header>

      <p role="status" aria-live="polite" className="sr-only">
        {announcement}
      </p>
      {/* Independently scrollable results pane — vertical only (#364): a
          horizontal axis would let one wide child stretch the pane past a
          mobile viewport and clip the answer, chips and inspector. */}
      <ScrollArea horizontal={false} viewportClassName="px-4 py-5 sm:px-6">
        <div className="mx-auto w-full max-w-6xl">
          {!hasQuery ? (
            <InitialState
              collections={collectionItems}
              activeCollectionId={filters.collectionId}
              activeSource={filters.source}
              recentQueries={recentItems.map((r) => r.query)}
              collectionNames={collectionNames}
              onSelectSpace={scopeToSpace}
              onSelectSource={scopeToSource}
              onRunQuery={(q) => {
                setDraft(q);
                setSubmitted(q.trim());
              }}
              onRunSaved={applySaved}
            />
          ) : isLoading ? (
            <LoadingState onCancel={cancelSearch} />
          ) : isError ? (
            <ErrorState message={errorMessage(query.error)} onRetry={() => void query.refetch()} />
          ) : isEmpty && !hasFilter ? (
            // Truly nothing matched (no active scope) — a rich recovery empty state.
            <EmptyState query={data?.query ?? submitted} onClearSearch={resetSearch} />
          ) : data ? (
            <div className="flex flex-col gap-5 md:flex-row">
              {/* LEFT: filter sidebar — backed by the real contract only. Kept
                  visible even on a filtered-empty result so the active scope is
                  always visible and clearable. */}
              <WorkspacePanel
                as="aside"
                workspace="search"
                panel="filters"
                label="Search filters"
                initialWidth={244}
                maxWideWidth={0.38}
                className="shrink-0"
              >
                <div className="lc-surface-card p-3.5 md:sticky md:top-0">
                  <SearchFilters
                    state={filters}
                    onChange={setFilters}
                    collections={collectionItems}
                    collectionsLoading={collections.isLoading}
                    results={results}
                  />
                </div>
              </WorkspacePanel>

              {/* RIGHT: direct answer + ranked results. */}
              <div className="min-w-0 flex-1 space-y-4">
                {results.length === 0 ? (
                  // The active scope filtered every row away. Keep the sidebar
                  // (above) so the user can see and clear the scope, and offer a
                  // one-click reset here.
                  <FilteredEmptyState
                    query={data.query}
                    onClearFilters={() => setFilters({})}
                    onClearSearch={resetSearch}
                  />
                ) : (
                  <>
                    {data.direct_answer ? (
                      <DirectAnswerBlock
                        answer={data.direct_answer}
                        resultsById={resultsById}
                        currentUserId={currentUserId}
                        onOpenDocument={(documentId, title, initialTimeMs) =>
                          setPreview({
                            documentId,
                            title,
                            ...(initialTimeMs !== undefined ? { initialTimeMs } : {}),
                          })
                        }
                      />
                    ) : null}

                    <ResultsToolbar
                      count={results.length}
                      filtered={hasFilter}
                      query={data.query}
                      filters={filters}
                    />

                    <TrimNotice hiddenCount={data.hidden_count} />

                    <ul
                      className="divide-y divide-border rounded-[var(--r-lg)] border border-border bg-surface"
                      aria-label="Search results"
                    >
                      {results.map((result) => {
                        // Only a result that resolves to a document is openable
                        // (#375); rows without one stay non-interactive.
                        const documentId = result.document_id;
                        const mediaSpan = validMediaTimeSpan(
                          result.time_start_ms,
                          result.time_end_ms,
                        );
                        return (
                          <li
                            key={result.id}
                            className="first:[&>article]:rounded-t-[var(--r-lg)] last:[&>article]:rounded-b-[var(--r-lg)]"
                          >
                            <SearchResultRow
                              result={result}
                              currentUserId={currentUserId}
                              {...(documentId
                                ? {
                                    onOpen: () =>
                                      setPreview({
                                        documentId,
                                        title: result.title,
                                        ...(mediaSpan ? { initialTimeMs: mediaSpan.startMs } : {}),
                                      }),
                                  }
                                : {})}
                            />
                          </li>
                        );
                      })}
                    </ul>
                  </>
                )}
              </div>
            </div>
          ) : null}
        </div>
      </ScrollArea>

      {/* The document a clicked result opened (#375). */}
      {preview ? (
        <ResultPreviewDrawer
          documentId={preview.documentId}
          title={preview.title}
          {...(preview.initialTimeMs !== undefined ? { initialTimeMs: preview.initialTimeMs } : {})}
          onClose={() => setPreview(null)}
        />
      ) : null}
    </div>
  );
}

function ResultsToolbar({
  count,
  filtered,
  query,
  filters,
}: {
  count: number;
  filtered: boolean;
  query: string;
  filters: SearchFilterState;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <p className="text-sm tabular-nums text-foreground-muted">
        <strong className="font-semibold text-foreground">{count}</strong>{' '}
        {count === 1 ? 'result' : 'results'} · permission-trimmed
        {filtered ? ' · filtered' : ''}
      </p>
      {/* Keyed on the search it would save, so a confirmation never outlives it. */}
      <SaveSearchControl
        key={JSON.stringify([query, filters.collectionId, filters.source, filters.type])}
        query={query}
        filters={filters}
      />
    </div>
  );
}

/**
 * "Save search" — names the current query + filters into a saved search. Inline
 * (a button that expands to a small name field), so the user never leaves the
 * results. A successful save is confirmed inline (#385) and points at where it
 * now lives; applying it later re-runs the same /search (the saved list on the
 * search home, or the typeahead).
 */
function SaveSearchControl({ query, filters }: { query: string; filters: SearchFilterState }) {
  const create = useCreateSavedSearch();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState('');
  const [savedName, setSavedName] = useState<string | null>(null);

  if (!query.trim()) return null;

  function submit(e: React.FormEvent) {
    e.preventDefault();
    const n = name.trim();
    if (!n) return;
    create.mutate(
      {
        name: n,
        query,
        ...(filters.collectionId ? { collection_id: filters.collectionId } : {}),
        ...(filters.source ? { source: filters.source } : {}),
        ...(filters.type ? { type: filters.type } : {}),
      },
      {
        onSuccess: (saved) => {
          setOpen(false);
          setName('');
          setSavedName(saved.name);
        },
      },
    );
  }

  if (!open) {
    return (
      <div className="flex shrink-0 items-center gap-2">
        {/* Polite live region so the confirmation is announced, not just shown. */}
        <span role="status" aria-live="polite" className="text-xs text-ok">
          {savedName ? (
            <>
              Saved “{savedName}” <span aria-hidden="true">✓</span>
              <span className="text-foreground-muted"> · listed under Saved searches</span>
            </>
          ) : null}
        </span>
        <button
          type="button"
          onClick={() => {
            setSavedName(null);
            setOpen(true);
          }}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs font-medium text-foreground-muted hover:bg-surface-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          <Icon name="list" className="h-3.5 w-3.5" />
          Save search
        </button>
      </div>
    );
  }

  return (
    <form onSubmit={submit} className="flex shrink-0 items-center gap-2">
      <input
        autoFocus
        name="saved-search-name"
        autoComplete="off"
        value={name}
        onChange={(e) => setName(e.target.value)}
        aria-label="Saved search name"
        placeholder="Name this search…"
        maxLength={200}
        className="w-44 rounded-md border border-border bg-surface px-2.5 py-1 text-xs text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      />
      <button
        type="submit"
        disabled={create.isPending || name.trim().length === 0}
        className="rounded-md bg-accent px-2.5 py-1 text-xs font-medium text-[var(--accent-contrast)] transition-[filter] hover:brightness-105 disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        {create.isPending ? 'Saving…' : 'Save'}
      </button>
      <button
        type="button"
        onClick={() => {
          setOpen(false);
          setName('');
        }}
        className="rounded-md px-2 py-1 text-xs text-foreground-muted transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        Cancel
      </button>
      {create.isError ? (
        <span role="alert" className="text-xs text-danger">
          Couldn’t save.
        </span>
      ) : null}
    </form>
  );
}

function InitialState({
  collections,
  activeCollectionId,
  activeSource,
  recentQueries,
  collectionNames,
  onSelectSpace,
  onSelectSource,
  onRunQuery,
  onRunSaved,
}: {
  collections: Collection[];
  activeCollectionId?: string;
  activeSource?: ResultSource;
  recentQueries: string[];
  collectionNames: Readonly<Record<string, string>>;
  onSelectSpace: (collectionId: string) => void;
  onSelectSource: (source: ResultSource) => void;
  onRunQuery: (query: string) => void;
  onRunSaved: (saved: SavedSearch) => void;
}) {
  return (
    <div className="grid grid-cols-1 items-start gap-5 lg:grid-cols-12">
      {/* Main column: starter queries + scope filters + recents (no brochure tiles). */}
      <div className="lg:col-span-7">
        <div className="lc-surface-card space-y-5 p-5">
          <div>
            <h2 className="text-sm font-semibold text-foreground">
              Search across your connected sources and uploaded documents.
            </h2>
            <p className="mt-1 max-w-[65ch] text-xs leading-relaxed text-foreground-muted">
              Results are permission-trimmed with cited answers drawn strictly from passages you can
              access.
            </p>
          </div>

          <div className="space-y-2">
            <p className="text-xs font-medium text-foreground-muted">Try a query</p>
            <div className="flex flex-wrap gap-2">
              {STARTER_QUERIES.map((q) => (
                <button
                  key={q}
                  type="button"
                  onClick={() => onRunQuery(q)}
                  className="inline-flex items-center gap-1.5 rounded-full border border-border bg-[var(--surface-2)] px-3 py-1.5 text-xs font-medium text-foreground transition-colors hover:border-[var(--accent-line)] hover:bg-[var(--accent-weak)] hover:text-[var(--accent-strong)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                >
                  <Icon
                    name="search"
                    className="h-3.5 w-3.5 shrink-0 text-foreground-muted"
                    aria-hidden="true"
                  />
                  <span>{q}</span>
                </button>
              ))}
            </div>
          </div>

          <div className="space-y-2 border-t border-border pt-4">
            <p className="text-xs font-medium text-foreground-muted">Scope by source</p>
            <div className="flex flex-wrap gap-2" role="group" aria-label="Filter by source">
              {SOURCE_FILTERS.map((source) => {
                const active = activeSource === source;
                return (
                  <button
                    key={source}
                    type="button"
                    aria-pressed={active}
                    onClick={() => onSelectSource(source)}
                    className={cn(
                      'inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
                      active
                        ? 'border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)]'
                        : 'border-border bg-surface text-foreground hover:border-[var(--border-strong)] hover:bg-surface-muted',
                    )}
                  >
                    <span>{sourceLabel(source)}</span>
                  </button>
                );
              })}
            </div>
          </div>

          {collections.length > 0 ? (
            <div className="space-y-2 border-t border-border pt-4">
              <p className="text-xs font-medium text-foreground-muted">Scope by Space</p>
              <div className="flex flex-wrap gap-2">
                {collections.map((c) => {
                  const active = activeCollectionId === c.id;
                  return (
                    <button
                      key={c.id}
                      type="button"
                      aria-pressed={active}
                      onClick={() => onSelectSpace(c.id)}
                      className={cn(
                        'inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
                        active
                          ? 'border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)]'
                          : 'border-border bg-surface text-foreground hover:border-[var(--border-strong)] hover:bg-surface-muted',
                      )}
                    >
                      <Icon name="database" className="h-3 w-3 shrink-0" aria-hidden="true" />
                      <span className="max-w-[14rem] truncate">{c.name}</span>
                      <span className="rounded-full bg-[var(--surface-3)] px-1.5 py-0.25 text-xs tabular-nums text-foreground-muted">
                        {c.document_count}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          ) : null}

          {recentQueries.length > 0 ? (
            <div className="space-y-2 border-t border-border pt-4">
              <p className="text-xs font-medium text-foreground-muted">Recent searches</p>
              <div className="flex flex-wrap gap-2">
                {recentQueries.slice(0, 6).map((q) => (
                  <button
                    key={q}
                    type="button"
                    onClick={() => onRunQuery(q)}
                    className="inline-flex max-w-[16rem] items-center gap-1.5 rounded-full border border-border bg-[var(--surface-2)] px-3 py-1 text-xs text-foreground transition-colors hover:border-[var(--border-strong)] hover:bg-[var(--surface-3)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                  >
                    <Icon
                      name="clock"
                      className="h-3 w-3 shrink-0 text-foreground-muted"
                      aria-hidden="true"
                    />
                    <span className="truncate">{q}</span>
                  </button>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      </div>

      {/* Side column: flat hairline Saved searches panel */}
      <div className="lg:col-span-5">
        <WorkspacePanel
          workspace="search"
          panel="saved"
          label="Saved searches"
          className="lc-surface-card w-full p-4"
        >
          <SavedSearchesPanel collectionNames={collectionNames} onRun={onRunSaved} />
        </WorkspacePanel>
      </div>
    </div>
  );
}

function LoadingState({ onCancel }: { onCancel: () => void }) {
  return (
    <div
      aria-busy="true"
      aria-label="Searching"
      className="divide-y divide-border rounded-[var(--r-lg)] border border-border bg-surface"
    >
      <div className="flex items-center justify-between gap-3 px-4 py-2.5 text-xs text-foreground-muted">
        <span className="inline-flex items-center gap-2 font-medium">
          <Icon
            name="search"
            className="h-3.5 w-3.5 motion-safe:animate-pulse"
            aria-hidden="true"
          />
          Searching…
        </span>
        <button
          type="button"
          onClick={onCancel}
          aria-label="Cancel search"
          className="rounded-md px-2 py-1 text-xs font-medium text-foreground-muted transition-colors hover:bg-surface-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          Cancel
        </button>
      </div>
      {[0, 1, 2].map((i) => (
        <div key={i} className="px-4 py-4">
          <div className="lc-skeleton" style={{ width: '38%' }} />
          <div className="lc-skeleton" style={{ width: '96%', marginTop: 10 }} />
          <div className="lc-skeleton" style={{ width: '78%', marginTop: 8 }} />
        </div>
      ))}
    </div>
  );
}

function ErrorState({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div
      role="alert"
      className="lc-surface-card flex flex-col items-center gap-3 border-danger/40 p-8 text-center"
      style={{
        background: 'color-mix(in srgb, var(--danger) 6%, var(--surface))',
      }}
    >
      <span
        aria-hidden="true"
        className="grid h-10 w-10 place-items-center rounded-lg border border-danger/30 bg-[var(--danger-weak)] text-danger"
      >
        <Icon name="alert-triangle" className="h-5 w-5" />
      </span>
      <p className="text-sm font-medium text-danger">{message}</p>
      <button type="button" onClick={onRetry} className="lc-btn-secondary">
        Try again
      </button>
    </div>
  );
}

function EmptyState({ query, onClearSearch }: { query: string; onClearSearch: () => void }) {
  return (
    <div className="lc-empty-state">
      <div className="lc-empty-state__icon" aria-hidden="true">
        <Icon name="search" />
      </div>
      <div>
        <h2 className="lc-empty-state__title">
          No results for <span className="text-[var(--accent-strong)]">“{query}”</span>.
        </h2>
        <p className="lc-empty-state__body">
          Try broader wording, check spelling, or verify the file has finished indexing.
        </p>
      </div>
      <div className="lc-empty-state__actions">
        <button type="button" onClick={onClearSearch} className="lc-btn-secondary">
          Start a new search
        </button>
      </div>
    </div>
  );
}

/**
 * When the active scope filters (collection / source / type) leave no results,
 * keep the sidebar (rendered alongside) and offer a one-click reset of the scope
 * so the user is never stranded with an empty pane and an invisible filter.
 */
function FilteredEmptyState({
  query,
  onClearFilters,
  onClearSearch,
}: {
  query: string;
  onClearFilters: () => void;
  onClearSearch: () => void;
}) {
  return (
    <div role="status" className="lc-empty-state">
      <div className="lc-empty-state__icon" aria-hidden="true">
        <Icon name="filter" />
      </div>
      <div>
        <h2 className="lc-empty-state__title">No matching results</h2>
        <p className="lc-empty-state__body">
          No results for <span className="font-medium text-foreground">“{query}”</span> under the
          active filters.
        </p>
      </div>
      <div className="lc-empty-state__actions">
        <button type="button" onClick={onClearFilters} className="lc-btn-primary">
          Clear filters
        </button>
        <button type="button" onClick={onClearSearch} className="lc-btn-secondary">
          Start a new search
        </button>
      </div>
    </div>
  );
}

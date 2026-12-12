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
import { useMemo, useState } from 'react';
import { ApiError } from '@/api';
import type { SavedSearch, SearchResult } from '@/api';
import { ScrollArea } from '@/components/ScrollArea';
import { Icon } from '@/ui';
import { useCreateSavedSearch, useSearch, useSearchCollections } from '../model/queries';
import { SearchTypeahead } from './SearchTypeahead';
import { DirectAnswerBlock } from './DirectAnswerBlock';
import { ResultPreviewDrawer } from './ResultPreviewDrawer';
import { validMediaTimeSpan } from '@/lib/mediaTime';
import { SearchResultRow } from './SearchResultRow';
import { SearchFilters, type SearchFilterState } from './SearchFilters';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { SavedSearchesPanel } from './SavedSearchesPanel';
import { TrimNotice } from './TrimNotice';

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
    if (error.status === 503 && error.problem?.code === 'llm_unconfigured') {
      return 'Search is temporarily unavailable — the answer service isn’t configured yet. Try again shortly.';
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
  const data = query.data;
  const collectionNames = useMemo(
    () => Object.fromEntries((collections.data?.items ?? []).map((c) => [c.id, c.name])),
    [collections.data],
  );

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
  const announcement = !hasQuery
    ? 'Ready to search.'
    : query.isFetching
      ? 'Searching.'
      : query.isError
        ? 'Search failed. Try again.'
        : query.isSuccess
          ? `${results.length} ${results.length === 1 ? 'result' : 'results'} for ${submitted}.`
          : '';
  const isLoading = hasQuery && query.isLoading;
  const isError = hasQuery && query.isError;
  const isEmpty =
    hasQuery && query.isSuccess && (data?.results.length ?? 0) === 0 && !data?.direct_answer;

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* Page head + pinned composer — stay put while results scroll below. */}
      <div className="shrink-0 border-b border-border bg-surface px-6 pb-4 pt-5">
        <div className="mx-auto w-full max-w-5xl">
          <header className="mb-4">
            <h1 className="text-xl font-semibold text-foreground">Search</h1>
            <p className="mt-1 text-sm text-foreground-muted">
              One permissioned box across your connected sources and uploaded documents.
            </p>
          </header>
          <SearchTypeahead
            value={draft}
            onChange={(next) => {
              setDraft(next);
              if (!next.trim()) {
                setSubmitted('');
                setFilters({});
                setPreview(null);
              }
            }}
            onRunQuery={(q) => {
              setDraft(q);
              setSubmitted(q.trim());
            }}
            onApplySaved={applySaved}
            busy={hasQuery && (isLoading || query.isFetching)}
          />
        </div>
      </div>

      <p role="status" aria-live="polite" className="sr-only">
        {announcement}
      </p>
      {/* Independently scrollable results pane — vertical only (#364): a
          horizontal axis would let one wide child stretch the pane past a
          mobile viewport and clip the answer, chips and inspector. */}
      <ScrollArea horizontal={false} viewportClassName="px-6 py-6">
        <div className="mx-auto w-full max-w-5xl">
          {!hasQuery ? (
            <InitialState collectionNames={collectionNames} onRunSaved={applySaved} />
          ) : isLoading ? (
            <LoadingState />
          ) : isError ? (
            <ErrorState message={errorMessage(query.error)} onRetry={() => void query.refetch()} />
          ) : isEmpty && !hasFilter ? (
            // Truly nothing matched (no active scope) — a plain empty state.
            <EmptyState query={data?.query ?? submitted} />
          ) : data ? (
            <div className="flex flex-col gap-6 md:flex-row">
              {/* LEFT: filter sidebar — backed by the real contract only. Kept
                  visible even on a filtered-empty result so the active scope is
                  always visible and clearable. */}
              <WorkspacePanel
                as="aside"
                workspace="search"
                panel="filters"
                label="Search filters"
                initialWidth={240}
                maxWideWidth={0.38}
                className="shrink-0"
              >
                <div className="rounded-lg border border-border bg-surface p-4 md:sticky md:top-0">
                  <SearchFilters
                    state={filters}
                    onChange={setFilters}
                    collections={collections.data?.items ?? []}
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
                  <FilteredEmptyState query={data.query} onClear={() => setFilters({})} />
                ) : (
                  <>
                    {data.direct_answer ? (
                      <DirectAnswerBlock
                        answer={data.direct_answer}
                        resultsById={resultsById}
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

                    <ul className="space-y-3" aria-label="Search results">
                      {results.map((result) => {
                        // Only a result that resolves to a document is openable
                        // (#375); rows without one stay non-interactive.
                        const documentId = result.document_id;
                        const mediaSpan = validMediaTimeSpan(
                          result.time_start_ms,
                          result.time_end_ms,
                        );
                        return (
                          <li key={result.id}>
                            <SearchResultRow
                              result={result}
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
    <div className="flex items-center justify-between gap-3">
      <p className="text-sm text-foreground-muted">
        <b className="text-foreground">{count}</b> {count === 1 ? 'result' : 'results'} ·
        permission-trimmed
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
        value={name}
        onChange={(e) => setName(e.target.value)}
        aria-label="Saved search name"
        placeholder="Name this search"
        maxLength={200}
        className="w-40 rounded-md border border-border bg-surface px-2 py-1 text-xs text-foreground focus:outline-none focus:ring-2 focus:ring-accent"
      />
      <button
        type="submit"
        disabled={create.isPending || name.trim().length === 0}
        className="rounded-md bg-accent px-2.5 py-1 text-xs font-medium text-white hover:bg-accent/90 disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        {create.isPending ? 'Saving…' : 'Save'}
      </button>
      <button
        type="button"
        onClick={() => {
          setOpen(false);
          setName('');
        }}
        className="rounded-md px-2 py-1 text-xs text-foreground-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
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
  collectionNames,
  onRunSaved,
}: {
  collectionNames: Readonly<Record<string, string>>;
  onRunSaved: (saved: SavedSearch) => void;
}) {
  return (
    <div className="flex flex-col items-center gap-8 py-12">
      <div className="flex flex-col items-center gap-2 text-center text-foreground-muted">
        <Icon name="search" aria-hidden="true" />
        <p className="text-sm">Search across your connected sources and uploaded documents.</p>
        <p className="text-xs">
          Results are permission-trimmed — you only ever see what you can access.
        </p>
      </div>
      <WorkspacePanel
        workspace="search"
        panel="saved"
        label="Saved searches"
        initialWidth={640}
        className="w-full max-w-2xl"
      >
        <SavedSearchesPanel collectionNames={collectionNames} onRun={onRunSaved} />
      </WorkspacePanel>
    </div>
  );
}

function LoadingState() {
  return (
    <div aria-busy="true" aria-label="Searching" className="space-y-3">
      {[0, 1, 2].map((i) => (
        <div key={i} className="rounded-lg border border-border bg-surface p-4">
          <div className="lc-skeleton" style={{ width: '40%' }} />
          <div className="lc-skeleton" style={{ width: '100%', marginTop: 10 }} />
          <div className="lc-skeleton" style={{ width: '85%', marginTop: 8 }} />
        </div>
      ))}
    </div>
  );
}

function ErrorState({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div
      role="alert"
      className="flex flex-col items-center gap-3 rounded-lg border border-danger/40 bg-danger/10 p-6 text-center"
    >
      <Icon name="alert-triangle" aria-hidden="true" />
      <p className="text-sm text-danger">{message}</p>
      <button
        type="button"
        onClick={onRetry}
        className="rounded-md border border-border bg-surface px-3 py-1.5 text-sm text-foreground hover:bg-surface-muted"
      >
        Try again
      </button>
    </div>
  );
}

function EmptyState({ query }: { query: string }) {
  return (
    <div className="flex flex-col items-center gap-2 py-16 text-center text-foreground-muted">
      <Icon name="search" aria-hidden="true" />
      <p className="text-sm">
        No results for <span className="font-medium text-foreground">“{query}”</span>.
      </p>
      <p className="text-xs">Try different words, or check that the source has been indexed.</p>
    </div>
  );
}

/**
 * When the active scope filters (collection / source / type) leave no results,
 * keep the sidebar (rendered alongside) and offer a one-click reset of the scope
 * so the user is never stranded with an empty pane and an invisible filter.
 */
function FilteredEmptyState({ query, onClear }: { query: string; onClear: () => void }) {
  return (
    <div
      role="status"
      className="rounded-lg border border-border bg-surface p-6 text-center text-sm text-foreground-muted"
    >
      <p>
        No results for <span className="font-medium text-foreground">“{query}”</span> under the
        active filters.
      </p>
      <button
        type="button"
        onClick={onClear}
        className="mt-2 rounded-md border border-border bg-surface px-3 py-1.5 text-foreground hover:bg-surface-muted"
      >
        Clear filters
      </button>
    </div>
  );
}

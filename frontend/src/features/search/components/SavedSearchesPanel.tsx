/**
 * Saved searches list (#385) — the discoverable home for searches the user has
 * saved. Shown on the search screen's initial state, each row shows the name,
 * the saved query and its recorded scope (collection / source / type), with a
 * Run action (re-runs `/search` with exactly those params, spec 0005 §2) and a
 * Delete action. Every async state is handled (frontend/AGENTS.md): loading,
 * error (retry), empty (explains how to save one), success.
 *
 * Server state only — the list comes from `GET /saved-searches` through the
 * api/ boundary (per-user + tenant-scoped server-side, INV-1/INV-2); delete
 * invalidates the same query the typeahead's "Saved searches" group reads, so
 * both surfaces stay in step.
 */
import { ApiError } from '@/api';
import type { SavedSearch } from '@/api';
import { Icon } from '@/ui';
import { sourceLabel } from '../model/presentation';
import { useDeleteSavedSearch, useSavedSearches } from '../model/queries';

interface SavedSearchesPanelProps {
  /** Collection id → name, to show a saved collection scope by name. */
  collectionNames: Readonly<Record<string, string>>;
  /** Apply a saved search — its query AND its recorded filters. */
  onRun: (saved: SavedSearch) => void;
}

export function SavedSearchesPanel({ collectionNames, onRun }: SavedSearchesPanelProps) {
  const query = useSavedSearches();

  return (
    <section aria-labelledby="saved-searches-heading" className="w-full text-left">
      <h2 id="saved-searches-heading" className="mb-2 text-sm font-semibold text-foreground">
        Saved searches
      </h2>
      <SavedSearchesBody query={query} collectionNames={collectionNames} onRun={onRun} />
    </section>
  );
}

function SavedSearchesBody({
  query,
  collectionNames,
  onRun,
}: {
  query: ReturnType<typeof useSavedSearches>;
  collectionNames: Readonly<Record<string, string>>;
  onRun: (saved: SavedSearch) => void;
}) {
  if (query.isPending) {
    return (
      <div role="status" aria-busy="true" className="space-y-2">
        <span className="sr-only">Loading saved searches…</span>
        {[0, 1].map((i) => (
          <div
            key={i}
            className="h-12 animate-pulse rounded-md bg-surface-muted"
            aria-hidden="true"
          />
        ))}
      </div>
    );
  }

  if (query.isError) {
    const message =
      query.error instanceof ApiError ? query.error.displayMessage : 'Please try again.';
    return (
      <div role="alert" className="space-y-2 rounded-md border border-border p-3 text-sm">
        <p className="font-medium text-danger">Couldn’t load saved searches</p>
        <p className="text-foreground-muted">{message}</p>
        <button
          type="button"
          onClick={() => void query.refetch()}
          disabled={query.isFetching}
          className="rounded-md border border-border bg-surface px-3 py-1.5 text-foreground hover:bg-surface-muted disabled:opacity-60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          {query.isFetching ? 'Retrying…' : 'Retry'}
        </button>
      </div>
    );
  }

  const items = query.data.items;
  if (items.length === 0) {
    return (
      <p className="rounded-md border border-dashed border-border px-3 py-4 text-sm text-foreground-muted">
        No saved searches yet. Run a search, then choose <b>Save search</b> above the results to
        keep it here.
      </p>
    );
  }

  return (
    <ul className="divide-y divide-border rounded-md border border-border">
      {items.map((saved) => (
        <SavedSearchRow
          key={saved.id}
          saved={saved}
          scope={scopeSummary(saved, collectionNames)}
          onRun={() => onRun(saved)}
        />
      ))}
    </ul>
  );
}

/** Human-readable recorded filters, e.g. "Contracts · Uploaded documents". */
function scopeSummary(
  saved: SavedSearch,
  collectionNames: Readonly<Record<string, string>>,
): string {
  const parts: string[] = [];
  if (saved.collection_id) parts.push(collectionNames[saved.collection_id] ?? 'A collection');
  if (saved.source) parts.push(sourceLabel(saved.source));
  if (saved.type) parts.push(saved.type);
  return parts.join(' · ');
}

function SavedSearchRow({
  saved,
  scope,
  onRun,
}: {
  saved: SavedSearch;
  scope: string;
  onRun: () => void;
}) {
  const remove = useDeleteSavedSearch();

  return (
    <li className="flex items-center gap-3 px-3 py-2">
      <Icon name="list" className="h-4 w-4 shrink-0 text-foreground-muted" aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium text-foreground" title={saved.name}>
          {saved.name}
        </p>
        <p className="truncate text-xs text-foreground-muted" title={saved.query}>
          “{saved.query}”{scope ? ` · ${scope}` : ''}
        </p>
        {remove.isError ? (
          <p role="alert" className="text-xs text-danger">
            {remove.error instanceof ApiError ? remove.error.displayMessage : 'Delete failed.'}
          </p>
        ) : null}
      </div>
      <button
        type="button"
        onClick={onRun}
        aria-label={`Run saved search ${saved.name}`}
        className="shrink-0 rounded-md border border-border px-2.5 py-1 text-xs font-medium text-foreground hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        Run
      </button>
      <button
        type="button"
        onClick={() => remove.mutate(saved.id)}
        disabled={remove.isPending}
        aria-label={`Delete saved search ${saved.name}`}
        className="shrink-0 rounded-md px-2 py-1 text-xs text-foreground-muted hover:text-danger disabled:opacity-60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        {remove.isPending ? 'Deleting…' : 'Delete'}
      </button>
    </li>
  );
}

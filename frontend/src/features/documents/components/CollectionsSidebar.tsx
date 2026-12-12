/**
 * Collections sidebar (#49 AC-1) — list / create / rename / delete via the
 * /collections endpoints. Every async state is implemented (loading / error /
 * empty / success), errors are actionable retries, and destructive actions
 * confirm. Selecting a collection drives the document list to its right.
 *
 * An "All documents" scope (#383) sits above the collections and is the default
 * landing selection (`selectedId === undefined`): collection scoping is a filter
 * the user opts into, not an arbitrary first pick. It renders independently of
 * the collections load so it is reachable while that list loads or fails.
 */
import { useEffect, useRef, useState } from 'react';
import { ApiError } from '@/api';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { ScrollArea } from '@/components/ScrollArea';
import { Icon } from '@/ui';
import { cn } from '@/lib/cn';
import {
  useCollections,
  useCreateCollection,
  useDeleteCollection,
  useUpdateCollection,
} from '../model/queries';
import type { Collection } from '@/api';

interface CollectionsSidebarProps {
  /** The selected collection, or `undefined` for the "All documents" scope. */
  selectedId: string | undefined;
  /** Select a collection, or `undefined` to widen back to all documents. */
  onSelect: (id: string | undefined) => void;
}

export function CollectionsSidebar({ selectedId, onSelect }: CollectionsSidebarProps) {
  const query = useCollections();
  const count = query.data?.items.length ?? 0;

  return (
    <div className="flex h-full min-h-0 flex-col bg-surface">
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-3">
        <div className="flex items-center gap-2">
          <Icon name="database" className="text-accent" aria-hidden="true" />
          <h2 className="text-sm font-semibold text-foreground">Spaces</h2>
        </div>
        {query.isSuccess && count > 0 ? (
          <span className="lc-badge tabular-nums">{count}</span>
        ) : null}
      </div>

      <div className="min-h-0 flex-1">
        <ScrollArea viewportClassName="px-2.5 py-2.5">
          <AllDocumentsRow
            selected={selectedId === undefined}
            onSelect={() => onSelect(undefined)}
          />
          <CollectionsBody query={query} selectedId={selectedId} onSelect={onSelect} />
        </ScrollArea>
      </div>

      <div className="shrink-0 border-t border-border bg-[var(--surface-2)] p-3">
        <CreateCollectionForm />
      </div>
    </div>
  );
}

type CollectionsQuery = ReturnType<typeof useCollections>;

function spaceErrorMessage(error: unknown, fallback: string): string {
  if (!(error instanceof ApiError)) return fallback;
  if (error.status === 404) return 'Space not found.';
  return error.displayMessage;
}

/** The unscoped "All documents" entry (#383) — the default landing scope. */
function AllDocumentsRow({ selected, onSelect }: { selected: boolean; onSelect: () => void }) {
  return (
    <div className="mb-2 border-b border-border pb-2">
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected ? 'true' : undefined}
        className={cn(
          'flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
          selected
            ? 'bg-[var(--accent-weak)] font-medium text-[var(--accent-strong)]'
            : 'text-foreground hover:bg-surface-muted',
        )}
      >
        <Icon
          name="file-text"
          className={cn('shrink-0', selected ? 'text-accent' : 'text-foreground-muted')}
          aria-hidden="true"
        />
        <span>All documents</span>
      </button>
    </div>
  );
}

function CollectionsBody({
  query,
  selectedId,
  onSelect,
}: {
  query: CollectionsQuery;
  selectedId: string | undefined;
  onSelect: (id: string) => void;
}) {
  if (query.isPending) {
    return (
      <div role="status" aria-live="polite" aria-busy="true" className="space-y-2 px-1">
        <span className="sr-only">Loading spaces…</span>
        {[0, 1, 2].map((i) => (
          <div key={i} className="h-9 animate-pulse rounded bg-surface-muted" aria-hidden="true" />
        ))}
      </div>
    );
  }

  if (query.isError) {
    const message = spaceErrorMessage(query.error, 'Try again in a moment.');
    return (
      <div role="alert" className="space-y-2 px-1 py-2 text-sm">
        <p className="font-medium text-danger">Couldn’t load spaces</p>
        <p className="text-foreground-muted">{message}</p>
        <button
          type="button"
          onClick={() => void query.refetch()}
          disabled={query.isFetching}
          className="rounded-md border border-border bg-surface px-3 py-1.5 hover:bg-surface-muted disabled:opacity-60"
        >
          {query.isFetching ? 'Retrying…' : 'Retry'}
        </button>
      </div>
    );
  }

  const collections = query.data.items;
  if (collections.length === 0) {
    return (
      <div className="flex flex-col items-center gap-2 rounded-xl border border-dashed border-border bg-[var(--surface-2)] px-3 py-6 text-center">
        <span
          aria-hidden="true"
          className="grid h-8 w-8 place-items-center rounded-lg border border-border bg-surface text-foreground-muted"
        >
          <Icon name="inbox" />
        </span>
        <p className="text-xs leading-relaxed text-foreground-muted">
          No spaces yet. Create one below to start uploading documents.
        </p>
      </div>
    );
  }

  return (
    <ul aria-label="Spaces" className="space-y-0.5">
      {collections.map((collection) => (
        <CollectionRow
          key={collection.id}
          collection={collection}
          selected={collection.id === selectedId}
          onSelect={() => onSelect(collection.id)}
        />
      ))}
    </ul>
  );
}

function CollectionRow({
  collection,
  selected,
  onSelect,
}: {
  collection: Collection;
  selected: boolean;
  onSelect: () => void;
}) {
  const [renaming, setRenaming] = useState(false);
  const [name, setName] = useState(collection.name);
  // Confirm-before-destructive via the shared focus-managed dialog (mirrors
  // SourcesPanel), replacing native window.confirm.
  const [confirmOpen, setConfirmOpen] = useState(false);
  const renameInputRef = useRef<HTMLInputElement>(null);
  const update = useUpdateCollection();
  const remove = useDeleteCollection();

  // Move focus into the rename field when it opens (managed focus, a11y).
  useEffect(() => {
    if (renaming) renameInputRef.current?.focus();
  }, [renaming]);

  if (renaming) {
    return (
      <li>
        <form
          className="flex items-center gap-1 px-1 py-1"
          onSubmit={(e) => {
            e.preventDefault();
            const trimmed = name.trim();
            if (!trimmed || trimmed === collection.name) {
              setRenaming(false);
              setName(collection.name);
              return;
            }
            update.mutate(
              { id: collection.id, body: { name: trimmed } },
              { onSuccess: () => setRenaming(false) },
            );
          }}
        >
          <input
            ref={renameInputRef}
            value={name}
            onChange={(e) => setName(e.target.value)}
            aria-label={`Rename ${collection.name}`}
            className="min-w-0 flex-1 rounded border border-border bg-surface px-2 py-1 text-sm"
            maxLength={200}
          />
          <button
            type="submit"
            disabled={update.isPending}
            className="rounded border border-border px-2 py-1 text-xs hover:bg-surface-muted disabled:opacity-60"
          >
            {update.isPending ? '…' : 'Save'}
          </button>
          <button
            type="button"
            onClick={() => {
              setRenaming(false);
              setName(collection.name);
            }}
            className="rounded px-2 py-1 text-xs text-foreground-muted hover:bg-surface-muted"
          >
            Cancel
          </button>
        </form>
        {update.isError && (
          <p role="alert" className="px-2 pb-1 text-xs text-danger">
            {spaceErrorMessage(update.error, 'Could not rename the space.')}
          </p>
        )}
      </li>
    );
  }

  return (
    <li className="group">
      <div
        className={cn(
          'flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 transition-colors',
          selected
            ? 'bg-[var(--accent-weak)] text-[var(--accent-strong)]'
            : 'text-foreground hover:bg-surface-muted',
        )}
      >
        <button
          type="button"
          onClick={onSelect}
          aria-current={selected ? 'true' : undefined}
          className="flex min-w-0 flex-1 items-center justify-between gap-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          <span className={cn('truncate text-sm', selected && 'font-medium')}>
            {collection.name}
          </span>
          <span
            className={cn(
              'shrink-0 rounded-full px-1.5 py-0.5 text-[11px] tabular-nums',
              selected
                ? 'bg-surface/80 font-medium text-[var(--accent-strong)]'
                : 'bg-[var(--surface-3)] text-foreground-muted',
            )}
          >
            {collection.document_count}
          </span>
        </button>
        <div className="flex shrink-0 items-center gap-0.5 opacity-0 transition-opacity focus-within:opacity-100 group-hover:opacity-100">
          <button
            type="button"
            onClick={() => {
              setName(collection.name);
              setRenaming(true);
            }}
            aria-label={`Rename ${collection.name}`}
            className="rounded-md p-1 text-foreground-muted transition-colors hover:bg-surface hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            <Icon name="pencil" className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
          <button
            type="button"
            disabled={remove.isPending}
            onClick={() => setConfirmOpen(true)}
            aria-label={`Delete ${collection.name}`}
            className="rounded-md p-1 text-foreground-muted transition-colors hover:bg-danger/10 hover:text-danger disabled:opacity-60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger"
          >
            <Icon name="trash" className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      </div>
      {remove.isError && (
        <p role="alert" className="px-2 pb-1 text-xs text-danger">
          {spaceErrorMessage(remove.error, 'Could not delete the space.')}
        </p>
      )}
      <ConfirmDialog
        open={confirmOpen}
        title="Delete space?"
        description={`Permanently delete “${collection.name}” and all its documents?`}
        confirmLabel="Delete"
        busyLabel="Deleting…"
        busy={remove.isPending}
        onConfirm={() => {
          remove.mutate(collection.id);
          setConfirmOpen(false);
        }}
        onCancel={() => setConfirmOpen(false)}
      />
    </li>
  );
}

function CreateCollectionForm() {
  const [name, setName] = useState('');
  const create = useCreateCollection();

  return (
    <form
      className="space-y-1"
      onSubmit={(e) => {
        e.preventDefault();
        const trimmed = name.trim();
        if (!trimmed) return;
        create.mutate({ name: trimmed }, { onSuccess: () => setName('') });
      }}
    >
      <label htmlFor="new-collection" className="sr-only">
        New space name
      </label>
      <div className="flex items-center gap-1.5">
        <input
          id="new-collection"
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="New space…"
          maxLength={200}
          className="min-w-0 flex-1 rounded-lg border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground placeholder:text-foreground-muted focus:border-accent/60 focus:outline-none focus:ring-2 focus:ring-accent/20"
        />
        <button
          type="submit"
          disabled={create.isPending || name.trim().length === 0}
          className="inline-flex items-center gap-1 rounded-lg border border-border bg-surface px-3 py-1.5 text-sm font-medium text-foreground transition-colors hover:border-[var(--border-strong)] hover:bg-surface-muted disabled:opacity-55 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          {create.isPending ? 'Adding…' : 'Add'}
        </button>
      </div>
      {create.isError && (
        <p role="alert" className="text-xs text-danger">
          {spaceErrorMessage(create.error, 'Could not create the space.')}
        </p>
      )}
    </form>
  );
}

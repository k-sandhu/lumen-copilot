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

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0 border-b border-border px-4 py-3">
        <h2 className="text-sm font-semibold">Spaces</h2>
      </div>

      <div className="min-h-0 flex-1">
        <ScrollArea viewportClassName="px-2 py-2">
          <AllDocumentsRow
            selected={selectedId === undefined}
            onSelect={() => onSelect(undefined)}
          />
          <CollectionsBody query={query} selectedId={selectedId} onSelect={onSelect} />
        </ScrollArea>
      </div>

      <div className="shrink-0 border-t border-border p-3">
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
    <div className="mb-1 border-b border-border pb-1">
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected ? 'true' : undefined}
        className={cn(
          'flex w-full items-center rounded-md px-2 py-1.5 text-left text-sm',
          selected ? 'bg-accent/15 font-medium' : 'hover:bg-surface-muted',
        )}
      >
        All documents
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
      <p className="px-2 py-6 text-center text-sm text-foreground-muted">
        No spaces yet. Create one below to start uploading documents.
      </p>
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
          'flex items-center gap-2 rounded-md px-2 py-1.5',
          selected ? 'bg-accent/15' : 'hover:bg-surface-muted',
        )}
      >
        <button
          type="button"
          onClick={onSelect}
          aria-current={selected ? 'true' : undefined}
          className="flex min-w-0 flex-1 items-center justify-between gap-2 text-left"
        >
          <span className="truncate text-sm">{collection.name}</span>
          <span className="shrink-0 rounded-full bg-surface-muted px-1.5 py-0.5 text-xs text-foreground-muted">
            {collection.document_count}
          </span>
        </button>
        <div className="flex shrink-0 items-center gap-0.5 opacity-0 focus-within:opacity-100 group-hover:opacity-100">
          <button
            type="button"
            onClick={() => {
              setName(collection.name);
              setRenaming(true);
            }}
            aria-label={`Rename ${collection.name}`}
            className="rounded p-1 text-xs hover:bg-surface"
          >
            ✎
          </button>
          <button
            type="button"
            disabled={remove.isPending}
            onClick={() => setConfirmOpen(true)}
            aria-label={`Delete ${collection.name}`}
            className="rounded p-1 text-xs text-danger hover:bg-surface disabled:opacity-60"
          >
            🗑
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
      <div className="flex items-center gap-1">
        <input
          id="new-collection"
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="New space…"
          maxLength={200}
          className="min-w-0 flex-1 rounded-md border border-border bg-surface px-2 py-1.5 text-sm"
        />
        <button
          type="submit"
          disabled={create.isPending || name.trim().length === 0}
          className="rounded-md border border-border bg-surface px-3 py-1.5 text-sm hover:bg-surface-muted disabled:opacity-60"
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

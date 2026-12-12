/**
 * Document list — all documents, or one collection's (#49 AC-3 · re-laid-out to the documents.html
 * wireframe in #119) — a TABLE whose columns are all backed by REAL document
 * fields: Name + file-type badge, Collection, Visibility (kit PermissionPill,
 * derived from the INV-2 owner-only invariant), Owner (from `owner_id`, "You" for
 * the current user), Updated (kit FreshnessPill, from `updated_at`), Status.
 *
 * Keeps every prior behavior: filter by status + filename (`q`), poll ingestion
 * while unsettled, open the ready file, confirm deletion, and show
 * a `failed` row's error inline (AC-4). Every state is handled: loading, error
 * (retry), empty vs. filtered-empty.
 *
 * Without a `collectionId` the list is the "All documents" scope (#383): one
 * unscoped `GET /documents`, which the server owner/permission-filters exactly as
 * it does a collection-scoped page (INV-1/INV-2). Each row then names its own
 * collection via `collectionNames`.
 */
import { useState } from 'react';
import { ApiError } from '@/api';
import type { Document, DocumentStatus } from '@/api';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { StatusBadge } from '@/components/StatusBadge';
import { ScrollArea } from '@/components/ScrollArea';
import { FreshnessPill, PermissionPill, StatusDot } from '@/ui';
import { cn } from '@/lib/cn';
import { useFilenameFilter } from '../model/useFilenameFilter';
import { useDeleteDocument, useDocuments, type DocumentFilters } from '../model/queries';
import {
  documentFreshness,
  documentStatusPresentation,
  fileKind,
  fileKindTone,
  isIngesting,
  ownerLabel,
  visibility,
  type FileKindTone,
} from '../model/presentation';
import './document-list.css';

const STATUS_FILTERS: { value: DocumentStatus | 'all'; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'pending', label: 'Queued' },
  { value: 'processing', label: 'Processing' },
  { value: 'ready', label: 'Ready' },
  { value: 'failed', label: 'Failed' },
];

/**
 * Token-driven tint for the file-type badge — only the semantic colors the
 * frontend exposes as Tailwind utilities (no wireframe gradients, no invented
 * `info` color the theme doesn't define).
 */
const KIND_TONE: Record<FileKindTone, string> = {
  pdf: 'bg-danger/15 text-danger',
  doc: 'bg-accent/15 text-accent',
  sheet: 'bg-ok/15 text-ok',
  slide: 'bg-warn/15 text-warn',
  image: 'bg-accent/15 text-accent',
  text: 'bg-foreground-muted/15 text-foreground-muted',
  default: 'bg-surface-muted text-foreground-muted',
};

interface DocumentListProps {
  /** The selected collection; omit for the "All documents" scope (#383). */
  collectionId?: string;
  /** Name of the selected collection (for the Collection column + caption). */
  collectionName?: string;
  /** Collection id → name, so an all-documents row names its own collection. */
  collectionNames?: Readonly<Record<string, string>>;
  /** The signed-in user's id, to label the Owner column ("You"). */
  currentUserId?: string;
  onOpen: (doc: Document) => void;
}

export function DocumentList({
  collectionId,
  collectionName,
  collectionNames,
  currentUserId,
  onOpen,
}: DocumentListProps) {
  const [status, setStatus] = useState<DocumentStatus | 'all'>('all');
  const [q, setQ] = useState('');
  const filename = useFilenameFilter(q, collectionId, status);

  const filters: DocumentFilters = {
    collectionId,
    status: status === 'all' ? undefined : status,
    q: filename,
  };
  const query = useDocuments(filters);
  const filtered = status !== 'all' || Boolean(filename);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0 space-y-2 border-b border-border px-4 py-3">
        <div className="flex items-center gap-2">
          <input
            type="search"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Filter by filename…"
            aria-label="Filter documents by filename"
            className="min-w-0 flex-1 rounded-md border border-border bg-surface px-3 py-1.5 text-sm"
          />
          {query.isFetching && (
            <span className="text-xs text-foreground-muted" aria-live="polite">
              Refreshing…
            </span>
          )}
        </div>
        <div className="flex flex-wrap gap-1" role="group" aria-label="Filter by status">
          {STATUS_FILTERS.map((f) => (
            <button
              key={f.value}
              type="button"
              onClick={() => setStatus(f.value)}
              aria-pressed={status === f.value}
              className={
                status === f.value
                  ? 'rounded-full bg-accent/15 px-2.5 py-0.5 text-xs font-medium text-accent'
                  : 'rounded-full border border-border px-2.5 py-0.5 text-xs hover:bg-surface-muted'
              }
            >
              {f.label}
            </button>
          ))}
        </div>
      </div>

      <div className="min-h-0 flex-1">
        <ScrollArea viewportClassName="p-4">
          <ListBody
            query={query}
            filtered={filtered}
            scoped={collectionId !== undefined}
            collectionName={collectionName}
            collectionNames={collectionNames}
            currentUserId={currentUserId}
            onOpen={onOpen}
          />
        </ScrollArea>
      </div>
    </div>
  );
}

type DocsQuery = ReturnType<typeof useDocuments>;

function ListBody({
  query,
  filtered,
  scoped,
  collectionName,
  collectionNames,
  currentUserId,
  onOpen,
}: {
  query: DocsQuery;
  filtered: boolean;
  /** True for one collection's documents; false for "All documents". */
  scoped: boolean;
  collectionName?: string;
  collectionNames?: Readonly<Record<string, string>>;
  currentUserId?: string;
  onOpen: (doc: Document) => void;
}) {
  if (query.isPending) {
    return (
      <div role="status" aria-live="polite" aria-busy="true" className="space-y-2">
        <span className="sr-only">Loading documents…</span>
        {[0, 1, 2, 3].map((i) => (
          <div key={i} className="h-12 animate-pulse rounded bg-surface-muted" aria-hidden="true" />
        ))}
      </div>
    );
  }

  if (query.isError) {
    const message =
      query.error instanceof ApiError ? query.error.displayMessage : 'Could not load documents.';
    return (
      <div role="alert" className="space-y-2 py-2 text-sm">
        <p className="font-medium text-danger">Couldn’t load documents</p>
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

  const docs = query.data.items;
  if (docs.length === 0) {
    return (
      <p className="py-10 text-center text-sm text-foreground-muted">
        {filtered
          ? 'No documents match these filters.'
          : scoped
            ? 'This space is empty. Upload files above to get started.'
            : 'No documents yet. Choose a space to upload files.'}
      </p>
    );
  }

  return (
    <div className="lc-document-list rounded-lg border border-border">
      <table
        role="table"
        className="lc-document-table w-full table-fixed border-collapse text-left text-sm"
      >
        <caption className="sr-only">
          {!scoped
            ? 'All documents'
            : collectionName
              ? `Documents in ${collectionName}`
              : 'Documents in this space'}
        </caption>
        <thead>
          <tr className="border-b border-border bg-surface-muted/50 text-xs uppercase tracking-wide text-foreground-muted">
            <th scope="col" className="px-3 py-2 font-medium">
              Name
            </th>
            <th scope="col" className="px-3 py-2 font-medium">
              Space
            </th>
            <th scope="col" className="px-3 py-2 font-medium">
              Visibility
            </th>
            <th scope="col" className="px-3 py-2 font-medium">
              Owner
            </th>
            <th scope="col" className="px-3 py-2 font-medium">
              Updated
            </th>
            <th scope="col" className="px-3 py-2 font-medium">
              Status
            </th>
            <th scope="col" className="px-3 py-2 text-right font-medium">
              <span className="sr-only">Actions</span>
            </th>
          </tr>
        </thead>
        <tbody role="rowgroup" aria-label="Documents">
          {docs.map((doc) => (
            <DocumentRow
              key={doc.id}
              doc={doc}
              collectionName={collectionNames?.[doc.collection_id] ?? collectionName}
              currentUserId={currentUserId}
              onOpen={() => onOpen(doc)}
            />
          ))}
        </tbody>
      </table>
    </div>
  );
}

function StatusCell({ doc }: { doc: Document }) {
  if (isIngesting(doc.status)) {
    return (
      <StatusDot
        tone={doc.status === 'processing' ? 'sync' : 'muted'}
        label={doc.status === 'pending' ? 'Waiting to process…' : 'Preparing for search…'}
      />
    );
  }
  const status = documentStatusPresentation(doc);
  return (
    <StatusBadge tone={status.tone} detail={status.detail}>
      {status.label}
    </StatusBadge>
  );
}

function DocumentRow({
  doc,
  collectionName,
  currentUserId,
  onOpen,
}: {
  doc: Document;
  collectionName?: string;
  currentUserId?: string;
  onOpen: () => void;
}) {
  const remove = useDeleteDocument();
  // Confirm-before-destructive via the shared focus-managed dialog (mirrors
  // SourcesPanel's pending-target state machine), replacing native window.confirm.
  const [confirmOpen, setConfirmOpen] = useState(false);
  const ready = doc.status === 'ready';
  const kind = fileKind(doc);
  const fresh = documentFreshness(doc);
  const vis = visibility(doc, currentUserId);
  const filename = (
    <span className="flex min-w-0 items-center gap-2.5">
      <span
        aria-hidden="true"
        className={cn(
          'grid h-7 w-9 shrink-0 place-items-center rounded text-[10px] font-bold',
          KIND_TONE[fileKindTone(doc)],
        )}
      >
        {kind.slice(0, 4)}
      </span>
      <span className="min-w-0">
        <span className="lc-document-filename block truncate font-medium" title={doc.filename}>
          {doc.filename}
        </span>
        <span className="block text-[11px] text-foreground-muted">{kind}</span>
      </span>
    </span>
  );

  return (
    <>
      <tr role="row" className="lc-document-row border-b border-border/60 last:border-0">
        <td role="cell" className="lc-document-cell--name px-3 py-2.5 align-middle">
          {ready ? (
            <button
              type="button"
              aria-label={`Open ${doc.filename}`}
              onClick={onOpen}
              className="lc-document-open"
            >
              {filename}
            </button>
          ) : (
            filename
          )}
        </td>
        <td
          role="cell"
          className="lc-document-cell--space px-3 py-2.5 align-middle text-foreground-muted"
        >
          {collectionName ?? '—'}
        </td>
        <td role="cell" className="lc-document-cell--access px-3 py-2.5 align-middle">
          <PermissionPill level={vis.level} label={vis.label} title={vis.title} />
        </td>
        <td
          role="cell"
          className="lc-document-cell--owner px-3 py-2.5 align-middle text-foreground-muted"
        >
          {ownerLabel(doc, currentUserId)}
        </td>
        <td role="cell" className="lc-document-cell--updated px-3 py-2.5 align-middle">
          {fresh ? (
            <FreshnessPill label={fresh.label} stale={fresh.stale} title={fresh.title} />
          ) : (
            <span className="text-foreground-muted">—</span>
          )}
        </td>
        <td role="cell" className="lc-document-cell--status px-3 py-2.5 align-middle">
          <StatusCell doc={doc} />
        </td>
        <td role="cell" className="lc-document-cell--actions px-3 py-2.5 text-right align-middle">
          <button
            type="button"
            disabled={remove.isPending}
            onClick={() => setConfirmOpen(true)}
            aria-label={`Delete ${doc.filename}`}
            className="rounded-md px-2.5 py-1 text-xs text-danger hover:bg-surface-muted disabled:opacity-60"
          >
            Delete
          </button>
          {/* `fixed`-positioned overlay; a <div> here is valid inside the cell and
              renders nothing until opened. */}
          <ConfirmDialog
            open={confirmOpen}
            title="Delete document?"
            description={`Delete “${doc.filename}”? This permanently removes it and its indexed chunks. This can't be undone.`}
            confirmLabel="Delete"
            busyLabel="Deleting…"
            busy={remove.isPending}
            onConfirm={() => {
              remove.mutate(doc.id);
              setConfirmOpen(false);
            }}
            onCancel={() => setConfirmOpen(false)}
          />
        </td>
      </tr>

      {(doc.status === 'failed' || remove.isError) && (
        <tr role="row" className="lc-document-error-row">
          <td role="cell" colSpan={7} className="px-3 pb-2">
            {doc.status === 'failed' && (
              <p role="alert" className="rounded bg-danger/10 px-2 py-1 text-xs text-danger">
                {doc.error ?? 'Could not prepare this file for search.'}
              </p>
            )}
            {remove.isError && (
              <p role="alert" className="mt-1 text-xs text-danger">
                {remove.error instanceof ApiError ? remove.error.displayMessage : 'Delete failed.'}
              </p>
            )}
          </td>
        </tr>
      )}
    </>
  );
}

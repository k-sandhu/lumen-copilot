/**
 * ArtifactPanel (#222) — the surface that lists, previews, downloads, and deletes
 * the files an assistant produced (E9-4). List + detail in two independently
 * scrollable panes (frontend/AGENTS.md): pick an artifact on the left, preview it
 * on the right; each artifact has a Download button (bytes through the api/
 * boundary, bearer attached) and a Delete behind a ConfirmDialog.
 *
 * Every async state is implemented (AC-3): a loading skeleton, a labelled empty
 * state, an actionable error with Retry, and the populated list. A previewable
 * type (text/markdown/csv/json/image) previews inline via ArtifactPreview; others
 * show a download-only card (AC-2). A failed download surfaces an inline
 * error + retry (negative, AC-3). Sanitized preview only — never raw HTML.
 *
 * Reusable: an optional `sessionId` scopes the panel to one chat session's
 * artifacts (the in-chat panel), and `initialArtifactId` deep-links a specific
 * file (the code-run inspector chip → /artifacts?artifact=<id>). Server data lives
 * in TanStack Query (queries.ts); only the selection + confirm/download UI state
 * is local.
 */
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { useCallback, useMemo, useState } from 'react';
import { ApiError, fetchArtifactContent } from '@/api';
import type { Artifact, ArtifactProducedBy } from '@/api';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { ScrollArea } from '@/components/ScrollArea';
import { Icon } from '@/ui';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';
import {
  useArtifactDetail,
  useArtifacts,
  useDeleteArtifact,
  type ArtifactFilters,
} from '../model/queries';
import {
  fileKind,
  formatBytes,
  previewKind,
  producedByLabel,
  relativeTime,
} from '../model/presentation';
import { ArtifactPreview } from './ArtifactPreview';

const ORIGIN_FILTERS: { value: ArtifactProducedBy | 'all'; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'tool', label: 'Tool' },
  { value: 'run', label: 'Run' },
  { value: 'chat_session', label: 'Chat' },
];

const ARTIFACT_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

export interface ArtifactPanelProps {
  /** Scope to one chat session's artifacts (the in-chat panel). Omit for all. */
  sessionId?: string;
  /** Deep-link a specific artifact selected on first render (code-run chip). */
  initialArtifactId?: string;
  /** Optional heading id so a container can label the region. */
  headingId?: string;
}

export function ArtifactPanel({ sessionId, initialArtifactId, headingId }: ArtifactPanelProps) {
  const [origin, setOrigin] = useState<ArtifactProducedBy | 'all'>('all');
  const [selection, setSelection] = useState<{ id: string | null; priorLink?: string }>({
    id: null,
  });
  const linked = initialArtifactId !== undefined && selection.priorLink !== initialArtifactId;
  const linkedId =
    linked && ARTIFACT_ID.test(initialArtifactId) ? initialArtifactId.toLowerCase() : null;
  const detail = useArtifactDetail(linkedId);
  const [pendingDelete, setPendingDelete] = useState<Artifact | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [downloadingId, setDownloadingId] = useState<string | null>(null);
  const downloadScope = usePrincipalAbortScope(sessionId);

  const filters: ArtifactFilters = {
    ...(sessionId ? { sessionId } : {}),
    ...(origin !== 'all' ? { producedBy: origin } : {}),
  };
  const query = useArtifacts(filters);
  const deleteMutation = useDeleteArtifact();

  const items = useMemo(() => query.data?.items ?? [], [query.data]);
  const select = useCallback(
    (id: string | null) => {
      setSelection({
        id,
        ...(initialArtifactId === undefined ? {} : { priorLink: initialArtifactId }),
      });
    },
    [initialArtifactId],
  );
  const listSelection = items.find((artifact) => artifact.id === selection.id) ?? items[0] ?? null;
  const detailInScope = !sessionId || detail.data?.session_id === sessionId;
  const selected = linked
    ? detail.isSuccess && !detail.isFetching && detailInScope
      ? detail.data
      : null
    : !query.isError
      ? listSelection
      : null;
  const selectedId = linked ? linkedId : (selected?.id ?? null);

  const download = useCallback(
    async (artifact: Artifact) => {
      const signal = downloadScope.current?.signal;
      if (!signal || signal.aborted) return;
      setDownloadError(null);
      setDownloadingId(artifact.id);
      try {
        // Bytes on demand through the api/ boundary (bearer attached; 302→presigned
        // followed). Trigger a same-doc anchor download, then revoke on the next tick.
        const blob = await fetchArtifactContent(artifact.id, signal);
        if (signal.aborted) return;
        const url = URL.createObjectURL(blob);
        const anchor = document.createElement('a');
        anchor.href = url;
        anchor.download = artifact.filename;
        anchor.rel = 'noopener';
        document.body.appendChild(anchor);
        try {
          anchor.click();
        } finally {
          anchor.remove();
          setTimeout(() => URL.revokeObjectURL(url), 0);
        }
      } catch (error: unknown) {
        if (signal.aborted) return;
        setDownloadError(
          error instanceof ApiError
            ? error.status === 404
              ? 'This artifact is no longer available.'
              : error.displayMessage
            : 'Download failed. Please try again.',
        );
      } finally {
        if (!signal.aborted) setDownloadingId(null);
      }
    },
    [downloadScope],
  );

  const confirmDelete = useCallback(() => {
    if (!pendingDelete) return;
    const id = pendingDelete.id;
    deleteMutation.mutate(id, {
      onSuccess: () => {
        setPendingDelete(null);
        if (selectedId === id) select(null);
      },
    });
  }, [pendingDelete, deleteMutation, selectedId, select]);

  return (
    <div className="flex h-full min-h-0 flex-col gap-3">
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h2 id={headingId} className="text-sm font-semibold">
          Artifacts
        </h2>
        {/* Write-origin filter (chat_session / run / tool). */}
        <div className="flex items-center gap-1" role="group" aria-label="Filter by origin">
          {ORIGIN_FILTERS.map((f) => (
            <button
              key={f.value}
              type="button"
              aria-pressed={origin === f.value}
              onClick={() => setOrigin(f.value)}
              className={`rounded-md border px-2 py-1 text-xs focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
                origin === f.value
                  ? 'border-accent bg-accent/10 text-accent'
                  : 'border-border text-foreground-muted hover:bg-surface-muted'
              }`}
            >
              {f.label}
            </button>
          ))}
        </div>
      </header>

      <div className="flex min-h-0 flex-1 flex-wrap items-start gap-3 overflow-auto">
        {/* --- List pane (independently scrollable) --- */}
        <WorkspacePanel
          workspace={sessionId ? 'chat' : 'artifacts'}
          panel="artifact-list"
          label="Artifact list"
          initialWidth={320}
          className="rounded-lg border border-border"
        >
          <ScrollArea className="min-h-0 flex-1" viewportClassName="p-1.5">
            <ArtifactListBody
              query={query}
              items={items}
              selectedId={selectedId}
              onSelect={select}
            />
          </ScrollArea>
        </WorkspacePanel>

        {/* --- Detail pane (preview + actions) --- */}
        <WorkspacePanel
          workspace={sessionId ? 'chat' : 'artifacts'}
          panel="artifact-preview"
          label="Artifact preview"
          initialWidth={576}
          className="rounded-lg border border-border"
        >
          {selected ? (
            <ArtifactDetail
              artifact={selected}
              downloading={downloadingId === selected.id}
              downloadError={downloadError}
              onDownload={() => void download(selected)}
              onDelete={() => setPendingDelete(selected)}
            />
          ) : linked ? (
            <LinkedArtifactState id={linkedId} detail={detail} inScope={detailInScope} />
          ) : (
            <div className="flex h-full items-center justify-center p-6 text-center">
              <p className="text-sm text-foreground-muted">
                {items.length > 0 ? 'Select an artifact to preview it.' : 'No artifact selected.'}
              </p>
            </div>
          )}
        </WorkspacePanel>
      </div>

      <ConfirmDialog
        open={pendingDelete !== null}
        title="Delete artifact?"
        description={
          pendingDelete
            ? `“${pendingDelete.filename}” will be permanently deleted. This can’t be undone.`
            : ''
        }
        confirmLabel="Delete"
        busy={deleteMutation.isPending}
        busyLabel="Deleting…"
        onConfirm={confirmDelete}
        onCancel={() => setPendingDelete(null)}
      />
    </div>
  );
}

function LinkedArtifactState({
  id,
  detail,
  inScope,
}: {
  id: string | null;
  detail: ReturnType<typeof useArtifactDetail>;
  inScope: boolean;
}) {
  if (id && (detail.isPending || detail.isFetching)) {
    return (
      <p role="status" className="p-4 text-sm text-foreground-muted">
        Loading artifact…
      </p>
    );
  }
  const status = detail.error instanceof ApiError ? detail.error.status : 0;
  if (!id || (detail.isSuccess && !inScope) || [401, 403, 404, 422].includes(status)) {
    return (
      <p role="status" className="p-4 text-sm text-foreground-muted">
        This artifact is unavailable.
      </p>
    );
  }
  return (
    <div role="alert" className="space-y-2 p-4 text-sm">
      <p>Couldn’t load this artifact.</p>
      <button
        type="button"
        className="rounded-md border border-border px-2 py-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        onClick={() => void detail.refetch()}
      >
        Retry
      </button>
    </div>
  );
}

/** The list body — every state: loading skeleton, error+retry, empty, rows. */
function ArtifactListBody({
  query,
  items,
  selectedId,
  onSelect,
}: {
  query: ReturnType<typeof useArtifacts>;
  items: Artifact[];
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  if (query.isPending) {
    return (
      <div role="status" aria-live="polite" aria-busy="true" className="space-y-1.5 p-1.5">
        <span className="sr-only">Loading artifacts…</span>
        {[0, 1, 2].map((i) => (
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
    const status = query.error instanceof ApiError ? query.error.status : 0;
    const message =
      status === 401
        ? 'Your session expired. Sign in again to continue.'
        : query.error instanceof ApiError
          ? query.error.displayMessage || 'Couldn’t load your artifacts.'
          : 'Couldn’t load your artifacts.';
    return (
      <div role="alert" className="space-y-2 p-3 text-sm">
        <p className="flex items-center gap-2 font-medium text-danger">
          <Icon name="alert-triangle" className="shrink-0" />
          Couldn’t load artifacts
        </p>
        <p className="text-foreground-muted">{message}</p>
        {status !== 401 ? (
          <button
            type="button"
            onClick={() => void query.refetch()}
            disabled={query.isFetching}
            className="rounded-md border border-border bg-surface px-3 py-1.5 hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
          >
            {query.isFetching ? 'Retrying…' : 'Retry'}
          </button>
        ) : null}
      </div>
    );
  }

  if (items.length === 0) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-1 p-6 text-center">
        <Icon name="inbox" className="text-foreground-muted" />
        <p className="text-sm font-medium">No artifacts yet</p>
        <p className="text-xs text-foreground-muted">
          Files an assistant produces (written files, code-run output) will appear here.
        </p>
      </div>
    );
  }

  return (
    <ul className="space-y-1" aria-label="Artifacts">
      {items.map((artifact) => {
        const active = artifact.id === selectedId;
        const when = relativeTime(artifact.created_at);
        return (
          <li key={artifact.id}>
            <button
              type="button"
              aria-current={active || undefined}
              onClick={() => onSelect(artifact.id)}
              className={`flex w-full items-center gap-2 rounded-md px-2 py-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
                active ? 'bg-accent/10 ring-1 ring-accent/40' : 'hover:bg-surface-muted'
              }`}
            >
              <Icon name="file-text" className="shrink-0 text-foreground-muted" />
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm font-medium">{artifact.filename}</span>
                <span className="block truncate text-xs text-foreground-muted">
                  {fileKind(artifact)} · {formatBytes(artifact.size_bytes)}
                  {when ? ` · ${when}` : ''}
                </span>
              </span>
            </button>
          </li>
        );
      })}
    </ul>
  );
}

/** The detail pane for the selected artifact — metadata, actions, and a preview. */
function ArtifactDetail({
  artifact,
  downloading,
  downloadError,
  onDownload,
  onDelete,
}: {
  artifact: Artifact;
  downloading: boolean;
  downloadError: string | null;
  onDownload: () => void;
  onDelete: () => void;
}) {
  const canPreview = previewKind(artifact.mime_type) !== 'download';
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex shrink-0 flex-wrap items-start justify-between gap-2 border-b border-border px-4 py-3">
        <div className="min-w-0">
          <p className="truncate text-sm font-semibold" title={artifact.filename}>
            {artifact.filename}
          </p>
          <p className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-foreground-muted">
            <span>{fileKind(artifact)}</span>
            <span aria-hidden="true">·</span>
            <span>{formatBytes(artifact.size_bytes)}</span>
            <span aria-hidden="true">·</span>
            <span>From {producedByLabel(artifact.produced_by)}</span>
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            onClick={onDownload}
            disabled={downloading}
            className="inline-flex items-center gap-1 rounded-md border border-border bg-surface px-2.5 py-1.5 text-xs font-medium hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
          >
            <Icon name="arrow-up-right" className="shrink-0" />
            {downloading ? 'Downloading…' : 'Download'}
          </button>
          <button
            type="button"
            onClick={onDelete}
            aria-label={`Delete ${artifact.filename}`}
            className="inline-flex items-center gap-1 rounded-md border border-border bg-surface px-2.5 py-1.5 text-xs font-medium text-danger hover:bg-danger/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger"
          >
            <Icon name="trash" className="shrink-0" />
            Delete
          </button>
        </div>
      </div>

      {downloadError ? (
        <p
          role="alert"
          className="shrink-0 border-b border-border bg-danger/10 px-4 py-2 text-xs text-danger"
        >
          {downloadError}
        </p>
      ) : null}

      {/* Preview (independently scrollable). Non-previewable → a download card. */}
      <div className="min-h-0 flex-1">
        {canPreview ? (
          <ArtifactPreview
            key={artifact.id}
            artifactId={artifact.id}
            filename={artifact.filename}
            mimeType={artifact.mime_type}
          />
        ) : (
          <div className="flex h-full flex-col items-center justify-center gap-2 p-6 text-center">
            <Icon name="file-text" className="text-foreground-muted" />
            <p className="text-sm text-foreground-muted">No inline preview for this file type.</p>
            <button
              type="button"
              onClick={onDownload}
              disabled={downloading}
              className="rounded-md border border-border bg-surface px-3 py-1.5 text-sm hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
            >
              {downloading ? 'Downloading…' : 'Download original'}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

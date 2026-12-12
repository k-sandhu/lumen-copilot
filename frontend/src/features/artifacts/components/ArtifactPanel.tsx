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
import { Link, useInRouterContext } from 'react-router-dom';
import { ApiError, fetchArtifactContent } from '@/api';
import type { Artifact, ArtifactProducedBy } from '@/api';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { ScrollArea } from '@/components/ScrollArea';
import { cn } from '@/lib/cn';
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
import './artifact-panel.css';

const ORIGIN_FILTERS: { value: ArtifactProducedBy | 'all'; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'tool', label: 'Tool' },
  { value: 'run', label: 'Run' },
  { value: 'chat_session', label: 'Chat' },
];

const ARTIFACT_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

/** Token-driven tint for artifact file-type badges — adapts across all themes & modes. */
function kindBadgeTone(kind: string): string {
  switch (kind.toUpperCase()) {
    case 'CSV':
    case 'XLSX':
    case 'TSV':
      return 'bg-ok/15 text-ok';
    case 'PDF':
      return 'bg-danger/15 text-danger';
    case 'PNG':
    case 'JPG':
    case 'JPEG':
    case 'GIF':
    case 'WEBP':
      return 'bg-warn/15 text-warn';
    case 'MD':
    case 'MARKDOWN':
    case 'JSON':
    case 'YAML':
    case 'YML':
    case 'DOCX':
      return 'bg-accent/15 text-accent';
    default:
      return 'bg-[var(--surface-3)] text-foreground-muted';
  }
}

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

  const isStandalone = !sessionId;
  const showStandaloneEmptyHero = isStandalone && !linked && query.isSuccess && items.length === 0;

  const originFilterControls = (
    <div className="flex flex-wrap items-center gap-1" role="group" aria-label="Filter by origin">
      {ORIGIN_FILTERS.map((f) => (
        <button
          key={f.value}
          type="button"
          aria-pressed={origin === f.value}
          onClick={() => setOrigin(f.value)}
          className={cn(
            'rounded-full px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
            origin === f.value
              ? 'border border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)]'
              : 'border border-border bg-surface text-foreground-muted hover:border-[var(--border-strong)] hover:text-foreground',
          )}
        >
          {f.label}
        </button>
      ))}
    </div>
  );

  const previewContent = selected ? (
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
    <div className="flex h-full flex-col items-center justify-center gap-2 p-6 text-center">
      <span
        aria-hidden="true"
        className="grid h-10 w-10 place-items-center rounded-xl border border-border bg-[var(--surface-2)] text-foreground-muted"
      >
        <Icon name="eye" className="h-4 w-4" />
      </span>
      <p className="text-sm text-foreground-muted">
        {items.length > 0 ? 'Select an artifact to preview it.' : 'No artifact selected.'}
      </p>
    </div>
  );

  return (
    <div className={cn('flex h-full min-h-0 flex-col', isStandalone ? 'bg-[var(--bg)]' : 'gap-3')}>
      {isStandalone ? (
        <header className="lc-page-header">
          <div className="lc-page-header__inner">
            <div>
              <div className="lc-page-header__eyebrow">
                <Icon name="package" />
                Generated Outputs
              </div>
              <h1 id={headingId} className="lc-page-header__title">
                Artifacts
              </h1>
              <p className="lc-page-header__sub">
                Preview, download, and manage files produced by your assistant, tools, and scheduled
                runs.
              </p>
            </div>
            <div className="lc-page-header__actions">
              {query.isSuccess ? (
                <span className="lc-badge tabular-nums">
                  {items.length} {items.length === 1 ? 'artifact' : 'artifacts'}
                </span>
              ) : null}
              {originFilterControls}
            </div>
          </div>
        </header>
      ) : (
        <header className="flex flex-wrap items-center justify-between gap-2">
          <h2 id={headingId} className="text-sm font-semibold">
            Artifacts
          </h2>
          {/* Write-origin filter (chat_session / run / tool). */}
          {originFilterControls}
        </header>
      )}

      {showStandaloneEmptyHero ? (
        <ScrollArea className="min-h-0 flex-1" viewportClassName="p-6">
          <div className="mx-auto w-full max-w-5xl">
            <StandaloneEmptyHero
              filtered={origin !== 'all'}
              onResetOrigin={() => setOrigin('all')}
            />
          </div>
        </ScrollArea>
      ) : isStandalone ? (
        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto p-4 md:flex-row md:overflow-hidden md:p-5">
          {/* --- List pane (independently scrollable) --- */}
          <WorkspacePanel
            workspace="artifacts"
            panel="artifact-list"
            label="Artifact list"
            clampParentHeight
            className="lc-artifact-list-panel lc-surface-card shrink-0 overflow-hidden"
          >
            <ScrollArea className="min-h-0 flex-1" viewportClassName="p-2">
              <ArtifactListBody
                query={query}
                items={items}
                selectedId={selectedId}
                onSelect={select}
              />
            </ScrollArea>
          </WorkspacePanel>

          {/* --- Detail pane (fills remaining space, independently scrollable) --- */}
          <div className="lc-artifact-preview-wrap flex min-h-0 min-w-0 flex-1">
            <WorkspacePanel
              workspace="artifacts"
              panel="artifact-preview"
              label="Artifact preview"
              clampParentHeight
              className="lc-artifact-preview-panel lc-surface-card overflow-hidden"
            >
              {previewContent}
            </WorkspacePanel>
          </div>
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-wrap items-start gap-3 overflow-auto">
          {/* --- List pane (compact in-chat drawer) --- */}
          <WorkspacePanel
            workspace="chat"
            panel="artifact-list"
            label="Artifact list"
            initialWidth={320}
            className="rounded-lg border border-border bg-surface"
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

          {/* --- Detail pane (compact in-chat drawer) --- */}
          <WorkspacePanel
            workspace="chat"
            panel="artifact-preview"
            label="Artifact preview"
            initialWidth={576}
            className="rounded-lg border border-border bg-surface"
          >
            {previewContent}
          </WorkspacePanel>
        </div>
      )}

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

function StandaloneEmptyHero({
  filtered,
  onResetOrigin,
}: {
  filtered: boolean;
  onResetOrigin: () => void;
}) {
  const inRouter = useInRouterContext();
  return (
    <div className="lc-empty-hero">
      <div className="lc-empty-hero__icon" aria-hidden="true">
        <Icon name="package" />
      </div>
      <div>
        <h2 className="lc-empty-hero__title">No artifacts yet</h2>
        <p className="lc-empty-hero__body">
          Files an assistant produces — reports, exports, charts, and scheduled run outputs — will
          appear here ready for inline preview and download.
        </p>
      </div>
      <div className="lc-empty-hero__actions">
        {inRouter ? (
          <Link to="/chat" className="lc-btn-primary">
            <Icon name="sparkles" aria-hidden="true" />
            Open Assistant
          </Link>
        ) : (
          <a href="/chat" className="lc-btn-primary">
            <Icon name="sparkles" aria-hidden="true" />
            Open Assistant
          </a>
        )}
        {filtered ? (
          <button type="button" onClick={onResetOrigin} className="lc-btn-secondary">
            Show all origins
          </button>
        ) : null}
      </div>
      <div className="lc-empty-hero__grid">
        <div className="lc-empty-hero__tile">
          <div className="lc-empty-hero__tile-head">
            <Icon name="sliders" />
            Tool outputs
          </div>
          <p>Charts, CSV tables, and structured files generated during assistant tool runs.</p>
        </div>
        <div className="lc-empty-hero__tile">
          <div className="lc-empty-hero__tile-head">
            <Icon name="play" />
            Scheduled runs
          </div>
          <p>Recurring digests, briefs, and audit-ready reports saved automatically by agents.</p>
        </div>
        <div className="lc-empty-hero__tile">
          <div className="lc-empty-hero__tile-head">
            <Icon name="message-square" />
            Chat exports
          </div>
          <p>
            Written summaries, markdown drafts, and data extracts created in your conversations.
          </p>
        </div>
      </div>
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
        const kind = fileKind(artifact);
        return (
          <li key={artifact.id}>
            <button
              type="button"
              aria-current={active || undefined}
              onClick={() => onSelect(artifact.id)}
              className={cn(
                'flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
                active
                  ? 'border border-[var(--accent-line)] bg-[var(--accent-weak)]'
                  : 'border border-transparent hover:bg-surface-muted',
              )}
            >
              <span
                aria-hidden="true"
                className={cn(
                  'grid h-8 w-10 shrink-0 place-items-center rounded-md text-[10px] font-bold tracking-tight',
                  kindBadgeTone(kind),
                )}
              >
                {kind.slice(0, 4)}
              </span>
              <span className="min-w-0 flex-1">
                <span
                  className={cn(
                    'block truncate text-sm font-medium',
                    active ? 'text-[var(--accent-strong)]' : 'text-foreground',
                  )}
                >
                  {artifact.filename}
                </span>
                <span className="mt-0.5 block truncate text-xs text-foreground-muted">
                  {kind} · {formatBytes(artifact.size_bytes)}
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
  const kind = fileKind(artifact);
  return (
    <div className="flex h-full min-h-0 flex-1 flex-col bg-surface">
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-border bg-[var(--surface-2)] px-4 py-3.5">
        <div className="flex min-w-0 items-center gap-3">
          <span
            aria-hidden="true"
            className={cn(
              'grid h-9 w-11 shrink-0 place-items-center rounded-lg text-[11px] font-bold tracking-tight',
              kindBadgeTone(kind),
            )}
          >
            {kind.slice(0, 4)}
          </span>
          <div className="min-w-0">
            <p className="truncate text-sm font-semibold text-foreground" title={artifact.filename}>
              {artifact.filename}
            </p>
            <p className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-foreground-muted">
              <span>{kind}</span>
              <span aria-hidden="true">·</span>
              <span className="tabular-nums">{formatBytes(artifact.size_bytes)}</span>
              <span aria-hidden="true">·</span>
              <span className="inline-flex items-center rounded-full border border-border bg-surface px-2 py-0.25 text-[11px] font-medium text-foreground-muted">
                From {producedByLabel(artifact.produced_by)}
              </span>
            </p>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            onClick={onDownload}
            disabled={downloading}
            className="lc-btn-secondary"
          >
            <Icon name="arrow-up-right" className="shrink-0" />
            {downloading ? 'Downloading…' : 'Download'}
          </button>
          <button
            type="button"
            onClick={onDelete}
            aria-label={`Delete ${artifact.filename}`}
            className="inline-flex min-h-[calc(36px*max(var(--fs),var(--space)))] items-center gap-1.5 rounded-[var(--r-md)] border border-border bg-surface px-3 text-xs font-medium text-danger transition-colors hover:border-danger/40 hover:bg-danger/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger"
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
      <div className="flex min-h-0 flex-1 flex-col bg-surface">
        {canPreview ? (
          <ArtifactPreview
            key={artifact.id}
            artifactId={artifact.id}
            filename={artifact.filename}
            mimeType={artifact.mime_type}
          />
        ) : (
          <div className="flex h-full flex-col items-center justify-center gap-3 p-8 text-center">
            <span
              aria-hidden="true"
              className="grid h-12 w-12 place-items-center rounded-xl border border-border bg-[var(--surface-2)] text-foreground-muted"
            >
              <Icon name="file-text" className="h-5 w-5" />
            </span>
            <div className="space-y-1">
              <p className="text-sm font-medium text-foreground">
                No inline preview for this file type.
              </p>
              <p className="text-xs text-foreground-muted">
                Download the file to inspect it in a local application.
              </p>
            </div>
            <button
              type="button"
              onClick={onDownload}
              disabled={downloading}
              className="lc-btn-primary"
            >
              <Icon name="arrow-up-right" aria-hidden="true" />
              {downloading ? 'Downloading…' : 'Download original'}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

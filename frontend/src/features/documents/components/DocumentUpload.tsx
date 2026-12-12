/**
 * Direct multipart document/media upload (#571): the API controls sessions while
 * bounded File.slice() bodies flow browser → object storage. Tiles expose queue,
 * transfer, finalization, cancel, resume/start-again, and typed failure states.
 */
import { useLayoutEffect, useRef, useState } from 'react';
import type { Collection } from '@/api';
import { cn } from '@/lib/cn';
import { Icon } from '@/ui';
import {
  isActiveUpload,
  isCancellableUpload,
  useUploadStore,
  type UploadState,
} from '../model/uploadStore';
import { useUploadDocuments } from '../model/useUploadDocuments';

const SUPPORTED_FORMATS = ['PDF', 'DOCX', 'PPTX', 'XLSX', 'Audio', 'Video', 'Markdown'] as const;

interface DocumentUploadProps {
  collectionId: string | undefined;
  focusUpload?: boolean;
  /** Available spaces so the All-documents dropzone can offer one-click targeting. */
  collections?: Collection[];
  onSelectCollection?: (id: string) => void;
}

export function DocumentUpload({
  collectionId,
  focusUpload,
  collections,
  onSelectCollection,
}: DocumentUploadProps) {
  const region = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    if (focusUpload) region.current?.focus();
  }, [focusUpload]);
  const inputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const uploadActions = useUploadDocuments(collectionId);
  const uploads = useUploadStore((s) => s.uploads);
  const clearFinished = useUploadStore((s) => s.clearFinished);
  const remove = useUploadStore((s) => s.remove);

  const disabled = !collectionId;
  // A collection scope shows its own uploads; the "All documents" scope (#383,
  // no collection) shows every upload so widening the view never hides one.
  const entries = collectionId
    ? Object.values(uploads).filter((u) => u.collectionId === collectionId)
    : Object.values(uploads);
  const hasFinished = entries.some((u) => !isActiveUpload(u.state));

  function handleFiles(fileList: FileList | null) {
    if (!fileList || fileList.length === 0) return;
    uploadActions.start(Array.from(fileList));
  }

  return (
    <section
      id="upload"
      ref={region}
      tabIndex={-1}
      aria-label="Upload documents"
      className="space-y-3 focus-visible:outline-accent"
    >
      <div
        onDragOver={(e) => {
          if (disabled) return;
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          if (disabled) return;
          e.preventDefault();
          setDragging(false);
          handleFiles(e.dataTransfer.files);
        }}
        className={cn(
          'rounded-xl border border-dashed bg-surface p-3 shadow-[var(--shadow-sm)] transition-colors sm:p-4 md:p-5',
          disabled
            ? 'border-[var(--border-strong)]'
            : dragging
              ? 'border-accent bg-[var(--accent-weak)]'
              : 'border-[var(--border-strong)] hover:border-accent/60',
        )}
      >
        <div className="flex flex-col items-center gap-2 text-center sm:gap-3">
          <span
            aria-hidden="true"
            className="hidden h-10 w-10 place-items-center rounded-xl border border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)] shadow-[var(--shadow-sm)] sm:grid"
          >
            <Icon name={disabled ? 'database' : 'file-text'} className="h-5 w-5" />
          </span>

          <div className="space-y-1">
            <p className="text-sm font-medium text-foreground">
              {disabled
                ? 'Select a space to upload documents.'
                : 'Drag documents, audio, or video here, or'}
            </p>
            {disabled ? (
              <p className="hidden text-xs text-foreground-muted sm:block">
                Every upload belongs to a Space so access permissions stay clear and auditable.
              </p>
            ) : null}
          </div>

          {!disabled && (
            <button
              type="button"
              onClick={() => inputRef.current?.click()}
              className="lc-btn-primary"
            >
              <Icon name="plus" aria-hidden="true" />
              Choose files
            </button>
          )}

          {disabled && collections && collections.length > 0 && onSelectCollection ? (
            <div className="flex flex-wrap items-center justify-center gap-1.5 pt-0.5">
              <span className="text-xs text-foreground-muted">Quick-select:</span>
              {collections.slice(0, 6).map((c) => (
                <button
                  key={c.id}
                  type="button"
                  aria-label={`Upload to ${c.name}`}
                  onClick={() => onSelectCollection(c.id)}
                  className="inline-flex items-center gap-1.5 rounded-full border border-border bg-[var(--surface-2)] px-2.5 py-1 text-xs font-medium text-foreground transition-colors hover:border-[var(--accent-line)] hover:bg-[var(--accent-weak)] hover:text-[var(--accent-strong)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                >
                  <span className="max-w-[12rem] truncate">{c.name}</span>
                  <span className="tabular-nums text-[10px] text-foreground-muted">
                    {c.document_count}
                  </span>
                </button>
              ))}
            </div>
          ) : null}

          <div
            aria-label="Supported formats"
            className="hidden flex-wrap items-center justify-center gap-1.5 pt-1 sm:flex"
          >
            {SUPPORTED_FORMATS.map((fmt) => (
              <span
                key={fmt}
                className="rounded-md border border-border bg-[var(--surface-2)] px-2 py-0.5 text-[11px] font-medium text-foreground-muted"
              >
                {fmt}
              </span>
            ))}
          </div>
        </div>

        <input
          ref={inputRef}
          type="file"
          multiple
          accept=".pdf,.docx,.pptx,.xlsx,.txt,.md,.wav,.mp3,.m4a,.aac,.flac,.ogg,.webm,.mp4,audio/wav,audio/mpeg,audio/mp4,audio/aac,audio/flac,audio/ogg,audio/webm,video/mp4,video/webm"
          className="sr-only"
          aria-label="Choose files to upload"
          disabled={disabled}
          onChange={(e) => {
            handleFiles(e.target.files);
            // Reset so picking the same file again re-fires change.
            e.target.value = '';
          }}
        />
      </div>

      {entries.length > 0 && (
        <div>
          <div className="mb-1.5 flex items-center justify-between">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-foreground-muted">
              Uploads
            </h3>
            {hasFinished && (
              <button
                type="button"
                onClick={clearFinished}
                className="text-xs text-foreground-muted underline hover:text-foreground"
              >
                Clear finished
              </button>
            )}
          </div>
          <ul className="space-y-2" aria-label="Upload progress">
            {entries.map((u) => (
              <li key={u.id} className="lc-surface-card px-3.5 py-2.5 text-sm" data-state={u.state}>
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate font-medium text-foreground">{u.filename}</span>
                  <UploadStateTag state={u.state} progress={u.progress} />
                  {isCancellableUpload(u.state) ? (
                    <button
                      type="button"
                      onClick={() => uploadActions.cancel(u.id)}
                      aria-label={`Cancel ${u.filename}`}
                      className="shrink-0 rounded-md border border-border px-2 py-0.5 text-xs text-foreground-muted hover:bg-surface-muted"
                    >
                      Cancel
                    </button>
                  ) : !isActiveUpload(u.state) ? (
                    <button
                      type="button"
                      onClick={() => remove(u.id)}
                      aria-label={`Dismiss ${u.filename}`}
                      className="shrink-0 rounded-md p-1 text-foreground-muted hover:bg-surface-muted hover:text-foreground"
                    >
                      <Icon name="x" className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                  ) : null}
                </div>
                {isActiveUpload(u.state) && (
                  <div
                    className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-surface-muted"
                    role="progressbar"
                    aria-label={`Uploading ${u.filename}`}
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={Math.round(u.progress * 100)}
                  >
                    <div
                      className="h-full bg-accent transition-[width]"
                      style={{ width: `${Math.round(u.progress * 100)}%` }}
                    />
                  </div>
                )}
                {u.state === 'error' && (
                  <div className="mt-1 flex items-center justify-between gap-2">
                    <p role="alert" className="text-xs text-danger">
                      {u.error}
                    </p>
                    <button
                      type="button"
                      onClick={() => uploadActions.retry(u.id)}
                      className="shrink-0 rounded border border-border px-2 py-0.5 text-xs hover:bg-surface-muted"
                    >
                      {u.uploadId ? 'Resume upload' : 'Try again'}
                    </button>
                  </div>
                )}
                {u.state === 'cancelled' && (
                  <div className="mt-1 flex items-center justify-between gap-2">
                    <p role="status" className="text-xs text-foreground-muted">
                      Upload cancelled.
                    </p>
                    <button
                      type="button"
                      onClick={() => uploadActions.retry(u.id)}
                      className="shrink-0 rounded border border-border px-2 py-0.5 text-xs hover:bg-surface-muted"
                    >
                      Start again
                    </button>
                  </div>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}

function UploadStateTag({ state, progress }: { state: UploadState; progress: number }) {
  if (state === 'done') return <span className="shrink-0 text-xs text-ok">Uploaded</span>;
  if (state === 'error') return <span className="shrink-0 text-xs text-danger">Failed</span>;
  if (state === 'cancelled') return <span className="shrink-0 text-xs">Cancelled</span>;
  if (state === 'queued') return <span className="shrink-0 text-xs">Queued</span>;
  if (state === 'initiating') return <span className="shrink-0 text-xs">Preparing…</span>;
  if (state === 'resuming') return <span className="shrink-0 text-xs">Resuming…</span>;
  if (state === 'completing') return <span className="shrink-0 text-xs">Finalizing…</span>;
  return (
    <span className="shrink-0 text-xs text-foreground-muted" aria-live="polite">
      {Math.round(progress * 100)}%
    </span>
  );
}

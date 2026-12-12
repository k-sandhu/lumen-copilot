/**
 * Shared preview for Spaces and chat citations. PDFs, Office files and text
 * use the authorized text endpoint. Audio and video use signed Range playback
 * and a transcript. The original is available through a fresh download grant.
 */
import { useCallback, useEffect, useState } from 'react';
import {
  ApiError,
  createDocumentAccessUrl,
  fetchDocumentText,
  type DocumentAccessUrl,
} from '@/api';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';
import { MediaTranscriptPlayer } from './MediaTranscriptPlayer';

/** OOXML office MIME types a browser cannot render natively. */
const OFFICE_MIME_TYPES = new Set([
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
]);

const TEXT_PREVIEW_MIME_TYPES = new Set([
  ...OFFICE_MIME_TYPES,
  'application/pdf',
  'text/plain',
  'text/markdown',
]);

export interface DocumentPreviewBodyProps {
  documentId: string;
  /** File name for playback controls and download. */
  filename: string;
  /**
   * The document's declared MIME type, when the caller knows it (documents
   * feature). Chat citations may omit it; the access capability decides.
   */
  mimeType?: string | undefined;
  /** Media citation target; seeks after metadata loads and never autoplays. */
  initialTimeMs?: number | undefined;
  /** Report whether protected preview content is ready or access is unavailable. */
  onAccessResult?: (result: 'ready' | 'unavailable') => void;
}

type PreviewState =
  | { kind: 'loading' }
  | { kind: 'download' }
  | { kind: 'media'; mediaKind: 'audio' | 'video'; access: DocumentAccessUrl }
  | { kind: 'text'; text: string; truncated: boolean }
  | { kind: 'processing' }
  | { kind: 'gone' } // 404 — INV-2: not permitted / deleted; no retry
  | { kind: 'error'; message: string; downloadOnly: boolean };

export function DocumentPreviewBody({
  documentId,
  filename,
  mimeType,
  initialTimeMs,
  onAccessResult,
}: DocumentPreviewBodyProps) {
  const scope = usePrincipalAbortScope(documentId);
  const [state, setState] = useState<PreviewState>({ kind: 'loading' });
  const [downloadError, setDownloadError] = useState<string | null>(null);
  // Bumping retries the load (errors stay actionable, never dead ends).
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const principal = scope.current?.signal;
    if (!principal || principal.aborted) return;
    const abort = new AbortController();
    const cancel = () => abort.abort();
    principal.addEventListener('abort', cancel, { once: true });
    setState({ kind: 'loading' });

    let downloadOnly = false;
    const readText = async (): Promise<PreviewState> => {
      downloadOnly = true;
      const text = await fetchDocumentText(documentId, abort.signal);
      return { kind: 'text', text: text.text, truncated: text.truncated };
    };

    const toState = async (): Promise<PreviewState> => {
      if (mimeType && TEXT_PREVIEW_MIME_TYPES.has(baseMime(mimeType))) return readText();

      const access = await createDocumentAccessUrl(documentId, 'preview', abort.signal);
      abort.signal.throwIfAborted();
      const mime = baseMime(access.mime_type);
      if (TEXT_PREVIEW_MIME_TYPES.has(mime)) return readText();
      if (mime.startsWith('audio/')) return { kind: 'media', mediaKind: 'audio', access };
      if (mime.startsWith('video/')) return { kind: 'media', mediaKind: 'video', access };
      return { kind: 'download' };
    };

    toState()
      .then((next) => {
        if (abort.signal.aborted) return;
        setState(next);
        onAccessResult?.('ready');
      })
      .catch((error: unknown) => {
        if (abort.signal.aborted) return;
        if (isUnavailable(error)) {
          setState({ kind: error.status === 409 ? 'processing' : 'gone' });
          onAccessResult?.('unavailable');
          return;
        }
        setState({
          kind: 'error',
          message:
            error instanceof ApiError ? error.displayMessage : 'Could not load the document.',
          downloadOnly,
        });
      });

    return () => {
      principal.removeEventListener('abort', cancel);
      abort.abort();
    };
  }, [documentId, mimeType, attempt, onAccessResult, scope]);

  const downloadOriginal = useCallback(async () => {
    const signal = scope.current?.signal;
    if (!signal || signal.aborted) return;
    setDownloadError(null);
    try {
      const access = await createDocumentAccessUrl(documentId, 'download', signal);
      if (signal.aborted) return;
      const anchor = document.createElement('a');
      anchor.href = access.url;
      anchor.download = access.filename || filename;
      anchor.rel = 'noopener';
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
    } catch (error) {
      if (signal.aborted) return;
      if (isUnavailable(error)) {
        setState({ kind: error.status === 409 ? 'processing' : 'gone' });
        onAccessResult?.('unavailable');
        return;
      }
      setDownloadError(
        error instanceof ApiError ? error.displayMessage : 'Could not start the download.',
      );
    }
  }, [documentId, filename, onAccessResult, scope]);

  if (state.kind === 'loading') {
    return (
      <div role="status" aria-live="polite" className="flex h-full items-center justify-center">
        <span className="text-sm text-foreground-muted">Loading document…</span>
      </div>
    );
  }

  if (state.kind === 'gone') {
    return (
      <div role="alert" className="flex h-full items-center justify-center p-6 text-center">
        <p className="text-sm text-foreground-muted">This document is no longer available.</p>
      </div>
    );
  }

  if (state.kind === 'processing') {
    return (
      <div
        role="status"
        className="flex h-full flex-col items-center justify-center gap-3 p-6 text-center"
      >
        <p className="text-sm text-foreground-muted">This file is still being processed.</p>
        <button
          type="button"
          onClick={() => setAttempt((value) => value + 1)}
          className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-surface-muted"
        >
          Check again
        </button>
      </div>
    );
  }

  if (state.kind === 'error') {
    return (
      <div
        role="alert"
        className="flex h-full flex-col items-center justify-center gap-3 p-6 text-center"
      >
        <p className="text-sm font-medium text-danger">Couldn’t open “{filename}”</p>
        <p className="text-sm text-foreground-muted">{state.message}</p>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setAttempt((n) => n + 1)}
            className="rounded-md border border-border bg-surface px-3 py-1.5 text-sm hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            Retry
          </button>
          {state.downloadOnly && (
            <button
              type="button"
              onClick={() => void downloadOriginal()}
              className="rounded-md border border-border bg-surface px-3 py-1.5 text-sm hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              Download original
            </button>
          )}
        </div>
        {downloadError && <p className="text-sm text-danger">{downloadError}</p>}
      </div>
    );
  }

  if (state.kind === 'text' || state.kind === 'download') {
    return (
      <div className="flex h-full flex-col">
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-3 py-1.5">
          <span className="text-[11px] font-medium uppercase tracking-wide text-foreground-muted">
            {state.kind === 'text' ? 'Extracted text preview' : 'Original file'}
          </span>
          <button
            type="button"
            onClick={() => void downloadOriginal()}
            className="rounded-md border border-border px-2 py-0.5 text-xs hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            Download original
          </button>
        </div>
        {state.kind === 'text' && state.truncated && (
          <p className="shrink-0 border-b border-border bg-surface-muted/40 px-3 py-1 text-[11px] text-foreground-muted">
            Long document — preview truncated. Download the original for the full content.
          </p>
        )}
        {downloadError ? (
          <p role="alert" className="shrink-0 border-b border-border px-3 py-1 text-xs text-danger">
            {downloadError}
          </p>
        ) : null}
        {state.kind === 'text' && state.text.trim() ? (
          <pre className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-words p-3 font-sans text-sm leading-relaxed text-foreground">
            {state.text}
          </pre>
        ) : (
          <p role="status" className="p-3 text-sm text-foreground-muted">
            {state.kind === 'text'
              ? 'No extracted text is available.'
              : 'This format opens in its original application.'}{' '}
            Download the original to view the file.
          </p>
        )}
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1">
        <MediaTranscriptPlayer
          documentId={documentId}
          filename={filename}
          kind={state.mediaKind}
          initialAccess={state.access}
          {...(initialTimeMs !== undefined ? { initialTimeMs } : {})}
        />
      </div>
      <div className="flex shrink-0 justify-end border-t border-border px-3 py-1.5">
        <button
          type="button"
          onClick={() => void downloadOriginal()}
          className="rounded-md border border-border px-2 py-0.5 text-xs hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          Download original
        </button>
      </div>
      {downloadError ? (
        <p role="alert" className="shrink-0 px-3 py-1 text-xs text-danger">
          {downloadError}
        </p>
      ) : null}
    </div>
  );
}

function isUnavailable(error: unknown): error is ApiError {
  return error instanceof ApiError && [401, 403, 404, 409].includes(error.status);
}

function baseMime(mime: string): string {
  return mime.split(';', 1)[0]?.trim().toLowerCase() ?? '';
}

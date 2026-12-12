/**
 * Document viewer (#49 AC-3, re-skinned for #89) — a right-side drawer that
 * surfaces the document's trust signals before its preview: a metadata grid, the
 * parse → chunk → embed → ready INGESTION TRACE (so a user can see exactly how a
 * file became answerable), and — when opened on a cited passage — the cited
 * SourceInspector passage. The preview itself is the shared
 * `DocumentPreviewBody`: signed PDF/media access, timestamped media transcript,
 * server-extracted office text, and signed downloads.
 *
 * A11y: role="dialog" aria-modal, focus moves into the drawer on open and is
 * restored on close, Escape and a backdrop click dismiss. Loading / error /
 * success states are all handled; a not-permitted document (INV-2 → 404) shows a
 * clear message.
 */
import { WorkspaceDrawer } from '@/components/workspacePanels/WorkspaceDrawer';
import type { Document } from '@/api';
import { DocumentPreviewBody } from '@/components/DocumentPreviewBody';
import { StatusBadge } from '@/components/StatusBadge';
import { SourceInspector, StatusDot, type SourcePassage } from '@/ui';
import {
  documentStatusPresentation,
  formatBytes,
  fileKind,
  ingestSteps,
  isIngesting,
  type IngestStep,
} from '../model/presentation';
import { DocumentDiagnostics } from './DocumentDiagnostics';

interface DocumentViewerProps {
  doc: Document;
  /** When opened from a citation, the cited passage to surface (#89). */
  citedPassage?: SourcePassage;
  onClose: () => void;
}

const INGEST_TONE: Record<IngestStep['state'], 'ok' | 'sync' | 'muted' | 'danger'> = {
  done: 'ok',
  active: 'sync',
  pending: 'muted',
  failed: 'danger',
  unknown: 'muted',
};

export function DocumentViewer({ doc, citedPassage, onClose }: DocumentViewerProps) {
  const steps = ingestSteps(doc);

  return (
    <WorkspaceDrawer
      workspace="spaces"
      panel="document-drawer"
      label="Document viewer"
      dialogName={`Document: ${doc.filename}`}
      closeLabel="Close viewer"
      onClose={onClose}
    >
      <header className="flex shrink-0 items-center gap-3 border-b border-border px-4 py-3">
        <span className="rounded bg-surface-muted px-1.5 py-0.5 text-xs font-semibold text-foreground-muted">
          {fileKind(doc)}
        </span>
        <div className="min-w-0">
          <h2 className="truncate text-sm font-semibold text-foreground">{doc.filename}</h2>
          <p className="text-xs tabular-nums text-foreground-muted">
            {fileKind(doc)} · {formatBytes(doc.size_bytes)}
          </p>
        </div>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto">
        {/* Metadata grid */}
        <dl className="grid grid-cols-2 gap-3 border-b border-border p-4 text-sm">
          <Meta label="Type" value={fileKind(doc)} />
          <Meta
            label="Size"
            value={<span className="tabular-nums">{formatBytes(doc.size_bytes)}</span>}
          />
          <Meta
            label="Chunks"
            value={
              <span className="tabular-nums">
                {doc.status === 'ready' ? String(doc.chunk_count) : '—'}
              </span>
            }
          />
          <Meta label="Status" value={<StatusLine doc={doc} />} />
        </dl>

        {/* Ingestion trace (parse → chunk → embed → ready) */}
        <section aria-label="File preparation" className="border-b border-border p-4">
          <p className="mb-2 text-xs font-semibold text-foreground-muted">File preparation</p>
          <ul className="flex flex-col gap-1.5">
            {steps.map((step) => (
              <li key={step.key} className="flex items-center gap-2 text-sm">
                <StatusDot tone={INGEST_TONE[step.state]} title={`${step.label}: ${step.state}`} />
                <span
                  className={
                    step.state === 'pending' || step.state === 'unknown'
                      ? 'text-foreground-muted'
                      : step.state === 'failed'
                        ? 'text-danger'
                        : 'text-foreground'
                  }
                >
                  {step.label}
                </span>
              </li>
            ))}
          </ul>
          {doc.status === 'failed' && doc.error && (
            <p role="alert" className="mt-2 rounded bg-danger/10 px-2 py-1 text-xs text-danger">
              {doc.error}
            </p>
          )}
        </section>

        {doc.extraction_diagnostics && (
          <DocumentDiagnostics diagnostics={doc.extraction_diagnostics} />
        )}

        {/* Cited passage, when opened from a citation */}
        {citedPassage && (
          <section aria-label="Cited passage" className="border-b border-border p-4">
            <p className="mb-2 text-xs font-semibold text-foreground-muted">Cited passage</p>
            <SourceInspector title={doc.filename} passage={citedPassage} />
          </section>
        )}

        {/* Preview (shared signed media/PDF, extracted text, and download body) */}
        <section aria-label="Preview" className="p-4">
          <p className="mb-2 text-xs font-semibold text-foreground-muted">Preview</p>
          <div className="h-[28rem] overflow-hidden rounded-lg border border-border bg-[var(--surface-2)]">
            {doc.status === 'ready' ? (
              <DocumentPreviewBody
                documentId={doc.id}
                filename={doc.filename}
                mimeType={doc.mime_type}
              />
            ) : (
              <div className="flex h-full items-center justify-center p-6 text-center">
                <span className="text-sm text-foreground-muted">
                  You can preview the file once it is ready.
                </span>
              </div>
            )}
          </div>
        </section>
      </div>
    </WorkspaceDrawer>
  );
}

function Meta({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div>
      <dt className="text-xs font-medium text-foreground-muted">{label}</dt>
      <dd className="mt-0.5 text-sm text-foreground">{value}</dd>
    </div>
  );
}

function StatusLine({ doc }: { doc: Document }) {
  const status = documentStatusPresentation(doc);
  return (
    <StatusBadge tone={status.tone} detail={status.detail} pulse={isIngesting(doc.status)}>
      {status.label}
    </StatusBadge>
  );
}

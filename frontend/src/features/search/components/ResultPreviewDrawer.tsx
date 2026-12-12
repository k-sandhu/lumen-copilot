/**
 * ResultPreviewDrawer (#375) — the right-side document preview a search result
 * opens into, so search-to-open is one click instead of a filename hunt through
 * Documents. Embeds the ONE shared `DocumentPreviewBody`: PDF/media through
 * short-lived signed storage URLs, office/text as server-extracted text, and a
 * download-original affordance — identical behavior to the documents drawer and
 * the chat citation viewer. The search wire carries no MIME type, so the body
 * decides by the access capability's MIME type (the chat-citation path).
 *
 * INV-2 stays intact downstream: a document the caller can no longer see 404s
 * and the shared body renders "no longer available" with no retry.
 *
 * A11y mirrors the documents drawer: role="dialog" aria-modal, focus moves to
 * Close on open and is restored on close, Escape and a backdrop click dismiss.
 */
import { WorkspaceDrawer } from '@/components/workspacePanels/WorkspaceDrawer';
import { DocumentPreviewBody } from '@/components/DocumentPreviewBody';

interface ResultPreviewDrawerProps {
  documentId: string;
  /** The result title — the document's filename for corpus results. */
  title: string;
  initialTimeMs?: number;
  onClose: () => void;
}

export function ResultPreviewDrawer({
  documentId,
  title,
  initialTimeMs,
  onClose,
}: ResultPreviewDrawerProps) {
  return (
    <WorkspaceDrawer
      workspace="search"
      panel="preview"
      label="Search preview"
      dialogName={`Document: ${title}`}
      closeLabel="Close preview"
      onClose={onClose}
    >
      <header className="flex shrink-0 items-center gap-3 border-b border-border px-4 py-3">
        <div className="min-w-0">
          <h2 className="truncate text-sm font-semibold text-foreground">{title}</h2>
          <p className="text-xs text-foreground-muted">Opened from search results</p>
        </div>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto p-4">
        <div className="h-full min-h-[24rem] overflow-hidden rounded-lg border border-border bg-[var(--surface-2)]">
          <DocumentPreviewBody
            documentId={documentId}
            filename={title}
            {...(initialTimeMs !== undefined ? { initialTimeMs } : {})}
          />
        </div>
      </div>
    </WorkspaceDrawer>
  );
}

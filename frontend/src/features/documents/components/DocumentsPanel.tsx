/**
 * Documents feature root (#49) — composes the collections sidebar, the upload
 * zone, the per-collection document list, and the document viewer into a
 * two-pane, independently-scrollable layout (frontend/AGENTS.md). Each pane has
 * its own ErrorBoundary so one failing region never wedges the others.
 *
 * Local UI state (selected collection, the document open in the viewer) lives
 * here; everything else is server state via the queries hooks.
 *
 * The landing scope is "All documents" (#383): every document the caller can
 * access, not whichever collection happens to sort first. Picking a collection
 * narrows the list (and gives uploads a target); "All documents" widens it back.
 */
import { useCallback, useId, useMemo, useRef, useState } from 'react';
import type { Document } from '@/api';
import { useCurrentUser } from '@/features/auth';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { ScrollArea } from '@/components/ScrollArea';
import { Icon } from '@/ui';
import { useCollections } from '../model/queries';
import { CollectionsSidebar } from './CollectionsSidebar';
import { DocumentUpload } from './DocumentUpload';
import { DocumentList, type DocumentStatusSummary } from './DocumentList';
import { DocumentViewer } from './DocumentViewer';
import './document-list.css';

export function DocumentsPanel({ focusUpload = false }: { focusUpload?: boolean } = {}) {
  const [selectedId, setSelectedId] = useState<string | undefined>(undefined);
  const [openDoc, setOpenDoc] = useState<Document | null>(null);
  const [collectionsOpen, setCollectionsOpen] = useState(false);
  const [statusSummary, setStatusSummary] = useState<DocumentStatusSummary | null>(null);
  const collectionPanelId = useId();
  const collectionTrigger = useRef<HTMLButtonElement>(null);

  const handleStatusSummary = useCallback((summary: DocumentStatusSummary | null) => {
    setStatusSummary(summary);
  }, []);

  const closeCollections = () => {
    setCollectionsOpen(false);
    collectionTrigger.current?.focus();
  };

  // `undefined` = the "All documents" scope (#383, the default). A selection
  // that no longer exists (e.g. the collection was deleted) falls back to it.
  // Read-only derivation — does not mirror server state.
  const collections = useCollections();
  const collectionItems = useMemo(() => collections.data?.items ?? [], [collections.data]);
  const effectiveId =
    selectedId && collectionItems.some((c) => c.id === selectedId) ? selectedId : undefined;
  const selectedCollection = collectionItems.find((c) => c.id === effectiveId);
  const scopeLabel = selectedCollection?.name ?? 'All documents';
  // Lets an all-documents row name its own collection in the Collection column.
  const collectionNames = useMemo(
    () => Object.fromEntries(collectionItems.map((c) => [c.id, c.name])),
    [collectionItems],
  );
  const noCollections = collections.isSuccess && collectionItems.length === 0;

  // Identify the signed-in user so the Owner column can read "You" for their own
  // documents (the contract carries owner_id, not a display name).
  const me = useCurrentUser();
  const currentUserId = me.data?.id;

  return (
    <div
      className="flex h-full min-h-0 min-w-0 flex-col bg-[var(--bg)] md:flex-row"
      onKeyDown={(event) => {
        if (!event.defaultPrevented && collectionsOpen && event.key === 'Escape') {
          event.preventDefault();
          closeCollections();
        }
      }}
    >
      <div className="shrink-0 border-b border-border bg-surface px-3 py-2 md:hidden">
        <button
          ref={collectionTrigger}
          type="button"
          aria-expanded={collectionsOpen}
          aria-controls={collectionPanelId}
          onClick={() => setCollectionsOpen((open) => !open)}
          className="flex w-full min-w-0 items-center justify-between gap-2 rounded-lg border border-border bg-surface px-3 py-2 text-left text-sm shadow-[var(--shadow-sm)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          <span className="min-w-0 truncate">
            <span className="font-medium">Choose space</span>
            {`: ${scopeLabel}`}
          </span>
          <span aria-hidden="true" className="shrink-0 text-foreground-muted">
            <Icon name={collectionsOpen ? 'minus' : 'plus'} />
          </span>
        </button>
      </div>
      {/* Left: collections sidebar — independently scrollable */}
      <WorkspacePanel
        as="aside"
        workspace="spaces"
        panel="organizer"
        label="Spaces organizer"
        maxWideWidth={0.4}
        clampParentHeight
        id={collectionPanelId}
        aria-label="Document spaces"
        data-open={collectionsOpen}
        className="lc-workspace-panel--organizer border-b border-border bg-surface md:border-b-0 md:border-r"
      >
        <ErrorBoundary label="Spaces">
          <CollectionsSidebar
            selectedId={effectiveId}
            onSelect={(id) => {
              setSelectedId(id);
              if (collectionsOpen) closeCollections();
            }}
          />
        </ErrorBoundary>
      </WorkspacePanel>

      {/* Right: page header + upload + document list */}
      <main className="flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto bg-[var(--bg)] md:overflow-hidden">
        <header className="lc-page-header lc-documents-header">
          <div className="lc-page-header__inner">
            <div>
              <div className="lc-page-header__eyebrow hidden sm:inline-flex">
                <Icon name="database" />
                Knowledge Base
              </div>
              <h1 className="lc-page-header__title">Documents</h1>
              <p className="lc-page-header__sub">
                Upload files to make them searchable by people with access.
              </p>
            </div>
            {statusSummary && statusSummary.total > 0 ? (
              <div
                className="lc-page-header__actions hidden sm:flex"
                aria-label="Document status summary"
              >
                {statusSummary.ready > 0 ? (
                  <span className="lc-badge lc-badge--ok tabular-nums">
                    <span className="lc-dot lc-dot--ok" aria-hidden="true" />
                    Ready · {statusSummary.ready}
                  </span>
                ) : null}
                {statusSummary.processing > 0 ? (
                  <span className="lc-badge lc-badge--info tabular-nums">
                    <span className="lc-dot lc-dot--sync" aria-hidden="true" />
                    Processing · {statusSummary.processing}
                  </span>
                ) : null}
                {statusSummary.failed > 0 ? (
                  <span className="lc-badge lc-badge--danger tabular-nums">
                    <span className="lc-dot lc-dot--danger" aria-hidden="true" />
                    Failed · {statusSummary.failed}
                  </span>
                ) : null}
              </div>
            ) : null}
          </div>
        </header>

        <div className="shrink-0 px-3 pb-1.5 pt-2 md:px-5 md:pb-2 md:pt-4">
          <WorkspacePanel workspace="spaces" panel="upload" label="Upload" reveal={focusUpload}>
            <ErrorBoundary label="Upload">
              <DocumentUpload
                collectionId={effectiveId}
                focusUpload={focusUpload}
                collections={collectionItems}
                onSelectCollection={(id) => setSelectedId(id)}
              />
            </ErrorBoundary>
          </WorkspacePanel>
        </div>

        {!noCollections && (
          <div className="flex shrink-0 items-center justify-between gap-2 px-3 pt-1 md:px-5 md:pt-2">
            <h2 className="truncate text-sm font-semibold text-foreground">{scopeLabel}</h2>
            {selectedCollection ? (
              <span className="lc-badge tabular-nums">
                {selectedCollection.document_count}{' '}
                {selectedCollection.document_count === 1 ? 'file' : 'files'}
              </span>
            ) : null}
          </div>
        )}

        <div className="min-h-0 flex-1 px-3 pb-4 pt-1.5 md:px-5 md:pb-5 md:pt-2">
          {!noCollections ? (
            <WorkspacePanel
              workspace="spaces"
              panel="files"
              label="Document list"
              clampParentHeight
              className="lc-workspace-panel--fill lc-documents-files-panel"
            >
              <ErrorBoundary label="Documents">
                <DocumentList
                  collectionId={effectiveId}
                  collectionName={selectedCollection?.name}
                  collectionNames={collectionNames}
                  currentUserId={currentUserId}
                  onOpen={setOpenDoc}
                  onStatusSummary={handleStatusSummary}
                />
              </ErrorBoundary>
            </WorkspacePanel>
          ) : (
            <ScrollArea viewportClassName="py-2">
              <div className="lc-empty-hero">
                <div className="lc-empty-hero__icon" aria-hidden="true">
                  <Icon name="database" />
                </div>
                <div>
                  <h2 className="lc-empty-hero__title">Start your first Space</h2>
                  <p className="lc-empty-hero__body">
                    Create a space in Spaces to start uploading and organizing documents.
                  </p>
                </div>
              </div>
            </ScrollArea>
          )}
        </div>
      </main>

      {openDoc && (
        <ErrorBoundary label="Document viewer">
          <DocumentViewer doc={openDoc} onClose={() => setOpenDoc(null)} />
        </ErrorBoundary>
      )}
    </div>
  );
}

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
import { useId, useMemo, useRef, useState } from 'react';
import type { Document } from '@/api';
import { useCurrentUser } from '@/features/auth';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { ScrollArea } from '@/components/ScrollArea';
import { useCollections } from '../model/queries';
import { CollectionsSidebar } from './CollectionsSidebar';
import { DocumentUpload } from './DocumentUpload';
import { DocumentList } from './DocumentList';
import { DocumentViewer } from './DocumentViewer';

export function DocumentsPanel({ focusUpload = false }: { focusUpload?: boolean } = {}) {
  const [selectedId, setSelectedId] = useState<string | undefined>(undefined);
  const [openDoc, setOpenDoc] = useState<Document | null>(null);
  const [collectionsOpen, setCollectionsOpen] = useState(false);
  const collectionPanelId = useId();
  const collectionTrigger = useRef<HTMLButtonElement>(null);

  const closeCollections = () => {
    setCollectionsOpen(false);
    collectionTrigger.current?.focus();
  };

  // `undefined` = the "All documents" scope (#383, the default). A selection
  // that no longer exists (e.g. the collection was deleted) falls back to it.
  // Read-only derivation — does not mirror server state.
  const collections = useCollections();
  const effectiveId =
    selectedId && collections.data?.items.some((c) => c.id === selectedId) ? selectedId : undefined;
  const selectedCollection = collections.data?.items.find((c) => c.id === effectiveId);
  const scopeLabel = selectedCollection?.name ?? 'All documents';
  // Lets an all-documents row name its own collection in the Collection column.
  const collectionNames = useMemo(
    () => Object.fromEntries((collections.data?.items ?? []).map((c) => [c.id, c.name])),
    [collections.data],
  );
  const noCollections = collections.isSuccess && collections.data.items.length === 0;

  // Identify the signed-in user so the Owner column can read "You" for their own
  // documents (the contract carries owner_id, not a display name).
  const me = useCurrentUser();
  const currentUserId = me.data?.id;

  return (
    <div
      className="flex h-full min-h-0 min-w-0 flex-col md:flex-row"
      onKeyDown={(event) => {
        if (!event.defaultPrevented && collectionsOpen && event.key === 'Escape') {
          event.preventDefault();
          closeCollections();
        }
      }}
    >
      <div className="shrink-0 border-b border-border p-3 md:hidden">
        <button
          ref={collectionTrigger}
          type="button"
          aria-expanded={collectionsOpen}
          aria-controls={collectionPanelId}
          onClick={() => setCollectionsOpen((open) => !open)}
          className="flex w-full min-w-0 items-center justify-between gap-2 rounded-md border border-border bg-surface px-3 py-2 text-left text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          <span className="min-w-0 truncate">
            <span className="font-medium">Choose space</span>
            {`: ${scopeLabel}`}
          </span>
          <span aria-hidden="true" className="shrink-0">
            {collectionsOpen ? '−' : '+'}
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
        className="lc-workspace-panel--organizer border-border border-b md:border-b-0 md:border-r"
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

      {/* Right: page heading + upload + document list */}
      <main className="flex min-h-0 min-w-0 flex-1 flex-col">
        <div className="shrink-0 border-b border-border p-4">
          <header className="mb-3">
            <h1 className="text-lg font-semibold text-foreground">Documents</h1>
            <p className="mt-0.5 text-sm text-foreground-muted">
              Upload many file types — each is parsed, chunked, embedded, and permission-scoped.
            </p>
          </header>
          <WorkspacePanel workspace="spaces" panel="upload" label="Upload" reveal={focusUpload}>
            <ErrorBoundary label="Upload">
              <DocumentUpload collectionId={effectiveId} focusUpload={focusUpload} />
            </ErrorBoundary>
          </WorkspacePanel>
        </div>
        {!noCollections && (
          <h2 className="shrink-0 truncate px-4 pt-3 text-sm font-semibold text-foreground">
            {scopeLabel}
          </h2>
        )}
        <div className="min-h-0 flex-1">
          {!noCollections ? (
            <WorkspacePanel
              workspace="spaces"
              panel="files"
              label="Document list"
              clampParentHeight
              className="lc-workspace-panel--fill"
            >
              <ErrorBoundary label="Documents">
                <DocumentList
                  collectionId={effectiveId}
                  collectionName={selectedCollection?.name}
                  collectionNames={collectionNames}
                  currentUserId={currentUserId}
                  onOpen={setOpenDoc}
                />
              </ErrorBoundary>
            </WorkspacePanel>
          ) : (
            <ScrollArea viewportClassName="p-6">
              <p className="text-sm text-foreground-muted">
                Create a space in Spaces to start uploading and organizing documents.
              </p>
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

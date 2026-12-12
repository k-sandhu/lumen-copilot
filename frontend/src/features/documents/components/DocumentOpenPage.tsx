import { useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useParams } from 'react-router-dom';
import { ApiError, getDocument, type Document } from '@/api';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { DocumentPreviewBody } from '@/components/DocumentPreviewBody';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';

export function DocumentOpenPage() {
  const scope = usePrincipalScopeKey();
  const { documentId = '' } = useParams();
  return <ReadyDocument key={`${scope}:${documentId}`} id={documentId} />;
}

function ReadyDocument({ id }: { id: string }) {
  const query = useQuery({
    queryKey: ['documents', 'direct', id],
    queryFn: ({ signal }) => getDocument(id, signal),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    networkMode: 'always',
    refetchOnMount: 'always',
  });
  const document =
    query.isSuccess &&
    query.isFetchedAfterMount &&
    !query.isFetching &&
    query.data?.status === 'ready' &&
    query.data.id === id
      ? query.data
      : null;
  const denied = query.error instanceof ApiError && query.error.status === 404;

  if (document) return <FilePreview document={document} />;

  return (
    <DocumentPage>
      {query.isFetching || query.isPending ? (
        <p role="status">Checking file access…</p>
      ) : denied || query.isSuccess ? (
        <p role="status">This file isn’t available.</p>
      ) : (
        <div>
          <p role="alert">Couldn’t check file access.</p>
          <button
            type="button"
            onClick={() => void query.refetch()}
            className="mt-2 rounded-md border border-border px-3 py-2"
          >
            Try again
          </button>
        </div>
      )}
    </DocumentPage>
  );
}

function FilePreview({ document }: { document: Document }) {
  const [access, setAccess] = useState<'checking' | 'ready' | 'unavailable'>('checking');
  const filename = access === 'ready' ? document.filename : undefined;

  return (
    <DocumentPage filename={filename}>
      {access === 'unavailable' ? (
        <p role="status">This file isn’t available.</p>
      ) : (
        <WorkspacePanel
          workspace="spaces"
          panel="direct-preview"
          label="File preview"
          clampParentHeight
          className="lc-workspace-panel--fill min-h-0 overflow-hidden rounded-xl border border-border"
        >
          <DocumentPreviewBody
            documentId={document.id}
            filename={filename ?? 'File'}
            mimeType={document.mime_type}
            onAccessResult={setAccess}
          />
        </WorkspacePanel>
      )}
    </DocumentPage>
  );
}

function DocumentPage({ filename, children }: { filename?: string; children: ReactNode }) {
  const title = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => title.current?.focus(), []);

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 bg-surface p-4 sm:p-6">
      <header className="shrink-0">
        <Link to="/documents" className="text-sm text-accent underline">
          Browse Spaces
        </Link>
        <h1 ref={title} tabIndex={-1} className="mt-2 break-words text-xl font-semibold">
          {filename ?? 'Open a file'}
        </h1>
      </header>
      {children}
    </div>
  );
}

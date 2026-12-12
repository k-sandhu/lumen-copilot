import { useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useParams } from 'react-router-dom';
import { ApiError, getDocument, type Document } from '@/api';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { DocumentPreviewBody } from '@/components/DocumentPreviewBody';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon } from '@/ui';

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
        <div className="lc-surface-card flex flex-col items-center gap-3 p-10 text-center">
          <span
            aria-hidden="true"
            className="grid h-11 w-11 place-items-center rounded-xl border border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)]"
          >
            <Icon name="lock" className="h-5 w-5" />
          </span>
          <p role="status" className="text-sm text-foreground-muted">
            Checking file access…
          </p>
        </div>
      ) : denied || query.isSuccess ? (
        <div className="lc-empty-hero">
          <div className="lc-empty-hero__icon" aria-hidden="true">
            <Icon name="shield-x" />
          </div>
          <p role="status" className="lc-empty-hero__title">
            This file isn’t available.
          </p>
        </div>
      ) : (
        <div
          className="lc-surface-card flex flex-col items-center gap-3 border-danger/35 p-8 text-center"
          style={{ background: 'color-mix(in srgb, var(--danger) 6%, var(--surface))' }}
        >
          <Icon name="alert-triangle" className="h-5 w-5 text-danger" aria-hidden="true" />
          <p role="alert" className="text-sm font-medium text-danger">
            Couldn’t check file access.
          </p>
          <button type="button" onClick={() => void query.refetch()} className="lc-btn-secondary">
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
        <div className="lc-empty-hero">
          <div className="lc-empty-hero__icon" aria-hidden="true">
            <Icon name="shield-x" />
          </div>
          <p role="status" className="lc-empty-hero__title">
            This file isn’t available.
          </p>
        </div>
      ) : (
        <WorkspacePanel
          workspace="spaces"
          panel="direct-preview"
          label="File preview"
          clampParentHeight
          className="lc-workspace-panel--fill lc-surface-card min-h-0 overflow-hidden"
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
    <div className="flex h-full min-h-0 flex-col bg-[var(--bg)]">
      <header className="lc-page-header">
        <div className="mx-auto w-full max-w-6xl">
          <div className="lc-page-header__inner">
            <div className="min-w-0">
              <div className="lc-page-header__eyebrow">
                <Icon name="file-text" />
                Document Preview
              </div>
              <h1
                ref={title}
                tabIndex={-1}
                className="lc-page-header__title break-words focus:outline-none"
              >
                {filename ?? 'Open a file'}
              </h1>
            </div>
            <div className="lc-page-header__actions">
              <Link to="/documents" className="lc-btn-secondary">
                <Icon name="database" aria-hidden="true" />
                Browse Spaces
              </Link>
            </div>
          </div>
        </div>
      </header>
      <div className="flex min-h-0 flex-1 flex-col p-4 sm:p-6">
        <div className="mx-auto flex min-h-0 w-full max-w-6xl flex-1 flex-col">{children}</div>
      </div>
    </div>
  );
}

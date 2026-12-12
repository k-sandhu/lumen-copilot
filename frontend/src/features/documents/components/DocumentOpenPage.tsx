import { useLayoutEffect, useRef } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useParams } from 'react-router-dom';
import { ApiError, getDocument } from '@/api';
import { DocumentPreviewBody } from '@/components/DocumentPreviewBody';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';

export function DocumentOpenPage() {
  const scope = usePrincipalScopeKey();
  const { documentId = '' } = useParams();
  return <ReadyDocument key={`${scope}:${documentId}`} id={documentId} />;
}

function ReadyDocument({ id }: { id: string }) {
  const title = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => title.current?.focus(), []);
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

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 bg-surface p-4 sm:p-6">
      <header className="shrink-0">
        <Link to="/documents" className="text-sm text-accent underline">
          Browse Spaces
        </Link>
        <h1 ref={title} tabIndex={-1} className="mt-2 break-words text-xl font-semibold">
          {document ? document.filename : 'Open a file'}
        </h1>
      </header>
      {document ? (
        <div className="min-h-0 flex-1 overflow-hidden rounded-xl border border-border">
          <DocumentPreviewBody
            documentId={document.id}
            filename={document.filename}
            mimeType={document.mime_type}
          />
        </div>
      ) : query.isFetching || query.isPending ? (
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
    </div>
  );
}

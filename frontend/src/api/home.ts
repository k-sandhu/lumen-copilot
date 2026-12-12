import { request } from './client';
import type { HomeDocumentFeed, HomeDocumentPage } from './types';

export function listHomeDocuments(
  feed: HomeDocumentFeed,
  page: { limit: number; cursor: string | null },
  signal?: AbortSignal,
): Promise<HomeDocumentPage> {
  const params = new URLSearchParams({ feed, limit: String(page.limit) });
  if (page.cursor !== null) params.set('cursor', page.cursor);
  return request<HomeDocumentPage>(`/home/documents?${params}`, { cache: 'no-store', signal });
}

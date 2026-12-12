import { useQuery } from '@tanstack/react-query';
import { listChatSessions } from '@/api';
import { listHomeDocuments } from '@/api/home';
import { chatSessionPath } from '@/features/chat/launch';

const PAGE_SIZE = 8;

export type ActivityFeed = 'chats' | 'uploads' | 'additions';
export interface ActivityRow {
  id: string;
  label: string;
  time: string;
  href: string;
}

interface ActivityPage {
  rows: ActivityRow[];
  nextCursor: string | null;
}

async function readPage(
  feed: ActivityFeed,
  cursor: string | null,
  signal: AbortSignal,
): Promise<ActivityPage> {
  if (feed === 'chats') {
    const { items, next_cursor } = await listChatSessions(
      { limit: PAGE_SIZE, cursor: cursor ?? undefined },
      signal,
    );
    return {
      rows: items.map((chat) => ({
        id: chat.id,
        label: chat.title || 'Untitled chat',
        time: chat.updated_at,
        href: chatSessionPath(chat.id),
      })),
      nextCursor: next_cursor ?? null,
    };
  }

  const { items, next_cursor } = await listHomeDocuments(
    feed,
    { limit: PAGE_SIZE, cursor },
    signal,
  );
  return {
    rows: items.map((document) => ({
      id: document.id,
      label: document.filename,
      time: document.created_at,
      href: `/documents/${encodeURIComponent(document.id)}`,
    })),
    nextCursor: next_cursor,
  };
}

export function useActivityPage(feed: ActivityFeed, cursor: string | null, iteration: number) {
  return useQuery({
    queryKey: [feed === 'chats' ? 'chat' : 'documents', 'home', feed, cursor, iteration],
    queryFn: ({ signal }) => readPage(feed, cursor, signal),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    networkMode: 'always',
    refetchOnMount: 'always',
  });
}

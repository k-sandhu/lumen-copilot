import { useEffect, useMemo, useState } from 'react';
import { useInfiniteQuery } from '@tanstack/react-query';
import { ApiError, listMessages, type Message, type MessageList } from '@/api';
import { chatKeys } from './queries';

const noMessages: Message[] = [];
const uuid = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const pageSize = 100;
// Spec 0052 bounds the prefix of every valid origin. Stop automatic reads
// after this page budget when a deep link does not identify one.
const maxOriginPages = Math.ceil(8192 / pageSize);

export function useConversationHistory(
  sessionId: string,
  firstPage: MessageList | undefined,
  requestedAnswer: string | undefined,
  visitKey: string | undefined,
) {
  const answerId =
    requestedAnswer && uuid.test(requestedAnswer) ? requestedAnswer.toLowerCase() : undefined;
  const startCursor = firstPage?.next_cursor ?? null;
  const firstMessages = firstPage?.items ?? noMessages;
  const [loadManually, setLoadManually] = useState(false);
  const followingOrigin = Boolean(answerId && !firstMessages.some((item) => item.id === answerId));
  const enabled = startCursor !== null && (loadManually || followingOrigin);
  const continuation = useInfiniteQuery({
    queryKey: [...chatKeys.messages(sessionId), 'continuation', visitKey, startCursor],
    initialPageParam: startCursor,
    queryFn: ({ pageParam, signal }) =>
      listMessages(sessionId, { limit: pageSize, cursor: pageParam ?? undefined }, signal),
    getNextPageParam: (page, _pages, _parameter, previousParameters) => {
      const next = page.next_cursor;
      return next && !previousParameters.includes(next) ? next : undefined;
    },
    enabled,
    retry: false,
    gcTime: 0,
    refetchOnMount: followingOrigin ? 'always' : true,
  });

  const lostAccess =
    continuation.error instanceof ApiError && [401, 403, 404].includes(continuation.error.status);
  const needsFreshContinuation = visitKey !== undefined || followingOrigin;
  const pages =
    !needsFreshContinuation || continuation.isFetchedAfterMount
      ? continuation.data?.pages
      : undefined;
  const items = useMemo(() => {
    if (lostAccess) return noMessages;
    if (!pages?.length) return firstMessages;
    // A send may have optimistically added the latest turn to the first page.
    // Sorting the merged result keeps such a turn after the cursor-loaded prefix.
    const byId = new Map(firstMessages.map((item) => [item.id, item]));
    for (const page of pages) {
      for (const item of page.items) byId.set(item.id, item);
    }
    return [...byId.values()].sort(
      (a, b) => a.created_at.localeCompare(b.created_at) || a.id.localeCompare(b.id),
    );
  }, [firstMessages, pages, lostAccess]);

  const target =
    answerId && items.some((item) => item.id === answerId && item.role === 'assistant')
      ? answerId
      : undefined;
  const { fetchNextPage, hasNextPage, isError, isFetching, isPending, refetch } = continuation;
  const withinOriginBudget = (pages?.length ?? 0) < maxOriginPages;

  useEffect(() => {
    if (
      followingOrigin &&
      !target &&
      withinOriginBudget &&
      hasNextPage &&
      !isError &&
      !isFetching
    ) {
      void fetchNextPage();
    }
  }, [
    fetchNextPage,
    followingOrigin,
    hasNextPage,
    isError,
    isFetching,
    target,
    withinOriginBudget,
  ]);

  const seeking =
    followingOrigin &&
    enabled &&
    !target &&
    !isError &&
    withinOriginBudget &&
    (!continuation.isFetchedAfterMount || isPending || isFetching || hasNextPage);
  const originMissing = requestedAnswer !== undefined && Boolean(firstPage) && !target && !seeking;
  const canContinue = startCursor !== null && (!pages?.length || hasNextPage);

  function loadMore() {
    if (isFetching || !canContinue || lostAccess) return;
    if (!enabled) setLoadManually(true);
    else void fetchNextPage();
  }

  return {
    items,
    target,
    seeking,
    originMissing,
    lostAccess,
    canContinue,
    moreLoading: isFetching,
    moreError: isError,
    loadMore,
    retry: () => {
      if (continuation.isFetchNextPageError) void fetchNextPage();
      else void refetch();
    },
  };
}

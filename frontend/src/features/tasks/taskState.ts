import { useRef, useState } from 'react';
import { useQuery, type QueryKey } from '@tanstack/react-query';
import { ApiError } from '@/api';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';

export const listIndexKey = ['work-tasks', 'lists'] as const;
export const listKey = (listId: string) => ['work-tasks', 'list', listId] as const;
export const taskIndexKey = (listId: string) => ['work-tasks', 'items', listId] as const;
export const taskKey = (listId: string, taskId: string) =>
  ['work-tasks', 'task', listId, taskId] as const;

export const listHref = (listId: string) => `/tasks/${encodeURIComponent(listId)}`;
export const taskHref = (listId: string, taskId: string) =>
  `${listHref(listId)}/${encodeURIComponent(taskId)}`;

export function useTaskRead<T>(
  queryKey: QueryKey,
  read: (signal: AbortSignal) => Promise<T>,
  enabled = true,
) {
  return useQuery({
    queryKey,
    queryFn: ({ signal }) => read(signal),
    enabled,
    gcTime: 0,
    staleTime: 0,
    retry: false,
    networkMode: 'always',
    refetchOnMount: 'always',
    refetchOnWindowFocus: 'always',
  });
}

export function isDenied(error: unknown) {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}

export function isConflict(error: unknown) {
  return error instanceof ApiError && error.status === 409;
}

export function usePage() {
  const [cursors, setCursors] = useState<string[]>([]);
  return {
    cursor: cursors.at(-1),
    hasPrevious: cursors.length > 0,
    next: (cursor: string) => setCursors((items) => [...items, cursor]),
    previous: () => setCursors((items) => items.slice(0, -1)),
    reset: () => setCursors([]),
  };
}

/** Keep drafts and mutation results out of the shared mutation cache. */
export function useTaskAction() {
  const scope = usePrincipalAbortScope();
  const ongoing = useRef<AbortSignal>();
  const [busy, setBusy] = useState(false);

  async function run(
    action: (signal: AbortSignal) => Promise<void>,
    onError: (error: unknown) => void,
  ) {
    const signal = scope.current?.signal;
    if (!signal || signal.aborted || ongoing.current === signal) return;
    ongoing.current = signal;
    setBusy(true);
    try {
      await action(signal);
    } catch (error) {
      if (!signal.aborted) onError(error);
    } finally {
      if (ongoing.current === signal) ongoing.current = undefined;
      if (!signal.aborted) setBusy(false);
    }
  }

  return { run, busy };
}

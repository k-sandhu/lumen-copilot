/**
 * The top-bar bell's unread run-delivery count (#595) — a bounded peek at the
 * caller's unread in-app run deliveries (GET /run-deliveries?unread=true, owner-
 * and tenant-scoped server-side, INV-1/INV-2). Lives in the shell (not the
 * schedules slice) so the always-mounted chrome does not pull the runs bundle into
 * the main chunk; it talks to the backend only through `@/api` (ADR-0004).
 *
 * Its key sits under the run inbox's `['run-deliveries']` root, so marking a
 * delivery read in the inbox (which invalidates that root) refreshes the badge.
 * A gentle refresh policy — 30 s stale, a 60 s interval that pauses while the tab
 * is hidden — avoids polling storms; logout cancels + clears every query
 * (principalTransition), aborting an in-flight peek via its signal. Reading the
 * count never marks anything read.
 */
import { useQuery } from '@tanstack/react-query';
import { listRunDeliveries } from '@/api';

/** Show an exact count up to this, then "9+". */
export const RUN_INBOX_BADGE_CAP = 9;

/** Fetch one more than the cap so "more than the cap" is detectable in one call. */
const PEEK_LIMIT = RUN_INBOX_BADGE_CAP + 1;

export const runInboxUnreadKey = ['run-deliveries', 'unread-peek'] as const;

/**
 * The display count — `null` while loading / on error / when zero (the bell then
 * renders as a plain link), else `"1"`…`"9"` or `"9+"`.
 */
export function useRunInboxUnread(): string | null {
  const query = useQuery({
    queryKey: runInboxUnreadKey,
    queryFn: ({ signal }) => listRunDeliveries({ unread: true, limit: PEEK_LIMIT }, signal),
    staleTime: 30_000,
    refetchInterval: 60_000,
  });
  const items = query.data?.items;
  if (!Array.isArray(items) || items.length === 0) return null;
  if (items.length > RUN_INBOX_BADGE_CAP || query.data?.next_cursor) {
    return `${RUN_INBOX_BADGE_CAP}+`;
  }
  return String(items.length);
}

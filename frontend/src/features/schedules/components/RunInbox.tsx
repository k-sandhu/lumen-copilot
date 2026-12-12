/**
 * RunInbox (#238, AC-1/AC-2/AC-3) — the in-app run inbox: a completed run's
 * deliveries newest first, each linking to the full cited run (#237). An "Unread
 * only" toggle drives the unread view; every delivery can be marked read. Every
 * async state is handled (loading skeletons / empty / error+retry). A `failed`
 * delivery is flagged inline so the negative case (AC-3) is never a blank/quiet row.
 * Scrolls independently inside a min-h-0 flex column.
 */
import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { ScrollArea } from '@/components/ScrollArea';
import { Icon, KpiCard } from '@/ui';
import { useMarkDeliveryRead, useRunDeliveries } from '../model/queries';
import { DeliveryRow } from './DeliveryRow';
import { EmptyState, ErrorState, Pagination, SkeletonRows } from './StateViews';

export function RunInbox() {
  const [unreadOnly, setUnreadOnly] = useState(false);
  const [cursorStack, setCursorStack] = useState<(string | undefined)[]>([undefined]);

  const cursor = cursorStack[cursorStack.length - 1];
  const query = useMemo(() => ({ unread: unreadOnly || undefined, cursor }), [unreadOnly, cursor]);

  const deliveries = useRunDeliveries(query);
  const markRead = useMarkDeliveryRead();

  const resetPaging = () => setCursorStack([undefined]);
  const nextPage = () => {
    const next = deliveries.data?.next_cursor;
    if (next) setCursorStack((s) => [...s, next]);
  };
  const prevPage = () => setCursorStack((s) => (s.length > 1 ? s.slice(0, -1) : s));

  const items = deliveries.data?.items ?? [];
  const unreadCount = items.filter((d) => d.status !== 'read').length;
  const readCount = items.length - unreadCount;
  const showPagination = items.length > 0 || cursorStack.length > 1;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1">
        <ScrollArea viewportClassName="px-6 py-6">
          <div className="mx-auto max-w-6xl space-y-5">
            {deliveries.isSuccess && items.length > 0 ? (
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <KpiCard label="Deliveries" value={items.length} />
                <KpiCard
                  label="Unread"
                  value={unreadCount}
                  delta={unreadCount > 0 ? 'Awaiting review' : 'All caught up'}
                  trend={unreadCount > 0 ? 'up' : 'flat'}
                />
                <KpiCard label="Read" value={readCount} />
              </div>
            ) : null}

            <div className="lc-surface-card flex flex-wrap items-center justify-between gap-3 px-4 py-3">
              <p className="text-sm text-foreground-muted">
                Completed runs delivered to you — open one for its full cited transcript.
              </p>
              <label className="inline-flex cursor-pointer items-center gap-2.5 text-sm font-medium text-foreground">
                <input
                  type="checkbox"
                  checked={unreadOnly}
                  onChange={(e) => {
                    setUnreadOnly(e.target.checked);
                    resetPaging();
                  }}
                  className="lc-switch"
                />
                Unread only
              </label>
            </div>

            <InboxBody
              query={deliveries}
              unreadOnly={unreadOnly}
              onMarkRead={(id) => markRead.mutate(id)}
              markingRead={markRead.isPending}
            />
          </div>
        </ScrollArea>
      </div>

      {showPagination ? (
        <Pagination
          label="Inbox pagination"
          page={cursorStack.length}
          canPrev={cursorStack.length > 1}
          canNext={Boolean(deliveries.data?.next_cursor)}
          onPrev={prevPage}
          onNext={nextPage}
        />
      ) : null}
    </div>
  );
}

type DeliveriesQuery = ReturnType<typeof useRunDeliveries>;

function InboxBody({
  query,
  unreadOnly,
  onMarkRead,
  markingRead,
}: {
  query: DeliveriesQuery;
  unreadOnly: boolean;
  onMarkRead: (id: string) => void;
  markingRead: boolean;
}) {
  if (query.isPending) return <SkeletonRows label="Loading your inbox…" />;
  if (query.isError) {
    return (
      <ErrorState
        title="Couldn’t load your inbox"
        error={query.error}
        onRetry={() => void query.refetch()}
        busy={query.isFetching}
      />
    );
  }
  if (query.data.items.length === 0) {
    return unreadOnly ? (
      <EmptyState
        icon="check"
        title="You’re all caught up"
        message="No unread run deliveries. Uncheck “Unread only” to see everything."
      />
    ) : (
      <EmptyState
        icon="inbox"
        title="No run deliveries yet"
        message="When a scheduled or manual run completes, its result lands here."
        action={
          <Link to="/schedules" className="lc-btn-primary">
            <Icon name="calendar" className="shrink-0" />
            Create a schedule
          </Link>
        }
        tiles={[
          {
            icon: 'inbox',
            title: 'Inbox briefings',
            body: 'Completed scheduled runs deliver concise executive summaries straight to your inbox.',
          },
          {
            icon: 'file-text',
            title: 'Cited transcripts',
            body: 'Open any delivery in one click to inspect the complete grounded answer and sources.',
          },
          {
            icon: 'check',
            title: 'Read tracking',
            body: 'Filter down to unread deliveries and mark briefings read as you work through them.',
          },
        ]}
      />
    );
  }
  return (
    <ul aria-label="Run deliveries" className="space-y-3">
      {query.data.items.map((delivery) => (
        <li key={delivery.id}>
          <DeliveryRow delivery={delivery} onMarkRead={onMarkRead} markingRead={markingRead} />
        </li>
      ))}
    </ul>
  );
}

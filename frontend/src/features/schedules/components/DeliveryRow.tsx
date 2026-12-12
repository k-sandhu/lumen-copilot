/**
 * DeliveryRow (#238) — one in-app run delivery in the inbox: status (dot + label),
 * the summary line, when it arrived, and a link to the full run (its cited
 * transcript). An unread delivery reads as fresh; a `failed` delivery is flagged in
 * danger so it is never a silent drop (AC-3). A "Mark read" button dismisses it from
 * the unread badge; opening the run marks it read too.
 */
import { Link } from 'react-router-dom';
import type { RunDelivery } from '@/api';
import { Icon, StatusDot } from '@/ui';
import {
  DELIVERY_STATUS_LABEL,
  DELIVERY_STATUS_TONE,
  formatDateTime,
  relativeTime,
} from '../model/presentation';

export function DeliveryRow({
  delivery,
  onMarkRead,
  markingRead,
}: {
  delivery: RunDelivery;
  onMarkRead: (id: string) => void;
  markingRead: boolean;
}) {
  const unread = delivery.status !== 'read';
  const failed = delivery.status === 'failed';
  const tint = failed
    ? 'bg-danger/[0.04] hover:bg-danger/[0.07]'
    : unread
      ? 'bg-[var(--surface-2)]/60 hover:bg-[var(--surface-2)]'
      : 'hover:bg-[var(--surface-2)]';

  return (
    <div
      className={`grid grid-cols-1 gap-2.5 px-4 py-3 transition-colors duration-150 lg:grid-cols-[8.5rem_minmax(0,1fr)_7rem_12rem] lg:items-center lg:gap-4 ${tint}`}
      aria-label={`Run delivery — ${DELIVERY_STATUS_LABEL[delivery.status]}`}
    >
      <div className="flex items-center gap-2">
        <StatusDot
          tone={DELIVERY_STATUS_TONE[delivery.status]}
          label={DELIVERY_STATUS_LABEL[delivery.status]}
        />
        {unread && !failed ? (
          <span className="rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] px-2 py-0.5 text-[0.6875rem] font-semibold text-[var(--accent-strong)]">
            Unread
          </span>
        ) : null}
      </div>

      <p
        className={`min-w-0 line-clamp-2 text-sm leading-relaxed ${
          failed ? 'text-danger' : unread ? 'font-medium text-foreground' : 'text-foreground-muted'
        }`}
      >
        {delivery.summary ??
          (failed
            ? 'This run’s delivery could not be produced — open the run to review and retry.'
            : 'A run completed.')}
      </p>

      <time
        dateTime={delivery.created_at}
        className="text-xs text-foreground-muted tabular-nums"
        title={formatDateTime(delivery.created_at)}
      >
        {relativeTime(delivery.created_at)}
      </time>

      <div className="flex flex-wrap items-center gap-1.5 lg:justify-end">
        <Link
          to={`/runs/${delivery.run_id}`}
          className="lc-btn-secondary min-h-[30px] px-2.5 text-xs"
        >
          <Icon name="arrow-up-right" className="shrink-0" aria-hidden="true" />
          Open run
        </Link>
        {unread ? (
          <button
            type="button"
            onClick={() => onMarkRead(delivery.id)}
            disabled={markingRead}
            className="inline-flex min-h-[30px] items-center gap-1 rounded-md px-2.5 text-xs font-medium text-foreground-muted transition-colors duration-150 hover:bg-[var(--surface-3)] hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
          >
            <Icon name="check" className="shrink-0" aria-hidden="true" />
            {markingRead ? 'Marking…' : 'Mark read'}
          </button>
        ) : null}
      </div>
    </div>
  );
}

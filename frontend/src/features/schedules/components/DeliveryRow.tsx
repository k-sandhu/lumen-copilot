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
  const border = failed
    ? 'border-danger/50'
    : unread
      ? 'border-[var(--accent-line)]'
      : 'border-border';

  return (
    <div
      className={`lc-surface-card lc-surface-card--interactive border ${border} p-4`}
      aria-label={`Run delivery — ${DELIVERY_STATUS_LABEL[delivery.status]}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2.5">
          <StatusDot
            tone={DELIVERY_STATUS_TONE[delivery.status]}
            label={DELIVERY_STATUS_LABEL[delivery.status]}
          />
          {unread ? (
            <span className="rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] px-2.5 py-0.5 text-xs font-semibold text-[var(--accent-strong)]">
              Unread
            </span>
          ) : null}
        </div>
        <span
          className="inline-flex items-center gap-1.5 text-xs text-foreground-muted"
          title={formatDateTime(delivery.created_at)}
        >
          <Icon name="clock" className="shrink-0 text-[var(--text-subtle)]" aria-hidden="true" />
          {relativeTime(delivery.created_at)}
        </span>
      </div>

      <p
        className={`mt-2 line-clamp-2 text-sm leading-relaxed ${
          failed ? 'text-danger' : 'text-foreground-muted'
        }`}
      >
        {delivery.summary ??
          (failed
            ? 'This run’s delivery could not be produced — open the run to review and retry.'
            : 'A run completed.')}
      </p>

      <div className="mt-3 flex flex-wrap items-center gap-2 text-sm">
        <Link
          to={`/runs/${delivery.run_id}`}
          className="lc-btn-secondary min-h-[34px] px-3 text-xs"
        >
          <Icon name="arrow-up-right" className="shrink-0" aria-hidden="true" />
          Open run
        </Link>
        {unread ? (
          <button
            type="button"
            onClick={() => onMarkRead(delivery.id)}
            disabled={markingRead}
            className="inline-flex min-h-[34px] items-center gap-1.5 rounded-md px-3 text-xs font-medium text-foreground-muted transition-colors hover:bg-[var(--surface-3)] hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
          >
            <Icon name="check" className="shrink-0" aria-hidden="true" />
            {markingRead ? 'Marking…' : 'Mark read'}
          </button>
        ) : null}
      </div>
    </div>
  );
}

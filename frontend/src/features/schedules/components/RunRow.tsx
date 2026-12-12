/**
 * RunRow (#237, AC-2/AC-3) — one run in the inbox: status (dot + label), trigger,
 * the summary digest line, and start/finish times. A failed or escalated run is
 * visually flagged (a danger/amber border + a needs-attention note) so it is never
 * a silent row — the negative case (AC-3) reads at a glance. The whole row is a
 * link to the run detail.
 */
import { Link } from 'react-router-dom';
import type { Run } from '@/api';
import { Icon, StatusDot } from '@/ui';
import {
  RUN_STATUS_LABEL,
  RUN_STATUS_TONE,
  TRIGGER_LABEL,
  formatDateTime,
  isFailureOrEscalation,
} from '../model/presentation';

export function RunRow({ run, assistantName }: { run: Run; assistantName: string }) {
  const flagged = isFailureOrEscalation(run.status);
  const border = flagged
    ? run.status === 'failed'
      ? 'border-danger/50'
      : 'border-warn/50'
    : 'border-border';

  return (
    <Link
      to={`/runs/${run.id}`}
      className={`lc-surface-card lc-surface-card--interactive block border ${border} p-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent`}
      aria-label={`Run of ${assistantName} — ${RUN_STATUS_LABEL[run.status]}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2.5">
          <StatusDot tone={RUN_STATUS_TONE[run.status]} label={RUN_STATUS_LABEL[run.status]} />
          <span className="truncate text-sm font-semibold tracking-tight">{assistantName}</span>
          <span className="rounded-full border border-border bg-[var(--surface-2)] px-2.5 py-0.5 text-xs font-medium text-foreground-muted">
            {TRIGGER_LABEL[run.trigger]}
          </span>
        </div>
        <span
          className="inline-flex items-center gap-1.5 text-xs text-foreground-muted"
          title={formatDateTime(run.created_at)}
        >
          <Icon name="clock" className="shrink-0 text-[var(--text-subtle)]" aria-hidden="true" />
          {formatDateTime(run.started_at ?? run.created_at)}
        </span>
      </div>

      {run.summary ? (
        <p className="mt-2 line-clamp-2 text-sm leading-relaxed text-foreground-muted">
          {run.summary}
        </p>
      ) : flagged && run.error ? (
        <p className="mt-2 text-sm text-danger">{run.error.message}</p>
      ) : null}

      {flagged ? (
        <p
          className={`mt-2.5 inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium ${
            run.status === 'failed' ? 'bg-danger/10 text-danger' : 'bg-warn/10 text-warn'
          }`}
        >
          <Icon name="alert-triangle" className="shrink-0" aria-hidden="true" />
          {run.status === 'failed'
            ? 'This run failed — open it for the reason.'
            : 'This run needs a human — open it to review.'}
        </p>
      ) : null}
    </Link>
  );
}

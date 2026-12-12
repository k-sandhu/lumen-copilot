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
  formatDuration,
  isFailureOrEscalation,
} from '../model/presentation';

export function RunRow({ run, assistantName }: { run: Run; assistantName: string }) {
  const flagged = isFailureOrEscalation(run.status);
  const tint = flagged
    ? run.status === 'failed'
      ? 'bg-danger/[0.04] hover:bg-danger/[0.07]'
      : 'bg-warn/[0.05] hover:bg-warn/[0.08]'
    : 'hover:bg-[var(--surface-2)]';
  const duration = formatDuration(run.started_at, run.finished_at);

  return (
    <Link
      to={`/runs/${run.id}`}
      className={`grid grid-cols-1 gap-2 px-4 py-3 transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent lg:grid-cols-[7.5rem_minmax(0,1fr)_6.5rem_11rem_5rem] lg:items-center lg:gap-4 ${tint}`}
      aria-label={`Run of ${assistantName} — ${RUN_STATUS_LABEL[run.status]}`}
    >
      <div className="flex items-center">
        <StatusDot tone={RUN_STATUS_TONE[run.status]} label={RUN_STATUS_LABEL[run.status]} />
      </div>

      <div className="min-w-0 space-y-0.5">
        <p className="truncate text-sm font-semibold tracking-tight text-foreground">
          {assistantName}
        </p>
        {run.summary ? (
          <p className="line-clamp-1 text-xs leading-relaxed text-foreground-muted">
            {run.summary}
          </p>
        ) : flagged && run.error ? (
          <p className="line-clamp-1 text-xs text-danger">{run.error.message}</p>
        ) : null}
        {flagged ? (
          <p
            className={`inline-flex items-center gap-1 text-xs font-medium ${
              run.status === 'failed' ? 'text-danger' : 'text-warn'
            }`}
          >
            <Icon name="alert-triangle" className="shrink-0" aria-hidden="true" />
            {run.status === 'failed'
              ? 'This run failed — open it for the reason.'
              : 'This run needs a human — open it to review.'}
          </p>
        ) : null}
      </div>

      <div className="text-xs text-foreground-muted">
        <span className="rounded-full border border-border bg-[var(--surface-2)] px-2 py-0.5 font-medium">
          {TRIGGER_LABEL[run.trigger]}
        </span>
      </div>

      <time
        dateTime={run.started_at ?? run.created_at}
        className="text-xs text-foreground-muted tabular-nums"
        title={formatDateTime(run.created_at)}
      >
        {formatDateTime(run.started_at ?? run.created_at)}
      </time>

      <span className="text-xs text-foreground-muted tabular-nums lg:text-right">{duration}</span>
    </Link>
  );
}

/**
 * ScheduleRow (#237, AC-1) — one schedule in the list: assistant, cadence,
 * timezone, next/last run, last status, an enabled toggle, and the pause/resume +
 * run-now + edit actions wired to the contract's POST endpoints. Presentational:
 * it takes the schedule + callbacks and renders; the panel owns the mutations.
 *
 * A11y: the enabled toggle is a labelled `switch`; every action is a real button
 * with an accessible name; the status is announced via the kit StatusDot.
 */
import { Link } from 'react-router-dom';
import type { Schedule } from '@/api';
import { Icon, StatusDot } from '@/ui';
import { describeCadence } from '../model/cadence';
import {
  formatDateTime,
  lastStatusLabel,
  lastStatusTone,
  relativeTime,
} from '../model/presentation';

interface ScheduleRowProps {
  schedule: Schedule;
  assistantName: string;
  onToggleEnabled: (schedule: Schedule) => void;
  onRunNow: (schedule: Schedule) => void;
  /** Whether a pause/resume mutation is in flight for THIS schedule. */
  toggling: boolean;
  /** Whether a run-now mutation is in flight for THIS schedule. */
  running: boolean;
}

export function ScheduleRow({
  schedule,
  assistantName,
  onToggleEnabled,
  onRunNow,
  toggling,
  running,
}: ScheduleRowProps) {
  const { enabled } = schedule;
  return (
    <div className="lc-surface-card lc-surface-card--interactive grid grid-cols-1 gap-4 p-4 lg:grid-cols-[minmax(0,1.25fr)_auto_auto] lg:items-center">
      <div className="flex min-w-0 items-start gap-3">
        <span
          aria-hidden="true"
          className={
            enabled
              ? 'grid h-10 w-10 shrink-0 place-items-center rounded-xl border border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)]'
              : 'grid h-10 w-10 shrink-0 place-items-center rounded-xl border border-border bg-[var(--surface-2)] text-foreground-muted'
          }
        >
          <Icon name="calendar" />
        </span>
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="truncate text-sm font-semibold tracking-tight">{assistantName}</span>
            <StatusDot
              tone={enabled ? lastStatusTone(schedule.last_status) : 'muted'}
              label={enabled ? lastStatusLabel(schedule.last_status) : 'Paused'}
            />
          </div>
          <p className="flex flex-wrap items-center gap-1.5 text-sm text-foreground-muted">
            <Icon name="clock" className="shrink-0 text-[var(--text-subtle)]" aria-hidden="true" />
            <span>
              {describeCadence(schedule.cadence)} · {schedule.timezone}
            </span>
          </p>
        </div>
      </div>

      <dl className="flex flex-wrap gap-2 text-xs text-foreground-muted">
        <div className="flex items-center gap-1.5 rounded-lg border border-border/80 bg-[var(--surface-2)] px-2.5 py-1.5">
          <dt className="font-medium text-foreground">Next run:</dt>
          <dd title={formatDateTime(schedule.next_run_at)}>
            {enabled ? relativeTime(schedule.next_run_at) : 'Paused'}
          </dd>
        </div>
        <div className="flex items-center gap-1.5 rounded-lg border border-border/80 bg-[var(--surface-2)] px-2.5 py-1.5">
          <dt className="font-medium text-foreground">Last run:</dt>
          <dd title={formatDateTime(schedule.last_run_at)}>{relativeTime(schedule.last_run_at)}</dd>
        </div>
      </dl>

      <div className="flex flex-wrap items-center gap-2 lg:justify-end">
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-label={`${enabled ? 'Pause' : 'Resume'} schedule for ${assistantName}`}
          disabled={toggling}
          onClick={() => onToggleEnabled(schedule)}
          className="lc-btn-secondary min-h-[34px] px-3 text-xs"
        >
          <Icon name={enabled ? 'pause' : 'play'} className="shrink-0" />
          {toggling ? '…' : enabled ? 'Pause' : 'Resume'}
        </button>

        <button
          type="button"
          onClick={() => onRunNow(schedule)}
          disabled={running}
          aria-label={`Run ${assistantName} now`}
          className="lc-btn-secondary min-h-[34px] border-[var(--accent-line)] px-3 text-xs font-semibold text-[var(--accent-strong)]"
        >
          <Icon name="play" className="shrink-0" />
          {running ? 'Starting…' : 'Run now'}
        </button>

        <Link
          to={`/schedules/${schedule.id}`}
          aria-label={`Edit schedule for ${assistantName}`}
          className="lc-btn-secondary min-h-[34px] px-3 text-xs"
        >
          <Icon name="settings" className="shrink-0" />
          Edit
        </Link>
      </div>
    </div>
  );
}

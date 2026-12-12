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
    <div className="grid grid-cols-1 gap-3 px-4 py-3 transition-colors duration-150 hover:bg-[var(--surface-2)] lg:grid-cols-[minmax(0,1.5fr)_7.5rem_7.5rem_7.5rem_15.5rem] lg:items-center lg:gap-4">
      <div className="min-w-0 space-y-0.5">
        <p className="truncate text-sm font-semibold tracking-tight text-foreground">
          {assistantName}
        </p>
        <p className="truncate text-xs text-foreground-muted tabular-nums">
          {describeCadence(schedule.cadence)} · {schedule.timezone}
        </p>
      </div>

      <div className="flex items-center">
        <StatusDot
          tone={enabled ? lastStatusTone(schedule.last_status) : 'muted'}
          label={enabled ? lastStatusLabel(schedule.last_status) : 'Paused'}
        />
      </div>

      <div className="flex items-baseline gap-1.5 text-xs tabular-nums lg:block">
        <span className="text-[var(--text-subtle)] lg:hidden">Next:</span>
        <span
          className={enabled ? 'text-foreground' : 'text-foreground-muted'}
          title={formatDateTime(schedule.next_run_at)}
        >
          {enabled ? relativeTime(schedule.next_run_at) : 'Paused'}
        </span>
      </div>

      <div className="flex items-baseline gap-1.5 text-xs text-foreground-muted tabular-nums lg:block">
        <span className="text-[var(--text-subtle)] lg:hidden">Last:</span>
        <span title={formatDateTime(schedule.last_run_at)}>
          {relativeTime(schedule.last_run_at)}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-1.5 lg:justify-end">
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-label={`${enabled ? 'Pause' : 'Resume'} schedule for ${assistantName}`}
          disabled={toggling}
          onClick={() => onToggleEnabled(schedule)}
          className="lc-btn-secondary min-h-[30px] px-2.5 text-xs"
        >
          <Icon name={enabled ? 'pause' : 'play'} className="shrink-0" aria-hidden="true" />
          {toggling ? '…' : enabled ? 'Pause' : 'Resume'}
        </button>

        <button
          type="button"
          onClick={() => onRunNow(schedule)}
          disabled={running}
          aria-label={`Run ${assistantName} now`}
          className="lc-btn-secondary min-h-[30px] border-[var(--accent-line)] px-2.5 text-xs font-semibold text-[var(--accent-strong)]"
        >
          <Icon name="play" className="shrink-0" aria-hidden="true" />
          {running ? 'Starting…' : 'Run now'}
        </button>

        <Link
          to={`/schedules/${schedule.id}`}
          aria-label={`Edit schedule for ${assistantName}`}
          className="lc-btn-secondary min-h-[30px] px-2.5 text-xs"
        >
          Edit
        </Link>
      </div>
    </div>
  );
}

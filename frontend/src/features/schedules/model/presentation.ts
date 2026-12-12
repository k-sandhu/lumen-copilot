/**
 * Pure presentation mappers for the schedules + runs slice (#237) — status →
 * tone/label, timestamp formatting, and the run-inbox digest. Kept out of the JSX
 * so components stay presentational and these map exactly once (frontend/AGENTS.md).
 */
import type { StatusTone } from '@/ui';
import type { RunDeliveryStatus, RunStatus, RunTrigger } from '@/api';

/** Human label for each terminal/active run status. */
export const RUN_STATUS_LABEL: Record<RunStatus, string> = {
  queued: 'Queued',
  running: 'Running',
  succeeded: 'Succeeded',
  failed: 'Failed',
  escalated: 'Escalated',
};

/**
 * The trust-signal dot tone for a run status. `escalated` is a first-class
 * terminal that needs a human — surfaced as a WARNING (distinct from failed's
 * danger) so it reads as "needs attention", not "broke" (ADR-0015 §6).
 */
export const RUN_STATUS_TONE: Record<RunStatus, StatusTone> = {
  queued: 'muted',
  running: 'sync',
  succeeded: 'ok',
  failed: 'danger',
  escalated: 'warn',
};

/** A schedule's last-fire status may be null before its first fire. */
export function lastStatusLabel(status: RunStatus | null | undefined): string {
  return status ? RUN_STATUS_LABEL[status] : 'Never run';
}

export function lastStatusTone(status: RunStatus | null | undefined): StatusTone {
  return status ? RUN_STATUS_TONE[status] : 'muted';
}

/** Trigger label for the run inbox. */
export const TRIGGER_LABEL: Record<RunTrigger, string> = {
  schedule: 'Scheduled',
  manual: 'Manual',
};

/** Human label for each in-app run-delivery status (#238). */
export const DELIVERY_STATUS_LABEL: Record<RunDeliveryStatus, string> = {
  pending: 'Queued for digest',
  delivered: 'New',
  read: 'Read',
  failed: 'Delivery failed',
};

/**
 * The trust-signal dot tone for a delivery status. A `failed` delivery is a DANGER
 * (visible + retryable, never a silent drop — AC-3); `delivered` reads as a fresh,
 * unread item; `read` and `pending` are muted.
 */
export const DELIVERY_STATUS_TONE: Record<RunDeliveryStatus, StatusTone> = {
  pending: 'muted',
  delivered: 'ok',
  read: 'muted',
  failed: 'danger',
};

/** Whether a run is in a terminal state (drives the "watch live" affordance). */
export function isTerminal(status: RunStatus): boolean {
  return status === 'succeeded' || status === 'failed' || status === 'escalated';
}

/**
 * Whether the run-detail Cancel control applies (#376): a run still waiting for a
 * worker or in flight. An escalated run is cancelled from its escalation handoff
 * (EscalationActions) instead; a finished run cannot be cancelled (409).
 */
export function isCancellable(status: RunStatus): boolean {
  return status === 'queued' || status === 'running';
}

/** Whether a failed run's terminal records the owner's cancellation (#376). */
export function isCancelled(run: { status: RunStatus; error?: { code: string } | null }): boolean {
  return run.status === 'failed' && run.error?.code === 'cancelled';
}

/**
 * How long a queued/running run may sit before the detail flags it as possibly
 * stalled (#376). The default answer budget is 10 minutes (ADR-0015 §5), so 15
 * minutes in either state is already outside normal behaviour — well before the
 * six-hour stale-run reaper closes it.
 */
export const RUN_STALL_AFTER_MS = 15 * 60_000;

/**
 * An honest "this looks stuck" cue for a queued/running run, or `null` when the run
 * is finished or still within normal time (#376). Age counts from `started_at` for
 * a running run and from `created_at` for a queued one.
 */
export function runStallCue(
  run: { status: RunStatus; created_at: string; started_at?: string | null },
  now: number = Date.now(),
): string | null {
  if (!isCancellable(run.status)) return null;
  const since = run.status === 'running' ? (run.started_at ?? run.created_at) : run.created_at;
  const t = new Date(since).getTime();
  if (Number.isNaN(t)) return null;
  const age = now - t;
  if (age < RUN_STALL_AFTER_MS) return null;
  return run.status === 'queued'
    ? `Queued for ${durationLabel(age)} — no worker has picked it up. The worker may not be running.`
    : `Running for ${durationLabel(age)} — far longer than a run normally takes. It may be stuck.`;
}

/** A coarse, human duration: "20 minutes", "3 hours", "12 days". */
export function durationLabel(ms: number): string {
  const minutes = Math.max(1, Math.floor(ms / 60_000));
  if (minutes < 60) return plural(minutes, 'minute');
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return plural(hours, 'hour');
  return plural(Math.floor(hours / 24), 'day');
}

function plural(n: number, unit: string): string {
  return `${n} ${unit}${n === 1 ? '' : 's'}`;
}

/** Whether a run is a failure or escalation (drives the prominent surface, AC-3). */
export function isFailureOrEscalation(status: RunStatus): boolean {
  return status === 'failed' || status === 'escalated';
}

/**
 * Format an ISO timestamp as a short local datetime, or an em-dash placeholder for
 * null (never a blank cell). Locale-driven; not faked when absent.
 */
export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleString(undefined, {
    dateStyle: 'medium',
    timeStyle: 'short',
  });
}

/** Relative "in 3h" / "2d ago" style label for next/last run at-a-glance. */
export function relativeTime(iso: string | null | undefined, now: number = Date.now()): string {
  if (!iso) return '—';
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return '—';
  const past = t < now;
  const mins = Math.round(Math.abs(t - now) / 60000);
  if (mins < 1) return past ? 'just now' : 'now';

  // Step the count up through minutes → hours → days → weeks.
  const steps = [60, 24, 7] as const;
  const labels = ['min', 'h', 'd', 'w'] as const;
  let value = mins;
  let idx = 0;
  while (idx < steps.length && value >= steps[idx]!) {
    value = Math.round(value / steps[idx]!);
    idx += 1;
  }
  const unit = labels[idx] ?? 'w';
  return past ? `${value}${unit} ago` : `in ${value}${unit}`;
}

/**
 * Compact tabular duration between two ISO timestamps ("<1s", "14s", "2m 18s",
 * "1h 4m"), or "—" when either bound is absent or inverted.
 */
export function formatDuration(
  startedAt: string | null | undefined,
  finishedAt: string | null | undefined,
): string {
  if (!startedAt || !finishedAt) return '—';
  const start = Date.parse(startedAt);
  const end = Date.parse(finishedAt);
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) return '—';
  const totalSec = Math.round((end - start) / 1000);
  if (totalSec < 1) return '<1s';
  if (totalSec < 60) return `${totalSec}s`;
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  if (mins < 60) return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hours}h ${remMins}m` : `${hours}h`;
}

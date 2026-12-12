/**
 * Run stall cue + cancellability (#376) — pure helpers behind the run-detail
 * Cancel control and the "possibly stalled" cue, so a stuck run never reads as
 * healthy.
 */
import { describe, it, expect } from 'vitest';
import {
  RUN_STALL_AFTER_MS,
  durationLabel,
  formatDuration,
  isCancellable,
  isCancelled,
  runStallCue,
} from './presentation';

const NOW = Date.parse('2026-07-15T12:00:00Z');
const ago = (ms: number) => new Date(NOW - ms).toISOString();

describe('isCancellable', () => {
  it('covers only runs still waiting or in flight', () => {
    expect(isCancellable('queued')).toBe(true);
    expect(isCancellable('running')).toBe(true);
    expect(isCancellable('escalated')).toBe(false); // handled by EscalationActions
    expect(isCancellable('succeeded')).toBe(false);
    expect(isCancellable('failed')).toBe(false);
  });
});

describe('isCancelled', () => {
  it('recognises the owner-cancelled terminal only', () => {
    expect(isCancelled({ status: 'failed', error: { code: 'cancelled' } })).toBe(true);
    expect(isCancelled({ status: 'failed', error: { code: 'model_unavailable' } })).toBe(false);
    expect(isCancelled({ status: 'succeeded', error: null })).toBe(false);
  });
});

describe('runStallCue', () => {
  it('is silent within the normal window and for finished runs', () => {
    const fresh = ago(RUN_STALL_AFTER_MS - 1);
    expect(runStallCue({ status: 'queued', created_at: fresh }, NOW)).toBeNull();
    expect(runStallCue({ status: 'succeeded', created_at: ago(30 * 86_400_000) }, NOW)).toBeNull();
  });

  it('flags a long-queued run from created_at', () => {
    const cue = runStallCue({ status: 'queued', created_at: ago(12 * 86_400_000) }, NOW);
    expect(cue).toMatch(/queued for 12 days/i);
    expect(cue).toMatch(/worker may not be running/i);
  });

  it('flags a long-running run from started_at, not created_at', () => {
    const run = {
      status: 'running' as const,
      created_at: ago(86_400_000),
      started_at: ago(20 * 60_000),
    };
    expect(runStallCue(run, NOW)).toMatch(/running for 20 minutes/i);
  });

  it('ignores an unparseable timestamp rather than inventing an age', () => {
    expect(runStallCue({ status: 'queued', created_at: 'nope' }, NOW)).toBeNull();
  });
});

describe('durationLabel', () => {
  it('steps minutes → hours → days with correct plurals', () => {
    expect(durationLabel(30_000)).toBe('1 minute');
    expect(durationLabel(45 * 60_000)).toBe('45 minutes');
    expect(durationLabel(60 * 60_000)).toBe('1 hour');
    expect(durationLabel(47 * 3_600_000)).toBe('47 hours');
    expect(durationLabel(2 * 86_400_000)).toBe('2 days');
  });
});

describe('formatDuration', () => {
  it('formats compact durations and returns em-dash for missing or inverted bounds', () => {
    expect(formatDuration(null, '2026-07-15T12:00:05Z')).toBe('—');
    expect(formatDuration('2026-07-15T12:00:10Z', '2026-07-15T12:00:05Z')).toBe('—');
    expect(formatDuration('2026-07-15T12:00:00.000Z', '2026-07-15T12:00:00.300Z')).toBe('<1s');
    expect(formatDuration('2026-07-15T12:00:00Z', '2026-07-15T12:00:14Z')).toBe('14s');
    expect(formatDuration('2026-07-15T12:00:00Z', '2026-07-15T12:02:18Z')).toBe('2m 18s');
    expect(formatDuration('2026-07-15T12:00:00Z', '2026-07-15T13:04:00Z')).toBe('1h 4m');
  });
});

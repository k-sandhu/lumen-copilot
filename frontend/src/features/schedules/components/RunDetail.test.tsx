/**
 * State-coverage tests for the RunDetail view (#237, AC-2/AC-3). Covers loading,
 * error+retry, a succeeded run rendering the transcript + answer + citations +
 * outputs, and the negative case: a failed/escalated run surfaces its typed error
 * prominently — never a blank pane (AC-3).
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { renderWithQuery } from '@/test/renderWithQuery';
import { ApiError } from '@/api';
import type { Run } from '@/api';

const getRun = vi.fn<() => Promise<Run>>();
const cancelRun = vi.fn<(id: string) => Promise<Run>>();

vi.mock('@/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api')>();
  return { ...actual, getRun: () => getRun(), cancelRun: (id: string) => cancelRun(id) };
});

vi.mock('@/components/DocumentPreviewBody', () => ({
  DocumentPreviewBody: ({ initialTimeMs }: { initialTimeMs?: number }) => (
    <div data-testid="run-media-preview">{initialTimeMs}</div>
  ),
}));

import { RunDetail } from './RunDetail';

const SUCCEEDED: Run = {
  id: 'r1',
  schedule_id: 's1',
  assistant_id: 'a1',
  trigger: 'schedule',
  status: 'succeeded',
  summary: 'Digest generated',
  inputs: { topic: 'weekly' },
  outputs: { headline: 'All systems nominal' },
  steps: [
    { seq: 0, kind: 'delta', payload: { text: 'The answer is ' }, created_at: 't' },
    { seq: 2, kind: 'delta', payload: { text: 'grounded.' }, created_at: 't' },
    { seq: 1, kind: 'tool_call', payload: { name: 'search' }, created_at: 't' },
  ],
  citations: [
    {
      id: 'c1',
      document_id: 'd1',
      document_name: 'Q3 Revenue.pdf',
      chunk_id: 'k1',
      snippet: 'Revenue grew 12% QoQ.',
      char_start: 0,
      char_end: 21,
    },
  ],
  started_at: '2026-07-02T08:00:00Z',
  finished_at: '2026-07-02T08:01:00Z',
  created_at: '2026-07-02T08:00:00Z',
};

const FAILED: Run = {
  id: 'r2',
  assistant_id: 'a1',
  trigger: 'manual',
  status: 'failed',
  error: { code: 'model_unavailable', message: 'The model was temporarily unavailable.' },
  created_at: '2026-07-02T09:00:00Z',
};

const ESCALATED: Run = {
  id: 'r3',
  assistant_id: 'a1',
  trigger: 'schedule',
  status: 'escalated',
  error: { code: 'ambiguous', message: 'The request was ambiguous.' },
  created_at: '2026-07-02T10:00:00Z',
};

function render(id = 'r1') {
  return renderWithQuery(
    <MemoryRouter>
      <RunDetail runId={id} />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  getRun.mockReset();
  cancelRun.mockReset();
});

const minutesAgo = (m: number) => new Date(Date.now() - m * 60_000).toISOString();

/** A run queued 12 days ago that no worker ever picked up (#376). */
const STUCK_QUEUED: Run = {
  id: 'r4',
  assistant_id: 'a1',
  trigger: 'schedule',
  status: 'queued',
  created_at: new Date(Date.now() - 12 * 24 * 60 * 60_000).toISOString(),
};

const CANCELLED: Run = {
  ...STUCK_QUEUED,
  status: 'failed',
  finished_at: new Date().toISOString(),
  error: { code: 'cancelled', message: 'The run was cancelled by its owner.' },
};

describe('RunDetail', () => {
  it('shows elapsed queue time, a missed worker deadline, and a way to cancel', async () => {
    const now = Date.now();
    const queued = {
      ...STUCK_QUEUED,
      trigger: 'manual' as const,
      schedule_id: 's1',
      created_at: new Date(now - 31_000).toISOString(),
      queue_timeout_at: new Date(now - 1_000).toISOString(),
    };
    getRun.mockResolvedValue(queued);
    render('r4');

    const warning = await screen.findByRole('status', { name: /queue deadline passed/i });
    expect(warning).toHaveTextContent(/cancel the run/i);
    expect(screen.getByText(/^3\d?s$/)).toHaveClass('tabular-nums');
    expect(screen.getByRole('button', { name: /^cancel run$/i })).toBeInTheDocument();
    expect(screen.queryByText(/still producing output/i)).not.toBeInTheDocument();
  });

  it('identifies a terminal queue timeout and links back to schedules', async () => {
    getRun.mockResolvedValue({
      ...FAILED,
      schedule_id: 's1',
      error: {
        code: 'queue_wait_timeout',
        message: 'No worker picked up this run. Ask an administrator to check the worker, then use Run now again.',
      },
    });
    render('r2');

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/timed out in the queue/i);
    expect(within(alert).getByRole('link', { name: /back to schedules/i })).toHaveAttribute(
      'href',
      '/schedules',
    );
    expect(screen.queryByRole('button', { name: /^cancel run$/i })).not.toBeInTheDocument();
  });

  it('renders a loading skeleton', () => {
    getRun.mockReturnValue(new Promise<Run>(() => {}));
    render();
    expect(screen.getByText(/loading run/i)).toBeInTheDocument();
  });

  it('renders an actionable retry on error', async () => {
    getRun.mockRejectedValue(new ApiError('boom', 500));
    render();
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument();
  });

  it('messages a 404 as existence non-disclosure without a retry (INV-1/INV-2)', async () => {
    getRun.mockRejectedValue(new ApiError('nope', 404));
    render();
    expect(await screen.findByText(/no longer exists/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /retry/i })).not.toBeInTheDocument();
  });

  it('renders the answer, transcript summary, and outputs on a succeeded run (AC-2)', async () => {
    getRun.mockResolvedValue(SUCCEEDED);
    render();
    expect(await screen.findByText(/the answer is grounded/i)).toBeInTheDocument();
    expect(screen.getByText(/1 tool call · 1 citation/i)).toBeInTheDocument();
    expect(screen.getByText(/All systems nominal/)).toBeInTheDocument();
    expect(screen.getByText('Digest generated')).toBeInTheDocument();
  });

  it('opens a citation into the source inspector (AC-2)', async () => {
    getRun.mockResolvedValue(SUCCEEDED);
    const user = userEvent.setup();
    render();
    const chip = await screen.findByRole('button', { name: /citation 1: q3 revenue.pdf/i });
    await user.click(chip);
    // The inspector renders in a desktop side pane AND a mobile panel (responsive);
    // jsdom keeps both in the tree, so at least one shows the cited passage.
    const inspectors = await screen.findAllByRole('region', { name: /source: q3 revenue.pdf/i });
    expect(inspectors.length).toBeGreaterThanOrEqual(1);
    expect(within(inspectors[0]!).getByText(/Revenue grew 12% QoQ/)).toBeInTheDocument();
  });

  it('does not mount a media player for REST citation fields serialized as null', async () => {
    getRun.mockResolvedValue({
      ...SUCCEEDED,
      citations: [
        {
          ...SUCCEEDED.citations![0]!,
        },
      ],
    });
    const user = userEvent.setup();
    render();

    await user.click(await screen.findByRole('button', { name: /citation 1: q3 revenue.pdf/i }));
    expect(screen.queryByTestId('run-media-preview')).not.toBeInTheDocument();
  });

  it('surfaces a FAILED run’s typed error prominently — not a blank pane (AC-3)', async () => {
    getRun.mockResolvedValue(FAILED);
    render('r2');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/this run failed/i)).toBeInTheDocument();
    expect(within(alert).getByText(/temporarily unavailable/i)).toBeInTheDocument();
    expect(within(alert).getByText(/model_unavailable/i)).toBeInTheDocument();
  });

  it('says a fresh queued run is waiting for a worker, not "producing output" (#376)', async () => {
    getRun.mockResolvedValue({ ...STUCK_QUEUED, created_at: minutesAgo(1) });
    render('r4');
    expect(await screen.findByText(/waiting for a worker/i)).toBeInTheDocument();
    expect(screen.queryByText(/still producing output/i)).not.toBeInTheDocument();
    // Fresh: no stall cue.
    expect(screen.queryByText(/may not be running/i)).not.toBeInTheDocument();
  });

  it('flags a long-queued run as possibly stalled, with its age (#376)', async () => {
    getRun.mockResolvedValue(STUCK_QUEUED);
    render('r4');
    const cue = await screen.findByRole('status', { name: /possibly stalled/i });
    expect(cue).toHaveTextContent(/queued for 12 days/i);
    expect(cue).toHaveTextContent(/worker may not be running/i);
  });

  it('flags a long-running run as possibly stuck (#376)', async () => {
    getRun.mockResolvedValue({
      ...STUCK_QUEUED,
      status: 'running',
      started_at: minutesAgo(3 * 60),
    });
    render('r4');
    const cue = await screen.findByRole('status', { name: /possibly stalled/i });
    expect(cue).toHaveTextContent(/running for 3 hours/i);
  });

  it('cancels a queued run only after confirmation, then shows it cancelled (#376)', async () => {
    getRun.mockResolvedValueOnce(STUCK_QUEUED).mockResolvedValue(CANCELLED);
    let settle: (run: Run) => void = () => {};
    cancelRun.mockReturnValue(new Promise<Run>((resolve) => (settle = resolve)));
    const user = userEvent.setup();
    render('r4');

    await user.click(await screen.findByRole('button', { name: /^cancel run$/i }));
    // Nothing is sent until the owner confirms.
    expect(cancelRun).not.toHaveBeenCalled();
    const confirm = screen.getByRole('group', { name: /cancel this run\?/i });
    // "Keep run" backs out without a request.
    await user.click(within(confirm).getByRole('button', { name: /keep run/i }));
    expect(cancelRun).not.toHaveBeenCalled();
    expect(screen.queryByRole('group', { name: /cancel this run\?/i })).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /^cancel run$/i }));
    await user.click(
      within(screen.getByRole('group', { name: /cancel this run\?/i })).getByRole('button', {
        name: /yes, cancel run/i,
      }),
    );
    expect(cancelRun).toHaveBeenCalledWith('r4');
    // Pending: the confirm button is busy + disabled (no double submit).
    expect(screen.getByRole('button', { name: /cancelling/i })).toBeDisabled();

    settle(CANCELLED);
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/this run was cancelled/i)).toBeInTheDocument();
    // A closed run offers no Cancel control.
    expect(screen.queryByRole('button', { name: /^cancel run$/i })).not.toBeInTheDocument();
  });

  it('shows an inline error and refreshes when the run already finished (409) (#376)', async () => {
    let refreshed: (run: Run) => void = () => {};
    getRun
      .mockResolvedValueOnce(STUCK_QUEUED)
      .mockReturnValue(new Promise<Run>((resolve) => (refreshed = resolve)));
    cancelRun.mockRejectedValue(new ApiError('conflict', 409));
    const user = userEvent.setup();
    render('r4');

    await user.click(await screen.findByRole('button', { name: /^cancel run$/i }));
    await user.click(screen.getByRole('button', { name: /yes, cancel run/i }));

    // The conflict is explained inline, never a silent no-op…
    expect(await screen.findByRole('alert')).toHaveTextContent(/already finished/i);
    // …and the detail refetches so it can show the run's real (finished) state.
    await waitFor(() => expect(getRun.mock.calls.length).toBeGreaterThanOrEqual(2));
    refreshed({ ...SUCCEEDED, id: 'r4' });
    expect(await screen.findByText(/the answer is grounded/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /cancel run/i })).not.toBeInTheDocument();
  });

  it('offers no Cancel control on a finished run (#376)', async () => {
    getRun.mockResolvedValue(SUCCEEDED);
    render();
    await screen.findByText(/the answer is grounded/i);
    expect(screen.queryByRole('button', { name: /cancel run/i })).not.toBeInTheDocument();
  });

  it('surfaces an ESCALATED run as needing a human (AC-3)', async () => {
    getRun.mockResolvedValue(ESCALATED);
    render('r3');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/it needs a human/i)).toBeInTheDocument();
    expect(within(alert).getByText(/the request was ambiguous/i)).toBeInTheDocument();
    // The typed error code is surfaced too (never a raw vendor string).
    expect(within(alert).getByText(/code: ambiguous/i)).toBeInTheDocument();
  });

  it('requires confirmation before cancelling an ESCALATED run (#900)', async () => {
    const cancelledEscalated: Run = {
      ...ESCALATED,
      status: 'failed',
      finished_at: new Date().toISOString(),
      error: { code: 'cancelled', message: 'The run was cancelled by its owner.' },
    };
    getRun.mockResolvedValueOnce(ESCALATED).mockResolvedValue(cancelledEscalated);
    cancelRun.mockResolvedValue(cancelledEscalated);
    const user = userEvent.setup();
    render('r3');

    const trigger = await screen.findByRole('button', { name: /^cancel run$/i });
    await user.click(trigger);
    expect(cancelRun).not.toHaveBeenCalled();

    const dialog = await screen.findByRole('alertdialog', { name: /cancel this run\?/i });
    await user.click(within(dialog).getByRole('button', { name: /keep run/i }));
    expect(cancelRun).not.toHaveBeenCalled();
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();

    await user.click(trigger);
    const reopened = await screen.findByRole('alertdialog', { name: /cancel this run\?/i });
    await user.click(within(reopened).getByRole('button', { name: /yes, cancel run/i }));

    await waitFor(() => expect(cancelRun).toHaveBeenCalledWith('r3'));
    expect(await screen.findByText(/this run was cancelled/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^cancel run$/i })).not.toBeInTheDocument();
  });
});

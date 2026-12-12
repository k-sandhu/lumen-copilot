/**
 * EscalationActions (E7-5, #239; #900) — the human handoff on an escalated run.
 * Covers: resume (re-enqueue), cancel (behind an accessible ConfirmDialog),
 * reroute (reassign to another owner), the disabled-while-pending + double-click
 * guards (no double handoff), and negative surfaces — a 409/404 shown inline,
 * never a silent no-op.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import { ApiError } from '@/api';
import type { Run } from '@/api';

const resumeRun = vi.fn<() => Promise<Run>>();
const cancelRun = vi.fn<(id: string) => Promise<Run>>();
const rerouteRun = vi.fn<(id: string, body: { to_owner_id: string }) => Promise<Run>>();

vi.mock('@/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api')>();
  return {
    ...actual,
    resumeRun: () => resumeRun(),
    cancelRun: (id: string) => cancelRun(id),
    rerouteRun: (id: string, body: { to_owner_id: string }) => rerouteRun(id, body),
  };
});

import { EscalationActions } from './EscalationActions';

const ESCALATED: Run = {
  id: 'r3',
  assistant_id: 'a1',
  trigger: 'schedule',
  status: 'escalated',
  error: { code: 'ambiguous', message: 'The request was ambiguous.' },
  created_at: '2026-07-02T10:00:00Z',
};

const TARGET = '11111111-1111-4111-8111-111111111111';

function render() {
  return renderWithQuery(<EscalationActions run={ESCALATED} />);
}

beforeEach(() => {
  resumeRun.mockReset();
  cancelRun.mockReset();
  rerouteRun.mockReset();
});

describe('EscalationActions', () => {
  it('resumes an escalated run', async () => {
    resumeRun.mockResolvedValue({ ...ESCALATED, status: 'queued', error: null });
    const user = userEvent.setup();
    render();
    await user.click(screen.getByRole('button', { name: /^resume$/i }));
    await waitFor(() => expect(resumeRun).toHaveBeenCalledTimes(1));
  });

  it('opens an accessible confirmation dialog before cancelling an escalated run (#900)', async () => {
    const user = userEvent.setup();
    render();

    const trigger = screen.getByRole('button', { name: /^cancel run$/i });
    await user.click(trigger);

    // Irreversible action must NOT fire on the first click.
    expect(cancelRun).not.toHaveBeenCalled();

    const dialog = await screen.findByRole('alertdialog', { name: /cancel this run\?/i });
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    expect(dialog).toHaveAccessibleDescription(/cancelled/i);

    const keepButton = within(dialog).getByRole('button', { name: /keep run/i });
    const confirmButton = within(dialog).getByRole('button', { name: /yes, cancel run/i });
    expect(confirmButton).toBeEnabled();
    await waitFor(() => expect(keepButton).toHaveFocus());
  });

  it('dismisses the cancel confirmation cleanly on Keep run and Escape without cancelling (#900)', async () => {
    const user = userEvent.setup();
    render();

    const trigger = screen.getByRole('button', { name: /^cancel run$/i });
    await user.click(trigger);
    const dialog = await screen.findByRole('alertdialog', { name: /cancel this run\?/i });

    await user.click(within(dialog).getByRole('button', { name: /keep run/i }));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(cancelRun).not.toHaveBeenCalled();
    expect(trigger).toHaveFocus();

    // Open again and dismiss via Escape.
    await user.click(trigger);
    await screen.findByRole('alertdialog', { name: /cancel this run\?/i });
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(cancelRun).not.toHaveBeenCalled();
    expect(trigger).toHaveFocus();
  });

  it('cancels an escalated run once when confirmed and locks controls while pending (#900)', async () => {
    let settle: (run: Run) => void = () => {};
    cancelRun.mockReturnValue(new Promise<Run>((resolve) => (settle = resolve)));
    const user = userEvent.setup();
    render();

    await user.click(screen.getByRole('button', { name: /^cancel run$/i }));
    const dialog = await screen.findByRole('alertdialog', { name: /cancel this run\?/i });
    const confirm = within(dialog).getByRole('button', { name: /yes, cancel run/i });

    // Two synchronous clicks must trigger exactly one cancel request.
    fireEvent.click(confirm);
    fireEvent.click(confirm);

    expect(await within(dialog).findByRole('button', { name: /cancelling/i })).toBeDisabled();
    expect(within(dialog).getByRole('button', { name: /keep run/i })).toBeDisabled();
    expect(cancelRun).toHaveBeenCalledTimes(1);
    expect(cancelRun).toHaveBeenCalledWith('r3');

    // Escape cannot dismiss while the cancel request is in flight.
    await user.keyboard('{Escape}');
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();

    settle({
      ...ESCALATED,
      status: 'failed',
      error: { code: 'cancelled', message: 'The run was cancelled by its owner.' },
    });
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
  });

  it('surfaces cancel errors (409/404) inline inside the dialog without duplicating alerts (INV-8, #900)', async () => {
    cancelRun.mockRejectedValue(new ApiError('conflict', 409));
    const user = userEvent.setup();
    render();

    await user.click(screen.getByRole('button', { name: /^cancel run$/i }));
    const dialog = await screen.findByRole('alertdialog', { name: /cancel this run\?/i });
    await user.click(within(dialog).getByRole('button', { name: /yes, cancel run/i }));

    const alerts = await screen.findAllByRole('alert');
    expect(alerts).toHaveLength(1);
    expect(within(dialog).getByRole('alert')).toHaveTextContent(/no longer awaiting a decision/i);

    // Dismissing resets the error and closes cleanly.
    await user.click(within(dialog).getByRole('button', { name: /keep run/i }));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('reroutes to another owner after entering a valid id', async () => {
    rerouteRun.mockResolvedValue({ ...ESCALATED, status: 'queued', error: null });
    const user = userEvent.setup();
    render();
    await user.click(screen.getByRole('button', { name: /reroute…/i }));
    const input = screen.getByRole('textbox', { name: /reassign to/i });
    await user.type(input, TARGET);
    await user.click(screen.getByRole('button', { name: /^reroute$/i }));
    await waitFor(() => expect(rerouteRun).toHaveBeenCalledWith('r3', { to_owner_id: TARGET }));
  });

  it('keeps reroute disabled until the target id is a valid uuid', async () => {
    const user = userEvent.setup();
    render();
    await user.click(screen.getByRole('button', { name: /reroute…/i }));
    await user.type(screen.getByRole('textbox', { name: /reassign to/i }), 'not-a-uuid');
    expect(screen.getByRole('button', { name: /^reroute$/i })).toBeDisabled();
    expect(rerouteRun).not.toHaveBeenCalled();
  });

  it('surfaces a 409 (no longer escalated) inline — never a silent no-op (INV-8)', async () => {
    resumeRun.mockRejectedValue(new ApiError('conflict', 409));
    const user = userEvent.setup();
    render();
    await user.click(screen.getByRole('button', { name: /^resume$/i }));
    expect(await screen.findByText(/no longer awaiting a decision/i)).toBeInTheDocument();
  });
});

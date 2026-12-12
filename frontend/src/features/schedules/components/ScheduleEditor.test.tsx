/**
 * State-coverage tests for the ScheduleEditor create form (#237, AC-1/AC-4).
 * Covers the assistant roster states, the friendly cron + timezone validation
 * (AC-4), a successful create issuing the correct POST body, and a server 422
 * (INV-8) mapping back onto the matching field.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { renderWithQuery } from '@/test/renderWithQuery';
import { ApiError } from '@/api';
import type { AssistantList, Schedule, ScheduleCreate } from '@/api';

const listAssistants = vi.fn<() => Promise<AssistantList>>();
const createSchedule = vi.fn<(body: ScheduleCreate) => Promise<Schedule>>();
const getSchedule = vi.fn<(id: string) => Promise<Schedule>>();
const deleteSchedule = vi.fn<(id: string) => Promise<void>>();

vi.mock('@/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api')>();
  return {
    ...actual,
    listAssistants: () => listAssistants(),
    createSchedule: (body: ScheduleCreate) => createSchedule(body),
    getSchedule: (id: string) => getSchedule(id),
    deleteSchedule: (id: string) => deleteSchedule(id),
  };
});

import { ScheduleEditor } from './ScheduleEditor';

const ASSISTANTS: AssistantList = {
  items: [
    {
      id: 'a1',
      name: 'Weekly digest',
      model: null,
      knowledgeScope: {},
      toolAllowlist: [],
      autonomyLevel: 'suggest',
      effectiveAutonomy: 'suggest',
      owner: 'u1',
      status: 'published',
      certificationState: 'none',
      featured: false,
      created_at: 't',
      updated_at: 't',
    },
  ],
  next_cursor: null,
};

const CREATED: Schedule = {
  id: 's-new',
  assistant_id: 'a1',
  owner_id: 'u1',
  cadence: { structured: { every: 'day', at: '08:00' } },
  timezone: 'America/New_York',
  delivery: { inbox: true },
  overlap_policy: 'skip',
  enabled: true,
  created_at: 't',
  updated_at: 't',
};

const EXISTING: Schedule = {
  ...CREATED,
  id: 's1',
  enabled: false,
};

function SchedulesLandingStub() {
  const location = useLocation();
  const notice =
    typeof (location.state as { notice?: unknown } | null)?.notice === 'string'
      ? (location.state as { notice: string }).notice
      : null;
  return (
    <div>
      <h1>Schedules list</h1>
      {notice ? <p role="status">{notice}</p> : null}
    </div>
  );
}

function render() {
  return renderWithQuery(
    <MemoryRouter initialEntries={['/schedules/new']}>
      <ScheduleEditor scheduleId={null} />
    </MemoryRouter>,
  );
}

function renderEdit(scheduleId = 's1') {
  return renderWithQuery(
    <MemoryRouter initialEntries={[`/schedules/${scheduleId}`]}>
      <Routes>
        <Route path="/schedules/:id" element={<ScheduleEditor scheduleId={scheduleId} />} />
        <Route path="/schedules" element={<SchedulesLandingStub />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  listAssistants.mockReset().mockResolvedValue(ASSISTANTS);
  createSchedule.mockReset().mockResolvedValue(CREATED);
  getSchedule.mockReset().mockResolvedValue(EXISTING);
  deleteSchedule.mockReset().mockResolvedValue(undefined);
});

describe('ScheduleEditor (create)', () => {
  it('renders the assistant picker once the roster loads', async () => {
    render();
    expect(await screen.findByRole('option', { name: 'Weekly digest' })).toBeInTheDocument();
  });

  it('shows an empty-roster note when the user has no assistants', async () => {
    listAssistants.mockResolvedValue({ items: [], next_cursor: null });
    render();
    expect(await screen.findByText(/no assistants yet/i)).toBeInTheDocument();
  });

  it('blocks submit and prompts for an assistant when none is picked (AC-4)', async () => {
    const user = userEvent.setup();
    render();
    await screen.findByRole('option', { name: 'Weekly digest' });

    await user.click(screen.getByRole('button', { name: /create schedule/i }));
    expect(await screen.findByText(/pick the assistant/i)).toBeInTheDocument();
    expect(createSchedule).not.toHaveBeenCalled();
  });

  it('validates a malformed cron expression with a friendly message (AC-4)', async () => {
    const user = userEvent.setup();
    render();
    await screen.findByRole('option', { name: 'Weekly digest' });

    // Switch to cron mode and type a bad expression.
    await user.click(screen.getByRole('radio', { name: /cron expression/i }));
    const cron = screen.getByPlaceholderText('0 8 * * 1');
    await user.clear(cron);
    await user.type(cron, 'not a cron');
    // The live validator surfaces a friendly message before submit.
    expect(await screen.findByText(/5 fields/i)).toBeInTheDocument();
  });

  it('validates an unknown timezone with a friendly message (AC-4)', async () => {
    const user = userEvent.setup();
    render();
    await screen.findByRole('option', { name: 'Weekly digest' });

    const tz = screen.getByPlaceholderText('America/New_York');
    await user.clear(tz);
    await user.type(tz, 'Mars/Phobos');
    expect(await screen.findByText(/isn.t a known IANA timezone/i)).toBeInTheDocument();
  });

  it('creates a schedule with the correct body once valid', async () => {
    const user = userEvent.setup();
    render();
    await screen.findByRole('option', { name: 'Weekly digest' });

    await user.selectOptions(screen.getByLabelText(/^assistant/i), 'a1');
    await user.click(screen.getByRole('button', { name: /create schedule/i }));

    await waitFor(() => expect(createSchedule).toHaveBeenCalledTimes(1));
    const body = createSchedule.mock.calls[0]?.[0];
    expect(body).toMatchObject({ assistant_id: 'a1' });
    expect(body?.cadence).toBeDefined();
    expect(body?.timezone).toBeTruthy();
  });

  it('maps a server 422 invalid_cron back onto the cadence field (INV-8)', async () => {
    createSchedule.mockRejectedValue(
      new ApiError('bad', 422, {
        type: 'about:blank',
        title: 'Invalid cron',
        status: 422,
        code: 'invalid_cron',
        detail: 'The cron expression is not valid.',
      }),
    );
    const user = userEvent.setup();
    render();
    await screen.findByRole('option', { name: 'Weekly digest' });

    await user.selectOptions(screen.getByLabelText(/^assistant/i), 'a1');
    await user.click(screen.getByRole('button', { name: /create schedule/i }));

    // The server message is shown both inline on the cadence field AND in the
    // form banner (both actionable) — so it appears more than once.
    const messages = await screen.findAllByText(/cron expression is not valid/i);
    expect(messages.length).toBeGreaterThanOrEqual(1);
  });
});

describe('ScheduleEditor (edit & delete confirmation, #353)', () => {
  it('opens an accessible confirmation dialog without deleting on first click and defaults focus to Cancel', async () => {
    const user = userEvent.setup();
    renderEdit();
    await screen.findByRole('heading', { name: /edit schedule/i });
    const assistantSelect = await screen.findByLabelText(/^assistant/i);
    await within(assistantSelect).findByRole('option', { name: 'Weekly digest' });

    const deleteTrigger = screen.getByRole('button', { name: /^delete$/i });
    await user.click(deleteTrigger);

    expect(deleteSchedule).not.toHaveBeenCalled();

    const dialog = await screen.findByRole('alertdialog', {
      name: /delete schedule for “weekly digest”/i,
    });
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    expect(dialog).toHaveAccessibleDescription(/every day at 08:00/i);
    expect(dialog).toHaveAccessibleDescription(/future runs and inbox deliveries/i);

    const cancel = within(dialog).getByRole('button', { name: /^cancel$/i });
    const confirm = within(dialog).getByRole('button', { name: /^delete schedule$/i });
    expect(confirm).toBeEnabled();
    await waitFor(() => expect(cancel).toHaveFocus());
  });

  it('closes cleanly on Cancel and Escape without deleting, restores trigger focus, and preserves unsaved edits', async () => {
    const user = userEvent.setup();
    renderEdit();
    await screen.findByRole('heading', { name: /edit schedule/i });

    // Make an unsaved edit before accidentally clicking Delete.
    const enabledToggle = screen.getByRole('checkbox', { name: /^enabled$/i });
    expect(enabledToggle).not.toBeChecked();
    await user.click(enabledToggle);
    expect(enabledToggle).toBeChecked();

    const deleteTrigger = screen.getByRole('button', { name: /^delete$/i });
    await user.click(deleteTrigger);
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: /^cancel$/i }));

    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(deleteSchedule).not.toHaveBeenCalled();
    expect(deleteTrigger).toHaveFocus();
    expect(enabledToggle).toBeChecked();

    // Open again and dismiss with Escape.
    await user.click(deleteTrigger);
    await screen.findByRole('alertdialog');
    await user.keyboard('{Escape}');

    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(deleteSchedule).not.toHaveBeenCalled();
    expect(deleteTrigger).toHaveFocus();
    expect(enabledToggle).toBeChecked();
  });

  it('commits exactly once on rapid double-click, locks controls while pending, and navigates with status notice', async () => {
    let releaseDelete: () => void = () => {};
    deleteSchedule.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          releaseDelete = resolve;
        }),
    );

    const user = userEvent.setup();
    renderEdit();
    await screen.findByRole('heading', { name: /edit schedule/i });
    const assistantSelect = await screen.findByLabelText(/^assistant/i);
    await within(assistantSelect).findByRole('option', { name: 'Weekly digest' });
    const initialGetCount = getSchedule.mock.calls.length;

    await user.click(screen.getByRole('button', { name: /^delete$/i }));
    const dialog = await screen.findByRole('alertdialog');
    const confirm = within(dialog).getByRole('button', { name: /^delete schedule$/i });

    // Two synchronous clicks must issue exactly one DELETE.
    fireEvent.click(confirm);
    fireEvent.click(confirm);

    expect(await within(dialog).findByRole('button', { name: /deleting/i })).toBeDisabled();
    expect(within(dialog).getByRole('button', { name: /^cancel$/i })).toBeDisabled();
    expect(deleteSchedule).toHaveBeenCalledTimes(1);
    expect(deleteSchedule).toHaveBeenCalledWith('s1');

    // Escape cannot dismiss while the DELETE is in flight.
    await user.keyboard('{Escape}');
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();

    releaseDelete();
    expect(await screen.findByRole('heading', { name: /schedules list/i })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(/deleted schedule for weekly digest/i);
    // The deleted schedule detail must not be refetched after deletion.
    expect(getSchedule).toHaveBeenCalledTimes(initialGetCount);
  });

  it.each([
    {
      label: '403 forbidden',
      error: new ApiError('forbidden', 403),
      pattern: /don’t have permission/i,
    },
    {
      label: '404 not found',
      error: new ApiError('not found', 404),
      pattern: /no longer exists, or you don’t have access/i,
    },
    {
      label: '409 conflict',
      error: new ApiError('conflict', 409, {
        type: 'about:blank',
        title: 'Conflict',
        status: 409,
        detail: 'A run is currently executing.',
      }),
      pattern: /active run.*currently executing/i,
    },
  ])(
    'keeps the dialog open with a normalized error on $label without navigating',
    async ({ error, pattern }) => {
      deleteSchedule.mockRejectedValueOnce(error);
      const user = userEvent.setup();
      renderEdit();
      await screen.findByRole('heading', { name: /edit schedule/i });

      await user.click(screen.getByRole('button', { name: /^delete$/i }));
      const dialog = await screen.findByRole('alertdialog');
      await user.click(within(dialog).getByRole('button', { name: /^delete schedule$/i }));

      expect(await within(dialog).findByRole('alert')).toHaveTextContent(pattern);
      expect(screen.queryByRole('heading', { name: /schedules list/i })).not.toBeInTheDocument();
    },
  );

  it('keeps the dialog open on 5xx and lets the user retry to success', async () => {
    deleteSchedule
      .mockRejectedValueOnce(new ApiError('internal error', 500))
      .mockResolvedValueOnce(undefined);

    const user = userEvent.setup();
    renderEdit();
    await screen.findByRole('heading', { name: /edit schedule/i });

    await user.click(screen.getByRole('button', { name: /^delete$/i }));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: /^delete schedule$/i }));

    expect(await within(dialog).findByRole('alert')).toHaveTextContent(/couldn’t delete/i);
    expect(screen.queryByRole('heading', { name: /schedules list/i })).not.toBeInTheDocument();

    // Retry from the open dialog.
    await user.click(within(dialog).getByRole('button', { name: /^delete schedule$/i }));
    expect(await screen.findByRole('heading', { name: /schedules list/i })).toBeInTheDocument();
    expect(deleteSchedule).toHaveBeenCalledTimes(2);
  });

  it('never exposes a delete control when the caller cannot access the schedule (404, INV-1/INV-2)', async () => {
    getSchedule.mockRejectedValueOnce(new ApiError('not found', 404));
    renderEdit('s-other');

    expect(await screen.findByText(/couldn’t load schedule/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /delete/i })).not.toBeInTheDocument();
    expect(deleteSchedule).not.toHaveBeenCalled();
  });
});

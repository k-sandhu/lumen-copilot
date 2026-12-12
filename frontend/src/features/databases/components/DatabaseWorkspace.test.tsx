import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ApiError,
  cancelDatabaseQuery,
  listDatabaseSources,
  planDatabaseQuery,
  runDatabaseQuery,
} from '@/api';
import { WorkspacePanelPreferences } from '@/components/workspacePanels/WorkspacePanelPreferences';
import { resetPrincipalScopedState } from '@/lib/principalScopedState';
import { DatabaseWorkspace } from './DatabaseWorkspace';

vi.mock('@/api', async (load) => ({
  ...(await load<typeof import('@/api')>()),
  cancelDatabaseQuery: vi.fn(),
  listDatabaseSources: vi.fn(),
  planDatabaseQuery: vi.fn(),
  runDatabaseQuery: vi.fn(),
}));

const connection = 'warehouse';
const view = 'sales';
const statement = 'SELECT amount FROM sales WHERE amount > :threshold';
const parameters = { threshold: '1.0000' };
const exactNumber = '9007199254740993.0000';
const when = '2026-12-11T18:30:00Z';
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
const evidence = {
  id: '39584dd7-447c-432b-8297-2582e7b4af7a',
  connection,
  view,
  occurred_at: when,
};
const amount = { name: 'amount', kind: 'decimal' as const, unit: 'CAD', precision: 4 };
const page = {
  evidence,
  columns: [amount],
  rows: [[exactNumber]],
  display_timezone: 'UTC',
  elapsed_ms: 24,
  completed_at: when,
  truncated: true,
  next_cursor: 'private-cursor',
};
const catalog = {
  sources: [
    {
      connection,
      label: 'Warehouse',
      max_rows: 20,
      views: [
        {
          view,
          label: 'Sales',
          columns: [
            {
              ...amount,
              label: 'Amount',
              filterable: true,
              orderable: true,
              aggregatable: true,
            },
          ],
        },
      ],
    },
  ],
};

function mountWorkspace() {
  render(
    <WorkspacePanelPreferences account="database-fixture:member">
      <DatabaseWorkspace />
    </WorkspacePanelPreferences>,
  );
}

async function selectView() {
  const user = userEvent.setup();
  await screen.findByRole('option', { name: 'Warehouse' });
  await user.selectOptions(screen.getByLabelText('Connection'), connection);
  await user.selectOptions(screen.getByLabelText('View'), view);
  return user;
}

async function typeQuery() {
  const user = await selectView();
  await user.type(screen.getByRole('textbox', { name: 'SQL statement' }), statement);
  fireEvent.change(screen.getByRole('textbox', { name: 'Parameters (JSON)' }), {
    target: { value: JSON.stringify(parameters) },
  });
  return user;
}

beforeEach(() => {
  vi.resetAllMocks();
  window.localStorage.clear();
  vi.mocked(listDatabaseSources).mockResolvedValue(catalog);
  vi.mocked(planDatabaseQuery).mockResolvedValue({ connection, view, statement, parameters });
  vi.mocked(runDatabaseQuery).mockResolvedValue(page);
  vi.mocked(cancelDatabaseQuery).mockResolvedValue({ status: 'requested' });
});

describe('DatabaseWorkspace', () => {
  it('requires source selection and explicit keyboard execution after drafting', async () => {
    const localDraft = 'SELECT amount FROM sales';
    vi.mocked(planDatabaseQuery).mockResolvedValueOnce({
      connection,
      view,
      statement: localDraft,
      parameters: {},
    });
    mountWorkspace();
    expect(screen.getByRole('button', { name: 'Run query' })).toBeDisabled();
    const user = await selectView();
    expect(screen.getByText('Amount')).toBeInTheDocument();
    await user.type(screen.getByRole('textbox', { name: 'Ask a question' }), 'Show amount');
    await user.click(screen.getByRole('button', { name: 'Draft query' }));
    expect(await screen.findByDisplayValue(localDraft)).toBeInTheDocument();
    expect(runDatabaseQuery).not.toHaveBeenCalled();

    fireEvent.keyDown(screen.getByRole('textbox', { name: 'SQL statement' }), {
      key: 'Enter',
      ctrlKey: true,
    });
    const table = await screen.findByRole('table', { name: 'Query results' });
    expect(table).toHaveTextContent(exactNumber);
    expect(runDatabaseQuery).toHaveBeenCalledWith(
      {
        connection,
        view,
        statement: localDraft,
        parameters: {},
        operation_id: expect.stringMatching(uuid),
      },
      expect.any(AbortSignal),
    );
    expect(screen.getByText('24 ms')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Show row 1, amount' }));
    expect(screen.getByRole('cell', { name: exactNumber })).toHaveFocus();
    expect(screen.getByRole('cell', { name: exactNumber })).toHaveAttribute(
      'data-evidence',
      evidence.id,
    );
    expect(window.location.href).not.toContain('sales');
    expect(Object.values(window.localStorage).join(' ')).not.toContain(exactNumber);
  });

  it('offers a working example and points unsupported requests to SQL', async () => {
    vi.mocked(planDatabaseQuery).mockRejectedValueOnce(new ApiError('Unsupported draft', 422));
    mountWorkspace();
    const user = await selectView();
    const question = screen.getByPlaceholderText('How many rows?');
    await user.type(question, 'Show amount for Europe');
    await user.click(screen.getByRole('button', { name: 'Draft query' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Try “how many rows?” or use SQL');
    expect(runDatabaseQuery).not.toHaveBeenCalled();
  });

  it('uses the original inputs for the next page and shows nulls', async () => {
    vi.mocked(runDatabaseQuery)
      .mockResolvedValueOnce(page)
      .mockResolvedValueOnce({
        ...page,
        rows: [[null]],
        truncated: false,
        next_cursor: null,
      });
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    await user.click(await screen.findByRole('button', { name: 'Next page' }));
    expect(await screen.findByRole('cell', { name: 'NULL' })).toBeInTheDocument();
    expect(runDatabaseQuery).toHaveBeenLastCalledWith(
      {
        connection,
        view,
        statement,
        parameters,
        cursor: page.next_cursor,
        operation_id: expect.stringMatching(uuid),
      },
      expect.any(AbortSignal),
    );
    const calls = vi.mocked(runDatabaseQuery).mock.calls;
    expect(calls[0]?.[0].operation_id).not.toBe(calls[1]?.[0].operation_id);
  });

  it('aborts the read, sends an independent Stop request, and ignores a late page', async () => {
    let resolve = (_: typeof page) => {};
    vi.mocked(runDatabaseQuery).mockImplementationOnce(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    await user.click(screen.getByRole('button', { name: 'Stop' }));
    const [query, signal] = vi.mocked(runDatabaseQuery).mock.calls[0]!;
    expect(signal.aborted).toBe(true);
    expect(query.operation_id).toMatch(uuid);
    expect(cancelDatabaseQuery).toHaveBeenCalledWith(
      { operation_id: query.operation_id },
      expect.any(AbortSignal),
    );
    const stopSignal = vi.mocked(cancelDatabaseQuery).mock.calls[0]![1];
    expect(stopSignal).not.toBe(signal);
    expect(stopSignal.aborted).toBe(false);
    await act(async () => resolve(page));
    expect(
      await screen.findByText('Stop requested. The query may still be ending.'),
    ).toBeInTheDocument();
    expect(screen.queryByRole('table', { name: 'Query results' })).not.toBeInTheDocument();
  });

  it('shows a terminal acknowledgement without asserting which outcome won', async () => {
    vi.mocked(runDatabaseQuery).mockImplementationOnce(() => new Promise(() => {}));
    vi.mocked(cancelDatabaseQuery).mockResolvedValueOnce({ status: 'settled' });
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    await user.click(screen.getByRole('button', { name: 'Stop' }));
    expect(await screen.findByText('Query ended. No results were shown.')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'SQL statement' })).toHaveFocus();
  });

  it('reports an unconfirmed Stop without showing source diagnostics', async () => {
    vi.mocked(runDatabaseQuery).mockImplementationOnce(() => new Promise(() => {}));
    vi.mocked(cancelDatabaseQuery).mockRejectedValueOnce(
      new ApiError('synthetic remote detail', 503),
    );
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    await user.click(screen.getByRole('button', { name: 'Stop' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Could not confirm the query ended.',
    );
    expect(screen.queryByText('synthetic remote detail')).not.toBeInTheDocument();
    expect(runDatabaseQuery).toHaveBeenCalledTimes(1);
    expect(cancelDatabaseQuery).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: 'Run query' })).toBeEnabled();
  });

  it('ends the wait for a missing Stop acknowledgement without retrying', async () => {
    vi.mocked(runDatabaseQuery).mockImplementationOnce(() => new Promise(() => {}));
    vi.mocked(cancelDatabaseQuery).mockImplementationOnce(() => new Promise(() => {}));
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    vi.useFakeTimers();
    try {
      fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
      expect(screen.getByText('Sending Stop request…')).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(5_000));
      expect(screen.getByRole('alert')).toHaveTextContent('Could not confirm the query ended.');
      expect(screen.getByRole('button', { name: 'Run query' })).toBeEnabled();
      expect(vi.mocked(cancelDatabaseQuery).mock.calls[0]?.[1].aborted).toBe(true);
      expect(cancelDatabaseQuery).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('drops Stop acknowledgements after switching accounts', async () => {
    let acknowledge = (_: { status: 'settled' }) => {};
    vi.mocked(runDatabaseQuery).mockImplementationOnce(() => new Promise(() => {}));
    vi.mocked(cancelDatabaseQuery).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          acknowledge = resolve;
        }),
    );
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    await user.click(screen.getByRole('button', { name: 'Stop' }));
    act(resetPrincipalScopedState);
    expect(vi.mocked(cancelDatabaseQuery).mock.calls[0]?.[1].aborted).toBe(true);
    await act(async () => acknowledge({ status: 'settled' }));
    expect(screen.queryByText('Query ended. No results were shown.')).not.toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'SQL statement' })).toHaveValue('');
  });

  it('clears results before checking current permissions on focus', async () => {
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    expect(await screen.findByRole('table', { name: 'Query results' })).toBeInTheDocument();
    vi.mocked(listDatabaseSources).mockResolvedValueOnce({ sources: [] });
    fireEvent.focus(window);
    expect(screen.queryByRole('table', { name: 'Query results' })).not.toBeInTheDocument();
    expect(
      await screen.findByText('No database views are available for this account.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run query' })).toBeDisabled();
  });

  it('aborts immediately on account change and removes private state', async () => {
    vi.mocked(runDatabaseQuery).mockImplementationOnce(() => new Promise(() => {}));
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    act(resetPrincipalScopedState);
    expect(vi.mocked(runDatabaseQuery).mock.calls[0]?.[1]?.aborted).toBe(true);
    expect(screen.getByRole('textbox', { name: 'SQL statement' })).toHaveValue('');
    expect(screen.getByRole('textbox', { name: 'Parameters (JSON)' })).toHaveValue('{}');
    expect(await screen.findByRole('option', { name: 'Warehouse' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run query' })).toBeDisabled();
  });

  it('reopens the result panel blank and requires a fresh read', async () => {
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    await screen.findByRole('table', { name: 'Query results' });
    await user.click(screen.getByRole('button', { name: 'Hide results' }));
    expect(screen.getByRole('button', { name: 'Run query' })).toBeDisabled();
    await user.click(screen.getByRole('button', { name: 'Show results' }));
    expect(screen.queryByRole('table', { name: 'Query results' })).not.toBeInTheDocument();
    expect(runDatabaseQuery).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    expect(await screen.findByRole('table', { name: 'Query results' })).toBeInTheDocument();
    expect(runDatabaseQuery).toHaveBeenCalledTimes(2);
  });

  it('retains an editable query and waits for explicit retry on a source error', async () => {
    vi.mocked(runDatabaseQuery).mockRejectedValueOnce(new ApiError('Unavailable', 503));
    mountWorkspace();
    const user = await typeQuery();
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not run the query.');
    expect(runDatabaseQuery).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('textbox', { name: 'SQL statement' })).toHaveValue(statement);
    await user.click(screen.getByRole('button', { name: 'Run query' }));
    await waitFor(() => expect(runDatabaseQuery).toHaveBeenCalledTimes(2));
  });
});

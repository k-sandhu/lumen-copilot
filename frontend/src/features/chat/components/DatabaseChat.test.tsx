import { act, fireEvent, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { registerRefreshHandler } from '@/api/client';
import { resetPrincipalScopedState } from '@/lib/principalScopedState';
import { renderWithQuery } from '@/test/renderWithQuery';
import { Composer } from './Composer';

const scope = { connection: 'warehouse', view: 'sales' };
const statement = 'SELECT amount FROM sales';
const question = 'Show amount';
const value = '9007199254740993.0000';
const amount = { name: 'amount', kind: 'decimal', unit: 'CAD', precision: 4 };
const catalog = {
  sources: [
    {
      connection: scope.connection,
      label: 'Warehouse',
      max_rows: 20,
      views: [
        {
          view: scope.view,
          label: 'Sales',
          columns: [
            { ...amount, label: 'Amount', filterable: true, orderable: true, aggregatable: true },
          ],
        },
      ],
    },
  ],
};
const id = '39584dd7-447c-432b-8297-2582e7b4af7a';
const citation = {
  handle: 'Q1',
  kind: 'dataset_cell',
  ref_id: id,
  dataset_ref: { dataset_id: crypto.randomUUID(), revision_id: crypto.randomUUID() },
  row_index: 0,
  field_id: crypto.randomUUID(),
};
const page = {
  evidence: { ...scope, id, occurred_at: new Date().toISOString() },
  columns: [amount],
  rows: [[value]],
  display_timezone: 'UTC',
  elapsed_ms: 24,
  completed_at: new Date().toISOString(),
  truncated: true,
  next_cursor: null,
};
const snapshot = 'private-snapshot';
const result = { page, snapshot, citations: [citation] };
const cell = { citation, column: 'amount', value };
const http = vi.fn<typeof fetch>();
const send = vi.fn();
const draftChanged = vi.fn();
const button = (name: string) => screen.getByRole('button', { name });
const editor = () => screen.getByLabelText('SQL statement');
const body = (index: number) =>
  JSON.parse(String(http.mock.calls[index]?.[1]?.body)) as Record<string, unknown>;

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal('fetch', http);
  http
    .mockImplementation(async () => Response.json({ sources: [] }))
    .mockResolvedValueOnce(Response.json(catalog))
    .mockResolvedValueOnce(Response.json({ ...scope, statement, parameters: {} }));
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  registerRefreshHandler(null);
});

async function draft() {
  const user = userEvent.setup();
  renderWithQuery(
    <Composer
      models={[]}
      model="m1"
      onModelChange={vi.fn()}
      busy={false}
      streaming={false}
      onSend={send}
      onStop={vi.fn()}
      modes={['web']}
      initialDraft="ordinary message"
      onDraftChange={draftChanged}
    />,
  );
  expect(http).not.toHaveBeenCalled();
  await user.click(button('Ask a database'));
  await screen.findByRole('option', { name: 'Warehouse' });
  expect(screen.getByLabelText('Ask a question')).toBeDisabled();
  await user.selectOptions(screen.getByLabelText('Connection'), scope.connection);
  await user.selectOptions(screen.getByLabelText('View'), scope.view);
  await user.type(screen.getByLabelText('Ask a question'), question + '{Enter}');
  expect(await screen.findByDisplayValue(statement)).toBeInTheDocument();
  expect(body(1)).toEqual({ ...scope, question });
  expect(http).toHaveBeenCalledTimes(2);
  return user;
}

describe('Private SQL turn (#1086)', () => {
  it('keeps edits isolated, reads once on consent and rechecks the cited cell on every open', async () => {
    http
      .mockResolvedValueOnce(Response.json(result))
      .mockResolvedValueOnce(Response.json(cell))
      .mockResolvedValueOnce(Response.json({}, { status: 404 }))
      .mockResolvedValueOnce(Response.json({ sources: [] }));
    const user = await draft();
    expect(screen.getByText('Shows amount from sales, up to ten rows.')).toBeInTheDocument();
    const edited = statement + ' WHERE amount > :minimum';
    fireEvent.change(editor(), { target: { value: edited } });
    expect(screen.queryByText('Shows amount from sales, up to ten rows.')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Parameters (JSON)'), {
      target: { value: '{"minimum":"1.0000"}' },
    });
    fireEvent.keyDown(editor(), { key: 'Enter', ctrlKey: true });
    await screen.findByText('Result truncated');
    expect(body(2)).toEqual({
      ...scope,
      statement: edited,
      parameters: { minimum: '1.0000' },
      operation_id: expect.any(String),
    });
    const open = () => button('Show row 1, amount');
    open().focus();
    await user.keyboard('{Enter}');
    expect(await screen.findByRole('cell', { name: value })).toHaveFocus();
    expect(body(3)).toEqual({ snapshot, citation });
    await user.click(open());
    expect(body(4)).toEqual({ snapshot, citation });
    expect(screen.queryByText(value)).not.toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(
      http.mock.calls
        .slice(1, 5)
        .map(([url, init]) => [String(url).split('/database/')[1], init?.method, init?.cache]),
    ).toEqual(
      ['chat/plan', 'chat/run', 'chat/cell', 'chat/cell'].map((path) => [path, 'POST', 'no-store']),
    );
    await user.keyboard('{Escape}');
    expect(button('Ask a database')).toHaveFocus();
    expect(send).not.toHaveBeenCalled();
    expect(draftChanged.mock.calls).toEqual([['ordinary message']]);
    expect(screen.getByLabelText('Message')).toHaveValue('ordinary message');
  });

  it.each([
    { ...result, citations: [] },
    { ...result, citations: [{ ...citation, row_index: 1 }] },
    { ...result, page: { ...page, next_cursor: 'unwanted' } },
    { ...result, page: { ...page, evidence: { ...page.evidence, view: 'other' } } },
  ])('withholds unsupported or mismatched evidence %#', async (response) => {
    http.mockResolvedValueOnce(Response.json(response));
    const user = await draft();
    await user.click(button('Run query'));
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.queryByText(value)).not.toBeInTheDocument();
  });

  it('hides the whole answer during a citation check and rejects a changed value', async () => {
    let release!: (response: Response) => void;
    http.mockResolvedValueOnce(Response.json(result)).mockReturnValueOnce(
      new Promise((resolve) => {
        release = resolve;
      }),
    );
    const user = await draft();
    await user.click(button('Run query'));
    await user.click(button('Show row 1, amount'));
    expect(screen.queryByText(value)).not.toBeInTheDocument();
    release(Response.json({ ...cell, value: 'different' }));
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.queryByText(value)).not.toBeInTheDocument();
    expect(screen.queryByText('different')).not.toBeInTheDocument();
  });

  it.each(['Stop', 'account', 'scope'])('fences a late read after %s', async (reason) => {
    let release!: (response: Response) => void;
    http
      .mockReturnValueOnce(
        new Promise((resolve) => {
          release = resolve;
        }),
      )
      .mockResolvedValueOnce(Response.json({ status: 'requested' }));
    const user = await draft();
    await user.click(button('Run query'));
    if (reason === 'Stop') {
      await user.click(button('Stop'));
      expect(body(3)).toEqual({ operation_id: body(2).operation_id });
      expect(http.mock.calls[3]?.[0]).toContain('/database/cancel');
    } else if (reason === 'account') {
      act(() => resetPrincipalScopedState());
    } else {
      await user.selectOptions(screen.getByLabelText('View'), '');
    }
    expect(http.mock.calls[2]?.[1]?.signal?.aborted).toBe(true);
    await act(async () => release(Response.json(result)));
    expect(screen.queryByText(value)).not.toBeInTheDocument();
    if (reason !== 'Stop') expect(screen.queryByDisplayValue(statement)).not.toBeInTheDocument();
  });

  it('does not retry a private read on an expired token', async () => {
    const refresh = vi.fn();
    registerRefreshHandler(refresh);
    http
      .mockResolvedValueOnce(Response.json({}, { status: 401 }))
      .mockResolvedValueOnce(Response.json({ sources: [] }));
    const user = await draft();
    await user.click(button('Run query'));
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(refresh).not.toHaveBeenCalled();
  });

  it('discards the active answer within five minutes', async () => {
    http.mockResolvedValueOnce(Response.json(result));
    await draft();
    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(button('Run query'));
    });
    expect(screen.getByRole('cell', { name: value })).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(300_000));
    expect(screen.queryByText(value)).not.toBeInTheDocument();
  });
});

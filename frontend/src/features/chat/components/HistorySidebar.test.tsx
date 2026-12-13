/**
 * HistorySidebar (AC-4) across every state (frontend/AGENTS.md): loading, empty,
 * error+retry, populated; new/rename/delete. Drives the real query hooks against
 * a mocked fetch so a contract match is an integration match (ADR-0006 Phase 1).
 *
 * Negative: a 404 listing (cross-tenant / not-permitted — spec 0004 INV-1/INV-2)
 * surfaces as an actionable error, never a blank pane.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import { setAccessToken, clearAccessToken } from '@/api';
import { HistorySidebar } from './HistorySidebar';

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}
function problem(status: number, title: string): Response {
  return new Response(JSON.stringify({ type: 'about:blank', title, status }), {
    status,
    headers: { 'Content-Type': 'application/problem+json' },
  });
}

const SESSIONS = {
  items: [
    {
      id: 's1',
      title: 'Budget questions',
      model: 'm1',
      owner_id: 'u1',
      message_count: 4,
      created_at: '2026-06-18T00:00:00Z',
      updated_at: '2026-06-18T00:00:00Z',
    },
  ],
  next_cursor: null,
};

beforeEach(() => setAccessToken('jwt'));
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

function render(props: Partial<React.ComponentProps<typeof HistorySidebar>> = {}) {
  return renderWithQuery(
    <HistorySidebar
      activeSessionId={null}
      onSelect={props.onSelect ?? (() => {})}
      onCreated={props.onCreated ?? (() => {})}
      onDeleted={props.onDeleted ?? (() => {})}
    />,
  );
}

describe('HistorySidebar message search (#977)', () => {
  const HIT = {
    message_id: 'm9',
    session_id: 's7',
    session_title: 'Old planning chat',
    role: 'user',
    created_at: '2026-01-01T00:00:00Z',
    snippet: 'we discussed the quarterly budget last week',
    match_start: 17,
    match_end: 33,
  };

  it('finds a message body and jumps to that exact message', async () => {
    const urls: string[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      urls.push(url);
      if (url.includes('/chat/messages/search')) {
        return json({ items: [HIT], total: 1, has_more: false });
      }
      return json(SESSIONS);
    });
    const onOpenMessage = vi.fn();
    renderWithQuery(
      <HistorySidebar
        activeSessionId={null}
        onSelect={() => {}}
        onOpenMessage={onOpenMessage}
        onCreated={() => {}}
        onDeleted={() => {}}
      />,
    );
    const user = userEvent.setup();
    await screen.findByText('Budget questions');
    await user.type(screen.getByRole('textbox', { name: /search chats/i }), 'quarterly budget');
    const result = await screen.findByRole('button', {
      name: /open message in old planning chat/i,
    });
    expect(result.querySelector('mark')).toHaveTextContent('quarterly budget');
    await user.click(result);
    expect(onOpenMessage).toHaveBeenCalledWith('s7', 'm9');
    expect(urls.some((u) => u.includes('q=quarterly+budget'))).toBe(true);
  });

  it('shows an honest empty state when no message matches', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) =>
      String(input).includes('/chat/messages/search')
        ? json({ items: [], total: 0, has_more: false })
        : json(SESSIONS),
    );
    renderWithQuery(
      <HistorySidebar
        activeSessionId={null}
        onSelect={() => {}}
        onOpenMessage={() => {}}
        onCreated={() => {}}
        onDeleted={() => {}}
      />,
    );
    const user = userEvent.setup();
    await screen.findByText('Budget questions');
    await user.type(screen.getByRole('textbox', { name: /search chats/i }), 'nothing here');
    expect(await screen.findByText(/no messages match/i)).toBeInTheDocument();
  });
});

describe('HistorySidebar', () => {
  it('shows a loading state then the session list (AC-4)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(SESSIONS));
    render();
    expect(screen.getByRole('status')).toHaveTextContent(/loading chats/i);
    expect(await screen.findByText('Budget questions')).toBeInTheDocument();
  });

  it('shows an empty state when there are no sessions', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(json({ items: [], next_cursor: null }));
    render();
    expect(await screen.findByText(/no chats yet/i)).toBeInTheDocument();
  });

  it('surfaces a load error with a Retry (negative: 404 INV-1/INV-2)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(problem(404, 'Not found'));
    render();
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByRole('button', { name: /retry/i })).toBeInTheDocument();
  });

  it('filters the list with the search box, with an honest no-match state (#136)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(SESSIONS));
    render();
    const user = userEvent.setup();
    await screen.findByText('Budget questions');
    const search = screen.getByRole('textbox', { name: /search chats/i });
    await user.type(search, 'budget');
    expect(screen.getByText('Budget questions')).toBeInTheDocument();
    await user.clear(search);
    await user.type(search, 'zzz no match');
    expect(screen.queryByText('Budget questions')).not.toBeInTheDocument();
    expect(screen.getByText(/no chats match/i)).toBeInTheDocument();
  });

  it('does not publish a late create-session response across principals', async () => {
    let finish: (result: Response) => void = () => undefined;
    let signal: AbortSignal | null | undefined;
    const requested = vi.fn();
    const onCreated = vi.fn();
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (_input, init) => {
      if (init?.method === 'POST') {
        signal = init.signal;
        requested();
        return new Promise((resolve) => {
          finish = resolve;
        });
      }
      return json(SESSIONS);
    });
    const { queryClient } = render({ onCreated });
    const user = userEvent.setup();
    await user.click(await screen.findByRole('button', { name: 'New chat' }));
    await waitFor(() => expect(requested).toHaveBeenCalledTimes(1));
    await act(async () => {
      setAccessToken('next-account', 'login');
      finish(json({ id: 'old-scope-late-chat' }, 201));
    });
    expect(signal?.aborted).toBe(true);
    expect(onCreated).not.toHaveBeenCalled();
    expect(
      queryClient
        .getQueryCache()
        .findAll()
        .some(({ queryKey }) => queryKey.includes('old-scope-late-chat')),
    ).toBe(false);
  });

  it('does not publish a completed session when the principal changes before success callbacks run', async () => {
    const onCreated = vi.fn();
    const reset = vi.fn(() => setAccessToken('next-account', 'login'));
    let signal: AbortSignal | null | undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (_input, init) => {
      if (init?.method === 'POST' && init.signal) {
        signal = init.signal;
        const check = signal.throwIfAborted.bind(signal);
        // The request has started, so the next guard is the mutation's final
        // check. Switch accounts before the resolved mutation can notify observers.
        vi.spyOn(signal, 'throwIfAborted').mockImplementationOnce(() => {
          check();
          queueMicrotask(reset);
        });
        return json({ id: 'prior-account-chat' }, 201);
      }
      return json(SESSIONS);
    });
    const { queryClient } = render({ onCreated });
    const user = userEvent.setup();
    const create = screen.getByRole('button', { name: 'New chat' });
    await user.click(create);
    await waitFor(() => expect(reset).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(create).toBeEnabled());
    expect(signal?.aborted).toBe(true);
    expect(onCreated).not.toHaveBeenCalled();
    expect(queryClient.getQueryData(['chat', 'session', 'prior-account-chat'])).toBeUndefined();
  });

  it('creates a new chat and reports its id (AC-4 new)', async () => {
    const onCreated = vi.fn();
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(json(SESSIONS))
      .mockResolvedValueOnce(
        json(
          {
            id: 's-new',
            title: 'New chat',
            model: 'm1',
            owner_id: 'u1',
            message_count: 0,
            created_at: '2026-06-18T00:00:00Z',
            updated_at: '2026-06-18T00:00:00Z',
          },
          201,
        ),
      )
      .mockResolvedValue(json(SESSIONS));
    render({ onCreated });
    const user = userEvent.setup();
    await screen.findByText('Budget questions');
    await user.click(screen.getByRole('button', { name: /new chat/i }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith('s-new'));
    const createCall = fetchSpy.mock.calls.find((c) => (c[1] as RequestInit)?.method === 'POST');
    expect(createCall).toBeTruthy();
  });

  it('renames a session via PATCH (AC-4 rename)', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(SESSIONS));
    render();
    const user = userEvent.setup();
    await screen.findByText('Budget questions');
    await user.click(screen.getByRole('button', { name: /rename budget questions/i }));
    const input = screen.getByRole('textbox', { name: /rename chat/i });
    await user.clear(input);
    await user.type(input, 'Renamed{Enter}');
    await waitFor(() => {
      const patch = fetchSpy.mock.calls.find((c) => (c[1] as RequestInit)?.method === 'PATCH');
      expect(patch).toBeTruthy();
      expect(JSON.parse((patch?.[1] as RequestInit).body as string)).toMatchObject({
        title: 'Renamed',
      });
    });
  });

  it('dismisses the delete confirm on Escape without deleting (#136 a11y)', async () => {
    const onDeleted = vi.fn();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(SESSIONS));
    render({ onDeleted });
    const user = userEvent.setup();
    await screen.findByText('Budget questions');
    await user.click(screen.getByRole('button', { name: /delete budget questions/i }));
    await screen.findByRole('alertdialog', { name: /confirm delete/i });
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    expect(onDeleted).not.toHaveBeenCalled();
    expect(fetchSpy.mock.calls.some((c) => (c[1] as RequestInit)?.method === 'DELETE')).toBe(false);
  });

  it('confirms and deletes a session (AC-4 delete)', async () => {
    const onDeleted = vi.fn();
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(json(SESSIONS))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValue(json({ items: [], next_cursor: null }));
    render({ onDeleted });
    const user = userEvent.setup();
    await screen.findByText('Budget questions');
    await user.click(screen.getByRole('button', { name: /delete budget questions/i }));
    // A confirm dialog appears before anything is deleted.
    const dialog = await screen.findByRole('alertdialog', { name: /confirm delete/i });
    await user.click(within(dialog).getByRole('button', { name: /^delete$/i }));
    await waitFor(() => expect(onDeleted).toHaveBeenCalled());
    const del = fetchSpy.mock.calls.find((c) => (c[1] as RequestInit)?.method === 'DELETE');
    expect(del).toBeTruthy();
  });

  it('pins the history scroll viewport width so long titles truncate without clipping row actions', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(SESSIONS));
    const { container } = render();
    await screen.findByText('Budget questions');
    const viewport = container.querySelector<HTMLElement>('[data-radix-scroll-area-viewport]');
    expect(viewport).not.toBeNull();
    expect(viewport?.style.overflowX).toBe('hidden');
  });
});

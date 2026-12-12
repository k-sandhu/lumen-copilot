import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearAccessToken, setAccessToken } from '@/api';
import { TooltipProvider } from '@/components/Tooltip';
import { PrincipalLifecycle } from '@/features/auth';
import { useChatStore } from '@/features/chat';
import { App } from './App';

const sourceId = 'bcf6f792-2d99-4c71-891e-accc76634fa5';
const forkId = '42e90579-607c-4a30-8761-0cb720c4239a';
const answerId = '7d21bd58-f09a-4bb6-9df8-5298001642a1';
const earlierId = '45b3188a-65aa-49eb-bd06-a4097087eee3';
const laterId = 'eb424be9-16c6-4744-a749-1bf6ba25be61';
const stamp = '2026-12-11T18:00:00Z';
const sourcePath = `/c/${sourceId}`;
const forkPath = `/c/${forkId}`;
const originPath = `${sourcePath}?answer=${answerId}`;
const sourceApi = `/chat/sessions/${sourceId}`;
const forkApi = `/chat/sessions/${forkId}`;
const forkTarget = `${sourceApi}/messages/${answerId}/fork`;

const source = {
  id: sourceId,
  title: 'Source conversation',
  model: 'fixture/model',
  owner_id: sourceId,
  message_count: 3,
  created_at: stamp,
  updated_at: stamp,
};
const fork = {
  ...source,
  id: forkId,
  title: 'Forked conversation',
  fork_origin: { session_id: sourceId, message_id: answerId },
};
const selected = {
  id: answerId,
  session_id: sourceId,
  role: 'assistant',
  content: 'The chosen completed answer.',
  created_at: stamp,
  citations: [],
  finish_reason: null,
};
const earlier = {
  ...selected,
  id: earlierId,
  content: 'Another completed answer.',
  created_at: '2026-12-11T17:59:00Z',
};
const cancelled = {
  ...selected,
  id: laterId,
  content: 'A cancelled candidate.',
  created_at: '2026-12-11T18:01:00Z',
  finish_reason: 'cancelled',
};

function json(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

type Override = (
  url: URL,
  path: string,
  init?: RequestInit,
) => Response | Promise<Response> | undefined;

function fixture(override?: Override) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = new URL(String(input), 'https://fixture.test');
    const path = url.pathname.replace(/^\/api\/v1/, '');
    const response = override?.(url, path, init);
    if (response) return response;
    if (path === '/auth/me')
      return json({
        id: sourceId,
        email: 'fixture@example.test',
        roles: ['member'],
        tenant_id: sourceId,
      });
    if (path === '/models')
      return json({
        items: [
          { id: source.model, label: 'Fixture', provider: 'test', tier: 'fast', is_default: true },
        ],
      });
    if (path === '/chat/sessions') return json({ items: [source], next_cursor: null });
    if (path === sourceApi) return json(source);
    if (path === forkApi) return json(fork);
    if (path === `${sourceApi}/messages`)
      return json({ items: [selected, cancelled], next_cursor: null });
    if (path === `${forkApi}/messages`)
      return json({
        items: [{ ...selected, id: earlierId, session_id: forkId }],
        next_cursor: null,
      });
    if (path === forkTarget && init?.method === 'POST') return json(fork, 201);
    return json({ items: [] });
  });
}

function LocationProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <span data-testid="current-location">{location.pathname + location.search}</span>
      <button type="button" onClick={() => navigate(-1)}>
        Browser back
      </button>
    </>
  );
}

function mount(path: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 5_000 } },
  });
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={client}>
      <PrincipalLifecycle>
        <TooltipProvider>
          <MemoryRouter
            initialEntries={[path]}
            future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
          >
            <Routes>
              <Route path="/c/:sessionId" element={<App />} />
              <Route path="/chat" element={<App />} />
            </Routes>
            <LocationProbe />
          </MemoryRouter>
        </TooltipProvider>
      </PrincipalLifecycle>
    </QueryClientProvider>,
  );
  return user;
}

beforeEach(() => {
  setAccessToken('fixture-user');
  useChatStore.setState({ activeSessionId: null, activeStreamId: null, viewer: null, panel: null });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  clearAccessToken();
});

describe('Fork a completed answer', () => {
  it('confirms one fork, leaves stopped turns ineligible, and opens the separate chat', async () => {
    let complete: (value: Response) => void = () => {};
    const pending = new Promise<Response>((resolve) => {
      complete = resolve;
    });
    const submit = vi.fn();
    fixture((_, path, init) => {
      if (path !== forkTarget) return;
      submit(init);
      return pending;
    });
    const user = mount(sourcePath);
    const action = await screen.findByRole('button', { name: 'Fork from here, answer 1' });
    expect(screen.getAllByRole('button', { name: /fork from here/i })).toHaveLength(1);
    action.focus();
    await user.keyboard('{Enter}');
    let dialog = screen.getByRole('alertdialog', { name: 'Fork from this answer?' });
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(action).toHaveFocus();
    expect(submit).not.toHaveBeenCalled();
    await user.keyboard('{Enter}');
    dialog = screen.getByRole('alertdialog', { name: 'Fork from this answer?' });
    await user.dblClick(within(dialog).getByRole('button', { name: 'Create fork' }));
    expect(submit).toHaveBeenCalledTimes(1);
    expect(submit).toHaveBeenCalledWith(
      expect.objectContaining({ method: 'POST', body: undefined }),
    );
    await act(async () => complete(json(fork, 201)));
    await waitFor(() => expect(screen.getByTestId('current-location')).toHaveTextContent(forkPath));
    expect(await screen.findByRole('link', { name: 'Go to original answer' })).toHaveAttribute(
      'href',
      originPath,
    );
  });

  it('follows the origin cursor, focuses the exact answer once, and goes back to the fork', async () => {
    const cursor = 'synthetic-next-page';
    const history = vi.fn();
    fixture((url, path) => {
      if (path !== `${sourceApi}/messages`) return;
      const next = url.searchParams.get('cursor');
      history(next);
      return next === cursor
        ? json({ items: [selected, cancelled], next_cursor: null })
        : json({ items: [earlier], next_cursor: cursor });
    });
    const user = mount(forkPath);
    await user.click(await screen.findByRole('link', { name: 'Go to original answer' }));
    await waitFor(() =>
      expect(screen.getByTestId('current-location')).toHaveTextContent(originPath),
    );
    const answer = await screen.findByRole('article', { name: 'Answer 2' });
    expect(within(answer).getByText(selected.content)).toBeVisible();
    await waitFor(() => expect(answer).toHaveFocus());
    expect(history.mock.calls).toEqual([[null], [cursor]]);
    await user.click(screen.getByRole('button', { name: 'Browser back' }));
    await waitFor(() => expect(screen.getByTestId('current-location')).toHaveTextContent(forkPath));
    expect(await screen.findByRole('link', { name: 'Go to original answer' })).toBeVisible();
  });

  it('reports an unavailable origin without jumping to another answer', async () => {
    fixture((_, path) => {
      if (path === `${sourceApi}/messages`) return json({ items: [earlier], next_cursor: null });
    });
    mount(originPath);
    expect(await screen.findByText('The original answer is unavailable.')).toBeVisible();
    expect(screen.getByRole('article', { name: 'Answer 1' })).not.toHaveFocus();
  });

  it('withholds the origin link until the current history is authorized', async () => {
    let resolveHistory: (response: Response) => void = () => {};
    const delayedHistory = new Promise<Response>((resolve) => {
      resolveHistory = resolve;
    });
    fixture((_, path) => {
      if (path === `${forkApi}/messages`) return delayedHistory;
    });
    mount(forkPath);
    await screen.findByRole('button', { name: 'Open conversation context' });
    expect(screen.queryByRole('link', { name: 'Go to original answer' })).toBeNull();
    await act(async () => resolveHistory(json({ status: 404, title: 'Not found' }, 404)));
    expect(await screen.findByText("This chat isn't available.")).toBeVisible();
    expect(screen.queryByRole('link', { name: 'Go to original answer' })).toBeNull();
  });

  it('withholds a cached original answer while checking access on return', async () => {
    let privateNow = false;
    let resolveCheck: (value: Response) => void = () => {};
    const permissionCheck = new Promise<Response>((resolve) => {
      resolveCheck = resolve;
    });
    fixture((_, path) => {
      if (privateNow && path === `${sourceApi}/messages`) return permissionCheck;
    });
    const user = mount(sourcePath);
    await user.click(
      await screen.findByRole('button', { name: 'Fork from here, answer 1' }, { timeout: 5000 }),
    );
    await user.click(screen.getByRole('button', { name: 'Create fork' }));
    const link = await screen.findByRole('link', { name: 'Go to original answer' });
    privateNow = true;
    await user.click(link);
    await waitFor(() =>
      expect(screen.getByTestId('current-location')).toHaveTextContent(originPath),
    );
    expect(screen.queryByText(selected.content)).not.toBeInTheDocument();
    await act(async () => resolveCheck(json({ status: 404, title: 'Not found' }, 404)));
    expect(await screen.findByText('The original answer is unavailable.')).toBeVisible();
  });

  it('handles an unsafe prefix without displaying server detail or navigating', async () => {
    fixture((_, path) => {
      if (path === forkTarget)
        return json({ status: 409, title: 'Conflict', detail: 'Synthetic private sentinel' }, 409);
    });
    const user = mount(sourcePath);
    await user.click(await screen.findByRole('button', { name: 'Fork from here, answer 1' }));
    const dialog = screen.getByRole('alertdialog', { name: 'Fork from this answer?' });
    await user.click(within(dialog).getByRole('button', { name: 'Create fork' }));
    expect(
      await within(dialog).findByText(
        'This answer cannot be forked. Choose another completed answer.',
      ),
    ).toBeVisible();
    expect(within(dialog).queryByText(/synthetic private sentinel/i)).not.toBeInTheDocument();
    expect(screen.getByTestId('current-location')).toHaveTextContent(sourcePath);
  });

  it('can fork a completed clarification with a structured question', async () => {
    fixture((_, path) => {
      if (path !== `${sourceApi}/messages`) return;
      return json({
        items: [
          {
            ...selected,
            content: '',
            finish_reason: 'ask_user',
            question: {
              question: 'Which report?',
              options: [{ label: 'Sales' }, { label: 'Delivery' }],
              allow_free_text: true,
            },
          },
        ],
      });
    });
    const user = mount(sourcePath);
    await user.click(await screen.findByRole('button', { name: 'Fork from here, answer 1' }));
    await user.click(screen.getByRole('button', { name: 'Create fork' }));
    expect(await screen.findByRole('link', { name: 'Go to original answer' })).toBeVisible();
  });

  it('withholds a cached orphaned fork and its continuation while reopening it', async () => {
    const copied = {
      ...selected,
      id: earlierId,
      session_id: forkId,
      content: 'Private copied prefix.',
    };
    const later = { ...copied, id: laterId, content: 'Private copied continuation.' };
    let revoked = false;
    let verify: (value: Response) => void = () => {};
    const recheck = new Promise<Response>((resolve) => {
      verify = resolve;
    });
    fixture((url, path) => {
      if (path === forkApi) return json({ ...fork, fork_origin: null });
      if (path !== `${forkApi}/messages`) return;
      if (revoked) return recheck;
      return url.searchParams.has('cursor')
        ? json({ items: [later], next_cursor: null })
        : json({ items: [copied], next_cursor: 'copied-cursor' });
    });
    const user = mount(forkPath);
    expect(await screen.findByText(copied.content)).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Load more history' }));
    expect(await screen.findByText(later.content)).toBeVisible();
    await user.click(screen.getByRole('button', { name: source.title }));
    await waitFor(() =>
      expect(screen.getByTestId('current-location')).toHaveTextContent(sourcePath),
    );
    revoked = true;
    await user.click(screen.getByRole('button', { name: 'Browser back' }));
    await waitFor(() => expect(screen.getByTestId('current-location')).toHaveTextContent(forkPath));
    for (const marker of [copied.content, later.content])
      expect(screen.queryByText(marker)).not.toBeInTheDocument();
    await act(async () => verify(json({ status: 404, title: 'Not found' }, 404)));
    expect(await screen.findByText("This chat isn't available.")).toBeVisible();
    for (const marker of [copied.content, later.content])
      expect(screen.queryByText(marker)).not.toBeInTheDocument();
  });

  it('aborts the old account fork and ignores a late success', async () => {
    let complete: (value: Response) => void = () => {};
    let signal: AbortSignal | null | undefined;
    const pending = new Promise<Response>((resolve) => {
      complete = resolve;
    });
    fixture((_, path, init) => {
      if (path !== forkTarget) return;
      signal = init?.signal;
      return pending;
    });
    const user = mount(sourcePath);
    await user.click(await screen.findByRole('button', { name: 'Fork from here, answer 1' }));
    const dialog = screen.getByRole('alertdialog', { name: 'Fork from this answer?' });
    await user.click(within(dialog).getByRole('button', { name: 'Create fork' }));
    await waitFor(() => expect(signal).toBeDefined());
    act(() => {
      clearAccessToken();
      setAccessToken('another-account');
    });
    expect(signal?.aborted).toBe(true);
    await act(async () => complete(json(fork, 201)));
    expect(screen.getByTestId('current-location')).toHaveTextContent(sourcePath);
    expect(
      screen.queryByRole('alertdialog', { name: 'Fork from this answer?' }),
    ).not.toBeInTheDocument();
  });
});

/**
 * #380 — the open chat session lives in the URL (`/c/:sessionId`), so a reload
 * (or a bookmark / shared link) reopens the same conversation instead of the
 * empty state. A missing or foreign session (the server's non-disclosing 404,
 * INV-1/INV-2) falls back to the empty state with a message that does not say
 * which of the two it was.
 *
 * Mounts the real chat route element (`App`) under the same two paths the chat
 * feature contributes (`/chat` and `/c/:sessionId`), against a mocked fetch.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { TooltipProvider } from '@/components/Tooltip';
import { clearAccessToken, setAccessToken } from '@/api';
import { useChatStore } from '@/features/chat';
import { renderWithQuery } from '@/test/renderWithQuery';
import { route as chatRoute, routes as chatRoutes } from '@/features/chat/route';
import { App } from './App';

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const SESSION = {
  id: 'sess-1',
  title: 'Q4 revenue',
  model: 'frontier/opus',
  owner_id: 'u1',
  message_count: 2,
  created_at: '2026-06-18T00:00:00Z',
  updated_at: '2026-06-18T00:00:00Z',
  effective_scope: null,
};
const OTHER = { ...SESSION, id: 'sess-2', title: 'Hiring plan' };
const MESSAGES = {
  items: [
    {
      id: 'um-1',
      session_id: 'sess-1',
      role: 'user',
      content: 'What was Q4 revenue?',
      citations: [],
      created_at: '2026-06-18T00:01:00Z',
    },
  ],
  next_cursor: null,
};
const NOT_FOUND = {
  type: 'about:blank',
  title: 'Not Found',
  status: 404,
  detail: 'Chat session not found.',
};

function installFetch() {
  return vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
    const url = typeof input === 'string' ? input : ((input as Request).url ?? String(input));
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.includes('/models')) {
      return Promise.resolve(
        json({
          items: [
            {
              id: 'frontier/opus',
              label: 'Opus',
              provider: 'anthropic',
              tier: 'frontier',
              is_default: true,
            },
          ],
        }),
      );
    }
    if (url.endsWith('/chat/sessions') && method === 'GET') {
      return Promise.resolve(json({ items: [SESSION, OTHER], next_cursor: null }));
    }
    const known = /\/chat\/sessions\/(sess-1|sess-2)(\/|$|\?)/.exec(url);
    if (/\/chat\/sessions\/[^/]+/.test(url) && !known) {
      // Missing and foreign sessions are indistinguishable on the wire.
      return Promise.resolve(json(NOT_FOUND, 404));
    }
    if (url.includes('/messages') && method === 'GET') {
      return Promise.resolve(json(url.includes('sess-1') ? MESSAGES : { items: [] }));
    }
    if (method === 'DELETE') return Promise.resolve(new Response(null, { status: 204 }));
    if (/\/chat\/sessions\/[^/?]+$/.test(url) && method === 'GET') {
      return Promise.resolve(json(url.endsWith('sess-2') ? OTHER : SESSION));
    }
    return Promise.resolve(json({ items: [], next_cursor: null }));
  });
}

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{location.pathname}</div>;
}

function renderAt(path: string) {
  return renderWithQuery(
    <TooltipProvider>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/chat" element={<App />} />
          <Route path="/c/:sessionId" element={<App />} />
          <Route path="/documents" element={<div>documents screen</div>} />
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </TooltipProvider>,
  );
}

beforeEach(() => {
  setAccessToken('jwt');
  useChatStore.setState({
    activeSessionId: null,
    activeStreamId: null,
    pendingModel: null,
    viewer: null,
    panel: null,
  });
});
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('chat session URL routing (#380)', () => {
  it('the chat feature contributes both the index and the /c/:sessionId route', () => {
    expect(chatRoute.path).toBe('/chat');
    expect(chatRoutes.map((r) => r.path)).toEqual(['/c/:sessionId']);
  });

  it('a reload of /c/:sessionId reopens that conversation, not the empty state', async () => {
    installFetch();
    renderAt('/c/sess-1');

    expect(await screen.findByText('What was Q4 revenue?')).toBeInTheDocument();
    expect(screen.getByLabelText('Message')).toBeInTheDocument();
    expect(screen.queryByText(/ask across your work/i)).not.toBeInTheDocument();
    expect(useChatStore.getState().activeSessionId).toBe('sess-1');
  });

  it('selecting a chat from the sidebar puts its id in the URL', async () => {
    installFetch();
    const user = userEvent.setup();
    renderAt('/chat');

    expect(await screen.findByText(/ask across your work/i)).toBeInTheDocument();
    await user.click(await screen.findByRole('button', { name: 'Hiring plan' }));

    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/c/sess-2'));
    expect(useChatStore.getState().activeSessionId).toBe('sess-2');
  });

  it('returning to /chat restores the chat that was open (SPA navigation away and back)', async () => {
    installFetch();
    useChatStore.setState({ activeSessionId: 'sess-1' });
    renderAt('/chat');

    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/c/sess-1'));
    expect(await screen.findByText('What was Q4 revenue?')).toBeInTheDocument();
  });

  it('a missing or foreign session falls back to the empty state with a non-disclosing message', async () => {
    installFetch();
    renderAt('/c/not-mine');

    const notice = await screen.findByRole('status');
    expect(notice).toHaveTextContent(/this chat isn.t available/i);
    // The copy must not reveal whether the chat exists for someone else.
    expect(notice.textContent ?? '').not.toMatch(/another user|permission|forbidden|owner/i);
    expect(screen.queryByLabelText('Message')).not.toBeInTheDocument();
    expect(screen.getByText(/ask across your work/i)).toBeInTheDocument();
    // The dead id is not remembered, so `/chat` will not bounce back to it.
    expect(useChatStore.getState().activeSessionId).toBeNull();
  });

  it('deleting the open chat returns the URL to /chat', async () => {
    installFetch();
    const user = userEvent.setup();
    renderAt('/c/sess-1');

    await screen.findByText('What was Q4 revenue?');
    await user.click(screen.getByRole('button', { name: 'Delete Q4 revenue' }));
    await user.click(screen.getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent(/^\/chat$/));
    expect(useChatStore.getState().activeSessionId).toBeNull();
    expect(screen.getByText(/ask across your work/i)).toBeInTheDocument();
  });

  it('picking another chat from the not-available state opens it', async () => {
    installFetch();
    const user = userEvent.setup();
    renderAt('/c/not-mine');

    await screen.findByRole('status');
    await user.click(await screen.findByRole('button', { name: 'Q4 revenue' }));
    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/c/sess-1'));
    expect(await screen.findByText('What was Q4 revenue?')).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });
});

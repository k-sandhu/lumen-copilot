/**
 * Regression & negative isolation test for Issue #903:
 * When User A has an active chat session open (`/c/:sessionId`), logs out, and
 * User B signs in on the same browser tab, User B must NEVER be routed to User
 * A's chat session id (URL, Zustand store, and sessionStorage are all cleared
 * at the principal boundary, and User B never issues a session read for User
 * A's id).
 */
import { useCallback, useMemo } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {
  Link,
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useParams,
} from 'react-router-dom';
import { clearAccessToken, setAccessToken } from '@/api';
import { TooltipProvider } from '@/components/Tooltip';
import { CurrentUserMenu, RouteGuard, useAuthStore } from '@/features/auth';
import { PRINCIPAL_SCOPED_PREFIX } from '@/lib/principalScopedState';
import { renderWithQuery } from '@/test/renderWithQuery';
import { ChatView } from './components/ChatView';
import { CHAT_DRAFTS_STORAGE_KEY, useChatStore } from './model/chatStore';
import { CHAT_WORKSPACE_PATH, chatSessionPath, type SessionRoute } from './model/sessionRoute';

const DRAFTS_STORAGE_KEY = `${PRINCIPAL_SCOPED_PREFIX}${CHAT_DRAFTS_STORAGE_KEY}`;
const USER_A_SESSION_ID = 'sess-user-a-private';

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function RoutedChatScreen() {
  const { sessionId } = useParams<{ sessionId?: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const goToSession = useCallback<SessionRoute['navigate']>(
    (id, options) => navigate(id === null ? CHAT_WORKSPACE_PATH : chatSessionPath(id), options),
    [navigate],
  );
  const sessionRoute = useMemo<SessionRoute>(
    () => ({
      sessionId: sessionId ?? null,
      answerId: sessionId
        ? (new URLSearchParams(location.search).get('answer') ?? undefined)
        : undefined,
      visitKey: location.key,
      navigate: goToSession,
    }),
    [sessionId, location.key, location.search, goToSession],
  );

  return <ChatView sessionRoute={sessionRoute} />;
}

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{`${location.pathname}${location.search}`}</div>;
}

beforeEach(() => {
  clearAccessToken();
  useAuthStore.setState({ status: 'unknown' });
  useChatStore.setState({
    activeSessionId: null,
    activeStreamId: null,
    pendingModel: null,
    viewer: null,
    panel: null,
    drafts: {},
  });
  sessionStorage.clear();
});

afterEach(() => {
  clearAccessToken();
  useAuthStore.setState({ status: 'unknown' });
  sessionStorage.clear();
  vi.restoreAllMocks();
});

describe('active chat isolation across logout and next-user login (#903)', () => {
  it('never routes User B to User A’s active chat after logout and login on the same tab', async () => {
    const user = userEvent.setup();
    const seenRequests: Array<{ path: string; auth: string | null }> = [];

    vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
      const url = typeof input === 'string' ? input : ((input as Request).url ?? String(input));
      const path = new URL(url, window.location.origin).pathname;
      const auth = new Headers(init?.headers).get('Authorization');
      seenRequests.push({ path, auth });

      if (path.endsWith('/auth/logout'))
        return Promise.resolve(new Response(null, { status: 204 }));
      if (path.endsWith('/auth/refresh')) {
        return Promise.resolve(
          json({ access_token: 'jwt-user-a', token_type: 'bearer', expires_in: 900 }),
        );
      }
      if (path.endsWith('/auth/login')) {
        return Promise.resolve(
          json({ access_token: 'jwt-user-b', token_type: 'bearer', expires_in: 900 }),
        );
      }
      if (path.endsWith('/auth/me')) {
        const isUserB = auth === 'Bearer jwt-user-b';
        return Promise.resolve(
          json({
            id: isUserB ? 'user-b-id' : 'user-a-id',
            tenant_id: isUserB ? 'tenant-b' : 'tenant-a',
            tenant_name: isUserB ? 'Beta Corp' : 'Alpha Corp',
            email: isUserB ? 'user-b@example.test' : 'user-a@example.test',
            roles: ['member'],
            created_at: '2026-06-18T00:00:00Z',
          }),
        );
      }
      if (path.endsWith('/models')) {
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
      if (path.endsWith('/chat/sessions')) {
        if (auth === 'Bearer jwt-user-b') {
          return Promise.resolve(json({ items: [], next_cursor: null }));
        }
        return Promise.resolve(
          json({
            items: [
              {
                id: USER_A_SESSION_ID,
                title: 'User A private Q4 plan',
                model: 'frontier/opus',
                owner_id: 'user-a-id',
                message_count: 1,
                created_at: '2026-06-18T00:00:00Z',
                updated_at: '2026-06-18T00:00:00Z',
                effective_scope: null,
              },
            ],
            next_cursor: null,
          }),
        );
      }
      if (path.includes(`/chat/sessions/${USER_A_SESSION_ID}`)) {
        if (auth === 'Bearer jwt-user-b') {
          return Promise.resolve(
            json({ type: 'about:blank', title: 'Not Found', status: 404 }, 404),
          );
        }
        if (path.endsWith('/messages')) {
          return Promise.resolve(
            json({
              items: [
                {
                  id: 'msg-a-1',
                  session_id: USER_A_SESSION_ID,
                  role: 'user',
                  content: 'User A confidential prompt',
                  citations: [],
                  created_at: '2026-06-18T00:01:00Z',
                },
              ],
              next_cursor: null,
            }),
          );
        }
        return Promise.resolve(
          json({
            id: USER_A_SESSION_ID,
            title: 'User A private Q4 plan',
            model: 'frontier/opus',
            owner_id: 'user-a-id',
            message_count: 1,
            created_at: '2026-06-18T00:00:00Z',
            updated_at: '2026-06-18T00:00:00Z',
            effective_scope: null,
          }),
        );
      }
      return Promise.resolve(json({ items: [], next_cursor: null }));
    });

    setAccessToken('jwt-user-a', 'login');
    useAuthStore.setState({ status: 'authenticated' });

    renderWithQuery(
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={[`/c/${USER_A_SESSION_ID}`]}>
          <RouteGuard>
            <header>
              <Link to="/chat">Open Assistant</Link>
              <CurrentUserMenu />
            </header>
            <Routes>
              <Route path="/" element={<div>home landing</div>} />
              <Route path="/chat" element={<RoutedChatScreen />} />
              <Route path="/c/:sessionId" element={<RoutedChatScreen />} />
            </Routes>
          </RouteGuard>
          <LocationProbe />
        </MemoryRouter>
      </TooltipProvider>,
    );

    // 1. User A is actively viewing their private conversation and has a persisted draft.
    expect(await screen.findByText('User A confidential prompt')).toBeInTheDocument();
    expect(useChatStore.getState().activeSessionId).toBe(USER_A_SESSION_ID);
    const composer = screen.getByLabelText('Message');
    await user.type(composer, 'User A unsent secret');
    expect(sessionStorage.getItem(DRAFTS_STORAGE_KEY)).toContain('User A unsent secret');

    // 2. User A logs out.
    await user.click(screen.getByRole('button', { name: /sign out/i }));

    await waitFor(() =>
      expect(screen.getByRole('button', { name: /sign in/i })).toBeInTheDocument(),
    );
    expect(screen.getByTestId('location')).toHaveTextContent(/^\/$/);
    expect(useChatStore.getState().activeSessionId).toBeNull();
    expect(useChatStore.getState().drafts).toEqual({});
    expect(sessionStorage.getItem(DRAFTS_STORAGE_KEY)).toBeNull();

    // 3. User B logs in on the same browser tab.
    await user.type(screen.getByLabelText(/email/i), 'user-b@example.test');
    await user.type(screen.getByLabelText(/^password$/i), 'user-b-password');
    await user.click(screen.getByRole('button', { name: /sign in/i }));

    expect(await screen.findByText('home landing')).toBeInTheDocument();
    expect(screen.getByTestId('location')).toHaveTextContent(/^\/$/);
    expect(useChatStore.getState().activeSessionId).toBeNull();

    // 4. When User B opens Assistant (/chat), it stays at /chat empty state — never bounces to User A's chat.
    await user.click(screen.getByRole('link', { name: 'Open Assistant' }));

    expect(await screen.findByText(/ask across your work/i)).toBeInTheDocument();
    expect(screen.getByTestId('location')).toHaveTextContent(/^\/chat$/);
    expect(screen.queryByText(/this chat isn.t available/i)).not.toBeInTheDocument();
    expect(screen.queryByText('User A confidential prompt')).not.toBeInTheDocument();
    expect(useChatStore.getState().activeSessionId).toBeNull();

    // Negative assertion: User B never requested User A's session id.
    const userBForeignReads = seenRequests.filter(
      ({ path, auth }) => auth === 'Bearer jwt-user-b' && path.includes(USER_A_SESSION_ID),
    );
    expect(userBForeignReads).toEqual([]);
  });
});

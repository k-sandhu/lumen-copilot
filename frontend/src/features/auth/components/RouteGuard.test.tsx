/**
 * RouteGuard (AC-3): unauthenticated users see the login screen; authenticated
 * users see the app shell (children). While the session is bootstrapping
 * (silent refresh in flight) it shows a loading state — never a login flash.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { PRINCIPAL_SCOPED_PREFIX, registerPrincipalScopedReset } from '@/lib/principalScopedState';
import { renderWithQuery } from '@/test/renderWithQuery';
import { RouteGuard } from './RouteGuard';
import { CurrentUserMenu } from './CurrentUserMenu';
import { useAuthStore } from '../model/authStore';
import { resetBootstrapForTests } from '../model/useBootstrapSession';
import { clearAccessToken, setAccessToken } from '@/api';

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{`${location.pathname}${location.search}`}</div>;
}

function tokenResponse(): Response {
  return new Response(
    JSON.stringify({ access_token: 'jwt', token_type: 'bearer', expires_in: 900 }),
    { status: 200, headers: { 'Content-Type': 'application/json' } },
  );
}

function unauthorized(): Response {
  return new Response(JSON.stringify({ type: 'about:blank', title: 'x', status: 401 }), {
    status: 401,
    headers: { 'Content-Type': 'application/problem+json' },
  });
}

beforeEach(() => {
  clearAccessToken();
  useAuthStore.setState({ status: 'unknown' });
  resetBootstrapForTests();
});
afterEach(() => vi.restoreAllMocks());

describe('RouteGuard', () => {
  it('shows a loading state while bootstrapping (no login flash) (AC-3)', () => {
    // Pending refresh — never resolves during this assertion.
    vi.spyOn(globalThis, 'fetch').mockReturnValue(new Promise<Response>(() => {}));
    renderWithQuery(
      <RouteGuard>
        <div>protected shell</div>
      </RouteGuard>,
    );
    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.queryByText('protected shell')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /sign in/i })).not.toBeInTheDocument();
  });

  it('routes unauthenticated users to the login screen (AC-3)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(unauthorized());
    renderWithQuery(
      <RouteGuard>
        <div>protected shell</div>
      </RouteGuard>,
    );
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /sign in/i })).toBeInTheDocument(),
    );
    // Verifies the lazy LoginScreen + SecretInput subtree rendered completely (#914).
    expect(screen.getByLabelText(/email/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/^password$/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /show password/i })).toBeInTheDocument();
    expect(screen.queryByText('protected shell')).not.toBeInTheDocument();
  });

  it('renders the app shell once authenticated (AC-3)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(tokenResponse());
    renderWithQuery(
      <RouteGuard>
        <div>protected shell</div>
      </RouteGuard>,
    );
    await waitFor(() => expect(screen.getByText('protected shell')).toBeInTheDocument());
  });

  it('clears a /c/:sessionId URL on logout so the next user on the same tab lands on Home (#903)', async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
      const url = String(input);
      if (url.includes('/auth/refresh')) return Promise.resolve(tokenResponse());
      if (url.includes('/auth/logout')) return Promise.resolve(new Response(null, { status: 204 }));
      if (url.includes('/auth/login')) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: 'jwt-user-b', token_type: 'bearer', expires_in: 900 }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        );
      }
      if (url.includes('/auth/me')) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              id: 'user-a',
              tenant_id: 'tenant-1',
              tenant_name: 'Acme',
              email: 'user-a@example.test',
              roles: ['member'],
              created_at: '2026-06-18T00:00:00Z',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        );
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    setAccessToken('jwt-user-a', 'login');
    useAuthStore.setState({ status: 'authenticated' });

    renderWithQuery(
      <MemoryRouter initialEntries={['/c/user-a-session?answer=msg-a']}>
        <RouteGuard>
          <CurrentUserMenu />
          <Routes>
            <Route path="/" element={<div>home screen</div>} />
            <Route path="/c/:sessionId" element={<div>user a conversation</div>} />
          </Routes>
        </RouteGuard>
        <LocationProbe />
      </MemoryRouter>,
    );

    expect(screen.getByText('user a conversation')).toBeInTheDocument();
    expect(screen.getByTestId('location')).toHaveTextContent('/c/user-a-session?answer=msg-a');

    await user.click(screen.getByRole('button', { name: /sign out/i }));

    await waitFor(() =>
      expect(screen.getByRole('button', { name: /sign in/i })).toBeInTheDocument(),
    );
    expect(screen.getByTestId('location')).toHaveTextContent(/^\/$/);

    await user.type(screen.getByLabelText(/email/i), 'user-b@example.test');
    await user.type(screen.getByLabelText(/^password$/i), 'user-b-password');
    await user.click(screen.getByRole('button', { name: /sign in/i }));

    expect(await screen.findByText('home screen')).toBeInTheDocument();
    expect(screen.queryByText('user a conversation')).not.toBeInTheDocument();
    expect(screen.getByTestId('location')).toHaveTextContent(/^\/$/);
  });

  it('scrubs /c/:sessionId and principal storage after a failed boot refresh before User B signs in (#903)', async () => {
    const user = userEvent.setup();
    const reset = vi.fn();
    const unregister = registerPrincipalScopedReset(reset);
    const storageKey = `${PRINCIPAL_SCOPED_PREFIX}chat-drafts`;
    sessionStorage.setItem(
      storageKey,
      JSON.stringify({ state: { drafts: { 'sess-a': 'draft' } } }),
    );

    vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
      const url = String(input);
      if (url.includes('/auth/refresh')) return Promise.resolve(unauthorized());
      if (url.includes('/auth/login')) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ access_token: 'jwt-user-b', token_type: 'bearer', expires_in: 900 }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        );
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    try {
      renderWithQuery(
        <MemoryRouter initialEntries={['/c/user-a-session?answer=msg-a']}>
          <RouteGuard>
            <Routes>
              <Route path="/" element={<div>home screen</div>} />
              <Route path="/c/:sessionId" element={<div>user a conversation</div>} />
            </Routes>
          </RouteGuard>
          <LocationProbe />
        </MemoryRouter>,
      );

      await waitFor(() =>
        expect(screen.getByRole('button', { name: /sign in/i })).toBeInTheDocument(),
      );
      expect(screen.getByTestId('location')).toHaveTextContent(/^\/$/);
      expect(sessionStorage.getItem(storageKey)).toBeNull();
      expect(reset).toHaveBeenCalled();

      await user.type(screen.getByLabelText(/email/i), 'user-b@example.test');
      await user.type(screen.getByLabelText(/^password$/i), 'user-b-password');
      await user.click(screen.getByRole('button', { name: /sign in/i }));

      expect(await screen.findByText('home screen')).toBeInTheDocument();
      expect(screen.queryByText('user a conversation')).not.toBeInTheDocument();
      expect(screen.getByTestId('location')).toHaveTextContent(/^\/$/);
    } finally {
      unregister();
      sessionStorage.clear();
    }
  });

  it('preserves /c/:sessionId on reload when silent refresh succeeds for the same user (#380)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(tokenResponse());

    renderWithQuery(
      <MemoryRouter initialEntries={['/c/my-session']}>
        <RouteGuard>
          <Routes>
            <Route path="/" element={<div>home screen</div>} />
            <Route path="/c/:sessionId" element={<div>reopened conversation</div>} />
          </Routes>
        </RouteGuard>
        <LocationProbe />
      </MemoryRouter>,
    );

    expect(await screen.findByText('reopened conversation')).toBeInTheDocument();
    expect(screen.getByTestId('location')).toHaveTextContent('/c/my-session');
  });

  it('clears /c/:sessionId on a direct principal switch while authenticated (#903)', () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(tokenResponse());
    setAccessToken('jwt-user-a', 'login');
    useAuthStore.setState({ status: 'authenticated' });

    renderWithQuery(
      <MemoryRouter initialEntries={['/c/user-a-session']}>
        <RouteGuard>
          <Routes>
            <Route path="/" element={<div>home screen</div>} />
            <Route path="/c/:sessionId" element={<div>user a conversation</div>} />
          </Routes>
        </RouteGuard>
        <LocationProbe />
      </MemoryRouter>,
    );

    expect(screen.getByText('user a conversation')).toBeInTheDocument();

    act(() => setAccessToken('jwt-user-b', 'login'));

    expect(screen.getByText('home screen')).toBeInTheDocument();
    expect(screen.getByTestId('location')).toHaveTextContent(/^\/$/);
  });
});

/**
 * Wrong-role gating for `/audit` (#363, INV-5). A member who deep-links to the
 * audit route gets ONE accessible forbidden state: no audit KPIs, filters,
 * export, or pagination are mounted and NO audit request is sent. While the
 * principal is still loading, nothing privileged renders either. Admin and
 * security keep the full screen. The backend 403 remains the real enforcement
 * (the panel's own 403 state is still there for a role revoked mid-session).
 */
import { describe, it, expect, beforeEach, afterEach, vi, type MockInstance } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { setAccessToken, clearAccessToken } from '@/api';
import { useAuthStore } from '@/features/auth';
import { AuditPage } from './AuditPage';

function me(roles: string[]) {
  return {
    id: 'u1',
    email: 'pat@acme.test',
    tenant_id: 't1',
    tenant_name: 'Acme',
    roles,
    created_at: '2026-06-18T00:00:00Z',
  };
}

const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

let fetchSpy: MockInstance<typeof fetch>;
let meReply: () => Promise<Response>;

function auditCalls(): string[] {
  return fetchSpy.mock.calls
    .map((c) => String(c[0] instanceof Request ? c[0].url : c[0]))
    .filter((u) => /\/audit(\?|$)/.test(u));
}

function renderPage(path = '/audit') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: 0 } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <AuditPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  setAccessToken('jwt');
  useAuthStore.setState({ status: 'authenticated' });
  meReply = () => Promise.resolve(json(me(['member'])));
  fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes('/auth/me')) return meReply();
    if (url.includes('/auth/refresh'))
      return Promise.resolve(json({ access_token: 'jwt', token_type: 'bearer', expires_in: 900 }));
    if (/\/audit(\?|$)/.test(url)) return Promise.resolve(json({ items: [], next_cursor: null }));
    return Promise.resolve(json({}, 404));
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  clearAccessToken();
});

function expectNoAuditChrome(): void {
  expect(screen.queryByRole('button', { name: /export/i })).toBeNull();
  expect(screen.queryByRole('navigation', { name: /audit pagination/i })).toBeNull();
  expect(screen.queryByRole('button', { name: /apply/i })).toBeNull();
  expect(screen.queryByText(/append-only ledger/i)).toBeNull();
}

describe('AuditPage role gate (#363)', () => {
  it('renders one forbidden state for a member and sends no audit request', async () => {
    renderPage('/audit?actor=someone%40acme.test&event_type=permission.denied');
    const heading = await screen.findByRole('heading', {
      level: 1,
      name: /you don.t have access to the audit log/i,
    });
    expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1);
    await waitFor(() => expect(heading).toHaveFocus());
    expect(screen.getByRole('link', { name: /back to assistant/i })).toHaveAttribute(
      'href',
      '/chat',
    );
    expectNoAuditChrome();
    // The deep-link filters are never echoed into the wrong-role UI.
    expect(screen.queryByText(/someone@acme\.test/)).toBeNull();
    expect(auditCalls()).toEqual([]);
  });

  it('shows no audit chrome and sends no audit request while the principal loads', async () => {
    let resolveMe: (r: Response) => void = () => {};
    meReply = () =>
      new Promise<Response>((resolve) => {
        resolveMe = resolve;
      });
    renderPage();
    expect(await screen.findByRole('status')).toHaveTextContent(/checking access/i);
    expectNoAuditChrome();
    expect(auditCalls()).toEqual([]);
    resolveMe(json(me(['member'])));
    await screen.findByRole('heading', { name: /you don.t have access/i });
    expect(auditCalls()).toEqual([]);
  });

  it('fails closed with a retry when the principal cannot be loaded', async () => {
    meReply = () => Promise.resolve(json({ title: 'boom' }, 500));
    renderPage();
    expect(await screen.findByRole('alert')).toHaveTextContent(/couldn.t verify your access/i);
    expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument();
    expectNoAuditChrome();
    expect(auditCalls()).toEqual([]);
  });

  it.each([['admin'], ['security']])('keeps the full audit screen for %s', async (role) => {
    meReply = () => Promise.resolve(json(me([role])));
    renderPage();
    expect(await screen.findByRole('button', { name: /export csv/i })).toBeInTheDocument();
    expect(screen.getByRole('navigation', { name: /audit pagination/i })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: /you don.t have access/i })).toBeNull();
    await waitFor(() => expect(auditCalls().length).toBeGreaterThan(0));
  });
});

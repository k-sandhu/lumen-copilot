/**
 * TopBar run-inbox bell (#595). The bell used to be a focusable, announced button
 * with no handler. It is now a real link to the existing Run Inbox (`/runs/inbox`)
 * with an accessible, capped unread count sourced from the owner-scoped
 * run-deliveries API. Covers: mouse + keyboard navigation, zero / unread / capped /
 * loading / error labels, that opening never marks anything read, and the active
 * state on the inbox route. A full notification center stays out of scope (#298).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Routes, Route, useLocation } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TooltipProvider } from '@/components/Tooltip';
import { setAccessToken, clearAccessToken } from '@/api';
import type { RunDelivery } from '@/api';
import { TopBar } from './TopBar';

const ME = {
  id: '11111111-1111-1111-1111-111111111111',
  email: 'avery.madison@northwind.test',
  tenant_id: 'northwind-uuid-0001',
  tenant_name: 'Northwind',
  roles: ['member'],
  created_at: '2026-06-18T00:00:00Z',
};

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function delivery(i: number): RunDelivery {
  return {
    id: `d${i}`,
    run_id: `r${i}`,
    kind: 'inbox',
    status: 'delivered',
    summary: `Run ${i} finished`,
    created_at: '2026-07-02T08:00:00Z',
  };
}

type DeliveriesReply = () => Promise<Response>;

/** Route fetch by URL: /me for the account chrome, /run-deliveries for the bell. */
function mockFetch(deliveries: DeliveriesReply) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
    const url = String(input);
    if (url.includes('/run-deliveries')) return deliveries();
    return Promise.resolve(json(ME));
  });
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location">{loc.pathname}</div>;
}

function renderTopBar(initialPath = '/') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TooltipProvider delayDuration={0}>
        <MemoryRouter initialEntries={[initialPath]}>
          <Routes>
            <Route path="*" element={<TopBar onOpenPalette={() => {}} onToggleRail={() => {}} />} />
          </Routes>
          <LocationProbe />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => setAccessToken('jwt'));
afterEach(() => {
  vi.restoreAllMocks();
  clearAccessToken();
});

describe('TopBar run-inbox bell (#595)', () => {
  it('is a link to the run inbox, not an inert Notifications button', async () => {
    mockFetch(() => Promise.resolve(json({ items: [], next_cursor: null })));
    renderTopBar();
    const bell = await screen.findByRole('link', { name: /^run inbox$/i });
    expect(bell).toHaveAttribute('href', '/runs/inbox');
    expect(screen.queryByRole('button', { name: /notifications/i })).not.toBeInTheDocument();
    // Zero unread → no badge.
    expect(screen.queryByTestId('run-inbox-unread')).not.toBeInTheDocument();
  });

  it('navigates to /runs/inbox on click', async () => {
    mockFetch(() => Promise.resolve(json({ items: [], next_cursor: null })));
    const user = userEvent.setup();
    renderTopBar();
    await user.click(screen.getByRole('link', { name: /run inbox/i }));
    expect(screen.getByTestId('location')).toHaveTextContent('/runs/inbox');
  });

  it('navigates to /runs/inbox with Enter from the keyboard', async () => {
    mockFetch(() => Promise.resolve(json({ items: [], next_cursor: null })));
    const user = userEvent.setup();
    renderTopBar();
    screen.getByRole('link', { name: /run inbox/i }).focus();
    await user.keyboard('{Enter}');
    expect(screen.getByTestId('location')).toHaveTextContent('/runs/inbox');
  });

  it('announces and badges the unread count', async () => {
    mockFetch(() =>
      Promise.resolve(json({ items: [delivery(1), delivery(2), delivery(3)], next_cursor: null })),
    );
    renderTopBar();
    const bell = await screen.findByRole('link', { name: /run inbox, 3 unread/i });
    expect(bell).toBeInTheDocument();
    expect(screen.getByTestId('run-inbox-unread')).toHaveTextContent('3');
  });

  it('caps a large unread count at 9+', async () => {
    const many = Array.from({ length: 10 }, (_, i) => delivery(i));
    mockFetch(() => Promise.resolve(json({ items: many, next_cursor: 'more' })));
    renderTopBar();
    await screen.findByRole('link', { name: /run inbox, 9\+ unread/i });
    expect(screen.getByTestId('run-inbox-unread')).toHaveTextContent('9+');
  });

  it('asks only for a bounded page of the caller’s unread deliveries', async () => {
    const spy = mockFetch(() => Promise.resolve(json({ items: [], next_cursor: null })));
    renderTopBar();
    await waitFor(() =>
      expect(spy.mock.calls.some(([u]) => String(u).includes('/run-deliveries'))).toBe(true),
    );
    const [url, init] = spy.mock.calls.find(([u]) => String(u).includes('/run-deliveries'))!;
    const params = new URL(String(url), 'http://x').searchParams;
    expect(params.get('unread')).toBe('true');
    expect(Number(params.get('limit'))).toBeLessThanOrEqual(10);
    // The request is abortable (logout cancels in-flight queries).
    expect(init?.signal).toBeInstanceOf(AbortSignal);
  });

  it('stays a working link while the count is loading', async () => {
    mockFetch(() => new Promise<Response>(() => {}));
    const user = userEvent.setup();
    renderTopBar();
    const bell = screen.getByRole('link', { name: /^run inbox$/i });
    await user.click(bell);
    expect(screen.getByTestId('location')).toHaveTextContent('/runs/inbox');
  });

  it('falls back to a plain, working link when the count fails to load', async () => {
    const spy = mockFetch(() =>
      Promise.resolve(
        new Response(JSON.stringify({ type: 'about:blank', title: 'Boom', status: 500 }), {
          status: 500,
          headers: { 'Content-Type': 'application/problem+json' },
        }),
      ),
    );
    const user = userEvent.setup();
    renderTopBar();
    await waitFor(() =>
      expect(spy.mock.calls.some(([u]) => String(u).includes('/run-deliveries'))).toBe(true),
    );
    const bell = screen.getByRole('link', { name: /^run inbox$/i });
    expect(screen.queryByTestId('run-inbox-unread')).not.toBeInTheDocument();
    await user.click(bell);
    expect(screen.getByTestId('location')).toHaveTextContent('/runs/inbox');
  });

  it('never marks deliveries read just by opening the inbox', async () => {
    const spy = mockFetch(() => Promise.resolve(json({ items: [delivery(1)], next_cursor: null })));
    const user = userEvent.setup();
    renderTopBar();
    await user.click(await screen.findByRole('link', { name: /run inbox, 1 unread/i }));
    expect(
      spy.mock.calls.some(
        ([u, i]) => String(u).includes('/read') || (i?.method ?? 'GET') !== 'GET',
      ),
    ).toBe(false);
  });

  it('marks itself current on the inbox route', async () => {
    mockFetch(() => Promise.resolve(json({ items: [], next_cursor: null })));
    renderTopBar('/runs/inbox');
    expect(screen.getByRole('link', { name: /run inbox/i })).toHaveAttribute(
      'aria-current',
      'page',
    );
  });
});

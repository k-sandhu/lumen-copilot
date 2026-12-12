/**
 * Auto-discovery contract for the admin slice (#88, #356, ADR-0008 §3): the
 * feature exposes `/admin` and `/admin/*` routes and a `navItem` pointing at
 * `/admin`, all tagged with `requiredCapability: 'admin.access'` so
 * `routes/discovery.ts` registers the screen by scanning — no edit to the
 * shared `routes/router.tsx`. Direct navigation by a non-admin to `/admin` or
 * `/admin/*` renders one accessible forbidden screen and issues zero admin API
 * requests.
 */
import { describe, it, expect, beforeEach, afterEach, vi, type MockInstance } from 'vitest';
import { isValidElement } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { clearAccessToken, setAccessToken } from '@/api';
import { useAuthStore } from '@/features/auth';
import { route, routes } from './route';
import { navItem } from './nav';

const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

describe('admin route/nav discovery descriptors', () => {
  it('exposes a /admin route with a renderable element and admin.access metadata', () => {
    expect(route.path).toBe('/admin');
    expect(isValidElement(route.element)).toBe(true);
    expect(route.requiredCapability).toBe('admin.access');
  });

  it('also covers /admin/* deep links with admin.access metadata (#356)', () => {
    expect(routes.map((r) => r.path)).toContain('/admin/*');
    for (const extra of routes) {
      expect(isValidElement(extra.element)).toBe(true);
      expect(extra.requiredCapability).toBe('admin.access');
    }
  });

  it('contributes a nav item that targets the same path and capability', () => {
    expect(navItem.to).toBe('/admin');
    expect(navItem.label).toBe('Admin');
    expect(navItem.to).toBe(route.path);
    expect(navItem.requiredCapability).toBe('admin.access');
  });
});

describe('admin route direct navigation gating (#356)', () => {
  let fetchSpy: MockInstance<typeof fetch>;

  beforeEach(() => {
    setAccessToken('jwt');
    useAuthStore.setState({ status: 'authenticated' });
    fetchSpy = vi.spyOn(globalThis, 'fetch');
  });

  afterEach(() => {
    vi.restoreAllMocks();
    clearAccessToken();
    useAuthStore.setState({ status: 'unknown' });
  });

  it.each([
    ['/admin', 'member'],
    ['/admin/branding', 'member'],
    ['/admin/members?filter=secret', 'security'],
  ] as const)(
    'blocks direct navigation to %s for %s with one forbidden screen and zero admin requests',
    async (initialPath, role) => {
      fetchSpy.mockImplementation((input) => {
        const url = String(input instanceof Request ? input.url : input);
        if (url.includes('/auth/me')) {
          return Promise.resolve(
            json({
              id: 'u1',
              email: 'member@acme.test',
              tenant_id: 't1',
              tenant_name: 'Acme',
              roles: [role],
              created_at: '2026-06-18T00:00:00Z',
            }),
          );
        }
        return Promise.resolve(json({ title: 'Forbidden', status: 403 }, 403));
      });

      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: 0 } },
      });
      render(
        <QueryClientProvider client={queryClient}>
          <MemoryRouter initialEntries={[initialPath]}>
            <Routes>
              <Route path={route.path} element={route.element} />
              {routes.map((extra) => (
                <Route key={extra.path} path={extra.path} element={extra.element} />
              ))}
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const heading = await screen.findByRole('heading', {
        level: 1,
        name: /you don.t have access to the admin console/i,
      });
      expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1);
      await waitFor(() => expect(heading).toHaveFocus());
      expect(screen.getByRole('link', { name: /back to assistant/i })).toHaveAttribute(
        'href',
        '/chat',
      );
      expect(screen.queryByRole('tablist')).toBeNull();
      expect(screen.queryByText(/secret/i)).toBeNull();
      const adminCalls = fetchSpy.mock.calls
        .map((call) => String(call[0] instanceof Request ? call[0].url : call[0]))
        .filter((url) => url.includes('/admin'));
      expect(adminCalls).toEqual([]);
    },
  );
});

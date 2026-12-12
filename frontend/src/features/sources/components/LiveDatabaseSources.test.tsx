import { act, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearAccessToken, setAccessToken, type DatabaseSource, type WebSource } from '@/api';
import { route as editorRoute } from '@/features/databases/route';
import { PrincipalLifecycle } from '@/features/auth';
import { SourcesPage } from './SourcesPage';

const stamp = '2026-12-11T12:00:00Z';
const live: DatabaseSource = {
  connection: 'warehouse',
  label: 'Warehouse reports',
  max_rows: 20,
  views: [
    {
      view: 'sales',
      label: 'Sales totals',
      columns: [
        {
          name: 'amount',
          label: 'Amount',
          kind: 'decimal',
          unit: 'CAD',
          precision: 2,
          filterable: true,
          orderable: true,
          aggregatable: true,
        },
      ],
    },
  ],
};
const web: WebSource = {
  id: 'web-1',
  type: 'web',
  config: { url: 'https://handbook.example.test/policy', mode: 'page' },
  status: 'ready',
  indexed_count: 2,
  last_synced_at: stamp,
  owner_id: 'fixture-user',
  created_at: stamp,
  updated_at: stamp,
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

type Override = (path: string, init?: RequestInit) => Response | Promise<Response> | undefined;

function fixture(role: 'admin' | 'member', override?: Override) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const path = new URL(String(input), 'https://fixture.test').pathname.replace(/^\/api\/v1/, '');
    const custom = override?.(path, init);
    if (custom) return custom;
    if (path === '/auth/me')
      return json({
        id: 'fixture-user',
        tenant_id: 'fixture-tenant',
        roles: [role],
        email: 'fixture@example.test',
      });
    if (path === '/sources') return json({ items: [web], next_cursor: null });
    if (path === '/database/catalog') return json({ sources: [live] });
    if (path === '/admin/database-catalog/sources') return json({ items: [], next_cursor: null });
    if (path === '/admin/database-catalog/policies')
      return json({ items: [{ policy_alias: 'warehouse', label: 'Approved reporting policy' }] });
    if (path === '/database/controls') return json({ sources: [] });
    throw new Error(`Unexpected request: ${path}`);
  });
}

function Path() {
  const location = useLocation();
  return <span data-testid="source-path">{location.pathname + location.search}</span>;
}

function mount(path = '/sources', staleTime = 0) {
  const user = userEvent.setup();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0, staleTime } },
  });
  render(
    <QueryClientProvider client={client}>
      <PrincipalLifecycle>
        <MemoryRouter
          initialEntries={[path]}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <Routes>
            <Route path="/sources" element={<SourcesPage />} />
            <Route path="/databases" element={editorRoute.element} />
          </Routes>
          <Path />
        </MemoryRouter>
      </PrincipalLifecycle>
    </QueryClientProvider>,
  );
  return user;
}

beforeEach(() => setAccessToken('fixture-employer'));
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('Live PostgreSQL source cards', () => {
  it('verifies the current administrator before opening management', async () => {
    let admin = true;
    const fetch = fixture('admin', (path) => {
      if (path === '/auth/me')
        return json({
          id: 'fixture-user',
          tenant_id: 'fixture-tenant',
          roles: [admin ? 'admin' : 'member'],
          email: 'fixture@example.test',
        });
    });
    const user = mount('/sources', 60_000);
    const manage = await screen.findByRole('link', { name: 'Manage PostgreSQL' });
    admin = false;
    await user.click(manage);
    expect(
      await screen.findByText(
        'PostgreSQL management requires an administrator.',
        {},
        { timeout: 8000 },
      ),
    ).toBeVisible();
    expect(fetch.mock.calls.some(([url]) => String(url).includes('/admin/database-catalog'))).toBe(
      false,
    );
  }, 15000);

  it('shows permitted live and document sources in the same grid and opens the exact eligible connection', async () => {
    const fetch = fixture('member');
    const user = mount();
    const grid = await screen.findByRole('list', { name: 'Connected sources' });
    expect(await within(grid).findByRole('heading', { name: 'Warehouse reports' })).toBeVisible();
    expect(within(grid).getByRole('heading', { name: 'handbook.example.test' })).toBeVisible();
    const card = within(grid).getByRole('article', { name: 'Source: Warehouse reports' });
    expect(within(card).getByText('Live read-only')).toBeVisible();
    expect(within(card).queryByRole('button', { name: /sync|remove/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Manage PostgreSQL' })).not.toBeInTheDocument();
    const query = within(card).getByRole('link', { name: 'Open query editor' });
    expect(query).toHaveAttribute('href', '/databases?connection=warehouse');
    await user.click(query);
    await waitFor(() => expect(screen.getByLabelText('Connection')).toHaveValue('warehouse'));
    expect(screen.getByRole('link', { name: 'Back to Sources' })).toHaveAttribute(
      'href',
      '/sources',
    );
    expect(
      fetch.mock.calls.filter(([url]) => String(url).endsWith('/database/catalog')),
    ).toHaveLength(2);
  });

  it('withholds revoked source metadata when entering through a prior link', async () => {
    let permitted = true;
    fixture('member', (path) => {
      if (path === '/database/catalog') return json({ sources: permitted ? [live] : [] });
    });
    const user = mount();
    const open = await screen.findByRole('link', { name: 'Open query editor' });
    permitted = false;
    await user.click(open);
    expect(await screen.findByText('This live source is unavailable.')).toBeVisible();
    expect(screen.getByLabelText('Connection')).toHaveValue('');
    expect(screen.queryByText('Warehouse reports')).not.toBeInTheDocument();
    expect(screen.queryByText('Sales totals')).not.toBeInTheDocument();
  });

  it('keeps document sources usable when live discovery fails', async () => {
    fixture('member', (path) => {
      if (path === '/database/catalog')
        return json({ status: 503, detail: 'private backend host' }, 503);
    });
    mount();
    expect(await screen.findByRole('heading', { name: 'handbook.example.test' })).toBeVisible();
    expect(await screen.findByText('Could not load live database sources.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Retry live sources' })).toBeVisible();
    expect(screen.queryByText('private backend host')).not.toBeInTheDocument();
  });

  it('lets only admins register PostgreSQL through Add source', async () => {
    const fetch = fixture('admin');
    const user = mount();
    await user.click(await screen.findByRole('button', { name: 'Add source' }));
    const dialog = screen.getByRole('dialog', { name: 'Add a source' });
    await user.click(within(dialog).getByRole('radio', { name: /postgresql/i }));
    await user.click(within(dialog).getByRole('button', { name: 'Continue to PostgreSQL' }));
    expect(
      await screen.findByRole('heading', { name: 'Manage PostgreSQL' }, { timeout: 8000 }),
    ).toBeVisible();
    expect(await screen.findByLabelText('Source name')).toHaveFocus();
    expect(screen.getByLabelText('Credential reference')).toHaveAttribute('type', 'password');
    await user.click(screen.getByRole('tab', { name: 'Query controls' }));
    await waitFor(() =>
      expect(fetch.mock.calls.some(([url]) => String(url).endsWith('/database/controls'))).toBe(
        true,
      ),
    );
    expect(
      fetch.mock.calls.some(
        ([url, init]) => String(url).endsWith('/sources') && init?.method === 'POST',
      ),
    ).toBe(false);
  }, 15000);

  it('withholds previously visible sources while rechecking after management', async () => {
    let catalogReads = 0;
    let finish: (response: Response) => void = () => {};
    const recheck = new Promise<Response>((resolve) => {
      finish = resolve;
    });
    fixture('admin', (path) => {
      if (path !== '/database/catalog') return;
      catalogReads += 1;
      return catalogReads === 1 ? json({ sources: [live] }) : recheck;
    });
    const user = mount('/sources', 60_000);
    expect(await screen.findByRole('heading', { name: 'Warehouse reports' })).toBeVisible();
    await user.click(screen.getByRole('link', { name: 'Manage PostgreSQL' }));
    await user.click(
      await screen.findByRole('link', { name: 'Back to Sources' }, { timeout: 8000 }),
    );
    await waitFor(() => expect(screen.getByTestId('source-path')).toHaveTextContent(/^\/sources$/));
    expect(screen.queryByRole('heading', { name: 'Warehouse reports' })).not.toBeInTheDocument();
    await waitFor(() => expect(catalogReads).toBe(2));
    await act(async () => finish(json({ sources: [] })));
    expect(screen.queryByRole('heading', { name: 'Warehouse reports' })).not.toBeInTheDocument();
    expect(await screen.findByRole('heading', { name: 'handbook.example.test' })).toBeVisible();
  }, 15000);

  it('aborts a prior account catalog and drops its late result', async () => {
    let opened = 0;
    let signal: AbortSignal | null | undefined;
    let complete: (response: Response) => void = () => {};
    const earlier = new Promise<Response>((resolve) => {
      complete = resolve;
    });
    fixture('member', (path, init) => {
      if (path !== '/database/catalog') return;
      opened += 1;
      if (opened > 1) return json({ sources: [] });
      signal = init?.signal;
      return earlier;
    });
    mount();
    await waitFor(() => expect(signal).toBeDefined());
    act(() => {
      clearAccessToken();
      setAccessToken('replacement-account');
    });
    expect(signal?.aborted).toBe(true);
    await act(async () => complete(json({ sources: [live] })));
    expect(screen.queryByText('Warehouse reports')).not.toBeInTheDocument();
  });
});

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearAccessToken, setAccessToken } from '@/api';
import type { components } from '@/api/generated/schema';
import { PrincipalLifecycle } from '@/features/auth';
import { AdminPage } from './AdminPage';

const base = '/admin/database-catalog';
const id = '77ed8316-4ae1-43a2-9536-8d55701095db';
const ref = '6dd78136-7216-4dba-8cf2-bef1960308d6';
const detail = `${base}/sources/${id}`;
const initial: components['schemas']['AdminDatabaseSource'] = {
  id,
  name: 'Approved orders',
  policy_alias: 'reporting',
  state: 'ready',
  revision: 1,
  validated_at: null,
  query_available: false,
};

const operatorPolicy = {
  discoverable: true,
  selectable: true,
  filterable: false,
  groupable: true,
  sortable: true,
  model_visible: false,
  export_policy: 'deny',
} as const;

const view: components['schemas']['AdminDatabaseView'] = {
  alias: 'orders',
  label: 'Orders',
  description: 'Authorized order summaries',
  columns: [
    {
      alias: 'region',
      label: 'Region',
      description: 'Sales region',
      kind: 'text',
      unit: null,
      currency: null,
      policy: operatorPolicy,
      allowed_policy: operatorPolicy,
    },
  ],
  grants: [],
  examples: [],
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

type Override = (path: string, init?: RequestInit) => Response | Promise<Response> | undefined;

function fixture(override?: Override, role = 'admin') {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const path = new URL(String(input), 'https://fixture.test').pathname.replace(/^\/api\/v1/, '');
    if (path.startsWith(base)) expect(init?.cache).toBe('no-store');
    const custom = override?.(path, init);
    if (custom) return custom;
    if (path === '/auth/me')
      return json({ id, email: 'signed-in@example.test', roles: [role], tenant_id: id });
    if (path === '/admin/members') return json({ items: [], next_cursor: null });
    if (path === '/admin/groups') return json({ items: [] });
    if (path === `${base}/policies`)
      return json({ items: [{ policy_alias: 'reporting', label: 'Reporting policy' }] });
    if (path === `${base}/sources`) return json({ items: [initial], next_cursor: null });
    if (path === detail) return json({ source: initial, views: [] });
    throw new Error(`Unexpected request: ${path}`);
  });
}

function mount() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={queryClient}>
      <PrincipalLifecycle>
        <MemoryRouter
          initialEntries={['/admin']}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <AdminPage />
        </MemoryRouter>
      </PrincipalLifecycle>
    </QueryClientProvider>,
  );
  return user;
}

async function openSources(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole('tab', { name: 'Database sources' }));
}

beforeEach(() => setAccessToken('test-admin'));
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  clearAccessToken();
});

describe('Admin Database sources', () => {
  it('registers a write-only connection, validates without activating, and disables explicitly', async () => {
    const request = vi.fn();
    const ready = { ...initial, name: 'Quarterly orders' };
    const validated = {
      ...ready,
      revision: 2,
      state: 'validated',
      validated_at: '2026-12-11T14:30:00Z',
    };
    fixture((path, init) => {
      if (!path.startsWith(base) || init?.method !== 'POST') return;
      request(path, JSON.parse(String(init.body)));
      if (path === `${base}/sources`) return json({ source: ready, views: [] }, 201);
      if (path === `${detail}/validate`) return json({ source: validated, views: [view] });
      return json({ source: { ...validated, revision: 3, state: 'disabled' }, views: [view] });
    });
    const user = mount();
    await openSources(user);
    await user.click(await screen.findByRole('button', { name: 'Register source' }));
    await user.selectOptions(await screen.findByLabelText('Connection policy'), 'reporting');
    await user.type(screen.getByLabelText('Source name'), 'Quarterly orders');
    await user.type(screen.getByLabelText('Host'), 'synthetic-reporting.example');
    await user.type(screen.getByLabelText('Database name'), 'reporting');
    await user.type(screen.getByLabelText('Credential reference'), ref);
    await user.click(screen.getByRole('button', { name: 'Register connection' }));
    const heading = await screen.findByRole('heading', { name: 'Quarterly orders' });
    expect(heading).toHaveFocus();
    expect(screen.queryByDisplayValue(ref)).not.toBeInTheDocument();
    expect(request).toHaveBeenCalledWith(`${base}/sources`, {
      name: 'Quarterly orders',
      policy_alias: 'reporting',
      connection: {
        host: 'synthetic-reporting.example',
        port: 5432,
        database: 'reporting',
        tls_mode: 'verify-full',
      },
      secret_ref: ref,
    });
    await user.click(screen.getByRole('button', { name: 'Validate connection' }));
    expect(await screen.findByText('Waiting for operator activation')).toBeVisible();
    expect(request).toHaveBeenCalledWith(`${detail}/validate`, { revision: 1 });
    await user.click(screen.getByRole('button', { name: 'Disable source' }));
    const confirmation = screen.getByRole('alertdialog', { name: 'Disable Quarterly orders?' });
    await user.click(within(confirmation).getByRole('button', { name: 'Disable source' }));
    await waitFor(() => expect(request).toHaveBeenCalledWith(`${detail}/disable`, { revision: 2 }));
    expect(await screen.findByText('Queries disabled')).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Validate connection' })).not.toBeInTheDocument();
  });

  it('keeps the name draft after a conflict and reloads the current revision before saving', async () => {
    let current = initial;
    const patch = vi.fn();
    fixture((path, init) => {
      if (path !== detail) return;
      if (init?.method !== 'PATCH') return json({ source: current, views: [] });
      const body = JSON.parse(String(init.body));
      patch(body);
      if (body.revision === 1) {
        current = { ...initial, name: 'Updated elsewhere', revision: 2 };
        return json({ status: 409, title: 'Conflict' }, 409);
      }
      return json({ source: { ...current, name: body.name, revision: 3 }, views: [] });
    });
    const user = mount();
    await openSources(user);
    await user.click(await screen.findByRole('button', { name: /Approved orders/ }));
    await user.click(await screen.findByRole('button', { name: 'Edit connection' }));
    const name = screen.getByLabelText('Source name');
    await user.clear(name);
    await user.type(name, 'My revised title');
    await user.click(screen.getByRole('button', { name: 'Save connection' }));
    await user.click(await screen.findByRole('button', { name: 'Reload current revision' }));
    expect(await screen.findByRole('heading', { name: 'Updated elsewhere' })).toBeVisible();
    expect(name).toHaveValue('My revised title');
    await user.click(screen.getByRole('button', { name: 'Save connection' }));
    expect(await screen.findByRole('heading', { name: 'My revised title' })).toBeVisible();
    expect(patch.mock.calls).toEqual([
      [{ revision: 1, name: 'My revised title' }],
      [{ revision: 2, name: 'My revised title' }],
    ]);
  });

  it('withholds the source when an action reports revoked access', async () => {
    fixture((path) => {
      if (path === `${detail}/validate`) return json({ title: 'Not found', status: 404 }, 404);
    });
    const user = mount();
    await openSources(user);
    await user.click(await screen.findByRole('button', { name: /Approved orders/ }));
    await user.click(await screen.findByRole('button', { name: 'Validate connection' }));
    expect(await screen.findByText('This database source is no longer available.')).toBeVisible();
    expect(screen.queryByText('Approved orders')).not.toBeInTheDocument();
  });

  it('shows schema drift after a private validation failure and rereads the current revision', async () => {
    let current = { ...initial, state: 'validated', query_available: true };
    fixture((path) => {
      if (path === detail) return json({ source: current, views: [view] });
      if (path === `${detail}/validate`) {
        current = { ...current, state: 'drifted', revision: 2, query_available: false };
        return json({ title: 'Service unavailable', status: 503 }, 503);
      }
    });
    const user = mount();
    await openSources(user);
    await user.click(await screen.findByRole('button', { name: /Approved orders/ }));
    expect(await screen.findByText('Available to readers with current grants')).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Validate connection' }));
    expect(await screen.findByText('Validate again to check the approved schema.')).toBeVisible();
    expect(screen.getByText(/Validation did not complete/)).toBeVisible();
    expect(screen.queryByText('Available to readers with current grants')).not.toBeInTheDocument();
  });

  it('curates a permitted field and group grant, then verifies a logical example', async () => {
    const validated = { ...initial, state: 'validated', revision: 2 };
    const record = vi.fn();
    fixture((path, init) => {
      if (path === detail) return json({ source: validated, views: [view] });
      if (path === '/admin/groups')
        return json({ items: [{ id: ref, name: 'Analytics reviewers', kind: 'user' }] });
      if (path === `${detail}/views/orders`) {
        const body = JSON.parse(String(init?.body));
        record('curate', body);
        return json({
          source: { ...validated, revision: 3 },
          views: [{ ...view, description: body.description, grants: body.grants }],
        });
      }
      if (path === `${detail}/views/orders/examples/verify`) {
        record('verify', JSON.parse(String(init?.body)));
        return json({
          source: { ...validated, revision: 4 },
          views: [
            {
              ...view,
              examples: [
                {
                  id: ref,
                  question: 'Show order regions',
                  verified_at: '2026-12-11T14:30:00Z',
                  status: 'verified',
                },
              ],
            },
          ],
        });
      }
    });
    const user = mount();
    await openSources(user);
    await user.click(await screen.findByRole('button', { name: /Approved orders/ }));
    await user.click(await screen.findByRole('button', { name: 'Edit view' }));
    const viewDescription = screen.getByLabelText('View description');
    await user.clear(viewDescription);
    await user.type(viewDescription, 'Order reporting by region');
    await user.click(screen.getByText('Region', { selector: 'summary' }));
    expect(screen.getByRole('checkbox', { name: 'Filterable' })).toBeDisabled();
    await user.selectOptions(screen.getByLabelText('Grant to'), 'group');
    await user.selectOptions(await screen.findByLabelText('Group'), ref);
    await user.click(screen.getByRole('checkbox', { name: 'Region' }));
    await user.click(screen.getByRole('button', { name: 'Add grant' }));
    await user.click(screen.getByRole('button', { name: 'Save view' }));
    await waitFor(() =>
      expect(record).toHaveBeenCalledWith(
        'curate',
        expect.objectContaining({
          revision: 2,
          description: 'Order reporting by region',
          grants: [{ kind: 'group', subject_id: ref, columns: ['region'] }],
        }),
      ),
    );
    await user.click(await screen.findByRole('button', { name: 'Add verified example' }));
    await user.type(screen.getByLabelText('Example question'), 'Show order regions');
    await user.type(screen.getByLabelText('Logical statement'), 'SELECT region FROM orders');
    await user.click(screen.getByRole('button', { name: 'Verify example' }));
    expect(await screen.findByText('Show order regions')).toBeVisible();
    expect(record).toHaveBeenCalledWith('verify', {
      revision: 3,
      question: 'Show order regions',
      statement: 'SELECT region FROM orders',
      parameters: {},
    });
    expect(screen.queryByDisplayValue('SELECT region FROM orders')).not.toBeInTheDocument();
  });

  it('aborts the old account request and ignores a late detail response', async () => {
    let signal: AbortSignal | null | undefined;
    let finish: (response: Response) => void = () => {};
    const oldDetail = new Promise<Response>((resolve) => {
      finish = resolve;
    });
    fixture((path, init) => {
      if (path !== detail) return;
      signal = init?.signal;
      return oldDetail;
    });
    const user = mount();
    await openSources(user);
    await user.click(await screen.findByRole('button', { name: /Approved orders/ }));
    await waitFor(() => expect(signal).toBeDefined());
    act(() => {
      clearAccessToken();
      setAccessToken('next-account');
    });
    expect(signal?.aborted).toBe(true);
    await act(async () => {
      finish(json({ source: { ...initial, name: 'Old account only' }, views: [] }));
    });
    expect(screen.queryByText('Old account only')).not.toBeInTheDocument();
  });

  it('does not request the catalog for members', async () => {
    const fetch = fixture(undefined, 'member');
    mount();
    await waitFor(() =>
      expect(fetch.mock.calls.some(([url]) => String(url).endsWith('/auth/me'))).toBe(true),
    );
    await screen.findByRole('heading', {
      level: 1,
      name: /you don.t have access to the admin console/i,
    });
    expect(screen.queryByRole('tab', { name: 'Database sources' })).not.toBeInTheDocument();
    expect(fetch.mock.calls.some(([url]) => String(url).includes(base))).toBe(false);
    expect(fetch.mock.calls.some(([url]) => String(url).includes('/admin/'))).toBe(false);
  });
});

/**
 * AdminPage integration (#88/#122/#223/#356): the console is auth-gated by
 * RouteGuard and role-gated by RequireCapability('admin.access'). A non-admin
 * (member or security) sees ONE accessible forbidden screen — no admin header,
 * no governance tabs, no branding/write controls, and zero admin API calls.
 * While `/auth/me` is pending or errors, the screen fails closed (least
 * privilege). An authenticated admin gets the full segmented tab bar and every
 * governance panel.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { ApiError, clearAccessToken, setAccessToken } from '@/api';
import type {
  AutonomyPolicy,
  GroupList,
  MemberList,
  ModelGovernance,
  RiskTierList,
  SandboxPolicy,
  ToolPolicy,
} from '@/api';
import { PrincipalLifecycle, useAuthStore } from '@/features/auth';
import { AdminPage } from './AdminPage';

const listMembers = vi.hoisted(() => vi.fn());
const listGroups = vi.hoisted(() => vi.fn());
const getModelGovernance = vi.hoisted(() => vi.fn());
const getRiskTiers = vi.hoisted(() => vi.fn());
const getToolPolicy = vi.hoisted(() => vi.fn());
const updateToolPolicy = vi.hoisted(() => vi.fn());
const getSandboxPolicy = vi.hoisted(() => vi.fn());
const updateSandboxPolicy = vi.hoisted(() => vi.fn());
const getAutonomyPolicy = vi.hoisted(() => vi.fn());
const updateAutonomyPolicy = vi.hoisted(() => vi.fn());
const getCurrentUser = vi.hoisted(() => vi.fn());
const refresh = vi.hoisted(() =>
  vi.fn().mockResolvedValue({
    access_token: 'synthetic-user-token',
    token_type: 'bearer',
    expires_in: 900,
  }),
);
const listDatabaseControls = vi.hoisted(() => vi.fn());
const changeDatabaseControl = vi.hoisted(() => vi.fn());
vi.mock('@/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api')>();
  return {
    ...actual,
    listMembers,
    listGroups,
    getModelGovernance,
    getRiskTiers,
    getToolPolicy,
    updateToolPolicy,
    getSandboxPolicy,
    updateSandboxPolicy,
    getAutonomyPolicy,
    updateAutonomyPolicy,
    getCurrentUser,
    refresh,
    listDatabaseControls,
    changeDatabaseControl,
  };
});

const MEMBERS: MemberList = {
  items: [{ id: 'u1', email: 'admin@acme.test', role: ['admin'], email_attested_at: null }],
  next_cursor: null,
};
const GROUPS: GroupList = {
  items: [
    {
      id: 'g0',
      name: 'All members',
      kind: 'system',
      member_count: null,
      created_at: '2026-07-30T00:00:00Z',
      updated_at: '2026-07-30T00:00:00Z',
    },
  ],
};
const GOVERNANCE: ModelGovernance = {
  allowed_models: [{ model_id: 'anthropic/claude-opus-4.8', tier: 'frontier' }],
  tiers: [{ id: 'frontier', description: 'Highest-capability tier.' }],
};
const TIERS: RiskTierList = {
  items: [{ tier: 'T0', description: 'Read-only retrieval.', approval: 'none' }],
};
const TOOL_POLICY: ToolPolicy = {
  items: [
    {
      tool_name: 'run_python',
      risk_tier: 'T2',
      read_only: false,
      enabled: true,
      requires_approval: true,
      is_default: true,
    },
  ],
};
const SANDBOX_POLICY: SandboxPolicy = {
  enabled: false,
  allowed_packages: [],
  denied_packages: [],
  egress_allowed: false,
  egress_allowlist: [],
  max_runtime_s: 30,
  max_memory_mb: 512,
  daily_runtime_cap_s: 3600,
  max_concurrency: 2,
  is_default: true,
  max_runtime_s_ceiling: 30,
  max_memory_mb_ceiling: 512,
  daily_runtime_cap_s_ceiling: 3600,
  max_concurrency_ceiling: 2,
  cpus: 1,
  pids_limit: 128,
  output_bytes_cap: 33554432,
  scratch_bytes: 268435456,
  limits_enabled: true,
  limit_sources: {},
  current_concurrency: 0,
  daily_runtime_used_s: 0,
  accounting_available: true,
  denial_reasons: [],
};
const AUTONOMY_POLICY: AutonomyPolicy = {
  max_autonomy: 'act_auto',
  is_default: true,
  levels: ['suggest', 'draft', 'act_with_approval', 'act_auto'],
};

const control = { connection: 'warehouse', paused: false, revision: 1, active: 2, waiting: 1 };

function signIn(roles: ('admin' | 'member' | 'security') | ('admin' | 'member' | 'security')[]) {
  const roleList = Array.isArray(roles) ? roles : [roles];
  getCurrentUser.mockResolvedValue({
    id: 'u1',
    email: 'user@acme.test',
    tenant_id: 't1',
    tenant_name: 'Fixture tenant',
    roles: roleList,
    created_at: '2026-06-18T00:00:00Z',
  });
  setAccessToken('synthetic-user-token', 'login');
  useAuthStore.setState({ status: 'authenticated' });
}

function renderAdmin(initialPath = '/admin') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: 0 } },
  });
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <QueryClientProvider client={queryClient}>
        <PrincipalLifecycle>
          <AdminPage />
        </PrincipalLifecycle>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

function expectNoAdminChromeOrCalls() {
  expect(screen.queryByRole('tablist', { name: /admin sections/i })).toBeNull();
  expect(screen.queryByRole('tab')).toBeNull();
  expect(screen.queryByText(/governance, models, and data controls/i)).toBeNull();
  expect(screen.queryByRole('button', { name: /upload logo/i })).toBeNull();
  expect(listMembers).not.toHaveBeenCalled();
  expect(listGroups).not.toHaveBeenCalled();
  expect(getModelGovernance).not.toHaveBeenCalled();
  expect(getRiskTiers).not.toHaveBeenCalled();
  expect(getToolPolicy).not.toHaveBeenCalled();
  expect(getSandboxPolicy).not.toHaveBeenCalled();
  expect(getAutonomyPolicy).not.toHaveBeenCalled();
  expect(listDatabaseControls).not.toHaveBeenCalled();
}

beforeEach(() => {
  listMembers.mockReset();
  listMembers.mockResolvedValue(MEMBERS);
  listGroups.mockReset();
  listGroups.mockResolvedValue(GROUPS);
  getModelGovernance.mockReset();
  getModelGovernance.mockResolvedValue(GOVERNANCE);
  getRiskTiers.mockReset();
  getRiskTiers.mockResolvedValue(TIERS);
  getToolPolicy.mockReset();
  getToolPolicy.mockResolvedValue(TOOL_POLICY);
  updateToolPolicy.mockReset();
  updateToolPolicy.mockResolvedValue(TOOL_POLICY);
  getSandboxPolicy.mockReset();
  getSandboxPolicy.mockResolvedValue(SANDBOX_POLICY);
  updateSandboxPolicy.mockReset();
  updateSandboxPolicy.mockResolvedValue(SANDBOX_POLICY);
  getAutonomyPolicy.mockReset();
  getAutonomyPolicy.mockResolvedValue(AUTONOMY_POLICY);
  updateAutonomyPolicy.mockReset();
  updateAutonomyPolicy.mockResolvedValue(AUTONOMY_POLICY);
  getCurrentUser.mockReset();
  listDatabaseControls.mockReset();
  listDatabaseControls.mockResolvedValue({ sources: [control] });
  changeDatabaseControl.mockReset();
});

afterEach(() => {
  clearAccessToken();
  useAuthStore.setState({ status: 'unknown' });
});

describe('AdminPage role gate (#356, INV-5)', () => {
  it.each(['member', 'security'] as const)(
    'renders one accessible forbidden state for %s and sends zero admin requests',
    async (role) => {
      signIn(role);
      renderAdmin('/admin?tab=branding&leak=internal-flag');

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
      expect(screen.queryByText(/internal-flag/i)).toBeNull();
      expectNoAdminChromeOrCalls();
    },
  );

  it('shows no admin chrome and sends no admin requests while identity loads', async () => {
    let resolveMe: (value: unknown) => void = () => {};
    getCurrentUser.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveMe = resolve;
        }),
    );
    setAccessToken('synthetic-user-token', 'login');
    useAuthStore.setState({ status: 'authenticated' });

    renderAdmin();
    expect(await screen.findByRole('status')).toHaveTextContent(/checking access/i);
    expectNoAdminChromeOrCalls();

    resolveMe({
      id: 'u1',
      email: 'member@acme.test',
      tenant_id: 't1',
      tenant_name: 'Fixture tenant',
      roles: ['member'],
      created_at: '2026-06-18T00:00:00Z',
    });
    await screen.findByRole('heading', {
      level: 1,
      name: /you don.t have access to the admin console/i,
    });
    expectNoAdminChromeOrCalls();
  });

  it('fails closed with Retry when the principal cannot be loaded', async () => {
    getCurrentUser.mockRejectedValue(new ApiError('Server error', 500));
    setAccessToken('synthetic-user-token', 'login');
    useAuthStore.setState({ status: 'authenticated' });

    renderAdmin();
    expect(await screen.findByRole('alert')).toHaveTextContent(/couldn.t verify your access/i);
    expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument();
    expectNoAdminChromeOrCalls();
  });

  it('unmounts admin chrome synchronously on principal switch from admin to member', async () => {
    signIn('admin');
    renderAdmin();
    expect(await screen.findByText('admin@acme.test')).toBeInTheDocument();
    const memberCallsBeforeSwitch = listMembers.mock.calls.length;

    let resolveNextMe: (value: unknown) => void = () => {};
    getCurrentUser.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveNextMe = resolve;
        }),
    );

    act(() => setAccessToken('member-token', 'login'));
    expect(screen.queryByRole('tablist')).toBeNull();
    expect(screen.getByRole('status')).toHaveTextContent(/checking access/i);

    resolveNextMe({
      id: 'u2',
      email: 'member@acme.test',
      tenant_id: 't2',
      tenant_name: 'Other tenant',
      roles: ['member'],
      created_at: '2026-06-18T00:00:00Z',
    });
    await screen.findByRole('heading', {
      level: 1,
      name: /you don.t have access to the admin console/i,
    });
    expect(listMembers.mock.calls.length).toBe(memberCallsBeforeSwitch);
  });
});

describe('AdminPage (admin role)', () => {
  it('renders a tenant-scoped header with the real tenant name (no fabricated name)', async () => {
    signIn('admin');
    renderAdmin();
    expect(await screen.findByText(/governance, models, and data controls/i)).toBeInTheDocument();
    expect(screen.getByText('Fixture tenant')).toBeInTheDocument();
    expect(screen.queryByText(/northwind/i)).not.toBeInTheDocument();
  });

  it('exposes all governance tabs for an admin (including Tool governance, #223)', async () => {
    signIn('admin');
    renderAdmin();
    const tablist = await screen.findByRole('tablist', { name: /admin sections/i });
    expect(tablist).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /members & roles/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /^groups$/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /identity & sso/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /model governance/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /approvals & risk/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /tool governance/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /sandbox governance/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /^autonomy$/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /data minimization/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /branding/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /database sources/i })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /database controls/i })).toBeInTheDocument();
  });

  it('shows the Members panel first and resolves its content', async () => {
    signIn('admin');
    renderAdmin();
    expect(await screen.findByRole('tab', { name: /members & roles/i })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    expect(await screen.findByText('admin@acme.test')).toBeInTheDocument();
  });

  it('switches panels when a tab is selected', async () => {
    signIn('admin');
    renderAdmin();
    await screen.findByText('admin@acme.test');

    await userEvent.click(screen.getByRole('tab', { name: /model governance/i }));
    expect(await screen.findByText('anthropic/claude-opus-4.8')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('tab', { name: /approvals & risk/i }));
    expect(await screen.findByText('Read-only retrieval.')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('tab', { name: /data minimization/i }));
    expect(
      await screen.findByRole('heading', { name: /^data minimization$/i }),
    ).toBeInTheDocument();
  });

  it('shows no settings controls on the default members panel', async () => {
    signIn(['member', 'admin']);
    renderAdmin();
    await screen.findByText('admin@acme.test');
    const tabs = screen.getAllByRole('tab');
    expect(tabs).toHaveLength(13);
    expect(screen.queryAllByRole('switch')).toHaveLength(0);
    expect(screen.queryAllByRole('checkbox')).toHaveLength(0);
  });

  it('surfaces the Tool governance write controls when that tab is active (#223)', async () => {
    signIn('admin');
    renderAdmin();
    await screen.findByText('admin@acme.test');
    await userEvent.click(screen.getByRole('tab', { name: /tool governance/i }));
    // The registered tool renders with an enable/approval switch (the write surface).
    expect(await screen.findByText('run_python')).toBeInTheDocument();
    expect(screen.getAllByRole('switch').length).toBeGreaterThan(0);
  });

  it('surfaces the Sandbox governance write controls when that tab is active (#233)', async () => {
    signIn('admin');
    renderAdmin();
    await screen.findByText('admin@acme.test');
    await userEvent.click(screen.getByRole('tab', { name: /sandbox governance/i }));
    // The sandbox policy form renders with its enable toggle + Save control.
    expect(
      await screen.findByRole('switch', { name: /enable code execution/i }),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /save policy/i })).toBeInTheDocument();
  });

  it('surfaces the Autonomy cap write control when that tab is active (#218)', async () => {
    signIn('admin');
    renderAdmin();
    await screen.findByText('admin@acme.test');
    await userEvent.click(screen.getByRole('tab', { name: /^autonomy$/i }));
    // The autonomy cap form renders with its level select (the write surface).
    expect(await screen.findByLabelText(/maximum autonomy/i)).toBeInTheDocument();
  });

  it('pauses and resumes with confirmation and the latest revision', async () => {
    const paused = { ...control, paused: true, revision: 2, active: 1, waiting: 0 };
    const resumed = { ...paused, paused: false, revision: 3, active: 0 };
    listDatabaseControls
      .mockResolvedValueOnce({ sources: [control] })
      .mockResolvedValueOnce({ sources: [paused] })
      .mockResolvedValue({ sources: [resumed] });
    changeDatabaseControl.mockResolvedValueOnce(paused).mockResolvedValueOnce(resumed);
    signIn('admin');
    renderAdmin();
    const user = userEvent.setup();
    await user.click(await screen.findByRole('tab', { name: 'Database controls' }));
    const pause = await screen.findByRole('button', { name: 'Pause warehouse' });
    expect(screen.getByText('2 active')).toBeInTheDocument();
    expect(screen.getByText('1 waiting')).toBeInTheDocument();
    await user.click(pause);
    const dialog = screen.getByRole('alertdialog', { name: 'Pause warehouse?' });
    expect(changeDatabaseControl).not.toHaveBeenCalled();
    await user.keyboard('{Escape}');
    expect(pause).toHaveFocus();
    await user.click(pause);
    await user.click(
      within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Pause queries' }),
    );
    expect(changeDatabaseControl).toHaveBeenNthCalledWith(
      1,
      { connection: control.connection, paused: true, revision: 1 },
      expect.any(AbortSignal),
    );
    await user.click(await screen.findByRole('button', { name: 'Resume warehouse' }));
    await user.click(
      within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Resume queries' }),
    );
    expect(changeDatabaseControl).toHaveBeenNthCalledWith(
      2,
      { connection: control.connection, paused: false, revision: 2 },
      expect.any(AbortSignal),
    );
    expect(await screen.findByRole('button', { name: 'Pause warehouse' })).toBeInTheDocument();
    expect(dialog).not.toBeInTheDocument();
  });

  it('refreshes a stale control before requiring new confirmation', async () => {
    listDatabaseControls
      .mockResolvedValueOnce({ sources: [control] })
      .mockResolvedValue({ sources: [{ ...control, paused: true, revision: 2 }] });
    changeDatabaseControl.mockRejectedValueOnce(
      new ApiError('Synthetic restricted detail', 409, {
        type: 'about:blank',
        title: 'Conflict',
        status: 409,
        code: 'database_control_stale',
      }),
    );
    signIn('admin');
    renderAdmin();
    const user = userEvent.setup();
    await user.click(await screen.findByRole('tab', { name: 'Database controls' }));
    await user.click(await screen.findByRole('button', { name: 'Pause warehouse' }));
    await user.click(
      within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Pause queries' }),
    );
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The control changed. Review its current state before trying again.',
    );
    expect(await screen.findByRole('button', { name: 'Resume warehouse' })).toBeInTheDocument();
    expect(screen.queryByText('Synthetic restricted detail')).not.toBeInTheDocument();
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(changeDatabaseControl).toHaveBeenCalledTimes(1);
  });
});

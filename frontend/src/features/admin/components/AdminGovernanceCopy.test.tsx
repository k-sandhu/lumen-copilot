/**
 * Regression suite for Issue #594: Admin governance copy must truthfully reflect
 * which surfaces are read-only, which mutate tenant state (audited), which risk
 * tiers are active under spec 0004 §2.5 + ADR-0044, and that Data minimization is
 * unavailable in this build with no faux controls.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { renderWithQuery } from '@/test/renderWithQuery';
import { ApiError } from '@/api';
import type {
  AutonomyPolicy,
  CurrentUser,
  GroupList,
  MemberList,
  ModelGovernance,
  RiskTierList,
  SandboxPolicy,
  ToolPolicy,
} from '@/api';
import { AdminHeader } from './AdminHeader';
import { AdminPage } from './AdminPage';
import { AutonomyGovernancePanel } from './AutonomyGovernancePanel';
import { BrandingPanel } from './BrandingPanel';
import { DatabaseControlsPanel } from './DatabaseControlsPanel';
import { DataMinimizationPanel } from './DataMinimizationPanel';
import { GroupsPanel } from './GroupsPanel';
import { IdentityPanel } from './IdentityPanel';
import { MembersPanel } from './MembersPanel';
import { ModelGovernancePanel } from './ModelGovernancePanel';
import { ProvidersPanel } from './ProvidersPanel';
import { RiskTierPanel } from './RiskTierPanel';
import { SandboxGovernancePanel } from './SandboxGovernancePanel';
import { ToolGovernancePanel } from './ToolGovernancePanel';
import { MemoryRouter } from 'react-router-dom';
import { ADMIN_PANEL_CAPABILITIES } from '../model/panelCapabilities';

const apiMocks = vi.hoisted(() => ({
  getCurrentUser: vi.fn(),
  hasAccessToken: vi.fn(() => true),
  listMembers: vi.fn(),
  attestMemberIdentity: vi.fn(),
  listGroups: vi.fn(),
  getModelGovernance: vi.fn(),
  getRiskTiers: vi.fn(),
  getToolPolicy: vi.fn(),
  updateToolPolicy: vi.fn(),
  getSandboxPolicy: vi.fn(),
  updateSandboxPolicy: vi.fn(),
  getAutonomyPolicy: vi.fn(),
  updateAutonomyPolicy: vi.fn(),
  listLlmProviders: vi.fn(),
  updateTenantBranding: vi.fn(),
  clearTenantBranding: vi.fn(),
  listIdentityProviders: vi.fn(),
  listTenantDomains: vi.fn(),
  getTenantAuthPolicy: vi.fn(),
  listScimTokens: vi.fn(),
  listDatabaseControls: vi.fn(),
}));

vi.mock('@/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api')>();
  return {
    ...actual,
    ...apiMocks,
  };
});

const ADMIN_USER: CurrentUser = {
  id: 'u-admin',
  email: 'admin@acme.test',
  tenant_id: 't-acme',
  tenant_name: 'Acme',
  roles: ['admin'],
  created_at: '2026-01-01T00:00:00Z',
  logo_url: null,
};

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

const MODEL_GOVERNANCE: ModelGovernance = {
  allowed_models: [{ model_id: 'anthropic/claude-opus-4.8', tier: 'frontier' }],
  tiers: [{ id: 'frontier', description: 'Highest-capability tier.' }],
};

const RISK_TIERS: RiskTierList = {
  items: [
    {
      tier: 'T0',
      description: 'Read-only: retrieve, answer, summarize, draft-in-chat, and read-only tools.',
      approval: 'none',
    },
    {
      tier: 'T1',
      description: 'Reversible internal write: collections, documents, artifacts, tenant settings.',
      approval: 'authorized owner or role; audited',
    },
    {
      tier: 'T2',
      description: 'Consequential / external write: run_python, external MCP writes.',
      approval: 'recorded approval + stated risk tier; audited',
    },
    {
      tier: 'T3',
      description: 'Destructive / irreversible external. Not currently shipped.',
      approval: 'explicit human approval + confirmation (never auto-approved)',
    },
  ],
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

beforeEach(() => {
  Object.values(apiMocks).forEach((fn) => fn.mockReset());
  apiMocks.hasAccessToken.mockReturnValue(true);
  apiMocks.getCurrentUser.mockResolvedValue(ADMIN_USER);
  apiMocks.listMembers.mockResolvedValue(MEMBERS);
  apiMocks.listGroups.mockResolvedValue(GROUPS);
  apiMocks.getModelGovernance.mockResolvedValue(MODEL_GOVERNANCE);
  apiMocks.getRiskTiers.mockResolvedValue(RISK_TIERS);
  apiMocks.getToolPolicy.mockResolvedValue(TOOL_POLICY);
  apiMocks.getSandboxPolicy.mockResolvedValue(SANDBOX_POLICY);
  apiMocks.getAutonomyPolicy.mockResolvedValue(AUTONOMY_POLICY);
  apiMocks.listLlmProviders.mockResolvedValue({ items: [] });
  apiMocks.listIdentityProviders.mockResolvedValue({ items: [] });
  apiMocks.listTenantDomains.mockResolvedValue({ items: [] });
  apiMocks.getTenantAuthPolicy.mockResolvedValue({
    tenant_id: 't-acme',
    auth_mode: 'local_only',
    default_idp_id: null,
    scim_enabled: false,
    break_glass_max_admins: 2,
  });
  apiMocks.listScimTokens.mockResolvedValue({ items: [] });
  apiMocks.listDatabaseControls.mockResolvedValue({ sources: [] });
});

describe('Admin governance copy truthfulness (#594)', () => {
  it('AdminHeader makes no global read-only-for-v1 claim and reflects audited controls', async () => {
    renderWithQuery(<AdminHeader />);
    expect(await screen.findByText('Acme')).toBeInTheDocument();
    expect(screen.queryByText(/read-only for v1/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/editing.*not available/i)).not.toBeInTheDocument();
    expect(screen.getByText(/audited/i)).toBeInTheDocument();
  });

  it('mutable governance panels clearly identify audited changes and never claim to be read-only', async () => {
    const panels = [
      { name: 'Groups', element: <GroupsPanel />, ready: () => screen.findByText('All members') },
      {
        name: 'Tools',
        element: <ToolGovernancePanel />,
        ready: () => screen.findByText('run_python'),
      },
      {
        name: 'Sandbox',
        element: <SandboxGovernancePanel />,
        ready: () => screen.findByRole('button', { name: /save policy/i }),
      },
      {
        name: 'Autonomy',
        element: <AutonomyGovernancePanel />,
        ready: () => screen.findByLabelText(/maximum autonomy/i),
      },
      {
        name: 'Branding',
        element: <BrandingPanel />,
        ready: () => screen.findByRole('button', { name: /upload logo/i }),
      },
      {
        name: 'Providers',
        element: <ProvidersPanel />,
        ready: () => screen.findByRole('button', { name: /add provider/i }),
      },
      {
        name: 'Database controls',
        element: <DatabaseControlsPanel />,
        ready: () => screen.findByText(/no database connections/i),
      },
    ];

    for (const panel of panels) {
      const view = renderWithQuery(panel.element);
      await panel.ready();
      const header = view.container.querySelector('header');
      expect(header, `${panel.name} header`).not.toBeNull();
      expect(within(header as HTMLElement).getByText(/^audited changes$/i)).toBeInTheDocument();
      expect(within(header as HTMLElement).queryByText(/read-only/i)).not.toBeInTheDocument();
      view.unmount();
    }

    const identityView = renderWithQuery(<IdentityPanel />);
    await screen.findByRole('button', { name: /save policy/i });
    const identityHeading = screen.getByRole('heading', { name: /identity & sso/i });
    const identityHeader = identityHeading.closest('div')?.parentElement as HTMLElement;
    expect(within(identityHeader).getByText(/^audited changes$/i)).toBeInTheDocument();
    expect(within(identityHeader).queryByText(/read-only/i)).not.toBeInTheDocument();
    identityView.unmount();
  });

  it('MembersPanel distinguishes its read-only roster from audited identity attestation', async () => {
    const view = renderWithQuery(<MembersPanel />);
    await screen.findByText('admin@acme.test');
    const header = view.container.querySelector('header') as HTMLElement;
    expect(within(header).getByText(/read-only roster.*audited attestation/i)).toBeInTheDocument();
    expect(header).toHaveTextContent(/read-only view/i);
    expect(header).toHaveTextContent(/audited t1 change/i);
  });

  it('read-only reference panels (Model governance & Approvals & risk) explicitly state Read-only', async () => {
    const modelView = renderWithQuery(<ModelGovernancePanel />);
    await screen.findByText('anthropic/claude-opus-4.8');
    expect(
      within(modelView.container.querySelector('header') as HTMLElement).getByText(/^read-only$/i),
    ).toBeInTheDocument();
    modelView.unmount();

    const riskView = renderWithQuery(<RiskTierPanel />);
    await screen.findByText(/read-only tools/i);
    const riskHeader = riskView.container.querySelector('header') as HTMLElement;
    expect(within(riskHeader).getByText(/^read-only$/i)).toBeInTheDocument();
    expect(riskHeader).toHaveTextContent(/configurable approval posture/i);
    expect(riskView.container).not.toHaveTextContent(/entire mvp is t0/i);
    expect(riskView.container).not.toHaveTextContent(/out of mvp/i);
  });

  it('RiskTierPanel preserves deadEndStatuses=[401, 403] without Retry', async () => {
    apiMocks.getRiskTiers.mockRejectedValue(new ApiError('unauthorized', 401));
    renderWithQuery(<RiskTierPanel />);
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/session has expired/i)).toBeInTheDocument();
    expect(within(alert).queryByRole('button', { name: /retry/i })).not.toBeInTheDocument();
  });

  it('DataMinimizationPanel shows accessible Not available in this build state with no faux controls', () => {
    render(<DataMinimizationPanel />);
    const region = screen.getByRole('region', { name: /^data minimization$/i });
    const describedBy = region.getAttribute('aria-describedby');
    expect(describedBy).toBeTruthy();
    const statusEl = document.getElementById(describedBy as string);
    expect(statusEl).not.toBeNull();
    expect(statusEl).toHaveTextContent(/not available in this build/i);
    // No obsolete "coming soon" or "will display ... read-only" claims.
    expect(screen.queryByText(/coming soon/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/display the tenant.*read-only/i)).not.toBeInTheDocument();
    // No interactive controls.
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    expect(screen.queryAllByRole('switch')).toHaveLength(0);
    expect(screen.queryAllByRole('checkbox')).toHaveLength(0);
    expect(screen.queryAllByRole('textbox')).toHaveLength(0);
    expect(screen.queryAllByRole('combobox')).toHaveLength(0);
  });

  it('AdminPage flags Data minimization as Unavailable in the tab list', async () => {
    renderWithQuery(
      <MemoryRouter>
        <AdminPage />
      </MemoryRouter>,
    );
    await screen.findByText('admin@acme.test');
    const dataTab = screen.getByRole('tab', { name: /data minimization/i });
    expect(dataTab).toHaveTextContent(/unavailable/i);
    expect(ADMIN_PANEL_CAPABILITIES.data.available).toBe(false);
  });
});

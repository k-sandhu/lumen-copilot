/**
 * `/admin` — the tenant admin console (#88/#122/#594, ADR-0007 §4). A
 * tenant-scoped header plus a segmented tab bar across the tenant's governance
 * surfaces — each a self-contained panel that owns its own loading / empty /
 * error states (frontend/AGENTS.md: every state, not just success) and declares
 * its true capability posture (read-only, audited changes, or unavailable in
 * this build) via `ADMIN_PANEL_CAPABILITIES`. Only one panel renders at a time;
 * the active tab's panel is a `role="tabpanel"` labelled by its tab. The page
 * body scrolls independently of the pinned shell chrome (min-h-0 + contained
 * overflow).
 *
 * Mutable surfaces (Groups, Identity & SSO, LLM providers, Tool governance,
 * Sandbox governance, Autonomy, Branding, Database sources/controls, and Member
 * identity attestation) perform audited tenant mutations; Model governance and
 * Approvals & risk are read-only references; Data minimization is clearly marked
 * unavailable in this build with no faux controls. The screen nests inside the
 * shell-aware PageChrome, so the top bar / nav / account menu / theme are the
 * SHELL's; this file refines CONTENT only. Each panel reads admin-only,
 * tenant-scoped data through the api/ boundary; a non-admin caller (403, INV-5)
 * or an expired session (401, INV-4) sees an actionable per-panel error rather
 * than a blank screen.
 */
import { useState, type ReactNode } from 'react';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { hasCapability, RequireCapability, useCurrentUser } from '@/features/auth';
import { PageChrome } from '@/components/PageChrome';
import { ScrollArea } from '@/components/ScrollArea';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { AdminHeader } from './AdminHeader';
import { AdminTabs, type AdminTab } from './AdminTabs';
import { adminTabIds } from './tabIds';
import { MembersPanel } from './MembersPanel';
import { GroupsPanel } from './GroupsPanel';
import { IdentityPanel } from './IdentityPanel';
import { ModelGovernancePanel } from './ModelGovernancePanel';
import { ProvidersPanel } from './ProvidersPanel';
import { RiskTierPanel } from './RiskTierPanel';
import { ToolGovernancePanel } from './ToolGovernancePanel';
import { SandboxGovernancePanel } from './SandboxGovernancePanel';
import { AutonomyGovernancePanel } from './AutonomyGovernancePanel';
import { DataMinimizationPanel } from './DataMinimizationPanel';
import { BrandingPanel } from './BrandingPanel';
import { DatabaseCatalogPanel } from './DatabaseCatalogPanel';
import { DatabaseControlsPanel } from './DatabaseControlsPanel';
import { ADMIN_PANEL_CAPABILITIES, type AdminPanelId } from '../model/panelCapabilities';

const TAB_PREFIX = 'admin';

type TabId = AdminPanelId;

const TABS: AdminTab[] = [
  { id: 'members', label: 'Members & roles', icon: 'user' },
  { id: 'groups', label: 'Groups', icon: 'lock' },
  { id: 'identity', label: 'Identity & SSO', icon: 'shield-check' },
  { id: 'models', label: 'Model governance', icon: 'database' },
  { id: 'providers', label: 'LLM providers', icon: 'plug' },
  { id: 'approvals', label: 'Approvals & risk', icon: 'shield-check' },
  { id: 'tools', label: 'Tool governance', icon: 'sliders' },
  { id: 'sandbox', label: 'Sandbox governance', icon: 'shield-check' },
  { id: 'autonomy', label: 'Autonomy', icon: 'shield-check' },
  { id: 'branding', label: 'Branding', icon: 'sparkles' },
  {
    id: 'data',
    label: 'Data minimization',
    icon: 'lock',
    unavailable: !ADMIN_PANEL_CAPABILITIES.data.available,
  },
];
const ALL_TABS: AdminTab[] = [
  ...TABS,
  { id: 'database-sources', label: 'Database sources', icon: 'database' },
  { id: 'database-controls', label: 'Database controls', icon: 'database' },
];

const PANELS: Record<TabId, { label: string; render: () => ReactNode }> = {
  members: { label: 'Members', render: () => <MembersPanel /> },
  groups: { label: 'Groups', render: () => <GroupsPanel /> },
  identity: { label: 'Identity & SSO', render: () => <IdentityPanel /> },
  models: { label: 'Model governance', render: () => <ModelGovernancePanel /> },
  providers: { label: 'LLM providers', render: () => <ProvidersPanel /> },
  approvals: { label: 'Risk tiers', render: () => <RiskTierPanel /> },
  tools: { label: 'Tool governance', render: () => <ToolGovernancePanel /> },
  sandbox: { label: 'Sandbox governance', render: () => <SandboxGovernancePanel /> },
  autonomy: { label: 'Autonomy cap', render: () => <AutonomyGovernancePanel /> },
  branding: { label: 'Branding', render: () => <BrandingPanel /> },
  data: { label: 'Data minimization', render: () => <DataMinimizationPanel /> },
  'database-sources': { label: 'Database sources', render: () => <DatabaseCatalogPanel /> },
  'database-controls': { label: 'Database controls', render: () => <DatabaseControlsPanel /> },
};

export function AdminPage() {
  return (
    <RequireCapability
      capability="admin.access"
      resourceLabel="the admin console"
      allowedLabel="tenant admins"
    >
      <AdminConsole />
    </RequireCapability>
  );
}

function AdminConsole() {
  const [section, setActive] = useState<TabId>('members');
  const me = useCurrentUser();
  const canArrange = me.isSuccess && hasCapability(me.data?.roles, 'admin.access');
  const databaseSection = section === 'database-sources' || section === 'database-controls';
  const active = databaseSection && !canArrange ? 'members' : section;
  const panel = PANELS[active];
  const ids = adminTabIds(TAB_PREFIX, active);
  const content = <ErrorBoundary label={panel.label}>{panel.render()}</ErrorBoundary>;

  return (
    <PageChrome title="Admin">
      <div className="flex h-full min-h-0 flex-col">
        <AdminHeader />
        <div className="min-h-0 flex-1">
          <ScrollArea viewportClassName="px-6 py-6 lg:pt-8">
            <div className="mx-auto grid max-w-6xl grid-cols-1 items-start gap-6 lg:grid-cols-[240px_minmax(0,1fr)]">
              <AdminTabs
                tabs={canArrange ? ALL_TABS : TABS}
                value={active}
                onChange={(id) => setActive(id as TabId)}
                idPrefix={TAB_PREFIX}
              />
              <div
                role="tabpanel"
                id={ids.panel}
                aria-labelledby={ids.tab}
                tabIndex={0}
                className="min-w-0 rounded-[var(--r-lg)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-[var(--bg)]"
              >
                {canArrange && active !== 'database-sources' ? (
                  <WorkspacePanel
                    workspace="admin"
                    panel={active}
                    label={panel.label}
                    className="lg:-mt-[1.85rem]"
                  >
                    {content}
                  </WorkspacePanel>
                ) : (
                  content
                )}
              </div>
            </div>
          </ScrollArea>
        </div>
      </div>
    </PageChrome>
  );
}

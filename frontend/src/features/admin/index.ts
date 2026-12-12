/**
 * Public surface of the admin feature slice (issue #88, #223, #540, #594). Routes
 * and other modules import from here, never from deep paths (frontend/AGENTS.md:
 * no cross-feature deep imports). Each panel's capability posture (read-only,
 * audited changes, or unavailable in this build) is defined in
 * `ADMIN_PANEL_CAPABILITIES`.
 */
export { AdminPage } from './components/AdminPage';
export { AdminHeader } from './components/AdminHeader';
export { AdminTabs, type AdminTab } from './components/AdminTabs';
export { adminTabIds } from './components/tabIds';
export { MembersPanel } from './components/MembersPanel';
export { GroupsPanel } from './components/GroupsPanel';
export { GroupMembersSection } from './components/GroupMembersSection';
export { ModelGovernancePanel } from './components/ModelGovernancePanel';
export { RiskTierPanel } from './components/RiskTierPanel';
export { ToolGovernancePanel } from './components/ToolGovernancePanel';
export { SandboxGovernancePanel } from './components/SandboxGovernancePanel';
export { DataMinimizationPanel } from './components/DataMinimizationPanel';
export { DatabaseCatalogPanel } from './components/DatabaseCatalogPanel';
export { DatabaseControlsPanel } from './components/DatabaseControlsPanel';
export {
  ADMIN_PANEL_CAPABILITIES,
  type AdminPanelCapability,
  type AdminPanelId,
  type AdminPanelMode,
} from './model/panelCapabilities';
export {
  useMembers,
  useAttestMemberIdentity,
  useGroups,
  useGroupMembers,
  useCreateGroup,
  useRenameGroup,
  useDeleteGroup,
  useAddGroupMember,
  useRemoveGroupMember,
  useMemberRoster,
  groupKeys,
  memberRosterQueryKey,
  useModelGovernance,
  useRiskTiers,
  useToolPolicy,
  useUpdateToolPolicy,
  useSandboxPolicy,
  useUpdateSandboxPolicy,
  membersQueryKey,
  modelGovernanceQueryKey,
  riskTiersQueryKey,
  toolPolicyQueryKey,
  sandboxPolicyQueryKey,
} from './model/queries';

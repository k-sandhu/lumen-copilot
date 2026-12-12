/**
 * Single source of truth for each Admin panel's capability posture (#594).
 *
 * Keeps tab indicators, panel headers, and copy truthful so no mutable surface
 * is ever described as read-only and unavailable surfaces are never presented
 * as operative controls.
 */
export type AdminPanelId =
  | 'members'
  | 'groups'
  | 'identity'
  | 'models'
  | 'providers'
  | 'approvals'
  | 'tools'
  | 'sandbox'
  | 'autonomy'
  | 'branding'
  | 'data'
  | 'database-sources'
  | 'database-controls';

export type AdminPanelMode = 'read_only' | 'mutable' | 'unavailable';

export interface AdminPanelCapability {
  readonly id: AdminPanelId;
  readonly mode: AdminPanelMode;
  readonly available: boolean;
  readonly badgeLabel: string;
  readonly unavailableReason?: string;
}

export const ADMIN_PANEL_CAPABILITIES: Readonly<Record<AdminPanelId, AdminPanelCapability>> = {
  members: {
    id: 'members',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Read-only roster · Audited attestation',
  },
  groups: {
    id: 'groups',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Audited changes',
  },
  identity: {
    id: 'identity',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Audited changes',
  },
  models: {
    id: 'models',
    mode: 'read_only',
    available: true,
    badgeLabel: 'Read-only',
  },
  providers: {
    id: 'providers',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Audited changes',
  },
  approvals: {
    id: 'approvals',
    mode: 'read_only',
    available: true,
    badgeLabel: 'Read-only',
  },
  tools: {
    id: 'tools',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Audited changes',
  },
  sandbox: {
    id: 'sandbox',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Audited changes',
  },
  autonomy: {
    id: 'autonomy',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Audited changes',
  },
  branding: {
    id: 'branding',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Audited changes',
  },
  data: {
    id: 'data',
    mode: 'unavailable',
    available: false,
    badgeLabel: 'Not available in this build',
    unavailableReason:
      'Data-minimization, retention, and redaction policy controls are not exposed by this build.',
  },
  'database-sources': {
    id: 'database-sources',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Audited changes',
  },
  'database-controls': {
    id: 'database-controls',
    mode: 'mutable',
    available: true,
    badgeLabel: 'Audited changes',
  },
};

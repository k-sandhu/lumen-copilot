/**
 * DataMinimizationPanel — informational notice for Data minimization (#122, #594).
 *
 * The frozen contract (`contracts/openapi.yaml` §admin) exposes no tenant
 * data-minimization, retention, or redaction policy endpoint, and neither spec
 * 0003 nor spec 0004 defines or enforces tenant-level data-minimization defaults.
 *
 * Availability is derived from `ADMIN_PANEL_CAPABILITIES.data` (overridable via
 * the `capability` prop when backend capability metadata becomes available).
 * When unavailable in this build, the panel renders a clear, accessible
 * "Not available in this build" status associated via `aria-describedby`, with
 * zero interactive controls, zero invented policy defaults, and zero audit
 * events.
 */
import { Icon } from '@/ui';
import { ADMIN_PANEL_CAPABILITIES, type AdminPanelCapability } from '../model/panelCapabilities';
import { PanelCapabilityBadge } from './PanelState';

export interface DataMinimizationPanelProps {
  /** Capability metadata controlling whether this surface is available in the current build. */
  capability?: AdminPanelCapability;
}

export function DataMinimizationPanel({
  capability = ADMIN_PANEL_CAPABILITIES.data,
}: DataMinimizationPanelProps) {
  const unavailable = !capability.available;
  const statusId = 'admin-datamin-status';

  return (
    <section
      aria-labelledby="admin-datamin-heading"
      aria-describedby={statusId}
      className="lc-surface-card overflow-hidden"
    >
      <header className="border-b border-border px-5 py-4">
        <div className="flex flex-wrap items-center gap-2">
          <h2 id="admin-datamin-heading" className="text-sm font-semibold text-foreground">
            Data minimization
          </h2>
          <PanelCapabilityBadge capability={capability} />
        </div>
        <p id={statusId} className="mt-0.5 text-xs text-foreground-muted">
          {unavailable
            ? 'Not available in this build — no tenant data-minimization, retention, or redaction policy API is exposed.'
            : 'Tenant data-minimization policy capability is reported as available by the server.'}
        </p>
      </header>

      <div role="note" className="space-y-3 px-5 py-4 text-sm text-foreground-muted">
        {unavailable ? (
          <>
            <p className="flex items-start gap-2.5">
              <Icon name="lock" aria-hidden="true" className="mt-0.5 shrink-0 text-foreground" />
              <span>
                Data-minimization controls (source exclusion, retention, and redaction policies) are{' '}
                <span className="font-medium text-foreground">not available in this build</span>. No
                backend policy endpoint is defined in the contract or enforced by this server.
              </span>
            </p>
            <p className="pl-6">
              No controls are offered here, no policy defaults are claimed, and viewing this notice
              makes no changes and records no audit events.
            </p>
          </>
        ) : (
          <p className="flex items-start gap-2.5">
            <Icon name="lock" aria-hidden="true" className="mt-0.5 shrink-0 text-foreground" />
            <span>
              {capability.unavailableReason ??
                'Data-minimization policy controls are enabled by server capability metadata.'}
            </span>
          </p>
        )}
      </div>
    </section>
  );
}

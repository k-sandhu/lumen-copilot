/**
 * AdminHeader — the tenant-scoped header for the read-only admin console (#122,
 * admin.html: "Admin · <tenant> · governance, models, and data controls"). The
 * tenant identity is the REAL principal the app already loads (GET /auth/me, via
 * useCurrentUser): we lead with the human-readable `tenant_name` (#247) and keep
 * the raw `tenant_id` in the tooltip for support — never inventing data (AGENTS.md
 * scope guard). Tenant isolation is a hard invariant (spec 0004 INV-1).
 *
 * Like every async surface (frontend/AGENTS.md), it never shows a blank or stuck
 * value: loading and unavailable both resolve to legible text.
 */
import { Icon } from '@/ui';
import { useCurrentUser } from '@/features/auth';

export function AdminHeader() {
  const me = useCurrentUser();

  const tenant = me.isLoading
    ? 'loading tenant…'
    : me.isError || !me.data
      ? 'tenant unavailable'
      : me.data.tenant_name;
  const idHint = me.data ? `Tenant ID: ${me.data.tenant_id}` : undefined;

  return (
    <header className="lc-page-header">
      <div className="lc-page-header__inner mx-auto max-w-6xl">
        <div className="min-w-0">
          <span className="lc-page-header__eyebrow">Tenant Governance</span>
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="lc-page-header__title">Admin</h1>
            <span
              aria-live="polite"
              className="inline-flex items-center gap-1.5 rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] px-2.5 py-0.5 text-xs font-medium text-[var(--accent-strong)]"
            >
              <Icon name="shield-check" className="!h-3 !w-3" />
              <span>Tenant</span>
              <span className="font-semibold text-foreground" title={idHint}>
                {tenant}
              </span>
            </span>
          </div>
          <p className="lc-page-header__sub">Governance, models, and data controls.</p>
        </div>
        <div className="max-w-md rounded-[var(--r-md)] border border-border bg-surface-muted/70 px-3 py-2 text-xs leading-relaxed text-foreground-muted">
          Read-only for v1: viewing members, model policy, approval tiers, and data-minimization
          policy. Editing them is gated behind read-before-write controls and is not available here.
        </div>
      </div>
    </header>
  );
}

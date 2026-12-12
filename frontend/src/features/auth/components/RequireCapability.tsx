/**
 * RequireCapability (#363) — the route-level gate for a privileged screen. It
 * renders its children ONLY once `/auth/me` has resolved to a principal whose
 * roles grant `capability`; until then nothing privileged mounts and none of
 * the screen's queries start:
 *
 *   principal loading  → neutral "Checking access…" status
 *   principal error    → fail-closed alert with Retry (never the screen)
 *   wrong role         → one accessible forbidden page (single h1, focused,
 *                        safe copy, a way home) — nothing from the URL echoed
 *   allowed            → children
 *
 * Progressive disclosure only: the backend's 403 (INV-5) stays the
 * enforcement, and the screen keeps its own 403 state for a role revoked
 * mid-session. On a principal switch the query cache is cleared
 * (`PrincipalLifecycle`), so the gate drops back to "loading" rather than
 * showing the previous principal's screen.
 */
import { useEffect, useId, useRef, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon } from '@/ui';
import { hasCapability, type Capability } from '../model/capabilities';
import { useCurrentUser } from '../model/queries';

interface RequireCapabilityProps {
  capability: Capability;
  /** What the screen is, for the forbidden copy, e.g. "the audit log". */
  resourceLabel: string;
  /** Who may use it, for the forbidden copy, e.g. "admin and security roles". */
  allowedLabel: string;
  children: ReactNode;
}

export function RequireCapability(props: RequireCapabilityProps) {
  // Remount synchronously on principal/tenant transitions (#356) so an active
  // query observer can never hold onto the previous principal's roles or chrome.
  const scope = usePrincipalScopeKey();
  return <RequireCapabilityGate key={scope} {...props} />;
}

function RequireCapabilityGate({
  capability,
  resourceLabel,
  allowedLabel,
  children,
}: RequireCapabilityProps) {
  const me = useCurrentUser();

  if (me.isPending) {
    return (
      <div className="flex flex-1 items-center justify-center bg-[var(--bg)] p-6">
        <div
          role="status"
          aria-live="polite"
          className="lc-surface-card flex w-full max-w-xs flex-col items-center gap-4 px-7 py-8 text-center"
        >
          <span
            aria-hidden="true"
            className="grid h-10 w-10 place-items-center rounded-[var(--r-md)] border border-border bg-surface-muted text-foreground-muted"
          >
            <Icon name="shield-check" className="!h-5 !w-5" />
          </span>
          <p className="text-sm font-medium text-foreground">Checking access…</p>
          <div className="lc-skeleton w-full" style={{ height: 6 }} aria-hidden="true" />
        </div>
      </div>
    );
  }

  if (me.isError) {
    return (
      <div className="flex flex-1 items-center justify-center bg-[var(--bg)] p-6">
        <div
          role="alert"
          className="lc-surface-card flex w-full max-w-md flex-col items-center gap-3 p-7 text-center text-sm"
        >
          <span
            aria-hidden="true"
            className="grid h-12 w-12 place-items-center rounded-xl border border-danger/30 bg-danger/10 text-danger"
          >
            <Icon name="alert-triangle" className="!h-6 !w-6" />
          </span>
          <p className="font-semibold text-foreground">Couldn’t verify your access</p>
          <p className="text-foreground-muted">Your account details didn’t load. Try again.</p>
          <button
            type="button"
            onClick={() => void me.refetch()}
            disabled={me.isFetching}
            className="lc-btn-secondary mt-1"
          >
            {me.isFetching ? 'Retrying…' : 'Retry'}
          </button>
        </div>
      </div>
    );
  }

  if (!hasCapability(me.data.roles, capability)) {
    return <Forbidden resourceLabel={resourceLabel} allowedLabel={allowedLabel} />;
  }

  return <>{children}</>;
}

function Forbidden({
  resourceLabel,
  allowedLabel,
}: {
  resourceLabel: string;
  allowedLabel: string;
}) {
  const headingId = useId();
  const headingRef = useRef<HTMLHeadingElement>(null);
  // Managed focus: land screen-reader and keyboard users on the explanation.
  useEffect(() => {
    headingRef.current?.focus();
  }, []);

  return (
    <div className="flex flex-1 items-center justify-center bg-[var(--bg)] p-6">
      <section
        aria-labelledby={headingId}
        className="lc-surface-card flex w-full max-w-md flex-col items-center gap-4 p-8 text-center text-sm"
      >
        <span
          aria-hidden="true"
          className="grid h-10 w-10 place-items-center rounded-[var(--r-md)] border border-border bg-surface-muted text-foreground-muted"
        >
          <Icon name="lock" className="!h-5 !w-5" />
        </span>
        <div className="space-y-1.5">
          <h1
            id={headingId}
            ref={headingRef}
            tabIndex={-1}
            className="text-lg font-semibold tracking-tight text-foreground focus:outline-none"
          >
            You don’t have access to {resourceLabel}
          </h1>
          <p className="leading-relaxed text-foreground-muted">
            {resourceLabel.charAt(0).toUpperCase() + resourceLabel.slice(1)} is available to{' '}
            {allowedLabel}. Ask a tenant admin if you need access.
          </p>
        </div>
        <div className="pt-1">
          <Link to="/chat" className="lc-btn-secondary no-underline">
            Back to Assistant
          </Link>
        </div>
      </section>
    </div>
  );
}

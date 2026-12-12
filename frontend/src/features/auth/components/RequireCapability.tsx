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

export function RequireCapability({
  capability,
  resourceLabel,
  allowedLabel,
  children,
}: RequireCapabilityProps) {
  const me = useCurrentUser();

  if (me.isPending) {
    return (
      <div
        role="status"
        aria-live="polite"
        className="flex flex-1 items-center justify-center p-6 text-sm text-foreground-muted"
      >
        Checking access…
      </div>
    );
  }

  if (me.isError) {
    return (
      <div role="alert" className="space-y-2 p-6 text-sm">
        <p className="font-medium text-danger">Couldn’t verify your access</p>
        <p className="text-foreground-muted">Your account details didn’t load. Try again.</p>
        <button
          type="button"
          onClick={() => void me.refetch()}
          disabled={me.isFetching}
          className="rounded-md border border-border bg-surface px-3 py-1.5 hover:bg-surface-muted disabled:opacity-60"
        >
          {me.isFetching ? 'Retrying…' : 'Retry'}
        </button>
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
    <section
      aria-labelledby={headingId}
      className="mx-auto flex max-w-md flex-1 flex-col justify-center gap-3 p-6 text-sm"
    >
      <h1
        id={headingId}
        ref={headingRef}
        tabIndex={-1}
        className="text-lg font-semibold focus:outline-none"
      >
        You don’t have access to {resourceLabel}
      </h1>
      <p className="text-foreground-muted">
        {resourceLabel.charAt(0).toUpperCase() + resourceLabel.slice(1)} is available to{' '}
        {allowedLabel}. Ask a tenant admin if you need access.
      </p>
      <p>
        <Link
          to="/chat"
          className="inline-flex rounded-md border border-border px-3 py-1.5 hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          Back to Assistant
        </Link>
      </p>
    </section>
  );
}

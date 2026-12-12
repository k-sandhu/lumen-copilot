/**
 * RouteGuard (AC-3) — the single auth gate around the app shell.
 *
 *   unknown          → loading state (silent refresh in flight; no login flash)
 *   unauthenticated  → <LoginScreen/>
 *   authenticated    → children (the app shell)
 *
 * Mounts `useBootstrapSession` so a page reload re-establishes the session from
 * the httpOnly refresh cookie before deciding. A failed silent refresh anywhere
 * in the app clears the token, which the authStore observes → unauthenticated →
 * this guard swaps back to the login screen (AC-4).
 */
import type { ReactNode } from 'react';
import { Icon } from '@/ui';
import { useAuthStore } from '../model/authStore';
import { useBootstrapSession } from '../model/useBootstrapSession';
import { LoginScreen } from './LoginScreen';

export function RouteGuard({ children }: { children: ReactNode }) {
  useBootstrapSession();
  const status = useAuthStore((s) => s.status);

  if (status === 'unknown') {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg)] p-6 text-foreground">
        <div
          role="status"
          aria-live="polite"
          className="lc-surface-card flex w-full max-w-xs flex-col items-center gap-4 px-7 py-8 text-center"
        >
          <span
            aria-hidden="true"
            className="grid h-12 w-12 place-items-center rounded-xl text-[var(--accent-contrast)] shadow-md"
            style={{ background: 'var(--accent-grad)' }}
          >
            <Icon name="sparkles" className="!h-6 !w-6" />
          </span>
          <div className="space-y-1">
            <p className="text-sm font-semibold text-foreground">Restoring your session…</p>
            <p className="text-xs text-foreground-muted">Verifying workspace credentials</p>
          </div>
          <div className="lc-skeleton w-full" style={{ height: 6 }} aria-hidden="true" />
        </div>
      </div>
    );
  }

  if (status === 'unauthenticated') {
    return <LoginScreen />;
  }

  return <>{children}</>;
}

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
import { lazy, Suspense, useLayoutEffect, useRef, type ReactNode } from 'react';
import { useInRouterContext, useLocation, useNavigate } from 'react-router-dom';
import { registerPrincipalScopedReset } from '@/lib/principalScopedState';
import { Icon } from '@/ui';
import { useAuthStore, type AuthStatus } from '../model/authStore';
import { useBootstrapSession } from '../model/useBootstrapSession';

const LoginScreen = lazy(() => import('./LoginScreen').then((m) => ({ default: m.LoginScreen })));

function AuthStatusCard({ title, subtitle }: { title: string; subtitle: string }) {
  return (
    <div className="flex min-h-screen items-center justify-center bg-[var(--bg)] p-6 text-foreground">
      <div
        role="status"
        aria-live="polite"
        className="lc-surface-card flex w-full max-w-xs flex-col items-center gap-4 px-7 py-8 text-center"
      >
        <span
          aria-hidden="true"
          className="grid h-10 w-10 place-items-center rounded-[var(--r-md)] border border-border bg-surface-muted text-foreground-muted"
        >
          <Icon name="sparkles" className="!h-5 !w-5" />
        </span>
        <div className="space-y-1">
          <p className="text-sm font-semibold text-foreground">{title}</p>
          <p className="text-xs text-foreground-muted">{subtitle}</p>
        </div>
        <div className="lc-skeleton w-full" style={{ height: 6 }} aria-hidden="true" />
      </div>
    </div>
  );
}

function isChatSessionPath(pathname: string): boolean {
  return pathname === '/c' || pathname.startsWith('/c/');
}

function ChatSessionRouteReset({ status }: { status: AuthStatus }) {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const latestRef = useRef({ pathname, status });
  latestRef.current = { pathname, status };

  // Leaving an authenticated session (logout, failed refresh, or direct
  // principal switch) must drop any `/c/:sessionId` URL immediately so the
  // previous user's session id never survives into the next login (#903).
  useLayoutEffect(
    () =>
      registerPrincipalScopedReset(() => {
        const { pathname: currentPath, status: currentStatus } = latestRef.current;
        if (currentStatus === 'authenticated' && isChatSessionPath(currentPath)) {
          navigate('/', { replace: true });
        }
      }),
    [navigate],
  );

  // Also scrub `/c/:sessionId` whenever the guard is unauthenticated (e.g.
  // reload after session expiry / revoked cookie before AppShell mounts).
  useLayoutEffect(() => {
    if (status === 'unauthenticated' && isChatSessionPath(pathname)) {
      navigate('/', { replace: true });
    }
  }, [status, pathname, navigate]);

  return null;
}

export function RouteGuard({ children }: { children: ReactNode }) {
  useBootstrapSession();
  const status = useAuthStore((s) => s.status);
  const inRouter = useInRouterContext();
  const routeReset = inRouter ? <ChatSessionRouteReset status={status} /> : null;

  if (status === 'unknown') {
    return (
      <>
        {routeReset}
        <AuthStatusCard
          title="Restoring your session…"
          subtitle="Verifying workspace credentials"
        />
      </>
    );
  }

  if (status === 'unauthenticated') {
    return (
      <>
        {routeReset}
        <Suspense
          fallback={
            <AuthStatusCard title="Loading sign-in…" subtitle="Preparing workspace sign-in" />
          }
        >
          <LoginScreen />
        </Suspense>
      </>
    );
  }

  return (
    <>
      {routeReset}
      {children}
    </>
  );
}

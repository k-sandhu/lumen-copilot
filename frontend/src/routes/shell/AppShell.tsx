import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Outlet, useLocation, useNavigate } from 'react-router-dom';
import { CommandPalette, useCommandPalette } from '@/ui';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { registerPrincipalScopedReset } from '@/lib/principalScopedState';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Brand } from './Brand';
import { TopBar } from './TopBar';
import { NavRail, MobileNavigation, NAVIGATION_ID } from './NavRail';
import { useShellCommands } from './useShellCommands';
import { InAppShellProvider } from './ShellContext';
import './shell.css';

const MOBILE_QUERY = '(max-width: 880px)';

function useIsMobile(): boolean {
  const [isMobile, setIsMobile] = useState(() => window.matchMedia(MOBILE_QUERY).matches);
  useEffect(() => {
    const mql = window.matchMedia(MOBILE_QUERY);
    const update = () => setIsMobile(mql.matches);
    mql.addEventListener('change', update);
    return () => mql.removeEventListener('change', update);
  }, []);
  return isMobile;
}

export function AppShell() {
  const scope = usePrincipalScopeKey();
  const navigate = useNavigate();
  const { pathname } = useLocation();

  useLayoutEffect(
    () =>
      registerPrincipalScopedReset(() => {
        if (pathname.startsWith('/c/')) navigate('/', { replace: true });
      }),
    [navigate, pathname],
  );

  return <AccountShell key={scope} />;
}

function AccountShell() {
  const { open: paletteOpen, setOpen: setPaletteOpen } = useCommandPalette();
  const commands = useShellCommands();
  const isMobile = useIsMobile();
  const { pathname } = useLocation();
  const mainRef = useRef<HTMLElement>(null);
  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const mobileVisible = isMobile && mobileOpen && !paletteOpen;

  const focusMain = useCallback(() => {
    mainRef.current?.focus();
    mainRef.current?.scrollTo?.(0, 0);
  }, []);

  useEffect(() => {
    if (!isMobile || paletteOpen) setMobileOpen(false);
  }, [isMobile, paletteOpen]);

  useEffect(() => {
    setMobileOpen(false);
    setPaletteOpen(false);
    focusMain();
  }, [pathname, setPaletteOpen, focusMain]);

  const closeMobile = useCallback(() => setMobileOpen(false), []);
  const followMobileLink = useCallback(() => {
    closeMobile();
    // Focus the destination after the modal has restored its opener. This
    // also handles selecting the link for the current page.
    requestAnimationFrame(() => mainRef.current?.focus());
  }, [closeMobile]);
  const toggleRail = useCallback(() => {
    if (isMobile) setMobileOpen((value) => !value);
    else setCollapsed((value) => !value);
  }, [isMobile]);

  const railState = isMobile
    ? mobileVisible
      ? 'open'
      : 'closed'
    : collapsed
      ? 'collapsed'
      : 'expanded';

  return (
    <div className="lc-shell" data-rail={railState}>
      <a href="#main-content" className="lc-skip">
        Skip to content
      </a>
      <Brand />
      <TopBar
        onOpenPalette={() => setPaletteOpen(true)}
        onToggleRail={toggleRail}
        navigationExpanded={isMobile ? mobileVisible : !collapsed}
        navigationId={!isMobile || mobileVisible ? NAVIGATION_ID : undefined}
      />
      {!isMobile && <NavRail compact={collapsed} />}
      {mobileVisible && <MobileNavigation onClose={closeMobile} onNavigate={followMobileLink} />}

      <main className="lc-shell__main" id="main-content" ref={mainRef} tabIndex={-1}>
        <ErrorBoundary label="Screen">
          <InAppShellProvider value={true}>
            <Outlet />
          </InAppShellProvider>
        </ErrorBoundary>
      </main>

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        items={commands}
        placeholder="Search commands…"
      />
    </div>
  );
}

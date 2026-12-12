import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { Outlet, useLocation, useNavigate } from 'react-router-dom';
import { useCommandPalette } from '@/ui';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { registerPrincipalScopedReset } from '@/lib/principalScopedState';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Brand } from './Brand';
import { TopBar } from './TopBar';
import { NavRail, MobileNavigation, NAVIGATION_ID } from './NavRail';
import { InAppShellProvider, ShellModalProvider } from './ShellContext';
import { useWorkspaceNarrow } from '../useWorkspaceNarrow';
import './shell.css';

const ShellCommandPalette = lazy(() =>
  import('./ShellCommandPalette').then((m) => ({ default: m.ShellCommandPalette })),
);

export function AppShell() {
  const scope = usePrincipalScopeKey();
  const navigate = useNavigate();
  const { pathname } = useLocation();

  useLayoutEffect(
    () =>
      registerPrincipalScopedReset(() => {
        if (pathname === '/c' || pathname.startsWith('/c/')) navigate('/', { replace: true });
      }),
    [navigate, pathname],
  );

  return <AccountShell key={scope} />;
}

function AccountShell() {
  const taskSheetActive = useRef(false);
  const mayOpenPalette = useCallback(() => !taskSheetActive.current, []);
  const { open: paletteOpen, setOpen: setPaletteOpen } = useCommandPalette(mayOpenPalette);
  const isMobile = useWorkspaceNarrow();
  const { pathname, search, hash } = useLocation();
  const navigate = useNavigate();
  const mainRef = useRef<HTMLElement>(null);
  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  // Keep the palette chunk unrequested until first open, then keep it mounted
  // so closing runs CommandPalette's focus-restoration effect and subsequent
  // opens never suspend or flicker (#914).
  const [paletteMounted, setPaletteMounted] = useState(false);
  if (paletteOpen && !paletteMounted) {
    setPaletteMounted(true);
  }
  const mobileVisible = isMobile && mobileOpen && !paletteOpen;
  const shellModalOpen = mobileVisible || paletteOpen;
  const shellModal = useMemo(
    () => ({
      shellModalOpen,
      setTaskSheetActive: (active: boolean) => {
        taskSheetActive.current = active;
      },
    }),
    [shellModalOpen],
  );

  const navigateFromPalette = useCallback(
    (destination: string) => {
      if (destination !== pathname || search || hash) navigate(destination);
      // The palette restores its opener when closing. Move focus after that,
      // even when the command resolved to the current route.
      requestAnimationFrame(() => {
        if (!taskSheetActive.current) mainRef.current?.focus();
      });
    },
    [navigate, pathname, search, hash],
  );
  const closePalette = useCallback(() => setPaletteOpen(false), [setPaletteOpen]);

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
    if (isMobile) {
      if (!taskSheetActive.current) setMobileOpen((value) => !value);
    } else setCollapsed((value) => !value);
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
            <ShellModalProvider value={shellModal}>
              <Outlet />
            </ShellModalProvider>
          </InAppShellProvider>
        </ErrorBoundary>
      </main>

      {paletteMounted ? (
        <Suspense fallback={null}>
          <ShellCommandPalette
            open={paletteOpen}
            onClose={closePalette}
            onNavigate={navigateFromPalette}
          />
        </Suspense>
      ) : null}
    </div>
  );
}

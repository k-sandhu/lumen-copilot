import { useRef, type MouseEvent } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { Icon } from '@/ui';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/Tooltip';
import { cn } from '@/lib/cn';
import { useFocusTrap } from '@/lib/useFocusTrap';
import { useCurrentUser } from '@/features/auth';
import { featureNavItems, featureRoutes } from '@/routes/discovery';
import { buildRailGroups, type RailLink } from './navModel';

export const NAVIGATION_ID = 'workspace-navigation';

function isActive(pathname: string, to: string): boolean {
  if (to === '/') return pathname === '/';
  if (to === '/chat' && pathname.startsWith('/c/')) return true;
  return pathname === to || pathname.startsWith(`${to}/`);
}

function RailItem({
  link,
  active,
  compact,
  onNavigate,
}: {
  link: RailLink;
  active: boolean;
  compact: boolean;
  onNavigate?: () => void;
}) {
  const body = (
    <>
      <Icon name={link.icon} />
      <span className="lc-navlink__label">{link.label}</span>
      {!link.available && <span className="lc-navlink__soon">Soon</span>}
    </>
  );

  if (!link.available) {
    return (
      <span
        className="lc-navlink is-disabled"
        aria-disabled="true"
        title={`${link.label} — coming soon`}
      >
        {body}
      </span>
    );
  }

  function follow(event: MouseEvent<HTMLAnchorElement>) {
    if (
      event.button === 0 &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.shiftKey &&
      !event.altKey
    ) {
      onNavigate?.();
    }
  }

  const destination = (
    <Link
      to={link.to}
      className={cn('lc-navlink', active && 'is-active')}
      aria-current={active ? 'page' : undefined}
      aria-label={compact ? link.label : undefined}
      onClick={follow}
    >
      {body}
    </Link>
  );

  if (!compact) return destination;
  return (
    <Tooltip>
      <TooltipTrigger asChild>{destination}</TooltipTrigger>
      <TooltipContent side="right">{link.label}</TooltipContent>
    </Tooltip>
  );
}

export function NavRail({
  compact = false,
  onNavigate,
}: {
  compact?: boolean;
  onNavigate?: () => void;
}) {
  const { pathname } = useLocation();
  const roles = useCurrentUser().data?.roles;
  const groups = buildRailGroups(featureNavItems, featureRoutes, roles);

  return (
    <WorkspacePanel
      as="aside"
      workspace="shell"
      panel="navigation"
      label="Primary navigation"
      className="lc-shell__rail"
      maxWideWidth={0.35}
      clampParentHeight
      reveal={!!onNavigate}
    >
      <nav id={NAVIGATION_ID} aria-label="Primary">
        {groups.map((group) => (
          <div key={group.label}>
            <div className="lc-rail__group-label">{group.label}</div>
            {group.links.map((link) => (
              <RailItem
                key={link.to}
                link={link}
                active={isActive(pathname, link.to)}
                compact={compact}
                onNavigate={onNavigate}
              />
            ))}
          </div>
        ))}
      </nav>
    </WorkspacePanel>
  );
}

export function MobileNavigation({
  onClose,
  onNavigate,
}: {
  onClose: () => void;
  onNavigate: () => void;
}) {
  const drawer = useRef<HTMLDivElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  useFocusTrap(true, drawer, onClose, { initialFocus: close });

  return (
    <div className="lc-shell__navigation-overlay">
      <button
        type="button"
        className="lc-shell__scrim"
        aria-hidden="true"
        tabIndex={-1}
        onClick={onClose}
        aria-label="Dismiss navigation"
      />
      <div
        ref={drawer}
        className="lc-shell__navigation-dialog"
        role="dialog"
        aria-modal="true"
        aria-label="Navigation"
        tabIndex={-1}
      >
        <header className="lc-shell__navigation-head">
          <h2>Navigate</h2>
          <button
            ref={close}
            type="button"
            className="lc-iconbtn--ghost"
            aria-label="Close navigation"
            onClick={onClose}
          >
            <Icon name="x" />
          </button>
        </header>
        <NavRail onNavigate={onNavigate} />
      </div>
    </div>
  );
}

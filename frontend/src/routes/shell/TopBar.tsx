/**
 * Top bar (issue #110) — the pinned chrome row: a rail-toggle button, the omni
 * bar (opens the command palette), and the trailing actions (appearance, tenant
 * pill, run inbox, account). Matches docs/wireframes (buildChrome) on
 * production tokens. Each control is its own component so the shell composes them.
 *
 * The bell (#595) is a real link to the existing Run Inbox (`/runs/inbox`) with an
 * accessible, capped unread count — not a general notification center (that is
 * #298). Loading/error simply omit the count; the link always works.
 */
import { NavLink } from 'react-router-dom';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/Tooltip';
import { Icon } from '@/ui';
import { OmniBar } from './OmniBar';
import { AppearanceMenu } from './AppearanceMenu';
import { TenantPill } from './TenantPill';
import { AccountMenu } from './AccountMenu';
import { useRunInboxUnread } from './useRunInboxUnread';

interface TopBarProps {
  onOpenPalette: () => void;
  onToggleRail: () => void;
  navigationExpanded?: boolean;
  navigationId?: string;
}

export function TopBar({
  onOpenPalette,
  onToggleRail,
  navigationExpanded,
  navigationId,
}: TopBarProps) {
  return (
    <header className="lc-shell__topbar">
      <button
        type="button"
        className="lc-iconbtn--ghost"
        onClick={onToggleRail}
        aria-label="Toggle navigation rail"
        aria-expanded={navigationExpanded}
        aria-controls={navigationId}
      >
        <Icon name="list" />
      </button>

      <OmniBar onOpen={onOpenPalette} />

      <div className="lc-shell__spacer" />

      <div className="lc-topbar__actions">
        <AppearanceMenu />
        <TenantPill />
        <RunInboxBell />
        <AccountMenu />
      </div>
    </header>
  );
}

/** The bell → Run Inbox link, with the unread run-delivery badge (#595). */
function RunInboxBell() {
  const unread = useRunInboxUnread();
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <NavLink
          to="/runs/inbox"
          className="lc-iconbtn--ghost lc-topbar__inbox"
          aria-label={unread ? `Run inbox, ${unread} unread` : 'Run inbox'}
        >
          <Icon name="bell" />
          {unread ? (
            <span className="lc-topbar__badge" data-testid="run-inbox-unread" aria-hidden="true">
              {unread}
            </span>
          ) : null}
        </NavLink>
      </TooltipTrigger>
      <TooltipContent>Run inbox</TooltipContent>
    </Tooltip>
  );
}

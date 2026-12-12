/**
 * RunsPage (#237, #238) — the body for the `/runs/*` surface (the run inbox +
 * history + detail). Contributes ONE route (`/runs/*`) and resolves its product
 * paths with a nested <Routes>:
 *
 *   /runs         → the run history list
 *   /runs/inbox   → the in-app run inbox (delivered completed runs, #238)
 *   /runs/:id     → the run detail (transcript, citations, outputs, error)
 *   anything else → back to the history (no blank pane)
 *
 * An ErrorBoundary around the feature root keeps a render crash from wedging the
 * app (frontend/AGENTS.md "Resilient").
 */
import { Link, NavLink, Navigate, Route, Routes, useParams } from 'react-router-dom';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { PageChrome } from '@/components/PageChrome';
import { Icon } from '@/ui';
import { RunHistory } from './RunHistory';
import { RunInbox } from './RunInbox';
import { RunDetail } from './RunDetail';

export function RunsPage() {
  return (
    <PageChrome title="Runs">
      <ErrorBoundary label="Runs">
        <Routes>
          <Route index element={<TabbedRuns tab="history" />} />
          <Route path="inbox" element={<TabbedRuns tab="inbox" />} />
          <Route path=":runId" element={<DetailRoute />} />
          <Route path="*" element={<Navigate to="/runs" replace />} />
        </Routes>
      </ErrorBoundary>
    </PageChrome>
  );
}

/** The two top-level run views (history + inbox) behind a unified header & pill-tab bar. */
function TabbedRuns({ tab }: { tab: 'history' | 'inbox' }) {
  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="lc-page-header">
        <div className="lc-page-header__inner">
          <div className="min-w-0">
            <span className="lc-page-header__eyebrow">
              <Icon name="inbox" aria-hidden="true" />
              Execution &amp; Delivery
            </span>
            <h1 className="lc-page-header__title">Run history</h1>
            <p className="lc-page-header__sub">
              Every scheduled and manual run — inspect grounded transcripts, citations, and inbox
              deliveries.
            </p>
          </div>
          <div className="lc-page-header__actions">
            <nav
              aria-label="Runs views"
              className="inline-flex items-center gap-1 rounded-lg border border-border bg-[var(--surface-3)] p-1"
            >
              <RunsTab to="/runs" end label="History" icon="list" />
              <RunsTab to="/runs/inbox" label="Inbox" icon="inbox" />
            </nav>
            <Link to="/schedules" className="lc-btn-secondary">
              <Icon name="calendar" className="shrink-0" />
              Schedules
            </Link>
          </div>
        </div>
      </header>

      <div className="min-h-0 flex-1">
        <WorkspacePanel
          workspace="runs"
          panel={tab}
          label={tab === 'inbox' ? 'Run inbox' : 'Run history'}
          clampParentHeight
          className="lc-workspace-panel--fill"
        >
          {tab === 'inbox' ? <RunInbox /> : <RunHistory />}
        </WorkspacePanel>
      </div>
    </div>
  );
}

function RunsTab({
  to,
  label,
  icon,
  end,
}: {
  to: string;
  label: string;
  icon: 'list' | 'inbox';
  end?: boolean;
}) {
  return (
    <NavLink
      to={to}
      end={end}
      className={({ isActive }) =>
        `inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
          isActive
            ? 'bg-surface font-semibold text-foreground shadow-sm'
            : 'text-foreground-muted hover:text-foreground'
        }`
      }
    >
      <Icon name={icon} className="shrink-0" aria-hidden="true" />
      {label}
    </NavLink>
  );
}

/** Reads the `:runId` param and hands it to the detail view. */
function DetailRoute() {
  const { runId } = useParams<{ runId: string }>();
  if (!runId) return <Navigate to="/runs" replace />;
  return <RunDetail runId={runId} />;
}

import { useCallback, useMemo, useState, type ReactNode } from 'react';
import { DatabaseChooser, DatabaseEditor } from './DatabaseEditor';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon } from '@/ui';
import { useDatabaseWorkspace } from '../model/useDatabaseWorkspace';
import type { DatabaseScope } from '../links';
import { QueryResult } from './QueryResult';
import './databaseWorkspace.css';

interface WorkspaceProps {
  initialScope?: DatabaseScope;
  sourcesLink?: ReactNode;
}

export function DatabaseWorkspace(props: WorkspaceProps = {}) {
  const accountKey = usePrincipalScopeKey();
  return <AccountWorkspace key={accountKey} {...props} />;
}

function AccountWorkspace({ initialScope, sourcesLink }: WorkspaceProps) {
  const db = useDatabaseWorkspace(initialScope);
  const { onResultVisibility } = db;
  const [resultPanelHidden, setResultPanelHidden] = useState(false);
  const noViews = db.catalog === 'ready' && db.sources.length === 0;
  const viewStats = useMemo(() => {
    if (!db.selectedView) return null;
    const cols = db.selectedView.columns;
    const filterable = cols.filter((c) => c.filterable).length;
    const aggregatable = cols.filter((c) => c.aggregatable).length;
    return { total: cols.length, filterable, aggregatable };
  }, [db.selectedView]);

  const handleResultVisibility = useCallback(
    (hidden: boolean) => {
      setResultPanelHidden(hidden);
      onResultVisibility(hidden);
    },
    [onResultVisibility],
  );

  return (
    <section
      className="db-workspace"
      aria-label="Databases workspace"
      data-empty={noViews || undefined}
    >
      <header className="lc-page-header db-workspace__page-header">
        <div className="lc-page-header__inner db-workspace__header-inner">
          <div>
            <h1 className="lc-page-header__title">Databases</h1>
            <p className="lc-page-header__sub">
              Inspect authorized read-only views, draft questions locally, and run verifiable
              parameterized SQL.
            </p>
          </div>
          <div className="lc-page-header__actions">
            {sourcesLink}
            <span className="lc-perm">
              <Icon name="shield-check" aria-hidden="true" /> Read-only governed
            </span>
            <button
              type="button"
              className="lc-btn-secondary"
              disabled={db.catalog === 'loading'}
              onClick={db.refreshCatalog}
            >
              Refresh sources
            </button>
          </div>
        </div>
      </header>

      <div className="db-workspace__content">
        {db.catalog === 'loading' && (
          <div role="status" className="db-workspace__banner">
            <Icon name="clock" />
            <span>Checking database access…</span>
          </div>
        )}
        {db.catalog === 'error' && (
          <div role="alert" className="db-workspace__banner db-workspace__banner--error">
            <Icon name="alert-triangle" />
            <span>Could not load database sources. Refresh sources to try again.</span>
          </div>
        )}
        {db.linkUnavailable && (
          <div role="status" className="db-workspace__banner">
            <Icon name="alert-triangle" />
            <span>This live source is unavailable.</span>
          </div>
        )}

        {noViews && (
          <section
            className="lc-empty-state db-workspace__empty-state"
            aria-label="Database access"
          >
            <div className="lc-empty-state__icon" aria-hidden="true">
              <Icon name="database" />
            </div>
            <div>
              <h2 className="lc-empty-state__title">
                No database views are available for this account.
              </h2>
              <p className="lc-empty-state__body">
                Lumen Copilot only queries operator-configured, read-only PostgreSQL views granted
                to your account. Ask your workspace administrator for view access, then refresh
                sources.
              </p>
            </div>
            <div className="lc-empty-state__actions">
              <button type="button" className="lc-btn-secondary" onClick={db.refreshCatalog}>
                Check access again
              </button>
            </div>
          </section>
        )}

        <section className="lc-surface-card db-workspace__scope-card" aria-label="Database source">
          <DatabaseChooser db={db} />
          {viewStats && (
            <div className="db-workspace__scope-meta" aria-label="Selected view summary">
              <span className="lc-badge">
                {viewStats.total} {viewStats.total === 1 ? 'column' : 'columns'}
              </span>
              {viewStats.filterable > 0 && (
                <span className="lc-badge lc-badge--info">{viewStats.filterable} filterable</span>
              )}
              {viewStats.aggregatable > 0 && (
                <span className="lc-badge lc-badge--ok">{viewStats.aggregatable} aggregatable</span>
              )}
              {db.selectedSource?.max_rows ? (
                <span className="lc-badge">Max {db.selectedSource.max_rows} rows/page</span>
              ) : null}
            </div>
          )}
        </section>

        <div className="db-workspace__grid">
          <WorkspacePanel
            workspace="databases"
            panel="schema"
            label="schema"
            as="aside"
            initialWidth={276}
            maxWideWidth={0.5}
            className="db-workspace__schema"
            data-empty={!db.selectedView || undefined}
            aria-label="View schema"
          >
            <div className="db-workspace__panel-content">
              <div className="db-workspace__panel-head">
                <h2>Schema</h2>
                {db.selectedView && (
                  <code className="db-workspace__view-chip">{db.selectedView.view}</code>
                )}
              </div>
              {!db.selectedView ? (
                <div className="db-empty-state">
                  <span className="db-empty-state__icon" aria-hidden="true">
                    <Icon name="list" />
                  </span>
                  <p className="db-workspace__message">Choose a view to see its columns.</p>
                </div>
              ) : (
                <ul className="db-workspace__columns">
                  {db.selectedView.columns.map((column) => (
                    <li key={column.name}>
                      <div className="db-workspace__col-head">
                        <strong>{column.label}</strong>
                        {column.label !== column.name && <code>{column.name}</code>}
                      </div>
                      <small className="db-workspace__col-type">
                        {column.kind}
                        {column.unit ? ` · ${column.unit}` : ''}
                        {column.precision === null ? '' : ` · precision ${column.precision}`}
                      </small>
                      {(column.filterable || column.orderable || column.aggregatable) && (
                        <div className="db-workspace__col-ops">
                          {column.filterable && <span className="db-op-tag">Filter</span>}
                          {column.orderable && <span className="db-op-tag">Sort</span>}
                          {column.aggregatable && (
                            <span className="db-op-tag db-op-tag--agg">Aggregate</span>
                          )}
                        </div>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </WorkspacePanel>

          <div className="db-workspace__editor-stack">
            <section className="lc-surface-card db-workspace__editor" aria-label="Query editor">
              <DatabaseEditor db={db} resultPanelHidden={resultPanelHidden} />
            </section>

            <WorkspacePanel
              workspace="databases"
              panel="results"
              label="results"
              className="db-workspace__results"
              data-empty={!db.result || undefined}
              aria-label="Database results"
              onVisibilityChange={handleResultVisibility}
            >
              <div className="db-workspace__panel-content">
                <div className="db-workspace__panel-head">
                  <h2>Results</h2>
                </div>
                {db.result ? (
                  <QueryResult result={db.result} onNextPage={db.nextPage} />
                ) : (
                  <div className="db-empty-state">
                    <span className="db-empty-state__icon" aria-hidden="true">
                      <Icon name={db.pending === 'querying' ? 'clock' : 'database'} />
                    </span>
                    <p className="db-workspace__message">
                      {db.pending === 'querying'
                        ? 'Waiting for the database…'
                        : 'Run a query to see results.'}
                    </p>
                  </div>
                )}
              </div>
            </WorkspacePanel>
          </div>
        </div>
      </div>
    </section>
  );
}

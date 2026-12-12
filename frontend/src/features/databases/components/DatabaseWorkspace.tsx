import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
} from 'react';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon } from '@/ui';
import { useDatabaseWorkspace } from '../model/useDatabaseWorkspace';
import type { DatabaseScope } from '../links';
import { QueryResult } from './QueryResult';
import './databaseWorkspace.css';

const NUMERIC_KINDS = new Set([
  'integer',
  'bigint',
  'smallint',
  'decimal',
  'numeric',
  'float',
  'double',
  'real',
  'number',
]);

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
  const paramsHintId = useId();
  const [resultPanelHidden, setResultPanelHidden] = useState(false);
  const sql = useRef<HTMLTextAreaElement>(null);
  const focusAfterStop = useRef(false);
  const viewAvailable = db.selectedView !== undefined;
  const busy = db.pending !== null;
  const canRun = viewAvailable && db.statement.trim() !== '' && !resultPanelHidden && !busy;
  const noViews = db.catalog === 'ready' && db.sources.length === 0;

  const viewStats = useMemo(() => {
    if (!db.selectedView) return null;
    const cols = db.selectedView.columns;
    const filterable = cols.filter((c) => c.filterable).length;
    const aggregatable = cols.filter((c) => c.aggregatable).length;
    return { total: cols.length, filterable, aggregatable };
  }, [db.selectedView]);

  const quickPrompts = useMemo(() => {
    if (!db.selectedView) return [];
    const prompts = ['How many rows?'];
    const firstCol = db.selectedView.columns[0];
    if (firstCol) {
      prompts.push(`Show ${firstCol.name}`);
    }
    const numericAggCol =
      db.selectedView.columns.find(
        (col) => col.aggregatable && NUMERIC_KINDS.has(col.kind.toLowerCase()),
      ) ?? db.selectedView.columns.find((col) => col.aggregatable);
    if (numericAggCol) {
      prompts.push(`Total ${numericAggCol.name}`);
    }
    return prompts;
  }, [db.selectedView]);

  const handleResultVisibility = useCallback(
    (hidden: boolean) => {
      setResultPanelHidden(hidden);
      onResultVisibility(hidden);
    },
    [onResultVisibility],
  );

  useEffect(() => {
    if (db.pending !== null) return;
    if (
      db.notice?.startsWith('Draft ready.') ||
      (focusAfterStop.current && document.activeElement === document.body)
    ) {
      sql.current?.focus();
    }
    focusAfterStop.current = false;
  }, [db.notice, db.pending]);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (canRun) db.run();
  }

  function runFromKeyboard(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      if (canRun) db.run();
    }
  }

  return (
    <section
      className="db-workspace"
      aria-label="Databases workspace"
      data-empty={noViews || undefined}
    >
      <header className="lc-page-header db-workspace__page-header">
        <div className="lc-page-header__inner db-workspace__header-inner">
          <div>
            <span className="lc-page-header__eyebrow">
              <Icon name="database" /> Governed SQL
            </span>
            <h1 className="lc-page-header__title">Databases</h1>
            <p className="lc-page-header__sub">
              Inspect authorized read-only views, draft questions locally, and run verifiable
              parameterized SQL.
            </p>
          </div>
          <div className="lc-page-header__actions">
            {sourcesLink}
            <span className="lc-perm">
              <Icon name="shield-check" /> Read-only governed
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
          <section className="lc-empty-hero db-workspace__empty-hero" aria-label="Database access">
            <div className="lc-empty-hero__icon" aria-hidden="true">
              <Icon name="database" />
            </div>
            <div>
              <h2 className="lc-empty-hero__title">
                No database views are available for this account.
              </h2>
              <p className="lc-empty-hero__body">
                Lumen Copilot only queries operator-configured, read-only PostgreSQL views granted
                to your account. Ask your workspace administrator for view access, then refresh
                sources.
              </p>
            </div>
            <div className="lc-empty-hero__actions">
              <button type="button" className="lc-btn-secondary" onClick={db.refreshCatalog}>
                Check access again
              </button>
            </div>
            <div className="lc-empty-hero__grid">
              <div className="lc-empty-hero__tile">
                <div className="lc-empty-hero__tile-head">
                  <Icon name="list" /> Schema Explorer
                </div>
                <p>
                  Browse logical column aliases, types, units, precision, and allowed filter, sort,
                  or aggregate operations.
                </p>
              </div>
              <div className="lc-empty-hero__tile">
                <div className="lc-empty-hero__tile-head">
                  <Icon name="sparkles" /> Natural-Language Drafts
                </div>
                <p>
                  Draft editable SQL locally from supported questions like row counts, column
                  selections, totals, and averages.
                </p>
              </div>
              <div className="lc-empty-hero__tile">
                <div className="lc-empty-hero__tile-head">
                  <Icon name="shield-check" /> Governed Read-Only SQL
                </div>
                <p>
                  Execute bounded, parameterized SELECT queries with live permission rechecks and
                  cell-level evidence citations.
                </p>
              </div>
            </div>
          </section>
        )}

        <section className="lc-surface-card db-workspace__scope-card" aria-label="Database source">
          <div className="db-workspace__scope">
            <label>
              Connection
              <select
                value={db.scope.connection}
                disabled={db.sources.length === 0}
                onChange={(event) => db.select({ connection: event.target.value, view: '' })}
              >
                <option value="">Choose a connection</option>
                {db.sources.map((source) => (
                  <option key={source.connection} value={source.connection}>
                    {source.label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              View
              <select
                value={db.scope.view}
                disabled={!db.selectedSource}
                onChange={(event) =>
                  db.select({ connection: db.scope.connection, view: event.target.value })
                }
              >
                <option value="">Choose a view</option>
                {db.selectedSource?.views.map((view) => (
                  <option key={view.view} value={view.view}>
                    {view.label}
                  </option>
                ))}
              </select>
            </label>
          </div>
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
              <form
                className="db-workspace__ask"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (!busy) void db.plan();
                }}
              >
                <label>
                  Ask a question
                  <input
                    autoComplete="off"
                    maxLength={2000}
                    value={db.question}
                    disabled={!viewAvailable || busy}
                    onChange={(event) => db.setQuestion(event.target.value)}
                    placeholder="How many rows?"
                  />
                </label>
                <button
                  type="submit"
                  className="lc-btn-secondary db-workspace__button"
                  disabled={!viewAvailable || busy || !db.question.trim()}
                >
                  <Icon name="sparkles" /> Draft query
                </button>
              </form>

              {quickPrompts.length > 0 && (
                <div className="db-workspace__prompts" aria-label="Quick question examples">
                  <span className="db-workspace__prompts-label">Try:</span>
                  {quickPrompts.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      className="db-prompt-chip"
                      disabled={busy}
                      onClick={() => db.setQuestion(prompt)}
                    >
                      {prompt}
                    </button>
                  ))}
                </div>
              )}

              <form className="db-workspace__sql-form" onSubmit={submit}>
                <label className="db-workspace__sql-label">
                  SQL statement
                  <textarea
                    ref={sql}
                    className="db-workspace__sql-input"
                    rows={noViews ? 2 : 5}
                    spellCheck={false}
                    autoComplete="off"
                    autoCapitalize="off"
                    maxLength={2048}
                    value={db.statement}
                    disabled={!viewAvailable || busy}
                    onChange={(event) => db.setStatement(event.target.value)}
                    onKeyDown={runFromKeyboard}
                    placeholder="SELECT amount FROM sales WHERE amount > :minimum"
                  />
                </label>
                <div className="db-workspace__params-field">
                  <label className="db-workspace__params-label">
                    Parameters (JSON)
                    <textarea
                      className="db-workspace__params-input"
                      rows={noViews ? 1 : 2}
                      spellCheck={false}
                      autoComplete="off"
                      autoCapitalize="off"
                      maxLength={32768}
                      aria-describedby={paramsHintId}
                      value={db.parameters}
                      disabled={!viewAvailable || busy}
                      onChange={(event) => db.setParameters(event.target.value)}
                    />
                  </label>
                  <p id={paramsHintId} className="db-workspace__field-hint">
                    Named bindings like <code>{'{"minimum": "10"}'}</code>
                  </p>
                </div>
                <div className="db-workspace__actions">
                  <button
                    className="lc-btn-primary db-workspace__button db-workspace__button--primary"
                    type="submit"
                    disabled={!canRun}
                  >
                    <Icon name="play" /> Run query
                  </button>
                  {(db.pending === 'planning' || db.pending === 'querying') && (
                    <button
                      type="button"
                      className="lc-btn-secondary db-workspace__button db-workspace__button--stop"
                      onClick={() => {
                        focusAfterStop.current = true;
                        void db.stop();
                      }}
                    >
                      <Icon name="x" /> Stop
                    </button>
                  )}
                  {resultPanelHidden ? (
                    <span className="db-workspace__hint">Show results to run a query.</span>
                  ) : (
                    <span className="db-workspace__shortcut">
                      <kbd className="lc-kbd">Ctrl/⌘ + Enter</kbd> to run
                    </span>
                  )}
                </div>
              </form>
              <div aria-live="polite" className="db-workspace__live">
                {db.pending === 'planning'
                  ? 'Drafting query…'
                  : db.pending === 'querying'
                    ? 'Running query…'
                    : db.pending === 'stopping'
                      ? 'Sending Stop request…'
                      : db.notice}
              </div>
              {db.error && (
                <p role="alert" className="db-workspace__error">
                  {db.error}
                </p>
              )}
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

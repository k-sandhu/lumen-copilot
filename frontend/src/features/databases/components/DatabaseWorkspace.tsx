import {
  useCallback,
  useEffect,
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
  const sql = useRef<HTMLTextAreaElement>(null);
  const focusAfterStop = useRef(false);
  const viewAvailable = db.selectedView !== undefined;
  const busy = db.pending !== null;
  const canRun = viewAvailable && db.statement.trim() !== '' && !resultPanelHidden && !busy;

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
    <section className="db-workspace" aria-label="Databases workspace">
      <header className="db-workspace__header">
        <div className="db-workspace__heading">
          <span aria-hidden="true" className="db-workspace__icon">
            <Icon name="database" />
          </span>
          <div>
            <h1>Databases</h1>
            <p>Ask a question or write a read-only SQL query.</p>
          </div>
        </div>
        <div className="db-workspace__actions">
          {sourcesLink}
          <button
            type="button"
            className="db-workspace__button"
            disabled={db.catalog === 'loading'}
            onClick={db.refreshCatalog}
          >
            Refresh sources
          </button>
        </div>
      </header>
      {db.catalog === 'loading' && (
        <p role="status" className="db-workspace__message">
          Checking database access…
        </p>
      )}
      {db.catalog === 'error' && (
        <p role="alert" className="db-workspace__message">
          Could not load database sources. Refresh sources to try again.
        </p>
      )}
      {db.catalog === 'ready' && db.sources.length === 0 && (
        <p className="db-workspace__message">No database views are available for this account.</p>
      )}
      {db.linkUnavailable && (
        <p role="status" className="db-workspace__message">
          This live source is unavailable.
        </p>
      )}
      <section className="db-workspace__scope" aria-label="Database source">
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
      </section>
      <div className="db-workspace__grid">
        <WorkspacePanel
          workspace="databases"
          panel="schema"
          label="schema"
          as="aside"
          initialWidth={260}
          maxWideWidth={0.5}
          className="db-workspace__schema"
          aria-label="View schema"
        >
          <div className="db-workspace__panel-content">
            <h2>Schema</h2>
            {!db.selectedView ? (
              <p className="db-workspace__message">Choose a view to see its columns.</p>
            ) : (
              <>
                <p className="db-workspace__view">
                  <code>{db.selectedView.view}</code>
                </p>
                <ul className="db-workspace__columns">
                  {db.selectedView.columns.map((column) => (
                    <li key={column.name}>
                      <strong>{column.label}</strong>
                      {column.label !== column.name && <code>{column.name}</code>}
                      <small>
                        {column.kind}
                        {column.unit ? ` · ${column.unit}` : ''}
                        {column.precision === null ? '' : ` · precision ${column.precision}`}
                      </small>
                      {(column.filterable || column.orderable || column.aggregatable) && (
                        <small>
                          {[
                            column.filterable ? 'Filter' : '',
                            column.orderable ? 'Sort' : '',
                            column.aggregatable ? 'Aggregate' : '',
                          ]
                            .filter(Boolean)
                            .join(' · ')}
                        </small>
                      )}
                    </li>
                  ))}
                </ul>
              </>
            )}
          </div>
        </WorkspacePanel>
        <div className="db-workspace__editor-stack">
          <section className="db-workspace__editor" aria-label="Query editor">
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
                className="db-workspace__button"
                disabled={!viewAvailable || busy || !db.question.trim()}
              >
                Draft query
              </button>
            </form>
            <form onSubmit={submit}>
              <label>
                SQL statement
                <textarea
                  ref={sql}
                  rows={5}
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
              <label>
                Parameters (JSON)
                <textarea
                  rows={2}
                  spellCheck={false}
                  autoComplete="off"
                  autoCapitalize="off"
                  maxLength={32768}
                  value={db.parameters}
                  disabled={!viewAvailable || busy}
                  onChange={(event) => db.setParameters(event.target.value)}
                />
              </label>
              <div className="db-workspace__actions">
                <button
                  className="db-workspace__button db-workspace__button--primary"
                  type="submit"
                  disabled={!canRun}
                >
                  Run query
                </button>
                {(db.pending === 'planning' || db.pending === 'querying') && (
                  <button
                    type="button"
                    className="db-workspace__button"
                    onClick={() => {
                      focusAfterStop.current = true;
                      void db.stop();
                    }}
                  >
                    Stop
                  </button>
                )}
                {resultPanelHidden ? (
                  <span>Show results to run a query.</span>
                ) : (
                  <span className="db-workspace__shortcut">Ctrl/⌘ + Enter</span>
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
            initialHeight={360}
            className="db-workspace__results"
            aria-label="Database results"
            onVisibilityChange={handleResultVisibility}
          >
            <div className="db-workspace__panel-content">
              <h2>Results</h2>
              {db.result ? (
                <QueryResult result={db.result} onNextPage={db.nextPage} />
              ) : (
                <p className="db-workspace__message">
                  {db.pending === 'querying'
                    ? 'Waiting for the database…'
                    : 'Run a query to see results.'}
                </p>
              )}
            </div>
          </WorkspacePanel>
        </div>
      </div>
    </section>
  );
}

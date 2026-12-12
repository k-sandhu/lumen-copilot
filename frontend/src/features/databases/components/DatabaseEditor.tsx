import { useEffect, useId, useMemo, useRef, type FormEvent, type KeyboardEvent } from 'react';
import { Icon } from '@/ui';
import type { useDatabaseWorkspace } from '../model/useDatabaseWorkspace';

type Workspace = ReturnType<typeof useDatabaseWorkspace>;

// Explain only the planner's four exact forms. Edits with filters, grouping or
// other clauses must never retain an explanation for a different query.
function describeRead(sql: string, view: string) {
  if (sql === `SELECT COUNT(*) AS row_count FROM ${view}`) {
    return `Counts the rows you can read in ${view}.`;
  }
  const aggregate = /^SELECT (SUM|AVG)\((\w+)\) AS \w+ FROM (\w+)$/.exec(sql);
  if (aggregate && aggregate[3] === view) {
    return `${aggregate[1] === 'SUM' ? 'Totals' : 'Averages'} ${aggregate[2]} across the rows you can read in ${view}.`;
  }
  const fields = /^SELECT (\w+(?:, \w+)*) FROM (\w+)$/.exec(sql);
  if (fields && fields[2] === view) return `Shows ${fields[1]} from ${view}, up to ten rows.`;
  return 'Review the edited query and its parameters before running it.';
}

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

export function DatabaseChooser({ db }: { db: Workspace }) {
  return (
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
  );
}

export function DatabaseEditor({
  db,
  resultPanelHidden = false,
  chat = false,
}: {
  db: Workspace;
  resultPanelHidden?: boolean;
  chat?: boolean;
}) {
  const showEditor = !chat || db.draftReady;
  const paramsHintId = useId();
  const sql = useRef<HTMLTextAreaElement>(null);
  const focusAfterStop = useRef(false);
  const viewAvailable = db.selectedView !== undefined;
  const busy = db.pending !== null;
  const canRun = viewAvailable && db.statement.trim() !== '' && !resultPanelHidden && !busy;
  const noViews = db.catalog === 'ready' && db.sources.length === 0;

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
    event.stopPropagation();
    if (canRun) db.run();
  }

  function runFromKeyboard(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      if (canRun) db.run();
    }
  }

  return (
    <>
      <form
        className="db-workspace__ask"
        onSubmit={(event) => {
          event.preventDefault();
          event.stopPropagation();
          if (!busy) void db.plan();
        }}
      >
        <label>
          Ask a question
          <input
            autoComplete="off"
            spellCheck={false}
            autoCapitalize="off"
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
          <Icon name="sparkles" aria-hidden="true" /> Draft query
        </button>
      </form>

      {!chat && quickPrompts.length > 0 && (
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

      {(showEditor || busy) && (
        <form className="db-workspace__sql-form" onSubmit={submit}>
          {showEditor && (
            <>
              {chat && (
                <p className="db-workspace__message">{describeRead(db.statement, db.scope.view)}</p>
              )}
              <label className="db-workspace__sql-label">
                SQL statement
                <textarea
                  ref={sql}
                  className="db-workspace__sql-input"
                  rows={chat || noViews ? 2 : 5}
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
                    rows={chat || noViews ? 1 : 2}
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
            </>
          )}
          <div className="db-workspace__actions">
            {showEditor && (
              <button
                className="lc-btn-primary db-workspace__button db-workspace__button--primary"
                type="submit"
                disabled={!canRun}
              >
                <Icon name="play" aria-hidden="true" /> Run query
              </button>
            )}
            {(db.pending === 'planning' ||
              db.pending === 'querying' ||
              db.pending === 'checking') && (
              <button
                type="button"
                className="lc-btn-secondary db-workspace__button db-workspace__button--stop"
                onClick={() => {
                  focusAfterStop.current = true;
                  void db.stop();
                }}
              >
                <Icon name="x" aria-hidden="true" /> Stop
              </button>
            )}
            {showEditor &&
              (resultPanelHidden ? (
                <span className="db-workspace__hint">Show results to run a query.</span>
              ) : (
                <span className="db-workspace__shortcut">
                  <kbd className="lc-kbd">Ctrl/⌘ + Enter</kbd> to run
                </span>
              ))}
          </div>
        </form>
      )}
      <div aria-live="polite" className="db-workspace__live">
        {db.pending === 'planning'
          ? 'Drafting query…'
          : db.pending === 'querying'
            ? 'Running query…'
            : db.pending === 'stopping'
              ? 'Sending Stop request…'
              : db.pending === 'checking'
                ? 'Checking cell access…'
                : db.notice}
      </div>
      {db.error && (
        <p role="alert" className="db-workspace__error">
          {db.error}
        </p>
      )}
    </>
  );
}

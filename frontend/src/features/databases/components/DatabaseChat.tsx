import { useId, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useFocusTrap } from '@/lib/useFocusTrap';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon } from '@/ui';
import { useDatabaseWorkspace } from '../model/useDatabaseWorkspace';
import { DatabaseChooser, DatabaseEditor } from './DatabaseEditor';
import { QueryResult } from './QueryResult';
import './databaseWorkspace.css';

export function DatabaseChat({ className, disabled }: { className: string; disabled?: boolean }) {
  const account = usePrincipalScopeKey();
  const [openedBy, setOpenedBy] = useState<number | null>(null);
  return (
    <>
      <button
        type="button"
        className={className}
        disabled={disabled}
        aria-haspopup="dialog"
        onClick={() => setOpenedBy(account)}
      >
        <Icon name="database" /> Ask a database
      </button>
      {openedBy === account &&
        !disabled &&
        createPortal(<PrivateTurn close={() => setOpenedBy(null)} />, document.body)}
    </>
  );
}

function PrivateTurn({ close }: { close: () => void }) {
  const db = useDatabaseWorkspace(undefined, 'chat');
  const modal = useRef<HTMLDivElement>(null);
  const title = useId();
  useFocusTrap(true, modal, close);
  return (
    <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 p-3">
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={title}
        ref={modal}
        className="db-workspace db-chat"
        onKeyDown={(event) => {
          if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
            event.preventDefault();
            event.stopPropagation();
          }
        }}
      >
        <header className="flex items-center justify-between gap-2">
          <h2 id={title} className="flex items-center gap-2">
            <Icon name="database" /> Ask a database
          </h2>
          <button
            type="button"
            className="lc-btn-secondary"
            onClick={close}
            aria-label="Close private turn"
          >
            <Icon name="x" />
          </button>
        </header>
        <div className="db-chat__body">
          <p className="db-workspace__message">
            This read-only turn stays out of chat history, shares and exports. Closing it clears
            your question and answer.
          </p>
          {db.catalog === 'loading' && <p role="status">Checking database access…</p>}
          {db.catalog === 'error' && (
            <p role="alert">Could not load database views. Refresh to try again.</p>
          )}
          {db.catalog === 'ready' && db.sources.length === 0 && (
            <p role="status">No database views are available for this account.</p>
          )}
          <DatabaseChooser db={db} />
          {db.selectedView && (
            <p className="db-workspace__message">
              Ask for a row count, specific columns, a total or an average. Available fields include{' '}
              {db.selectedView.columns.map((col) => col.name).join(', ')}.
            </p>
          )}
          <section aria-label="Private query">
            <DatabaseEditor db={db} chat />
          </section>
          {db.result?.chat && (
            <>
              <p className="db-workspace__message">
                Select a cited value to verify the original cell. This answer expires within five
                minutes.
              </p>
              <QueryResult result={db.result} onOpenCell={db.openCell} />
            </>
          )}
        </div>
        <footer className="flex flex-wrap items-center justify-between gap-2">
          <button
            type="button"
            className="lc-btn-secondary"
            onClick={db.refreshCatalog}
            disabled={db.catalog === 'loading' || !!db.pending}
          >
            Refresh sources
          </button>
          <a href="/databases" className="underline">
            Open SQL workspace
          </a>
        </footer>
      </div>
    </div>
  );
}

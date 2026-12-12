import { Link } from 'react-router-dom';
import type { DatabaseSource } from '@/api';
import { databaseEditorPath } from '@/features/databases/links';
import { Icon } from '@/ui';

export function LiveDatabaseCard({ source }: { source: DatabaseSource }) {
  return (
    <article
      aria-label={`Source: ${source.label}`}
      className="lc-surface-card lc-surface-card--interactive flex h-full min-w-0 flex-col gap-3.5 p-5"
    >
      <header className="flex min-w-0 items-start gap-3">
        <span
          aria-hidden="true"
          className="grid h-9 w-9 shrink-0 place-items-center rounded-[var(--r-md)] border border-border bg-surface-muted text-foreground"
        >
          <Icon name="database" />
        </span>
        <div className="min-w-0 grow">
          <h3 className="break-words text-sm font-semibold tracking-tight">{source.label}</h3>
          <p className="mt-0.5 text-xs text-foreground-muted">PostgreSQL</p>
        </div>
        <span className="lc-badge shrink-0">Live read-only</span>
      </header>
      <details className="min-w-0 border-t border-border pt-3 text-xs">
        <summary className="cursor-pointer rounded font-medium text-foreground tabular-nums focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent">
          {source.views.length} {source.views.length === 1 ? 'view' : 'views'} available
        </summary>
        <ul className="mt-2 grid gap-1">
          {source.views.map((view) => (
            <li key={view.view}>
              <Link
                to={databaseEditorPath(source.connection, view.view)}
                className="block break-words rounded-[var(--r-sm)] px-2 py-1 text-xs font-medium text-[var(--accent-strong)] underline-offset-2 hover:bg-surface-muted hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
              >
                {view.label}
              </Link>
            </li>
          ))}
        </ul>
      </details>
      <div className="mt-auto border-t border-border pt-3">
        <Link
          to={databaseEditorPath(source.connection)}
          className="lc-btn-secondary !min-h-[30px] !px-2.5 !text-xs"
        >
          Open query editor <Icon name="arrow-up-right" aria-hidden="true" />
        </Link>
      </div>
    </article>
  );
}

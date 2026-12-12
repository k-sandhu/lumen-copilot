import { Link } from 'react-router-dom';
import type { DatabaseSource } from '@/api';
import { databaseEditorPath } from '@/features/databases/links';
import { Icon } from '@/ui';

export function LiveDatabaseCard({ source }: { source: DatabaseSource }) {
  return (
    <article
      aria-label={`Source: ${source.label}`}
      className="flex h-full min-w-0 flex-col gap-3 rounded-xl border border-border bg-surface p-4"
    >
      <header className="flex min-w-0 items-start gap-3">
        <span className="grid h-10 w-10 shrink-0 place-items-center rounded-lg bg-surface-muted text-accent">
          <Icon name="database" />
        </span>
        <div className="min-w-0 grow">
          <h3 className="break-words text-sm font-semibold">{source.label}</h3>
          <p className="text-xs text-foreground-muted">PostgreSQL</p>
        </div>
      </header>
      <span className="lc-badge self-start">Live read-only</span>
      <details className="min-w-0 text-sm">
        <summary className="cursor-pointer rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent">
          {source.views.length} {source.views.length === 1 ? 'view' : 'views'} available
        </summary>
        <ul className="mt-2 grid gap-1">
          {source.views.map((view) => (
            <li key={view.view}>
              <Link
                to={databaseEditorPath(source.connection, view.view)}
                className="block break-words rounded px-2 py-1.5 text-accent underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
              >
                {view.label}
              </Link>
            </li>
          ))}
        </ul>
      </details>
      <Link
        to={databaseEditorPath(source.connection)}
        className="mt-auto inline-flex min-h-10 w-fit max-w-full items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-sm font-medium hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        Open query editor <Icon name="arrow-up-right" />
      </Link>
    </article>
  );
}

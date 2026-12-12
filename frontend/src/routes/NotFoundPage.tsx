import { Link, useLocation } from 'react-router-dom';
import { PageChrome } from '@/components/PageChrome';
import { Icon } from '@/ui';

export function NotFoundPage() {
  const { pathname } = useLocation();

  return (
    <PageChrome title="Page not found">
      <div className="flex min-h-0 flex-1 items-center justify-center p-6">
        <div role="alert" className="lc-empty-hero w-full max-w-lg">
          <span className="lc-empty-hero__icon" aria-hidden="true">
            <Icon name="alert-triangle" />
          </span>
          <div>
            <h1 className="lc-empty-hero__title">Page not found</h1>
            <p className="lc-empty-hero__body">
              No page matches{' '}
              <code className="rounded border border-border bg-surface-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
                {pathname}
              </code>
              .
            </p>
          </div>
          <div className="lc-empty-hero__actions">
            <Link to="/" className="lc-btn-primary">
              <Icon name="arrow-up-right" />
              Back to Home
            </Link>
          </div>
        </div>
      </div>
    </PageChrome>
  );
}

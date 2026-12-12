/**
 * SourcesPage (#27) — the `/sources` screen body. The app shell (issue #110) owns
 * the chrome (brand + top bar + nav rail + theme + account) and the auth gate
 * lives in the layout route, so — exactly like Audit/Admin/Search — this nests
 * through the shell-aware `PageChrome` and renders ONLY its body inside the shell.
 * It does not render its own top bar, RouteGuard, or account menu.
 *
 * The slice owns only its own files (ADR-0008 §1) — no edit to routes/.
 */
import { lazy, Suspense } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { hasAccessToken } from '@/api';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { PageChrome } from '@/components/PageChrome';
import { useCurrentUser } from '@/features/auth';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { RouteFallback } from '@/routes/RouteFallback';
import { useLiveDatabaseSources } from '../model/useLiveDatabaseSources';
import { SourcesPanel } from './SourcesPanel';

const PostgresManagement = lazy(() =>
  import('./PostgresManagement').then((module) => ({ default: module.PostgresManagement })),
);

export function SourcesPage() {
  const account = usePrincipalScopeKey();
  return <AccountSources key={account} account={account} />;
}

function AccountSources({ account }: { account: number }) {
  const [params, setParams] = useSearchParams();
  const mode = params.get('postgresql');

  return (
    <PageChrome title="Sources">
      <ErrorBoundary label="Sources">
        {mode === 'manage' || mode === 'register' ? (
          <PostgresAccess key={mode} register={mode === 'register'} />
        ) : (
          <SourceConnections
            account={account}
            onRegisterPostgres={() => setParams({ postgresql: 'register' })}
          />
        )}
      </ErrorBoundary>
    </PageChrome>
  );
}

function PostgresAccess({ register }: { register: boolean }) {
  const currentUser = useCurrentUser(true);
  if (hasAccessToken() && currentUser.isSuccess && currentUser.isFetchedAfterMount) {
    if (currentUser.data.roles?.includes('admin')) {
      return (
        <Suspense fallback={<RouteFallback label="PostgreSQL management" />}>
          <PostgresManagement register={register} />
        </Suspense>
      );
    }
  } else if (hasAccessToken() && !currentUser.isError) {
    return <RouteFallback label="Sources permissions" />;
  }

  return (
    <div className="grid justify-items-start gap-3 p-6 text-sm">
      {currentUser.isError ? (
        <>
          <p role="alert" className="text-danger">
            Could not check PostgreSQL management access.
          </p>
          <button
            type="button"
            className="lc-btn-secondary"
            onClick={() => void currentUser.refetch()}
          >
            Try again
          </button>
        </>
      ) : (
        <p role="status" className="text-foreground-muted">
          PostgreSQL management requires an administrator.
        </p>
      )}
      <Link to="/sources" className="lc-link">
        Back to Sources
      </Link>
    </div>
  );
}

function SourceConnections({
  account,
  onRegisterPostgres,
}: {
  account: number;
  onRegisterPostgres: () => void;
}) {
  const authorized = hasAccessToken();
  const currentUser = useCurrentUser(true);
  const canManage =
    authorized &&
    currentUser.isSuccess &&
    currentUser.isFetchedAfterMount &&
    currentUser.data.roles?.includes('admin') === true;
  const live = useLiveDatabaseSources(account, authorized);
  return (
    <WorkspacePanel
      workspace="sources"
      panel="list"
      label="Connected sources"
      clampParentHeight
      className="lc-workspace-panel--fill"
    >
      <SourcesPanel
        live={authorized ? live : undefined}
        onRegisterPostgres={canManage ? onRegisterPostgres : undefined}
        focusOnMount
      />
    </WorkspacePanel>
  );
}

/* eslint-disable react-refresh/only-export-components */
import { lazy, Suspense } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { RouteFallback } from '@/routes/RouteFallback';
import type { FeatureRoute } from '@/routes/types';
import { readDatabaseScope } from './links';

const DatabaseWorkspace = lazy(() =>
  import('./components/DatabaseWorkspace').then((module) => ({
    default: module.DatabaseWorkspace,
  })),
);

function LinkedDatabaseWorkspace() {
  const [params] = useSearchParams();
  const scope = readDatabaseScope(params);
  return (
    <DatabaseWorkspace
      key={scope ? `${scope.connection}/${scope.view}` : 'unselected'}
      initialScope={scope}
      sourcesLink={
        <Link className="db-workspace__button" to="/sources">
          Back to Sources
        </Link>
      }
    />
  );
}

export const route: FeatureRoute = {
  path: '/databases',
  order: 18,
  element: (
    <ErrorBoundary label="Databases">
      <Suspense fallback={<RouteFallback label="databases" />}>
        <LinkedDatabaseWorkspace />
      </Suspense>
    </ErrorBoundary>
  ),
};

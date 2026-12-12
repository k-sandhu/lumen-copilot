/* eslint-disable react-refresh/only-export-components */
import { lazy, Suspense } from 'react';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { RouteFallback } from '@/routes/RouteFallback';
import type { FeatureRoute } from '@/routes/types';

const DatabaseWorkspace = lazy(() =>
  import('./components/DatabaseWorkspace').then((module) => ({
    default: module.DatabaseWorkspace,
  })),
);

export const route: FeatureRoute = {
  path: '/databases',
  order: 18,
  element: (
    <ErrorBoundary label="Databases">
      <Suspense fallback={<RouteFallback label="databases" />}>
        <DatabaseWorkspace />
      </Suspense>
    </ErrorBoundary>
  ),
};

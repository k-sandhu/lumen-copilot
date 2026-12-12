/* eslint-disable react-refresh/only-export-components */
import { lazy, Suspense } from 'react';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { RouteFallback } from '@/routes/RouteFallback';
import type { FeatureRoute } from '@/routes/types';

const Tasks = lazy(() =>
  import('./TaskWorkspace').then(({ TaskWorkspace }) => ({ default: TaskWorkspace })),
);
const element = (
  <ErrorBoundary label="Tasks">
    <Suspense fallback={<RouteFallback label="Tasks" />}>
      <Tasks />
    </Suspense>
  </ErrorBoundary>
);

export const route: FeatureRoute = { path: '/tasks', element };
export const routes: FeatureRoute[] = [
  { path: '/tasks/:listId', element },
  { path: '/tasks/:listId/:taskId', element },
];

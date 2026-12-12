/* eslint-disable react-refresh/only-export-components */
import { lazy, Suspense } from 'react';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { RouteFallback } from '@/routes/RouteFallback';
import type { FeatureRoute } from '@/routes/types';

const Home = lazy(() =>
  import('./components/HomeView').then((module) => ({ default: module.HomeView })),
);

export const route: FeatureRoute = {
  path: '/',
  element: (
    <ErrorBoundary label="Home">
      <Suspense fallback={<RouteFallback label="Home" />}>
        <Home />
      </Suspense>
    </ErrorBoundary>
  ),
  order: 0,
};

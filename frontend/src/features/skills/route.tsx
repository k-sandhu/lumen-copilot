/* eslint-disable react-refresh/only-export-components */
import { lazy, Suspense } from 'react';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { RouteFallback } from '@/routes/RouteFallback';
import type { FeatureRoute } from '@/routes/types';

const SkillGuide = lazy(() =>
  import('./components/SkillGuide').then((module) => ({ default: module.SkillGuide })),
);

export const route: FeatureRoute = {
  path: '/assistants/skills',
  order: 21,
  element: (
    <ErrorBoundary label="Built-in skills">
      <Suspense fallback={<RouteFallback label="built-in skills" />}>
        <SkillGuide />
      </Suspense>
    </ErrorBoundary>
  ),
};

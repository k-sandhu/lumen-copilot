/**
 * Documents feature route (ADR-0008 §3, issue #79) — `/documents`, the
 * collections + documents management view (#49). Auth-gated inside the shell.
 * Lazy-loaded so the documents bundle stays out of the main app chunk until
 * visited (unchanged behavior). The shell chrome lives in
 * `routes/DocumentsRoute.tsx`; this module only declares the route descriptor.
 *
 * This module exports only the `route` descriptor (no component), but holds a
 * module-scope `lazy()` for code-splitting — so the react-refresh HMR heuristic
 * is disabled here; there is no component to fast-refresh.
 */
/* eslint-disable react-refresh/only-export-components */
import { lazy, Suspense } from 'react';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { RouteFallback } from '@/routes/RouteFallback';
import type { FeatureRoute } from '@/routes/types';

const DocumentsShell = lazy(() =>
  import('@/routes/DocumentsRoute').then((m) => ({ default: m.DocumentsRoute })),
);

const DocumentOpenPage = lazy(() =>
  import('./components/DocumentOpenPage').then((module) => ({ default: module.DocumentOpenPage })),
);

export const route: FeatureRoute = {
  path: '/documents',
  element: (
    <Suspense fallback={<RouteFallback label="documents" />}>
      <DocumentsShell />
    </Suspense>
  ),
  order: 20,
};

export const routes: FeatureRoute[] = [
  {
    path: '/documents/:documentId',
    element: (
      <ErrorBoundary label="File">
        <Suspense fallback={<RouteFallback label="file" />}>
          <DocumentOpenPage />
        </Suspense>
      </ErrorBoundary>
    ),
    order: 20,
  },
];

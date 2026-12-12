/**
 * Admin feature route (ADR-0008 §3, issue #79) — `/admin`, the tenant admin
 * console (#88, #594). Auto-discovered by `routes/discovery.ts` via import.meta.glob, so
 * adding this screen touches ONLY this feature's files — never the shared
 * `routes/router.tsx`. Lazy-loaded so the admin bundle (tables + the trust kit)
 * stays out of the main app chunk until the screen is visited.
 *
 * This module exports only the `route` descriptor (no component), but holds a
 * module-scope `lazy()` for code-splitting — so the react-refresh HMR heuristic
 * is disabled here; there is no component to fast-refresh.
 */
/* eslint-disable react-refresh/only-export-components */
import { lazy, Suspense } from 'react';
import { RequireCapability } from '@/features/auth';
import { RouteFallback } from '@/routes/RouteFallback';
import type { FeatureRoute } from '@/routes/types';

const AdminPage = lazy(() => import('./index').then((m) => ({ default: m.AdminPage })));

const element = (
  <RequireCapability
    capability="admin.access"
    resourceLabel="the admin console"
    allowedLabel="tenant admins"
  >
    <Suspense fallback={<RouteFallback label="admin console" />}>
      <AdminPage />
    </Suspense>
  </RequireCapability>
);

export const route: FeatureRoute = {
  path: '/admin',
  element,
  order: 30,
  requiredCapability: 'admin.access',
};

export const routes: FeatureRoute[] = [
  {
    path: '/admin/*',
    element,
    order: 30,
    requiredCapability: 'admin.access',
  },
];

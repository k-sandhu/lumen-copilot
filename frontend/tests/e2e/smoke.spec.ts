import { test, expect } from '@playwright/test';

/**
 * Auth gate (issue #48, AC-3): the app root is guarded. With no backend
 * reachable in CI/dev, the boot-time silent refresh fails and the app routes to
 * the login screen — not the shell. We assert that grounded behavior: an
 * accessible email/password form, never a blank pane or a perpetual spinner
 * (quality bar). The authenticated shell is exercised in component tests
 * (RouteGuard / LoginScreen) where the contract responses are mocked.
 */
test('unauthenticated root routes to the login screen', async ({ page }) => {
  await page.goto('/');

  await expect(page.getByText('Lumen Copilot', { exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: /sign in to your workspace/i })).toBeVisible();
  await expect(page.getByLabel(/email/i)).toBeVisible();
  await expect(page.getByLabel(/password/i)).toBeVisible();
  await expect(page.getByRole('button', { name: /sign in/i })).toBeVisible();
});

/**
 * The developer pages (`/docs`, `/features`) are build-time gated behind
 * `VITE_ENABLE_DEV_PAGES` (issue #40). In production builds where dev pages
 * are omitted, `/docs` falls through to login or `Page not found` and this
 * test skips cleanly; in dev builds with dev pages enabled, both render real
 * content.
 */
test('the docs viewer and features catalog render', async ({ page }) => {
  await page.goto('/docs');

  const docsNav = page.getByRole('navigation', { name: /documentation/i });
  const loginHeading = page.getByRole('heading', { name: /sign in to your workspace/i });
  const notFoundHeading = page.getByRole('heading', { name: /page not found/i });

  await expect(docsNav.or(loginHeading).or(notFoundHeading)).toBeVisible();

  if ((await loginHeading.isVisible()) || (await notFoundHeading.isVisible())) {
    test.skip(
      true,
      'Dev pages (/docs, /features) are omitted in production builds (VITE_ENABLE_DEV_PAGES=false)',
    );
  }

  await expect(page).toHaveURL(/\/docs\//); // index redirects to a default doc
  await expect(docsNav).toBeVisible();

  await page.goto('/features');
  await expect(page.getByRole('heading', { name: 'Features built', level: 1 })).toBeVisible();
  await expect(page.getByRole('heading', { name: /LLM model gateway/i })).toBeVisible();
});

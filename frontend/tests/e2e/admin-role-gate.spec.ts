import { expect, test } from '@playwright/test';

// #356: a member or security reviewer never discovers Admin in the rail or
// command palette, and direct navigation to /admin or /admin/* renders one
// accessible forbidden screen with zero admin API requests; an admin keeps the
// full console and all tabs.
for (const width of [1280, 390]) {
  for (const role of ['member', 'security', 'admin'] as const) {
    test(`admin route gating for a ${role} at ${width}px (#356)`, async ({ page }) => {
      test.setTimeout(90_000);
      await page.setViewportSize({ width, height: 844 });
      await page.emulateMedia({
        colorScheme: width > 390 ? 'light' : 'dark',
        reducedMotion: 'reduce',
      });
      const adminRequests: string[] = [];
      await page.route('**/api/**', async (route) => {
        const url = new URL(route.request().url());
        const path = url.pathname;
        const json = (body: unknown, status = 200) =>
          route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
        if (path.endsWith('/auth/refresh') || path.endsWith('/auth/login')) {
          return json({
            access_token: 'browser-test-token',
            token_type: 'bearer',
            expires_in: 900,
          });
        }
        if (path.endsWith('/auth/me')) {
          return json({
            id: 'u1',
            tenant_id: 't1',
            tenant_name: 'Test tenant',
            email: 'browser@example.test',
            roles: [role],
            created_at: '2026-10-01T00:00:00Z',
          });
        }
        if (path.includes('/admin')) {
          adminRequests.push(url.toString());
          return role === 'admin'
            ? json({ items: [], next_cursor: null })
            : json({ title: 'Forbidden', status: 403 }, 403);
        }
        if (path.endsWith('/preferences')) {
          return json({ default_model_id: null, custom_instructions: null, updated_at: null });
        }
        return json({ items: [], next_cursor: null });
      });

      await page.goto('/admin/branding?leak=hidden-query');

      if (role !== 'admin') {
        const heading = page.getByRole('heading', {
          level: 1,
          name: /you don.t have access to the admin console/i,
        });
        await expect(heading).toBeVisible({ timeout: 30_000 });
        await expect(heading).toBeFocused();
        await expect(page.getByRole('heading', { level: 1 })).toHaveCount(1);
        await expect(page.getByRole('tablist', { name: /admin sections/i })).toHaveCount(0);
        await expect(page.getByRole('button', { name: /upload logo/i })).toHaveCount(0);
        await expect(page.getByText('hidden-query')).toHaveCount(0);
        await expect(page.getByRole('link', { name: /^admin$/i })).toHaveCount(0);
        expect(adminRequests).toEqual([]);
      } else {
        await expect(page.getByRole('tablist', { name: /admin sections/i })).toBeVisible({
          timeout: 30_000,
        });
        await expect(page.getByRole('heading', { name: /you don.t have access/i })).toHaveCount(0);
        expect(adminRequests.length).toBeGreaterThan(0);
      }
      await expect(page.locator('body')).toHaveJSProperty('scrollWidth', width);
    });
  }
}

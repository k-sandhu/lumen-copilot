import { expect, test } from '@playwright/test';

// #363: a member never discovers the audit log and a direct deep link renders
// one forbidden page with zero audit requests; an admin keeps the full screen.
for (const width of [1280, 390]) {
  for (const role of ['member', 'security', 'admin'] as const) {
    test(`audit route gating for a ${role} at ${width}px (#363)`, async ({ page }) => {
      test.setTimeout(90_000); // first test pays the cold dev-server compile
      await page.setViewportSize({ width, height: 844 });
      await page.emulateMedia({
        colorScheme: width > 390 ? 'light' : 'dark',
        reducedMotion: 'reduce',
      });
      const auditRequests: string[] = [];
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
        if (path.endsWith('/auth/me'))
          return json({
            id: 'u1',
            tenant_id: 't1',
            tenant_name: 'Test tenant',
            email: 'browser@example.test',
            roles: [role],
            created_at: '2026-10-01T00:00:00Z',
          });
        if (path.endsWith('/audit')) {
          auditRequests.push(url.toString());
          return role !== 'member'
            ? json({ items: [], next_cursor: null })
            : json({ title: 'Forbidden', status: 403 }, 403);
        }
        if (path.endsWith('/preferences'))
          return json({ default_model_id: null, custom_instructions: null, updated_at: null });
        return json({ items: [], next_cursor: null });
      });

      await page.goto('/audit?actor=someone%40acme.test');

      if (role === 'member') {
        const heading = page.getByRole('heading', {
          level: 1,
          name: /you don.t have access to the audit log/i,
        });
        await expect(heading).toBeVisible({ timeout: 30_000 });
        await expect(heading).toBeFocused();
        await expect(page.getByRole('heading', { level: 1 })).toHaveCount(1);
        await expect(page.getByRole('button', { name: /export csv/i })).toHaveCount(0);
        await expect(page.getByRole('navigation', { name: /audit pagination/i })).toHaveCount(0);
        await expect(page.getByText('someone@acme.test')).toHaveCount(0);
        await expect(page.getByRole('link', { name: /^audit log$/i })).toHaveCount(0);
        expect(auditRequests).toEqual([]);
      } else {
        await expect(page.getByRole('button', { name: /export csv/i })).toBeVisible({
          timeout: 30_000,
        });
        await expect(page.getByRole('heading', { name: /you don.t have access/i })).toHaveCount(0);
        expect(auditRequests.length).toBeGreaterThan(0);
      }
      await expect(page.locator('body')).toHaveJSProperty('scrollWidth', width);
    });
  }
}

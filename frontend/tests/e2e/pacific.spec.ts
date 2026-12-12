import { expect, test } from '@playwright/test';

test('Pacific stays reachable and restores on narrow screens (#986)', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ colorScheme: 'dark' });
  await page.route('**/api/v1/**', (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/auth/refresh'))
      return route.fulfill({
        json: { access_token: 'test', token_type: 'bearer', expires_in: 900 },
      });
    if (path.endsWith('/auth/me'))
      return route.fulfill({
        json: {
          id: 'u1',
          tenant_id: 't1',
          tenant_name: 'Test tenant',
          email: 'browser@example.test',
          roles: ['admin'],
          created_at: '2026-10-01T00:00:00Z',
        },
      });
    if (path.endsWith('/preferences'))
      return route.fulfill({ json: { default_model_id: null, updated_at: null } });
    return route.fulfill({ json: { items: [], next_cursor: null } });
  });

  const menu = page.getByRole('button', { name: /^Appearance/ });
  const dialog = page.getByRole('dialog', { name: /Appearance/ });
  const root = page.locator('html');
  await page.goto('/');
  await menu.click();
  await expect(dialog).toBeInViewport({ ratio: 1 });
  const pacific = dialog.getByRole('button', { name: 'Pacific' });
  await pacific.press('Enter');
  await expect(pacific).toBeFocused();
  await expect(pacific).toHaveAttribute('aria-pressed', 'true');
  await expect(dialog).toBeInViewport({ ratio: 1 });
  await page.reload();
  await expect(menu).toHaveAccessibleName(/Pacific/);
  await expect(root).toHaveAttribute('data-mode', 'dark');
  await expect(page.locator('.lc-shell__topbar')).toHaveCSS('backdrop-filter', 'none');
  await menu.click();
  await dialog.getByRole('button', { name: 'Aurora' }).click();
  await expect(root).toHaveAttribute('data-theme', 'aurora');
  await expect(dialog).toBeInViewport({ ratio: 1 });
});

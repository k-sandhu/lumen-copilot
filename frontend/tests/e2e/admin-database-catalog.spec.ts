import { expect, test } from '@playwright/test';

const id = '0cc5121a-e09c-43a2-9dc9-51148de935cd';
const secret = 'df8c76be-20f7-4db6-b6f2-d3279b491b98';
const title = 'Quarterly reporting';
const host = 'reporting.fixture.test';
const base = '/api/v1/admin/database-catalog';

for (const width of [390, 1280]) {
  test(`register, validate and retire a database source with private form state at ${width}px`, async ({
    browser,
    baseURL,
  }, info) => {
    if (!baseURL) throw new Error('The database catalog fixture requires a loopback origin.');
    const context = await browser.newContext({
      baseURL,
      viewport: { width, height: 900 },
      hasTouch: width === 390,
      colorScheme: width === 390 ? 'dark' : 'light',
      reducedMotion: 'reduce',
      serviceWorkers: 'block',
    });
    const page = await context.newPage();
    const modes: string[] = [];
    const external: string[] = [];
    const unexpected: string[] = [];
    const source = {
      id,
      name: title,
      policy_alias: 'reporting',
      state: 'ready',
      revision: 1,
      validated_at: null as string | null,
      query_available: false,
    };
    let registered = false;
    const origin = new URL(baseURL).origin;

    try {
      await page.route('**/*', async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin !== origin) {
          external.push(url.origin);
          return route.abort();
        }
        if (!url.pathname.startsWith('/api/')) return route.continue();
        const json = (value: unknown, status = 200) =>
          route.fulfill({
            json: value,
            status,
            headers: { 'Cache-Control': 'private, no-store' },
          });
        const path = url.pathname;
        if (path.endsWith('/auth/refresh') || path.endsWith('/auth/login'))
          return json({
            access_token: 'fixture-admin-token',
            token_type: 'bearer',
            expires_in: 900,
          });
        if (path.endsWith('/auth/me'))
          return json({
            id,
            tenant_id: id,
            tenant_name: 'Fixture analyst team',
            email: 'fixture@example.test',
            roles: ['admin'],
          });
        if (path.endsWith('/preferences'))
          return json({
            default_model_id: null,
            home_layout: 'ask_resume',
            custom_instructions: null,
          });
        if (!path.startsWith(base)) {
          if (path.includes('/database/query')) unexpected.push(path);
          return json({ items: [], next_cursor: null });
        }
        expect(url.search).toBe('');
        if (path === `${base}/policies`)
          return json({ items: [{ policy_alias: 'reporting', label: 'Reporting policy' }] });
        if (path === `${base}/sources` && request.method() === 'GET')
          return json({ items: registered ? [source] : [], next_cursor: null });
        if (path === `${base}/sources` && request.method() === 'POST') {
          expect(request.postDataJSON()).toEqual({
            name: title,
            policy_alias: 'reporting',
            connection: { host, port: 5432, database: 'reporting', tls_mode: 'verify-full' },
            secret_ref: secret,
          });
          registered = true;
          modes.push('registered');
          return json({ source, views: [] }, 201);
        }
        if (path === `${base}/sources/${id}/validate`) {
          expect(request.postDataJSON()).toEqual({ revision: 1 });
          source.state = 'validated';
          source.revision = 2;
          source.validated_at = '2026-12-11T14:30:00Z';
          modes.push('validated');
          return json({ source, views: [] });
        }
        if (path === `${base}/sources/${id}/disable`) {
          expect(request.postDataJSON()).toEqual({ revision: 2 });
          source.state = 'disabled';
          source.revision = 3;
          modes.push('disabled');
          return json({ source, views: [] });
        }
        if (path === `${base}/sources/${id}`) return json({ source, views: [] });
        unexpected.push(path);
        return route.abort();
      });

      await page.goto('/admin');
      await page.getByRole('tab', { name: 'Database sources' }).press('Enter');
      await expect(page.getByText('No database sources are registered yet.')).toBeVisible();
      const start = page.getByRole('button', { name: 'Register source' });
      if (width === 390) await start.tap();
      else await start.press('Enter');
      await expect(page.getByLabel('Source name', { exact: true })).toBeFocused();
      await page.getByLabel('Source name', { exact: true }).fill(title);
      await page.getByLabel('Connection policy').selectOption('reporting');
      await page.getByLabel('Host', { exact: true }).fill(host);
      await page.getByLabel('Database name').fill('reporting');
      const credential = page.getByLabel('Credential reference', { exact: true });
      await expect(credential).toHaveAttribute('type', 'password');
      await credential.fill(secret);
      await page.getByRole('button', { name: 'Register connection' }).press('Enter');
      const heading = page.getByRole('heading', { name: title });
      await expect(heading).toBeFocused();
      await expect(credential).toHaveCount(0);
      await page.getByRole('button', { name: 'Validate connection' }).press('Enter');
      await expect(page.getByText('Waiting for operator activation')).toBeVisible();
      await heading.scrollIntoViewIfNeeded();
      await info.attach(`catalog-${width}px`, {
        body: await page.screenshot(),
        contentType: 'image/png',
      });

      const height = page.getByRole('separator', { name: 'Resize database source details height' });
      const before = await height.getAttribute('aria-valuenow');
      await height.press('ArrowUp');
      expect(Number(await height.getAttribute('aria-valuenow'))).toBeLessThan(Number(before));
      await height.press('Enter');
      const restore = page.getByRole('button', { name: 'Show database source details' });
      await expect(restore).toBeFocused();
      await restore.press('Enter');
      await expect(heading).toBeVisible();

      await page.getByRole('button', { name: 'Disable source' }).press('Enter');
      const dialog = page.getByRole('alertdialog', { name: `Disable ${title}?` });
      const disable = dialog.getByRole('button', { name: 'Disable source' });
      await expect(disable).toBeFocused();
      await disable.press('Enter');
      await expect(page.getByText('Queries disabled')).toBeVisible();
      await expect(page.getByRole('button', { name: 'Validate connection' })).toHaveCount(0);
      await expect(page.locator('body')).toHaveJSProperty('scrollWidth', width);
      const state = await page.evaluate(() =>
        JSON.stringify([location.href, localStorage, sessionStorage]),
      );
      for (const privateValue of [host, secret]) expect(state).not.toContain(privateValue);
      expect(modes).toEqual(['registered', 'validated', 'disabled']);
      expect(unexpected).toEqual([]);
      expect(external).toEqual([]);
    } finally {
      await context.close();
    }
  });
}

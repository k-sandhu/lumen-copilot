import { expect, test, type Page } from '@playwright/test';
import { installJourneyScenario } from './fixtures/journey-scenario';

const id = '724eeaca-2899-4227-89bb-79e689adb340';
const credential = 'e999e188-130f-42d3-8eab-1416ca044419';
const stamp = '2026-12-11T12:00:00Z';
const connection = 'warehouse';
const label = 'Reporting warehouse';
const source = {
  connection,
  label,
  max_rows: 20,
  views: [
    {
      view: 'sales',
      label: 'Sales totals',
      columns: [
        {
          name: 'total',
          label: 'Total',
          kind: 'decimal',
          filterable: true,
          orderable: true,
          aggregatable: true,
          unit: 'CAD',
          precision: 2,
        },
      ],
    },
  ],
};

async function sourcesFixture(page: Page, baseURL: string, role: 'admin' | 'member') {
  const scenario = await installJourneyScenario(page, baseURL);
  const writes: string[] = [];
  let allowed = true;
  await page.route('**/api/v1/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname.slice('/api/v1'.length);
    const json = (value: unknown, status = 200) =>
      route.fulfill({ json: value, status, headers: { 'Cache-Control': 'private, no-store' } });
    if (path === '/auth/me')
      return json({
        id,
        tenant_id: id,
        tenant_name: 'Synthetic reporting',
        roles: [role],
        email: 'fixture@example.test',
      });
    if (path === '/sources' && request.method() === 'GET')
      return json({
        items: [
          {
            id: 'fixture-web',
            type: 'web',
            config: { url: 'https://handbook.example.test/policy', mode: 'page' },
            status: 'ready',
            indexed_count: 2,
            last_synced_at: stamp,
            owner_id: id,
            created_at: stamp,
            updated_at: stamp,
          },
        ],
        next_cursor: null,
      });
    if (path === '/database/catalog') return json({ sources: allowed ? [source] : [] });
    if (path === '/admin/database-catalog/policies')
      return json({ items: [{ policy_alias: connection, label: 'Reporting policy' }] });
    if (path === '/admin/database-catalog/sources') {
      if (request.method() === 'GET') return json({ items: [], next_cursor: null });
      expect(request.postDataJSON()).toEqual({
        name: label,
        policy_alias: connection,
        connection: {
          host: 'reporting.fixture.test',
          port: 5432,
          database: 'reporting',
          tls_mode: 'verify-full',
        },
        secret_ref: credential,
      });
      writes.push('register');
      return json(
        {
          source: {
            id,
            policy_alias: connection,
            name: label,
            state: 'ready',
            revision: 1,
            validated_at: null,
            query_available: false,
          },
          views: [],
        },
        201,
      );
    }
    if (path.endsWith('/validate')) {
      expect(request.postDataJSON()).toEqual({ revision: 1 });
      writes.push('validate');
      return json({
        source: {
          id,
          policy_alias: connection,
          name: label,
          state: 'validated',
          revision: 2,
          validated_at: stamp,
          query_available: false,
        },
        views: [],
      });
    }
    if (path === '/database/controls')
      return json({ sources: [{ connection, paused: false, revision: 1, active: 0, waiting: 0 }] });
    return route.fallback();
  });
  return {
    scenario,
    writes,
    revoke: () => {
      allowed = false;
    },
  };
}

test('a narrow Sources grid opens only permitted live views', async ({
  browser,
  baseURL,
}, info) => {
  if (!baseURL) throw new Error('The source fixture requires the local preview.');
  const context = await browser.newContext({
    baseURL,
    viewport: { width: 390, height: 844 },
    hasTouch: true,
    colorScheme: 'dark',
    reducedMotion: 'reduce',
    serviceWorkers: 'block',
  });
  try {
    const page = await context.newPage();
    const fixture = await sourcesFixture(page, baseURL, 'member');
    await page.goto('/sources');
    const grid = page.getByRole('list', { name: 'Connected sources' });
    const card = grid.getByRole('article', { name: `Source: ${label}` });
    await expect(grid.getByRole('heading', { name: 'handbook.example.test' })).toBeVisible();
    await expect(card.getByText('Live read-only')).toBeVisible();
    await expect(page.getByRole('link', { name: 'Manage PostgreSQL' })).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'Databases', exact: true })).toHaveCount(0);
    await card.getByText('1 view available').tap();
    const started = performance.now();
    await card.getByRole('link', { name: 'Sales totals' }).press('Enter');
    await expect(page).toHaveURL(/\/databases\?connection=warehouse&view=sales$/);
    await expect(page.getByRole('combobox', { name: 'View', exact: true })).toHaveValue('sales');
    info.annotations.push({
      type: 'editor-access-ms',
      description: (performance.now() - started).toFixed(0),
    });
    await page.getByRole('link', { name: 'Back to Sources' }).press('Enter');
    await expect(card).toBeVisible();
    fixture.revoke();
    await card.getByRole('link', { name: 'Open query editor' }).press('Enter');
    await expect(page.getByText('This live source is unavailable.')).toBeVisible();
    await expect(page.getByRole('combobox', { name: 'Connection', exact: true })).toHaveValue('');
    await expect(page.getByText(label)).toHaveCount(0);
    await expect(page.locator('body')).toHaveJSProperty('scrollWidth', 390);
    expect(fixture.writes).toEqual([]);
    expect(fixture.scenario.unexpected()).toEqual([]);
  } finally {
    await context.close();
  }
});

test('a Sources admin registers, validates and reaches the same query controls', async ({
  page,
  baseURL,
}, info) => {
  if (!baseURL) throw new Error('The source fixture requires the local preview.');
  await page.setViewportSize({ width: 1280, height: 900 });
  const fixture = await sourcesFixture(page, baseURL, 'admin');
  await page.goto('/sources');
  await page.getByRole('button', { name: 'Add source', exact: true }).press('Enter');
  const dialog = page.getByRole('dialog', { name: 'Add a source' });
  await dialog.getByRole('radio', { name: /PostgreSQL/i }).check();
  const started = performance.now();
  await dialog.getByRole('button', { name: 'Continue to PostgreSQL' }).press('Enter');
  const name = page.getByLabel('Source name');
  await expect(name).toBeFocused();
  info.annotations.push({
    type: 'registration-focus-ms',
    description: (performance.now() - started).toFixed(0),
  });
  await name.fill(label);
  await page.getByLabel('Connection policy').selectOption(connection);
  await page.getByLabel('Host', { exact: true }).fill('reporting.fixture.test');
  await page.getByLabel('Database name').fill('reporting');
  const secret = page.getByLabel('Credential reference', { exact: true });
  await expect(secret).toHaveAttribute('type', 'password');
  await secret.fill(credential);
  await page.getByRole('button', { name: 'Register connection' }).press('Enter');
  await expect(secret).toHaveCount(0);
  await page.getByRole('button', { name: 'Validate connection' }).press('Enter');
  await expect(page.getByText('Waiting for operator activation')).toBeVisible();
  await page.getByRole('tab', { name: 'Query controls' }).press('Enter');
  await expect(page.getByRole('button', { name: 'Pause warehouse' })).toBeVisible();
  await page.getByRole('link', { name: 'Back to Sources' }).press('Enter');
  await expect(page.getByRole('heading', { name: 'Sources', exact: true })).toBeFocused();
  expect(fixture.writes).toEqual(['register', 'validate']);
  expect(fixture.scenario.unexpected()).toEqual([]);
  const local = await page.evaluate(() =>
    JSON.stringify([location.href, localStorage, sessionStorage]),
  );
  expect(local).not.toContain(credential);
  expect(local).not.toContain('reporting.fixture.test');
});

import { expect, test } from '@playwright/test';
import { installJourneyScenario } from './fixtures/journey-scenario';

const scope = { connection: 'warehouse', view: 'sales' };
const evidence = {
  ...scope,
  id: '00000000-0000-4000-8000-000000000033',
  occurred_at: '2026-12-11T19:24:36Z',
};
const amount = { name: 'amount', kind: 'decimal', unit: 'CAD', precision: 4 };
const exact = '9007199254740993.0000';
const statement = 'SELECT amount FROM sales';
const question = 'Show amount';
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
const privateHeaders = { 'Cache-Control': 'private, no-store' };
const catalog = {
  sources: [
    {
      connection: scope.connection,
      label: 'Warehouse',
      max_rows: 20,
      views: [
        {
          view: scope.view,
          label: 'Sales',
          columns: [
            { ...amount, label: 'Amount', filterable: true, orderable: true, aggregatable: true },
          ],
        },
      ],
    },
  ],
};

// Run against the production preview with E2E_BASE_URL. The fixture owns all API
// traffic, including authentication, so neither a provider nor a real database is contacted.
test('draft, run, cite and invalidate a read from the dedicated database mode', async ({
  page,
  baseURL,
}) => {
  if (!baseURL) throw new Error('The synthetic database scenario needs a base URL.');
  await installJourneyScenario(page, baseURL);
  let canRead = true;
  let runs = 0;
  await page.route('**/api/v1/database/**', async (route) => {
    const path = new URL(route.request().url());
    expect(path.search).toBe('');
    const headers = privateHeaders;
    if (path.pathname.endsWith('/catalog')) {
      return route.fulfill({
        headers,
        json: canRead ? catalog : { sources: [] },
      });
    }
    if (path.pathname.endsWith('/plan')) {
      expect(route.request().postDataJSON()).toEqual({ ...scope, question });
      return route.fulfill({
        headers,
        json: { ...scope, statement, parameters: {} },
      });
    }
    expect(path.pathname).toBe('/api/v1/database/query');
    expect(route.request().postDataJSON()).toEqual({
      ...scope,
      statement,
      parameters: {},
      operation_id: expect.stringMatching(uuid),
    });
    runs += 1;
    return route.fulfill({
      headers,
      json: {
        columns: [amount],
        rows: [[exact]],
        evidence,
        display_timezone: 'America/Toronto',
        elapsed_ms: 24,
        completed_at: evidence.occurred_at,
        truncated: false,
        next_cursor: null,
      },
    });
  });

  await page.goto('/chat');
  await page.getByRole('button', { name: 'Ask a database', exact: true }).click();
  await page.getByRole('link', { name: 'Open SQL workspace' }).click();
  await page.getByRole('combobox', { name: 'Connection' }).selectOption(scope.connection);
  await page.getByRole('combobox', { name: 'View' }).selectOption(scope.view);
  await page.getByRole('textbox', { name: 'Ask a question' }).fill(question);
  await page.getByRole('button', { name: 'Draft query' }).click();
  const editor = page.getByRole('textbox', { name: 'SQL statement' });
  await expect(editor).toHaveValue(statement);
  expect(runs).toBe(0);
  await editor.press('Control+Enter');
  const cell = page.getByRole('cell', { name: exact, exact: true });
  await expect(cell).toHaveAttribute('data-evidence', evidence.id);
  await page.getByRole('button', { name: 'Show row 1, amount' }).click();
  await expect(cell).toBeFocused();
  expect(runs).toBe(1);

  const state = await page.evaluate(() =>
    JSON.stringify([location.href, localStorage, sessionStorage]),
  );
  for (const privateValue of [exact, statement, question])
    expect(state).not.toContain(privateValue);
  canRead = false;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(page.getByText('No database views are available for this account.')).toBeVisible();
  await expect(cell).toHaveCount(0);
  await expect(editor).toHaveValue('');
});

test('private database turn stays in chat and rechecks on each tap', async ({ page, baseURL }) => {
  await installJourneyScenario(page, baseURL!);
  await page.setViewportSize({ width: 360, height: 800 });
  const citation = {
    kind: 'dataset_cell',
    handle: 'Q1',
    ref_id: evidence.id,
    row_index: 0,
    field_id: '00000000-0000-4000-8000-000000000034',
    dataset_ref: {
      dataset_id: '00000000-0000-4000-8000-000000000035',
      revision_id: '00000000-0000-4000-8000-000000000036',
    },
  };
  const snapshot = 'synthetic-snapshot';
  let opens = 0;
  let reads = 0;
  const headers = privateHeaders;
  await page.route('**/api/v1/database/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url());
    expect(path.search).toBe('');
    if (path.pathname.endsWith('/catalog')) return route.fulfill({ headers, json: catalog });
    expect(request.method()).toBe('POST');
    if (path.pathname.endsWith('/chat/plan')) {
      expect(request.postDataJSON()).toEqual({ ...scope, question });
      return route.fulfill({ headers, json: { ...scope, statement, parameters: {} } });
    }
    if (path.pathname.endsWith('/chat/run')) {
      reads++;
      expect(request.postDataJSON()).toEqual({
        ...scope,
        statement,
        parameters: {},
        operation_id: expect.stringMatching(uuid),
      });
      return route.fulfill({
        headers,
        json: {
          snapshot,
          citations: [citation],
          page: {
            evidence,
            columns: [amount],
            rows: [[exact]],
            display_timezone: 'UTC',
            elapsed_ms: 25,
            completed_at: evidence.occurred_at,
            truncated: false,
            next_cursor: null,
          },
        },
      });
    }
    expect(path.pathname).toBe('/api/v1/database/chat/cell');
    expect(request.postDataJSON()).toEqual({ snapshot, citation });
    if (++opens > 1) return route.fulfill({ headers, status: 404, json: {} });
    return route.fulfill({ headers, json: { citation, column: 'amount', value: exact } });
  });
  await page.goto('/chat');
  await page.getByRole('button', { name: 'Ask a database' }).click();
  const dialog = page.getByRole('dialog', { name: 'Ask a database' });
  await dialog.getByLabel('Connection').selectOption(scope.connection);
  await dialog.getByLabel('View', { exact: true }).selectOption(scope.view);
  await dialog.getByLabel('Ask a question').fill(question);
  const start = performance.now();
  await dialog.getByRole('button', { name: 'Draft query' }).click();
  await expect(dialog.getByLabel('SQL statement')).toHaveValue(statement);
  const planned = performance.now();
  await dialog.getByRole('button', { name: 'Run query' }).click();
  const ref = dialog.getByRole('button', { name: 'Show row 1, amount' });
  await expect(ref).toBeVisible();
  test.info().annotations.push({
    type: 'fixture-ms',
    description: JSON.stringify({
      draft: Math.round(planned - start),
      run: Math.round(performance.now() - planned),
    }),
  });
  expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
  await ref.click();
  await expect(dialog.getByRole('cell', { name: exact })).toBeFocused();
  await ref.click();
  await expect(dialog.getByRole('alert')).toBeVisible();
  await expect(dialog.getByText(exact)).toHaveCount(0);
  expect(opens).toBe(2);
  expect(reads).toBe(1);
  await expect(page).toHaveURL(/\/chat\/?$/);
  const state = await page.evaluate(() =>
    JSON.stringify([location.href, sessionStorage, localStorage]),
  );
  for (const privateValue of [statement, question, exact, snapshot])
    expect(state).not.toContain(privateValue);
  await page.reload();
  await expect(page.getByRole('button', { name: 'Ask a database' })).toBeVisible();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  expect(reads).toBe(1);
});

test('Stop requests cancellation of the pending read on a narrow keyboard layout', async ({
  page,
  baseURL,
}) => {
  await installJourneyScenario(page, baseURL!);
  await page.setViewportSize({ width: 390, height: 844 });
  let queryToken = '';
  let finishRead = () => {};
  const parked = new Promise<void>((resolve) => {
    finishRead = resolve;
  });
  let finishStop = () => {};
  const acknowledgement = new Promise<void>((resolve) => {
    finishStop = resolve;
  });
  await page.route('**/api/v1/database/catalog', (route) =>
    route.fulfill({ headers: privateHeaders, json: catalog }),
  );
  await page.route('**/api/v1/database/query', async (route) => {
    queryToken = (route.request().postDataJSON() as { operation_id: string }).operation_id;
    await parked;
    // The browser may already have aborted this transport when the source settles.
    await route
      .fulfill({ headers: privateHeaders, json: { evidence, columns: [amount], rows: [[exact]] } })
      .catch(() => undefined);
  });
  await page.route('**/api/v1/database/cancel', async (route) => {
    await acknowledgement;
    await route.fulfill({ headers: privateHeaders, json: { status: 'requested' } });
  });

  await page.goto('/databases');
  await page.getByRole('combobox', { name: 'Connection' }).selectOption(scope.connection);
  await page.getByRole('combobox', { name: 'View' }).selectOption(scope.view);
  const editor = page.getByRole('textbox', { name: 'SQL statement' });
  await editor.fill(statement);
  await editor.press('Control+Enter');
  await expect(page.getByText('Running query…')).toBeVisible();
  await expect.poll(() => queryToken).toMatch(uuid);
  const stop = page.waitForRequest((request) => request.url().endsWith('/database/cancel'));
  const clickedAt = performance.now();
  await page.getByRole('button', { name: 'Stop', exact: true }).press('Enter');
  const cancellation = await stop;
  const stopDispatchMs = Math.round(performance.now() - clickedAt);
  test.info().annotations.push({ type: 'stop-dispatch-ms', description: String(stopDispatchMs) });
  expect(stopDispatchMs).toBeLessThan(5_000);
  expect(queryToken).toMatch(uuid);
  expect(cancellation.postDataJSON()).toEqual({ operation_id: queryToken });
  await expect(page.getByText('Sending Stop request…')).toBeVisible();
  finishStop();
  await expect(page.getByText('Stop requested. The query may still be ending.')).toBeVisible();
  finishRead();
  await expect(editor).toBeFocused();
  await expect(page.getByRole('table', { name: 'Query results' })).toHaveCount(0);
  const privateState = await page.evaluate(() =>
    JSON.stringify([location.href, localStorage, sessionStorage]),
  );
  expect(privateState).not.toContain(queryToken);
});

test('admin confirms database pause and resume with current source revisions on mobile', async ({
  page,
  baseURL,
}) => {
  await installJourneyScenario(page, baseURL!);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route('**/api/v1/auth/me', (route) =>
    route.fulfill({
      json: {
        id: '00000000-0000-4000-8000-000000000001',
        tenant_id: '00000000-0000-4000-8000-000000000002',
        tenant_name: 'Synthetic tenant',
        email: 'admin@example.test',
        roles: ['admin'],
        created_at: evidence.occurred_at,
      },
    }),
  );
  await page.route('**/api/v1/admin/members**', (route) =>
    route.fulfill({ json: { items: [], next_cursor: null } }),
  );
  let control = {
    connection: scope.connection,
    paused: false,
    revision: 11,
    active: 2,
    waiting: 1,
  };
  const changes: { connection: string; paused: boolean; revision: number }[] = [];
  await page.route('**/api/v1/database/controls', async (route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill({ headers: privateHeaders, json: { sources: [control] } });
    }
    expect(route.request().method()).toBe('PATCH');
    const change = route.request().postDataJSON() as (typeof changes)[number];
    changes.push(change);
    control = { ...control, paused: change.paused, revision: control.revision + 1, waiting: 0 };
    return route.fulfill({ headers: privateHeaders, json: control });
  });

  await page.goto('/admin');
  await page.getByRole('tab', { name: 'Database controls' }).press('Enter');
  const pause = page.getByRole('button', { name: 'Pause warehouse' });
  await expect(page.getByText('2 active', { exact: true })).toBeVisible();
  await expect(page.getByText('1 waiting', { exact: true })).toBeVisible();
  await pause.press('Enter');
  const dialog = page.getByRole('alertdialog');
  await expect(dialog.getByRole('button', { name: 'Pause queries' })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(pause).toBeFocused();
  expect(changes).toHaveLength(0);
  await pause.press('Enter');
  await dialog.getByRole('button', { name: 'Pause queries' }).press('Enter');
  await expect(page.getByText('warehouse queries paused.')).toBeVisible();
  await expect(page.getByText('0 waiting', { exact: true })).toBeVisible();
  const resume = page.getByRole('button', { name: 'Resume warehouse' });
  await expect(resume).toHaveAttribute('aria-disabled', 'false');
  await resume.press('Enter');
  await dialog.getByRole('button', { name: 'Resume queries' }).press('Enter');
  await expect(page.getByText('warehouse queries resumed.')).toBeVisible();
  expect(changes).toEqual([
    { connection: scope.connection, paused: true, revision: 11 },
    { connection: scope.connection, paused: false, revision: 12 },
  ]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});

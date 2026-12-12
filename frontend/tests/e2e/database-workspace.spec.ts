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
const statement = 'SELECT amount FROM sales WHERE amount > :minimum';
const question = 'Show the largest sale';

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
    const headers = { 'Cache-Control': 'private, no-store' };
    if (path.pathname.endsWith('/catalog')) {
      return route.fulfill({
        headers,
        json: {
          sources: canRead
            ? [
                {
                  connection: scope.connection,
                  label: 'Warehouse',
                  max_rows: 20,
                  views: [
                    {
                      view: scope.view,
                      label: 'Sales',
                      columns: [
                        {
                          ...amount,
                          label: 'Amount',
                          filterable: true,
                          orderable: true,
                          aggregatable: true,
                        },
                      ],
                    },
                  ],
                },
              ]
            : [],
        },
      });
    }
    if (path.pathname.endsWith('/plan')) {
      expect(route.request().postDataJSON()).toEqual({ ...scope, question });
      return route.fulfill({
        headers,
        json: { ...scope, statement, parameters: { minimum: '1.2300' } },
      });
    }
    expect(path.pathname).toBe('/api/v1/database/query');
    expect(route.request().postDataJSON()).toEqual({
      ...scope,
      statement,
      parameters: { minimum: '1.2300' },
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
  await page.getByRole('link', { name: 'Ask a database', exact: true }).click();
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

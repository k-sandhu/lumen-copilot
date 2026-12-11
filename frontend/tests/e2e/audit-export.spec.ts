import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';

// #588: one click on Export CSV yields exactly one real browser download with a
// deterministic filename and the filtered rows, and the UI announces success.
test('audit CSV export downloads one file and announces success (#588)', async ({ page }) => {
  const auditRequests: URL[] = [];
  await page.route('**/api/v1/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
    if (path.endsWith('/auth/refresh') || path.endsWith('/auth/login')) {
      return json({ access_token: 'browser-test-token', token_type: 'bearer', expires_in: 900 });
    }
    if (path.endsWith('/auth/me'))
      return json({
        id: 'u1',
        tenant_id: 't1',
        tenant_name: 'Test tenant',
        email: 'browser@example.test',
        roles: ['admin'],
        created_at: '2026-10-01T00:00:00Z',
      });
    if (path.endsWith('/audit')) {
      auditRequests.push(url);
      return json({
        items: [
          {
            id: 'evt_1',
            ts: '2026-10-01T10:00:00Z',
            actor: 'dana@acme.test',
            tenant_id: 't1',
            event_type: 'answer.generated',
            resource_id: 'doc-9',
            decision: 'allowed',
            provenance: {
              candidates: [{ resource_id: 'p1', disposition: 'allow', reason: 'rank 1' }],
            },
          },
          {
            id: 'evt_2',
            ts: '2026-10-01T09:00:00Z',
            actor: '=cmd|"/c calc"!A1',
            tenant_id: 't1',
            event_type: 'retrieval.query',
            resource_id: null,
            decision: 'allowed',
            provenance: { candidates: [] },
          },
        ],
        next_cursor: null,
      });
    }
    if (path.endsWith('/preferences'))
      return json({ default_model_id: null, custom_instructions: null, updated_at: null });
    return json({ items: [], next_cursor: null });
  });

  await page.goto('/audit');
  const exportButton = page.getByRole('button', { name: 'Export CSV' });
  await expect(exportButton).toBeEnabled({ timeout: 30_000 });

  const downloadPromise = page.waitForEvent('download');
  await exportButton.click();
  const download = await downloadPromise;

  expect(download.suggestedFilename()).toMatch(
    /^lumen-audit-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}\.csv$/,
  );
  const filePath = await download.path();
  const csv = await readFile(filePath, 'utf8');
  const lines = csv.split('\r\n');
  expect(lines[0]).toBe(
    'id,ts,actor,tenant_id,event_type,resource_id,decision,candidates_allowed,candidates_excluded',
  );
  expect(lines).toHaveLength(3);
  expect(lines[1]).toBe(
    'evt_1,2026-10-01T10:00:00Z,dana@acme.test,t1,answer.generated,doc-9,allowed,1,0',
  );
  // Formula-leading actor is neutralized, then RFC-4180 quoted.
  expect(lines[2]).toContain(`"'=cmd|""/c calc""!A1"`);

  await expect(
    page.getByRole('status').filter({ hasText: /Exported 2 events to lumen-audit-/ }),
  ).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
  // The page fetched the audit list; the export itself is client-side.
  expect(auditRequests.length).toBeGreaterThan(0);
});

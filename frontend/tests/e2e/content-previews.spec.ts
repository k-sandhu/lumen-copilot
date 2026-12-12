import { readFile } from 'node:fs/promises';
import { expect, test, type Page } from '@playwright/test';

const id = '00000000-0000-4000-8000-000000000001';
const owner = '00000000-0000-4000-8000-000000000002';
const updated = '2026-12-11T10:00:00Z';
const file = {
  id,
  filename: 'Fixture PDF.pdf',
  mime_type: 'application/pdf',
  size_bytes: 5,
  status: 'ready',
  collection_id: id,
  owner_id: owner,
  created_at: updated,
  updated_at: updated,
  chunk_count: 1,
  kind: 'document',
};
const artifact = {
  id,
  filename: 'results.csv',
  mime_type: 'text/csv',
  size_bytes: 9,
  owner_id: owner,
  produced_by: 'run',
  created_at: updated,
  session_id: null,
  run_id: null,
  tool_invocation_id: null,
};

test.skip(process.env.LUMEN_CSP_PREVIEWS !== '1', 'Run against a production build.');

async function installFixtures(page: Page) {
  const config = await readFile(new URL('../../nginx.fast.conf', import.meta.url), 'utf8');
  const csp = /set \$lumen_csp "([^"]+)";/.exec(config)?.[1];
  if (!csp) throw new Error('Missing deployed browser policy');
  const calls: { path: string; purpose?: string }[] = [];

  await page.addInitScript(() => {
    const violations: string[] = [];
    Object.defineProperty(window, 'lumenPreviewViolations', { value: violations });
    document.addEventListener('securitypolicyviolation', (event) => {
      violations.push(event.violatedDirective);
    });
  });

  await page.route('**/*', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const json = (payload: unknown) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify(payload),
      });
    if (path === '/fixture-pdf-download') {
      return route.fulfill({
        contentType: 'application/pdf',
        headers: { 'content-disposition': 'attachment; filename="Fixture PDF.pdf"' },
        body: '%PDF-1.4\n',
      });
    }
    if (!path.startsWith('/api/')) {
      if (request.resourceType() !== 'document') return route.continue();
      const response = await route.fetch();
      return route.fulfill({
        response,
        headers: { ...response.headers(), 'content-security-policy': csp },
      });
    }
    const body = request.method() === 'POST' ? request.postDataJSON() : undefined;
    calls.push({ path, purpose: body?.purpose });
    if (path.endsWith('/auth/refresh'))
      return json({
        access_token: 'fixture-token',
        token_type: 'bearer',
        expires_in: 300,
      });
    if (path.endsWith('/auth/me'))
      return json({
        id: owner,
        tenant_id: id,
        tenant_name: 'Synthetic tenant',
        email: 'preview-fixture@example.test',
        roles: ['member'],
        created_at: updated,
      });
    if (path.endsWith(`/documents/${id}`)) return json(file);
    if (path.endsWith(`/documents/${id}/text`))
      return json({
        text: 'The authorized PDF text.',
        chunk_count: 1,
        truncated: false,
      });
    if (path.endsWith(`/documents/${id}/access-url`))
      return json({
        url: `${url.origin}/fixture-pdf-download`,
        filename: file.filename,
        mime_type: file.mime_type,
        size_bytes: file.size_bytes,
        expires_at: '2099-12-01T00:00:00Z',
        purpose: 'download',
        supports_byte_ranges: false,
      });
    if (path.endsWith('/artifacts')) return json({ items: [artifact], next_cursor: null });
    if (path.endsWith(`/artifacts/${id}/content`))
      return route.fulfill({
        contentType: 'text/csv',
        body: 'row,amount\n1,42',
      });
    return json({ items: [], next_cursor: null });
  });
  return calls;
}

async function expectNoCspViolations(page: Page) {
  expect(
    await page.evaluate(
      () => Object.getOwnPropertyDescriptor(window, 'lumenPreviewViolations')?.value,
    ),
  ).toEqual([]);
}

test('renders authorized PDF text and downloads the original under the deployed frame policy', async ({
  page,
}) => {
  const calls = await installFixtures(page);
  await page.goto(`/documents/${id}`);
  await expect(page.getByRole('heading', { name: file.filename })).toBeVisible();
  await expect(page.getByText('The authorized PDF text.')).toBeVisible();
  await expect(page.locator('iframe, object, embed')).toHaveCount(0);
  expect(calls.filter(({ path }) => path.endsWith('/access-url'))).toEqual([]);
  const saving = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download original' }).click();
  expect((await saving).suggestedFilename()).toBe(file.filename);
  expect(
    calls.filter(({ path }) => path.endsWith('/access-url')).map(({ purpose }) => purpose),
  ).toEqual(['download']);
  await expectNoCspViolations(page);
});

test('renders artifact text under the deployed connection policy with a single content request', async ({
  page,
}) => {
  const calls = await installFixtures(page);
  await page.goto('/artifacts');
  await expect(page.getByText('row,amount\n1,42')).toBeVisible();
  expect(calls.filter(({ path }) => path.endsWith(`/artifacts/${id}/content`))).toHaveLength(1);
  await expectNoCspViolations(page);
});

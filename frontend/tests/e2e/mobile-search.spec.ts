import { expect, test } from '@playwright/test';

/**
 * #364 — on a 390px viewport the Search results pane grew to ~1024px and
 * clipped the direct answer, evidence chips and source inspector. Every pane
 * must fit the viewport: no horizontal page scroll, and the answer, filters and
 * result cards end inside the viewport's right edge.
 */
const LONG_TOKEN = `https://example.test/${'very-long-unbroken-path-segment-'.repeat(12)}`;

for (const width of [390, 1280]) {
  test(`Search results fit the viewport at ${width}px (#364)`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.route('**/api/v1/**', async (route) => {
      const url = new URL(route.request().url());
      const path = url.pathname;
      const json = (body: unknown) =>
        route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) });
      if (path.endsWith('/auth/refresh') || path.endsWith('/auth/login'))
        return json({ access_token: 'browser-test-token', token_type: 'bearer', expires_in: 900 });
      if (path.endsWith('/auth/me'))
        return json({
          id: 'u1',
          tenant_id: 't1',
          tenant_name: 'Test tenant',
          email: 'browser@example.test',
          roles: ['member'],
          created_at: '2026-10-01T00:00:00Z',
        });
      if (path.endsWith('/search/suggest')) return json({ suggestions: [] });
      if (path.endsWith('/search/recent')) return json({ items: [] });
      if (path.endsWith('/saved-searches')) return json({ items: [] });
      if (path.endsWith('/collections'))
        return json({
          items: ['Product & Design / User Research', 'Engineering / Backend'].map((name, i) => ({
            id: `col-${i + 1}`,
            name,
            owner_id: 'u1',
            document_count: 1,
            created_at: '2026-10-01T00:00:00Z',
            updated_at: '2026-10-01T00:00:00Z',
          })),
          next_cursor: null,
        });
      if (path.endsWith('/search'))
        return json({
          query: url.searchParams.get('q'),
          results: [1, 2, 3, 4].map((n) => ({
            id: `r${n}`,
            title: `000${n}-_ pgvector-${'long-title-'.repeat(n)}.txt`,
            snippet: `HNSW builds a multilayer graph with better query performance. ${LONG_TOKEN}`,
            match_spans: [{ start: 0, end: 4 }],
            why_matched: 'semantic + title',
            source: 'upload',
            type: 'document',
            owner: 'Dana Ruiz',
            last_indexed: '2026-06-18T00:00:00Z',
            permission: 'allowed',
          })),
          direct_answer: {
            text:
              'HNSW is an index type that creates a multilayer graph. It has better query ' +
              `performance than IVFFlat but slower build times and uses more memory. ${LONG_TOKEN}`,
            citations: [1, 2, 3, 4].map((n) => ({
              result_id: `r${n}`,
              snippet: 'multilayer graph',
            })),
          },
          hidden_count: 2,
        });
      if (path.endsWith('/preferences'))
        return json({ default_model_id: null, custom_instructions: null, updated_at: null });
      return json({ items: [], next_cursor: null });
    });

    await page.goto('/search');
    const box = page.getByRole('combobox', { name: 'Search your sources' });
    await box.fill('HNSW');
    await box.press('Enter');
    const answer = page.getByRole('region', { name: /direct answer/i });
    await expect(answer).toBeVisible();
    // Open the source inspector from the first evidence chip.
    await answer.getByRole('button', { name: /^Citation 1:/ }).click();
    await expect(answer.getByText('multilayer graph', { exact: true })).toBeVisible();

    const rightEdge = async (locator: ReturnType<typeof page.locator>) =>
      locator.evaluate((node) => node.getBoundingClientRect().right);
    expect(await rightEdge(answer)).toBeLessThanOrEqual(width);
    expect(await rightEdge(page.getByRole('list', { name: 'Search results' }))).toBeLessThanOrEqual(
      width,
    );
    for (const card of await page.getByRole('article').all()) {
      expect(await rightEdge(card)).toBeLessThanOrEqual(width);
    }
    const pane = page
      .getByRole('list', { name: 'Search results' })
      .locator('xpath=ancestor::*[@data-radix-scroll-area-viewport][1]');
    const metrics = await pane.evaluate((node) => ({
      client: node.clientWidth,
      scroll: node.scrollWidth,
    }));
    expect(metrics.scroll).toBeLessThanOrEqual(metrics.client);
    await expect(page.locator('body')).toHaveJSProperty('scrollWidth', width);
  });
}

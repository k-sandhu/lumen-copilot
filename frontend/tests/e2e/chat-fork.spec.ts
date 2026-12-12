import { expect, test } from '@playwright/test';
import { installJourneyScenario } from './fixtures/journey-scenario';

const source = '00000000-0000-4000-8000-000000009000';
const branch = '00000000-0000-4000-8000-000000009001';
const idFor = (i: number) => `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`;
const stamp = '2026-12-11T00:00:00Z';
const sourcePath = `/c/${source}`;
const branchPath = `/c/${branch}`;
const origin = `/api/v1/chat/sessions/${source}`;
const copy = `/api/v1/chat/sessions/${branch}`;

for (const { width, depth } of [
  { width: 390, depth: 68 },
  { width: 1280, depth: 218 },
]) {
  test(`fork and return to answer ${depth} at ${width}px`, async ({ page, baseURL }, info) => {
    if (!baseURL) throw new Error('The chat fork scenario needs a loopback origin.');
    test.setTimeout(90_000);
    await page.setViewportSize({ width, height: 850 });
    await page.emulateMedia({
      reducedMotion: 'reduce',
      colorScheme: width === 390 ? 'dark' : 'light',
    });
    const scenario = await installJourneyScenario(page, baseURL);
    const sourceSession = {
      id: source,
      title: 'Synthetic conversation',
      model: 'test/synthetic',
      owner_id: '00000000-0000-4000-8000-000000000001',
      created_at: stamp,
      updated_at: stamp,
      message_count: 241,
    };
    const forkSession = {
      ...sourceSession,
      id: branch,
      title: 'Forked conversation',
      message_count: depth,
      fork_origin: { session_id: source, message_id: idFor(depth) },
    };
    const history = Array.from({ length: 241 }, (_, index) => ({
      id: idFor(index + 1),
      session_id: source,
      role: 'assistant',
      content: `Synthetic answer ${index + 1}.`,
      citations: [],
      created_at: new Date(Date.parse(stamp) + 1000 * index).toISOString(),
    }));
    let posts = 0;
    let wouldSendTurn = 0;
    let readPages = 0;
    let originAvailable = true;
    await page.route('**/api/v1/chat/sessions/**', async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const headers = { 'Cache-Control': 'private, no-store' };
      if (url.pathname === origin) return route.fulfill({ json: sourceSession, headers });
      if (url.pathname === copy)
        return route.fulfill({
          json: originAvailable ? forkSession : { ...forkSession, fork_origin: null },
          headers,
        });
      if (url.pathname === `${origin}/messages/${idFor(depth)}/fork`) {
        expect(request.method()).toBe('POST');
        expect(request.postData()).toBeNull();
        posts += 1;
        return route.fulfill({ status: 201, json: forkSession, headers });
      }
      if (url.pathname === `${origin}/messages` || url.pathname === `${copy}/messages`) {
        if (request.method() === 'POST') {
          wouldSendTurn += 1;
          return route.abort();
        }
        const forOrigin = url.pathname.startsWith(origin);
        if (forOrigin) readPages += 1;
        const remaining = forOrigin
          ? history
          : history.slice(0, depth).map((message, index) => ({
              ...message,
              id: idFor(index + 5000),
              session_id: branch,
            }));
        const cursor = Number(url.searchParams.get('cursor') ?? 0);
        const end = cursor + Number(url.searchParams.get('limit') ?? 50);
        return route.fulfill({
          json: {
            items: remaining.slice(cursor, end),
            next_cursor: end < remaining.length ? String(end) : null,
          },
          headers,
        });
      }
      return route.fallback();
    });

    await page.goto(sourcePath);
    const loadMore = page.getByRole('button', { name: 'Load more history' });
    for (const end of depth > 150 ? [150, 241] : [150]) {
      await loadMore.press('Enter');
      await expect(page.getByRole('article', { name: `Answer ${end}`, exact: true })).toHaveCount(
        1,
      );
    }
    await page
      .getByRole('button', { name: `Fork from here, answer ${depth}`, exact: true })
      .press('Enter');
    const dialog = page.getByRole('alertdialog', { name: 'Fork from this answer?' });
    const confirm = dialog.getByRole('button', { name: 'Create fork' });
    await expect(confirm).toBeFocused();
    await page.keyboard.press('Control+k');
    await expect(page.locator('[aria-modal="true"]')).toHaveCount(1);
    const forkStarted = performance.now();
    await confirm.press('Enter');
    await expect(page).toHaveURL(new RegExp(`${branchPath}$`));
    const link = page.getByRole('link', { name: 'Go to original answer' });
    await expect(link).toBeVisible();
    const forkMs = performance.now() - forkStarted;

    await page.reload();
    await expect(link).toBeVisible();
    const before = readPages;
    const jumpStarted = performance.now();
    await link.press('Enter');
    await expect(page).toHaveURL(new RegExp(`${sourcePath}\\?answer=${idFor(depth)}$`));
    const selected = page.getByRole('article', { name: `Answer ${depth}`, exact: true });
    await expect(selected).toBeFocused();
    await expect(selected).toHaveAttribute('aria-current', 'location');
    const jumpMs = performance.now() - jumpStarted;
    expect(readPages - before).toBe(depth > 150 ? 3 : 2);
    await expect(page.locator('body')).toHaveJSProperty('scrollWidth', width);
    await page.goBack();
    await expect(link).toBeVisible();
    originAvailable = false;
    await page.reload();
    await expect(page.getByText('Synthetic answer 1.')).toBeVisible();
    await expect(link).toHaveCount(0);
    expect(posts).toBe(1);
    expect(wouldSendTurn).toBe(0);
    expect(scenario.unexpected()).toEqual([]);
    info.annotations.push({
      type: 'synthetic-navigation-ms',
      description: `Fork receipt to route ${forkMs.toFixed(0)}ms · original answer focus ${jumpMs.toFixed(0)}ms`,
    });
  });
}

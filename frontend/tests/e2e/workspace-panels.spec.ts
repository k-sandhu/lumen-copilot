import { expect, test, type Page } from '@playwright/test';
import { installJourneyScenario, PARTIAL, QUESTION, ANSWER } from './fixtures/journey-scenario';

const DATE = '2026-11-10T12:00:00Z';
const DOC = 'dfffebd6-82a4-4a1f-aa6f-3ddb0aef86b1';
const SESSION = '4a4df029-7f1c-460e-a81f-289740ebde7f';

async function fixtures(page: Page, origin: string) {
  const external: string[] = [];
  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) {
      external.push(url.origin);
      return route.abort();
    }
    if (!url.pathname.startsWith('/api/')) return route.continue();
    const path = url.pathname.replace(/^\/api\/v\d+/, '');
    const values: Record<string, unknown> = {
      '/auth/refresh': {
        access_token: 'synthetic-workspace-token',
        token_type: 'bearer',
        expires_in: 900,
      },
      '/auth/me': {
        id: 'synthetic-user',
        tenant_id: 'synthetic-tenant',
        tenant_name: 'Synthetic workspace',
        email: 'synthetic@example.test',
        roles: ['member'],
        created_at: DATE,
      },
      '/preferences': {
        default_model_id: null,
        custom_instructions: null,
        home_layout: 'ask_resume',
        updated_at: null,
      },
      '/chat/sessions': {
        items: [{ id: SESSION, title: 'Panel screenshot fixture', updated_at: DATE }],
        next_cursor: null,
      },
    };
    if (path === '/home/documents') {
      return route.fulfill({
        json: {
          items:
            url.searchParams.get('feed') === 'uploads'
              ? [{ id: DOC, filename: 'Synthetic upload.pdf', created_at: DATE }]
              : [],
          next_cursor: null,
        },
      });
    }
    return route.fulfill({ json: values[path] ?? { items: [], next_cursor: null } });
  });
  return external;
}

async function numericValue(locator: ReturnType<Page['getByRole']>) {
  return Number(await locator.getAttribute('aria-valuenow'));
}

for (const width of [390, 1280, 1440]) {
  test(`panel controls fit width ${width}, resize and restore`, async ({
    browser,
    baseURL,
  }, info) => {
    if (!baseURL) throw new Error('A loopback Playwright base URL is required');
    test.setTimeout(90_000);
    const context = await browser.newContext({
      baseURL,
      viewport: { width, height: 900 },
      hasTouch: width === 390,
      colorScheme: width === 1280 ? 'dark' : 'light',
      reducedMotion: width === 390 ? 'reduce' : 'no-preference',
      serviceWorkers: 'block',
    });
    try {
      const page = await context.newPage();
      const external = await fixtures(page, baseURL);
      await page.goto('/');
      await expect(page.locator('html')).toHaveAttribute(
        'data-mode',
        width === 1280 ? 'dark' : 'light',
      );
      const inline = page.getByRole('separator', { name: 'Resize My uploads width' });
      const block = page.getByRole('separator', { name: 'Resize My uploads height' });
      await expect(page.getByRole('link', { name: 'Synthetic upload.pdf' })).toBeVisible();
      const widthBefore = await numericValue(inline);
      const heightBefore = await numericValue(block);
      await block.press('ArrowDown');
      expect(await numericValue(block)).toBeGreaterThan(heightBefore);
      expect(await numericValue(inline)).toBe(widthBefore);
      await inline.scrollIntoViewIfNeeded();
      const handle = await inline.boundingBox();
      if (!handle) throw new Error('Width handle has no layout box');
      const x = handle.x + handle.width / 2;
      const y = handle.y + handle.height / 2;
      const samples = page.evaluate(
        () =>
          new Promise<number[]>((resolve) => {
            let previous = 0;
            const intervals: number[] = [];
            const frame = (now: number) => {
              if (previous) intervals.push(now - previous);
              previous = now;
              if (intervals.length === 24) resolve(intervals);
              else requestAnimationFrame(frame);
            };
            requestAnimationFrame(frame);
          }),
      );
      if (width === 390) {
        const session = await context.newCDPSession(page);
        await session.send('Input.dispatchTouchEvent', {
          type: 'touchStart',
          touchPoints: [{ x, y }],
        });
        for (const offset of [-12, -24, -36, -48, -60]) {
          await session.send('Input.dispatchTouchEvent', {
            type: 'touchMove',
            touchPoints: [{ x: x + offset, y }],
          });
        }
        await session.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
        await session.detach();
      } else {
        await page.mouse.move(x, y);
        await page.mouse.down();
        await page.mouse.move(x - 60, y, { steps: 18 });
        await page.mouse.up();
      }
      expect(await numericValue(inline)).toBeLessThan(widthBefore);
      const frames = (await samples).sort((a, b) => a - b);
      info.annotations.push({
        type: 'resize-frames',
        description: `${width}px · p95 ${frames[Math.ceil(frames.length * 0.95) - 1]?.toFixed(1)} ms across ${frames.length} sampled animation frames`,
      });

      await inline.press('Enter');
      const show = page.getByRole('button', { name: 'Show My uploads' });
      await expect(show).toBeFocused();
      await expect(page.getByRole('link', { name: 'Synthetic upload.pdf' })).toHaveCount(0);
      await page.reload();
      await expect(show).toBeVisible();
      await show.press('Enter');
      await expect(page.getByRole('link', { name: 'Synthetic upload.pdf' })).toBeVisible();
      expect(await numericValue(inline)).toBeLessThan(widthBefore);

      await page.keyboard.press('Control+k');
      const commands = page.getByRole('combobox', { name: 'Search commands' });
      await commands.fill('Reset panel layouts');
      await commands.press('Enter');
      await expect(inline).toHaveAttribute('aria-valuenow', String(widthBefore));

      await page.evaluate(() => {
        document.documentElement.dir = 'rtl';
      });
      await inline.press('ArrowRight');
      expect(await numericValue(inline)).toBeLessThan(widthBefore);
      if (width === 1280) await page.setViewportSize({ width: 640, height: 450 });
      await page.evaluate(() => {
        document.documentElement.style.fontSize = '200%';
      });
      await expect(page.getByRole('button', { name: 'Hide My uploads' })).toBeVisible();
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth);
      expect(overflow).toBe(false);
      expect(external).toEqual([]);
    } finally {
      await context.close();
    }
  });
}

test('keeps one chat stream and the existing composer while panels resize', async ({
  page,
  baseURL,
}) => {
  if (!baseURL) throw new Error('A loopback Playwright base URL is required');
  test.setTimeout(90_000);
  await page.setViewportSize({ width: 1280, height: 900 });
  const scenario = await installJourneyScenario(page, baseURL);
  const sockets: string[] = [];
  page.on('websocket', (socket) => {
    if (new URL(socket.url()).pathname.includes('/chat/')) sockets.push(socket.url());
  });
  await page.goto('/chat');
  await page.getByRole('button', { name: 'New chat', exact: true }).click();
  const composer = page.getByRole('textbox', { name: 'Message', exact: true });
  await composer.fill(QUESTION);
  await page.getByRole('button', { name: 'Send message' }).click();
  await expect(page.getByText(PARTIAL, { exact: true })).toBeVisible();
  const before = await composer.elementHandle();
  await page.getByRole('separator', { name: 'Resize Chat history width' }).press('ArrowLeft');
  await page.getByRole('separator', { name: 'Resize Chat history height' }).press('ArrowUp');
  await page.getByRole('button', { name: 'Hide Chat history' }).click();
  await page.getByRole('button', { name: 'Show Chat history' }).click();
  await expect(page.getByText(PARTIAL, { exact: true })).toBeVisible();
  expect(await before?.evaluate((element) => element.isConnected)).toBe(true);
  expect(sockets).toHaveLength(1);
  scenario.finishTool();
  scenario.finishAnswer();
  await expect(page.getByText(ANSWER, { exact: false }).first()).toBeVisible();
});

import { test, expect, type Page } from '@playwright/test';

const CHAT_ID = '00000000-0000-4000-8000-000000000101';
const NEW_CHAT = '00000000-0000-4000-8000-000000000102';
const UPLOAD_ID = '00000000-0000-4000-8000-000000000201';
const SHARED_ID = '00000000-0000-4000-8000-000000000202';
const MODEL_ID = 'test/model';
const STAMP = '2026-12-10T12:00:00Z';

async function fakeAccount(page: Page) {
  let layout = 'ask_resume';
  let shared = true;
  let ready = false;
  const userId = '00000000-0000-4000-8000-000000000001';
  const session = {
    id: CHAT_ID,
    title: 'Project recap',
    model: MODEL_ID,
    owner_id: userId,
    message_count: 1,
    created_at: STAMP,
    updated_at: STAMP,
  };
  const upload = { id: UPLOAD_ID, filename: 'First upload.docx', created_at: STAMP };
  const addition = { id: SHARED_ID, filename: 'Shared brief.docx', created_at: STAMP };
  const calls: string[] = [];
  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    calls.push(`${request.method()} ${url.pathname}`);
    const path = url.pathname.replace(/^\/api(?:\/v\d+)?/, '');
    const json = (data: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
    if (path === '/auth/refresh')
      return json({ access_token: 'home-fixture', token_type: 'bearer', expires_in: 900 });
    if (path === '/auth/me')
      return json({
        id: userId,
        tenant_id: 'test-tenant',
        tenant_name: 'Test tenant',
        email: 'fixture@example.test',
        roles: ['member'],
        created_at: STAMP,
      });
    if (path === '/preferences') {
      if (request.method() === 'PATCH') layout = request.postDataJSON().home_layout ?? 'ask_resume';
      return json({
        default_model_id: MODEL_ID,
        custom_instructions: null,
        updated_at: STAMP,
        home_layout: layout,
      });
    }
    if (path === '/chat/sessions') {
      if (request.method() === 'POST')
        return json({ ...session, id: NEW_CHAT, title: 'Untitled chat', message_count: 0 }, 201);
      return json({ items: [session], next_cursor: null });
    }
    if (path === `/chat/sessions/${CHAT_ID}`) return json(session);
    if (path === `/chat/sessions/${NEW_CHAT}`)
      return json({ ...session, id: NEW_CHAT, message_count: 0 });
    if (path?.endsWith('/messages')) {
      const items = path.includes(CHAT_ID)
        ? [
            {
              id: 'user-message',
              session_id: CHAT_ID,
              role: 'user',
              content: 'Resume this exact conversation.',
              created_at: STAMP,
              citations: [],
              model: null,
            },
          ]
        : [];
      return json({ items, next_cursor: null });
    }
    if (path?.endsWith('/usage'))
      return json({
        model: MODEL_ID,
        totals: {
          answers: 0,
          prompt_tokens: 0,
          completion_tokens: 0,
          total_tokens: 0,
          cached_prompt_tokens: 0,
          cache_write_tokens: 0,
        },
        input_budget_tokens: 1000,
        window_known: true,
      });
    if (path?.endsWith('/sandbox')) return json({ status: 'not_created', enabled: false });
    if (path === '/models')
      return json({
        items: [
          {
            id: MODEL_ID,
            label: 'Fixture model',
            provider: 'test',
            tier: 'fast',
            is_default: true,
          },
        ],
      });
    if (path === '/home/documents') {
      const items =
        url.searchParams.get('feed') === 'uploads'
          ? ready
            ? [upload]
            : []
          : shared
            ? [addition]
            : [];
      return json({ items, next_cursor: null });
    }
    if (path === `/documents/${SHARED_ID}` && shared) {
      return json({
        ...addition,
        owner_id: 'file-owner',
        collection_id: 'hidden-parent-id',
        mime_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        status: 'ready',
        chunk_count: 1,
        size_bytes: 29,
        updated_at: STAMP,
      });
    }
    if (path === `/documents/${SHARED_ID}/text` && shared) {
      return json({ text: 'A permitted document preview.', chunk_count: 1, truncated: false });
    }
    if (path === '/collections' || path === '/documents')
      return json({ items: [], next_cursor: null });
    return json({ status: 404, title: 'Not found' }, 404);
  });
  return {
    markReady: () => {
      ready = true;
    },
    revoke: () => {
      shared = false;
    },
    sentMessages: () =>
      calls.filter((call) => call.startsWith('POST') && call.endsWith('/messages')),
  };
}

for (const width of [354, 390, 1440]) {
  test(`Home keyboard, permissions and exact links at ${width}px`, async ({ page }, testInfo) => {
    test.setTimeout(90_000);
    await page.setViewportSize({ width, height: 900 });
    const account = await fakeAccount(page);
    await page.goto('/');

    await expect(
      page.getByRole('heading', { name: 'What would you like to work on?' }),
    ).toBeVisible();
    const selector = page.getByRole('combobox', { name: 'Home layout' });
    await expect(selector).toHaveAttribute('aria-disabled', 'false');
    await selector.focus();
    await selector.press('ArrowDown');
    await expect(selector).toBeFocused();
    await expect(page.getByRole('heading', { name: 'Start a task' })).toBeVisible();
    await expect(selector).toHaveAttribute('aria-disabled', 'false');
    await selector.press('ArrowDown');
    await expect(page.getByRole('heading', { name: 'Team workspace' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Browse Spaces' })).toHaveAttribute(
      'href',
      '/documents',
    );
    await expect(selector).toHaveAttribute('aria-disabled', 'false');

    await page.reload();
    await expect(selector).toHaveValue('team_workspace');
    await expect(page.getByRole('heading', { name: 'Team workspace' })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      width,
    );

    const recent = page
      .getByRole('region', { name: 'Recent chats' })
      .getByRole('link', { name: 'Project recap' });
    await recent.focus();
    const start = performance.now();
    await recent.press('Enter');
    await expect(page).toHaveURL(new RegExp(`/c/${CHAT_ID}$`));
    await expect(page.getByText('Resume this exact conversation.')).toBeVisible();
    testInfo.annotations.push({
      type: 'resume-latency',
      description: `${Math.round(performance.now() - start)} ms from Enter to visible conversation using local fixtures`,
    });

    await page.goBack();
    await page.getByRole('link', { name: 'Shared brief.docx' }).click();
    await expect(page).toHaveURL(new RegExp(`/documents/${SHARED_ID}$`));
    await expect(page.getByRole('heading', { name: 'Shared brief.docx' })).toBeVisible();
    await expect(page.getByText('A permitted document preview.')).toBeVisible();

    account.revoke();
    await page.reload();
    await expect(page.getByText('This file isn’t available.')).toBeVisible();
    await expect(page.getByText('Shared brief.docx')).toHaveCount(0);
    await expect(page.getByText('A permitted document preview.')).toHaveCount(0);

    await page.goto('/');
    await expect(page.getByText('Your files will appear here when they’re ready.')).toBeVisible();
    await page.getByRole('link', { name: 'Upload a file' }).click();
    await expect(page).toHaveURL(/\/documents#upload$/);
    await expect(page.getByRole('region', { name: 'Upload documents' })).toBeFocused();
    account.markReady();
    await page.goBack();
    await expect(page.getByRole('link', { name: 'First upload.docx' })).toBeVisible();
    await expect(page.getByText('No new files yet.')).toBeVisible();

    await page.getByRole('textbox', { name: 'Ask Lumen' }).fill('Draft this in a fresh chat.');
    await page.getByRole('button', { name: 'Continue in chat' }).click();
    await expect(page).toHaveURL(new RegExp(`/c/${NEW_CHAT}$`));
    await expect(page.getByRole('textbox', { name: 'Message' })).toHaveValue(
      'Draft this in a fresh chat.',
    );
    expect(account.sentMessages()).toEqual([]);
  });
}

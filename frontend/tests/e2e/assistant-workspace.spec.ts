import { expect, test } from '@playwright/test';
import { ANSWER, PARTIAL, QUESTION, installJourneyScenario } from './fixtures/journey-scenario';

const owner = '00000000-0000-4000-8000-000000000001';
const stamp = '2026-12-11T08:00:00Z';
const list = {
  id: 'checklist',
  kind: 'personal',
  name: 'Launch notes',
  owner_id: owner,
  created_at: stamp,
  version: 1,
};
const task = {
  id: 'review',
  list_id: list.id,
  title: 'Review checklist',
  notes: 'Original note',
  assignee_id: owner,
  due_date: null,
  completed_at: null,
  created_at: stamp,
  updated_at: stamp,
  version: 1,
};

test('keeps the active conversation and draft while Tasks changes from split pane to sheet', async ({
  page,
  baseURL,
}) => {
  if (!baseURL) throw new Error('A local application URL is required');
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.emulateMedia({ colorScheme: 'light', reducedMotion: 'reduce' });
  const scenario = await installJourneyScenario(page, baseURL);
  let detailReads = 0;

  await page.route(/\/api\/(?:v1\/)?task-lists(?:\/[^?]*)?(?:\?.*)?$/, async (route) => {
    const path = new URL(route.request().url()).pathname;
    const payload = new Map<string, unknown>([
      ['/task-lists', { items: [list], next_cursor: null }],
      [
        `/task-lists/${list.id}`,
        { ...list, members: [{ id: owner, email: 'benchmark@example.test' }] },
      ],
      [`/task-lists/${list.id}/tasks`, { items: [task], next_cursor: null }],
      [`/task-lists/${list.id}/tasks/${task.id}`, task],
    ]);
    const key = path.replace(/^\/api(?:\/v1)?/, '');
    if (key.endsWith(`/tasks/${task.id}`)) detailReads++;
    const body = payload.get(key);
    await route.fulfill({
      status: body ? 200 : 404,
      contentType: 'application/json',
      body: JSON.stringify(body ?? {}),
    });
  });

  await page.goto('/chat');
  const search = page.getByRole('button', { name: /search or ask across your workspace/i });
  await search.click();
  await page.keyboard.press('Escape');
  await expect(search).toBeFocused();
  await search.click();
  const commands = page.getByRole('combobox', { name: 'Search commands' });
  await commands.fill('Go to Assistant');
  await commands.press('Enter');
  await expect(page.getByRole('main')).toBeFocused();
  await expect(page).toHaveURL(/\/chat$/);

  await page.getByRole('button', { name: 'New chat', exact: true }).click();
  const composer = page.getByRole('textbox', { name: 'Message', exact: true });
  await composer.fill(QUESTION);
  await page.getByRole('button', { name: 'Send message' }).click();
  await expect(page.getByText(PARTIAL, { exact: true })).toBeVisible();
  expect(detailReads).toBe(0);
  const conversation = page.url();

  const opener = page.getByRole('button', { name: 'Open Tasks beside Assistant' });
  await opener.press('Enter');
  const desktop = page.getByRole('complementary', { name: 'Tasks beside Assistant' });
  await desktop.getByRole('link', { name: /Launch notes/ }).click();
  await desktop.getByRole('link', { name: /Review checklist/ }).click();
  const notes = desktop.getByRole('textbox', { name: 'Notes', exact: true });
  await notes.fill('Unsaved fixture note');
  await expect(composer).toBeVisible();
  expect(page.url()).toBe(conversation);
  expect(detailReads).toBe(1);
  expect(scenario.streamConnections()).toBe(1);

  scenario.finishTool();
  scenario.finishAnswer();
  await expect(page.getByText(ANSWER, { exact: false }).first()).toBeVisible();
  await composer.fill('Unsent chat draft');

  await page.keyboard.press('Control+k');
  const palette = page.getByRole('dialog', { name: 'Command palette' });
  await expect(palette).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' });
  await page.addStyleTag({ content: 'html { font-size: 200% !important; }' });
  await expect(commands).toBeFocused();
  await expect(page.getByRole('dialog')).toHaveCount(1);
  await expect(page.getByRole('button', { name: 'Toggle navigation rail' })).toHaveAttribute(
    'aria-expanded',
    'false',
  );
  await commands.press('Escape');
  const mobile = page.getByRole('dialog', { name: 'Tasks beside Assistant' });
  await expect(mobile).toBeVisible();
  await expect(
    mobile.getByRole('button', { name: 'Close Tasks beside Assistant' }),
  ).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await expect(composer).toBeHidden();
  await expect(mobile.getByRole('textbox', { name: 'Notes', exact: true })).toHaveValue(
    'Unsaved fixture note',
  );
  await page.keyboard.press('Control+k');
  await expect(page.getByRole('dialog')).toHaveCount(1);
  await expect(palette).toHaveCount(0);
  expect(detailReads).toBe(1);
  await page.keyboard.press('Escape');
  await expect(opener).toBeFocused();
  await expect(composer).toHaveValue('Unsent chat draft');
  await expect(page.getByText(ANSWER, { exact: false }).first()).toBeVisible();
  expect(scenario.streamConnections()).toBe(1);
  expect(scenario.unexpected()).toEqual([]);
});

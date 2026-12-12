import { expect, test } from '@playwright/test';
import { readFile } from 'node:fs/promises';
import type { Artifact, ChatSession, CodeRun, Message } from '../../src/api/types';
import { installJourneyScenario } from './fixtures/journey-scenario';

const CHAT = '0c549070-3f69-4d8a-9054-a2d0ed160577';
const MESSAGE = '0c549070-3f69-4d8a-9054-a2d0ed160578';
const RUN_NO_FILE = '0c549070-3f69-4d8a-9054-a2d0ed160579';
const RUN_WITH_FILE = '0c549070-3f69-4d8a-9054-a2d0ed160580';
const FILE = '0c549070-3f69-4d8a-9054-a2d0ed160581';
const FIRST_PAGE_FILE = '0c549070-3f69-4d8a-9054-a2d0ed160582';
const FOREIGN_FILE = '0c549070-3f69-4d8a-9054-a2d0ed160583';
const OWNER = '00000000-0000-4000-8000-000000000001';
const CREATED = '2026-12-11T00:00:00Z';
const MODEL = 'test/synthetic';
const BYTES = Buffer.from([1, 21, 84, 255]);

test('reopens persisted executions and downloads only the exact captured file', async ({
  page,
  baseURL,
}) => {
  const fixture = await installJourneyScenario(page, baseURL!);
  const session: ChatSession = {
    id: CHAT,
    title: 'Synthetic sandbox results',
    owner_id: OWNER,
    model: MODEL,
    message_count: 1,
    created_at: CREATED,
    updated_at: CREATED,
  };
  const message: Message = {
    id: MESSAGE,
    session_id: CHAT,
    role: 'assistant',
    content: 'The second run saved one synthetic output file.',
    created_at: CREATED,
    tool_invocations: [RUN_NO_FILE, RUN_WITH_FILE].map((run, index) => ({
      id: `synthetic-invocation-${index}`,
      tool_name: 'run_python',
      ok: index === 0,
      code_run_id: run,
      duration_ms: 12,
      created_at: CREATED,
    })),
  };
  const run: CodeRun = {
    id: RUN_NO_FILE,
    status: 'succeeded',
    code: 'print(1)',
    requested_packages: [],
    stdout: '1\n',
    stderr: '',
    artifact_ids: [],
    output_capture_status: 'complete',
    created_at: CREATED,
  };
  const artifact: Artifact = {
    id: FILE,
    code_run_id: RUN_WITH_FILE,
    filename: 'sandbox-output.bin',
    mime_type: 'application/octet-stream',
    size_bytes: BYTES.length,
    session_id: CHAT,
    owner_id: OWNER,
    produced_by: 'tool',
    created_at: CREATED,
  };
  const opened: string[] = [];
  const downloaded: string[] = [];
  await page.route('**/api/v1/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/v1/chat/sessions')
      return route.fulfill({ json: { items: [session], next_cursor: null } });
    if (path.endsWith(`/chat/sessions/${CHAT}`)) return route.fulfill({ json: session });
    if (path.endsWith(`/chat/sessions/${CHAT}/messages`))
      return route.fulfill({ json: { items: [message], next_cursor: 'older' } });
    if (path.endsWith(`/chat/sessions/${CHAT}/usage`))
      return route.fulfill({
        json: {
          model: MODEL,
          totals: { answers: 1, prompt_tokens: 10, completion_tokens: 10, total_tokens: 20 },
          input_budget_tokens: 1000,
          window_known: true,
          tool_counts: [{ tool_name: 'run_python', invocations: 3, failures: 1 }],
        },
      });
    if (path.endsWith(`/code-runs/${RUN_NO_FILE}`)) return route.fulfill({ json: run });
    if (path.endsWith(`/code-runs/${RUN_WITH_FILE}`))
      return route.fulfill({
        json: { ...run, id: RUN_WITH_FILE, artifact_ids: [FILE], output_capture_status: 'partial' },
      });
    if (path.endsWith('/artifacts'))
      return route.fulfill({
        json: {
          items: [{ ...artifact, id: FIRST_PAGE_FILE, filename: 'another-file.bin' }],
          next_cursor: 'more',
        },
      });
    const detail = /\/artifacts\/([^/]+)$/.exec(path)?.[1];
    if (detail) {
      opened.push(detail);
      return detail === FILE ? route.fulfill({ json: artifact }) : route.fulfill({ status: 404 });
    }
    const content = /\/artifacts\/([^/]+)\/content$/.exec(path)?.[1];
    if (content) {
      downloaded.push(content);
      return content === FILE
        ? route.fulfill({ body: BYTES, contentType: artifact.mime_type })
        : route.fulfill({ status: 404 });
    }
    return route.fallback();
  });

  await page.goto(`/c/${CHAT}`);
  await expect(page.getByText(message.content, { exact: true })).toBeVisible();
  await page.reload();
  const runs = page.getByRole('button', { name: /code run.*view execution/i });
  await expect(runs).toHaveCount(2);
  await runs.first().press('Enter');
  await expect(page.getByText('No output files were produced.')).toBeVisible();
  await expect(page.getByRole('list', { name: 'Produced artifacts' })).toHaveCount(0);
  await runs.press('Enter');
  await expect(page.getByText('Some output files could not be captured.')).toBeVisible();

  await page.getByRole('button', { name: 'Open conversation context' }).click();
  const tools = page.getByRole('region', { name: 'Tools used' });
  await expect(tools).toContainText('3×');
  await expect(tools).toContainText('1 failed');
  await page.getByRole('button', { name: 'Close context panel' }).click();

  await page.getByRole('link', { name: `Open output file ${FILE}` }).press('Enter');
  await expect(page).toHaveURL(new RegExp(`\\?artifact=${FILE}$`));
  await expect(page.getByText(artifact.filename, { exact: true })).toBeVisible();
  expect(opened).toEqual([FILE]);
  const downloadEvent = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download', exact: true }).press('Enter');
  const download = await downloadEvent;
  expect(download.suggestedFilename()).toBe(artifact.filename);
  expect(await readFile((await download.path())!)).toEqual(BYTES);
  expect(downloaded).toEqual([FILE]);

  for (const id of [RUN_WITH_FILE, FOREIGN_FILE, 'invalid']) {
    await page.goto(`/artifacts?artifact=${id}`);
    await expect(page.getByText('This artifact is unavailable.')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Download', exact: true })).toHaveCount(0);
  }
  expect(opened).toEqual([FILE, RUN_WITH_FILE, FOREIGN_FILE]);
  expect(downloaded).toEqual([FILE]);
  expect(fixture.unexpected()).toEqual([]);
});

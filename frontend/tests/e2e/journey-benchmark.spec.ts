import { expect, test, type Locator, type Page } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import { writeFile } from 'node:fs/promises';
import { performance } from 'node:perf_hooks';

import {
  ANSWER,
  PARTIAL,
  PRIVATE_TITLE,
  QUESTION,
  RECOVERED,
  SNIPPET,
  TITLE,
  installJourneyScenario,
} from './fixtures/journey-scenario';

const PROFILE = [
  ['desktop', { width: 1280, height: 800 }],
  ['narrow', { width: 390, height: 844 }],
] as const;
const CASES = [
  'cold-entry',
  'warm-entry',
  'search',
  'first-token',
  'tool-complete',
  'final-render',
  'citation-open',
  'cancel',
  'recovery',
] as const;
type CaseId = (typeof CASES)[number];
type Status = 'completed' | 'failed' | 'timed_out';

interface WorkspaceDiagnostic {
  viewport: string;
  typing_ms: number[];
  pane_switch_ms: number[];
  heap_before_bytes: number | null;
  heap_after_bytes: number | null;
}

async function usedHeapBytes(page: Page): Promise<number | null> {
  const session = await page.context().newCDPSession(page);
  try {
    await session.send('Performance.enable');
    await session.send('HeapProfiler.collectGarbage');
    const { metrics } = await session.send('Performance.getMetrics');
    return metrics.find(({ name }) => name === 'JSHeapUsedSize')?.value ?? null;
  } finally {
    await session.detach();
  }
}

const EXTENDED_WORKSPACE = process.env.LUMEN_WORKSPACE_DIAGNOSTICS === '1';

test.skip(process.env.LUMEN_JOURNEY_BENCHMARK !== '1', 'On-demand synthetic benchmark');

async function visible(locator: Locator) {
  await expect(locator).toBeVisible({ timeout: 6_000 });
  await locator.evaluate(
    () => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())),
  );
}

test('measures usable synthetic browser journeys and closes every context', async ({
  browser,
  baseURL,
}, info) => {
  if (!baseURL) throw new Error('Use the benchmark Playwright config');
  const wallStart = performance.now();
  const planned = PROFILE.flatMap(([profile]) =>
    CASES.map((key) => ({
      case_id: `${profile}.${key}`,
      attempt_id: `${profile}.${key}.1`,
      required: ['usable'],
    })),
  );
  const samples: {
    attempt_id: string;
    elapsed_ms: number;
    status: Status;
    phases_ms: Record<string, number | null>;
    checks: { usable: boolean };
  }[] = [];
  const diagnostics: WorkspaceDiagnostic[] = [];
  let cleanupVerified = true;
  let verifiedProfiles = 0;
  try {
    for (const [profile, viewport] of PROFILE) {
      const prior = browser.contexts().length;
      const context = await browser.newContext({ baseURL, viewport, serviceWorkers: 'block' });
      try {
        const page = await context.newPage();
        const diagnostic: WorkspaceDiagnostic | undefined = EXTENDED_WORKSPACE
          ? {
              viewport: profile,
              typing_ms: [],
              pane_switch_ms: [],
              heap_before_bytes: null,
              heap_after_bytes: null,
            }
          : undefined;
        if (diagnostic) diagnostics.push(diagnostic);
        const scenario = await installJourneyScenario(page, baseURL);
        const composer = page.getByLabel('Message', { exact: true });
        const newChat = page.getByRole('button', { name: 'New chat', exact: true });
        const newConversation = async () => {
          if (profile === 'narrow') {
            await page.getByRole('button', { name: 'Open chat history' }).click();
          }
          await newChat.click();
        };
        const send = page.getByRole('button', { name: 'Send message' });
        const openComposer = async () => {
          await visible(composer);
          await composer.fill('Synthetic draft');
          await expect(composer).toHaveValue('Synthetic draft');
          await composer.clear();
        };
        const submit = async (question: string) => {
          await composer.fill(question);
          await send.click();
        };
        const measure = async (
          key: CaseId,
          action: () => Promise<void>,
          started = performance.now(),
          transport?: () => number | undefined,
        ) => {
          let status: Status = 'failed';
          try {
            await action();
            status = 'completed';
          } catch (error) {
            if (error instanceof Error && /timed out|timeout/i.test(error.message)) {
              status = 'timed_out';
            }
            throw error;
          } finally {
            const elapsed = performance.now() - started;
            const fixtureTiming = transport?.();
            samples.push({
              attempt_id: `${profile}.${key}.1`,
              status,
              elapsed_ms: elapsed,
              phases_ms: {
                'browser.observed': elapsed,
                'provider.generation': null,
                ...(fixtureTiming === undefined
                  ? {}
                  : { 'transport.fixture_dispatch': fixtureTiming }),
              },
              checks: { usable: status === 'completed' },
            });
          }
        };
        await measure('cold-entry', async () => {
          await page.goto('/chat');
          await newConversation();
          await openComposer();
        });
        await measure('warm-entry', async () => {
          await newConversation();
          await openComposer();
        });
        if (diagnostic) {
          for (let pass = 0; pass < 6; pass++) {
            const start = performance.now();
            await composer.pressSequentially('Retain this draft');
            await expect(composer).toHaveValue('Retain this draft');
            await visible(composer);
            diagnostic.typing_ms.push(performance.now() - start);
            await composer.clear();
          }
        }
        await page.goto('/search');
        const query = page.getByRole('combobox', { name: 'Search your sources' });
        await query.fill('retention');
        await measure('search', async () => {
          await query.press('Enter');
          await visible(page.getByRole('button', { name: `Open ${TITLE}` }));
          await expect(page.getByText(PRIVATE_TITLE, { exact: true })).toHaveCount(0);
        });

        await page.goto('/chat');
        await newConversation();
        const sentAt = performance.now();
        await measure(
          'first-token',
          async () => {
            await submit(QUESTION);
            await visible(page.getByText(PARTIAL, { exact: true }));
          },
          sentAt,
          scenario.dispatchMs,
        );
        await measure(
          'tool-complete',
          async () => {
            scenario.finishTool();
            await visible(page.getByRole('list', { name: 'Tool activity' }).getByText(/1 passage/));
          },
          scenario.toolStartedAt(),
        );
        const citation = page.getByRole('button', { name: `Citation S1: ${TITLE}` });
        await measure(
          'final-render',
          async () => {
            scenario.finishAnswer();
            await visible(page.getByText(ANSWER, { exact: false }).first());
            await visible(citation);
            await expect(page.getByRole('button', { name: 'Stop generating' })).toHaveCount(0);
          },
          sentAt,
        );
        await measure('citation-open', async () => {
          await citation.click();
          const source = page.getByRole('region', { name: `Cited document: ${TITLE}` });
          await visible(source.getByText(SNIPPET).first());
        });
        await page.getByRole('button', { name: 'Close document viewer' }).click();
        if (diagnostic) {
          const pane = page.getByRole('region', { name: `Cited document: ${TITLE}` });
          const close = page.getByRole('button', { name: 'Close document viewer' });
          await composer.fill('Draft across panes');
          diagnostic.heap_before_bytes = await usedHeapBytes(page);
          for (let pass = 0; pass < 8; pass++) {
            const start = performance.now();
            await citation.click();
            await visible(pane.getByText(SNIPPET).first());
            await close.click();
            await expect(pane).toBeHidden();
            await expect(composer).toHaveValue('Draft across panes');
            await visible(composer);
            diagnostic.pane_switch_ms.push(performance.now() - start);
          }
          diagnostic.heap_after_bytes = await usedHeapBytes(page);
          await composer.clear();
        }
        await newConversation();
        await submit('Exercise cancellation');
        await visible(page.getByText(PARTIAL, { exact: true }).last());
        await measure('cancel', async () => {
          await page.getByRole('button', { name: 'Stop generating' }).click();
          await visible(page.getByText(/Stopped by you/).first());
          await visible(composer);
        });
        await measure('recovery', async () => {
          await submit('Exercise recovery');
          await visible(page.getByText(RECOVERED, { exact: true }).last());
          await expect(page.getByRole('button', { name: 'Stop generating' })).toHaveCount(0);
        });
        expect(scenario.unexpected()).toEqual([]);
        verifiedProfiles += 1;
      } finally {
        try {
          await context.close();
          cleanupVerified &&= browser.contexts().length === prior;
        } catch {
          cleanupVerified = false;
        }
      }
    }
  } finally {
    const artifact = info.outputPath('journey-trace.json');
    await writeFile(
      artifact,
      JSON.stringify(
        {
          schema_version: 1,
          workload: 'lumen-browser-journey-v1',
          source: 'browser_fixture',
          run_id: randomUUID(),
          wall_ms: performance.now() - wallStart,
          cleanup_verified: cleanupVerified,
          integrity_verified: verifiedProfiles === PROFILE.length,
          planned,
          samples,
        },
        null,
        2,
      ),
    );
    if (EXTENDED_WORKSPACE) {
      await writeFile(
        info.outputPath('workspace-diagnostics.json'),
        JSON.stringify(diagnostics, null, 2),
      );
    }
    console.info(`Journey observations: ${artifact}`);
  }
  expect(cleanupVerified).toBe(true);
});

/**
 * Component and accessibility tests for RunTranscriptViewer (#599).
 *
 * Covers:
 * - Semantic disclosure (keyboard + click, aria-expanded / aria-controls / region)
 * - Copy safe JSON (writes ONLY server-redacted visible JSON to clipboard)
 * - Wrap lines toggle for narrow/long JSON lines
 * - Explicit distinction between missing, empty, redacted, truncated, failed, and denied
 * - Typed references: artifact deep-link & lazy CodeRunDetail disclosure (never fetched until expanded)
 * - Empty transcript state
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import type { RunStep } from '@/api';

const codeRunDetailSpy = vi.fn();
vi.mock('@/features/codeRuns', () => ({
  CodeRunDetail: ({ runId }: { runId: string }) => {
    codeRunDetailSpy(runId);
    return <div data-testid="inline-code-run-detail">CodeRun {runId}</div>;
  },
}));

import { RunTranscriptViewer } from './RunTranscriptViewer';

beforeEach(() => {
  codeRunDetailSpy.mockReset();
});

function renderViewer(steps: RunStep[] | undefined, defaultOpen = true) {
  return render(
    <MemoryRouter>
      <RunTranscriptViewer steps={steps} citations={[]} defaultOpen={defaultOpen} />
    </MemoryRouter>,
  );
}

describe('RunTranscriptViewer (#599)', () => {
  it('renders an honest empty state when no steps were recorded', () => {
    renderViewer([]);
    expect(screen.getByText(/no tool calls or trace steps recorded/i)).toBeInTheDocument();
  });

  it('copies only safe server-sanitized JSON and toggles line wrapping', async () => {
    const steps: RunStep[] = [
      {
        seq: 1,
        kind: 'tool_call',
        tool_detail: {
          tool: 'mcp:srv-1:query',
          call_id: 'call-99',
          phase: 'call',
          status: 'called',
          arguments: {
            state: 'redacted',
            data: { query: 'quarterly_revenue_report_with_long_name', api_key: '[REDACTED]' },
            redacted: true,
            redacted_fields: ['api_key'],
            truncated: false,
            original_bytes: 70,
            retained_bytes: 70,
          },
        },
        created_at: '2026-07-02T08:00:00Z',
      },
      {
        seq: 2,
        kind: 'tool_result',
        tool_detail: {
          tool: 'mcp:srv-1:query',
          call_id: 'call-99',
          phase: 'result',
          status: 'ok',
          duration_ms: 88,
          result: {
            state: 'present',
            data: { rows: 12, status: 'ready' },
            redacted: false,
            truncated: false,
            original_bytes: 30,
            retained_bytes: 30,
          },
        },
        created_at: '2026-07-02T08:00:01Z',
      },
    ];

    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined);
    renderViewer(steps);

    // Keyboard activation of semantic disclosure
    const toggle = screen.getByRole('button', { name: /mcp:srv-1:query/i });
    toggle.focus();
    await user.keyboard('{Enter}');
    expect(toggle).toHaveAttribute('aria-expanded', 'true');

    const region = screen.getByRole('region', { name: /details for mcp:srv-1:query/i });
    const copyInputsBtn = within(region).getByRole('button', { name: /copy inputs/i });
    await user.click(copyInputsBtn);

    expect(writeText).toHaveBeenCalledTimes(1);
    const copiedText = String(writeText.mock.calls[0]?.[0]);
    expect(copiedText).toContain('"[REDACTED]"');
    expect(copiedText).toContain('"quarterly_revenue_report_with_long_name"');

    // Wrap toggle switches pressed state and pre class
    const wrapButtons = within(region).getAllByRole('button', { name: /wrap: on/i });
    const firstWrap = wrapButtons[0]!;
    expect(firstWrap).toHaveAttribute('aria-pressed', 'true');
    await user.click(firstWrap);
    expect(firstWrap).toHaveAttribute('aria-pressed', 'false');
    expect(firstWrap).toHaveTextContent(/wrap: off/i);
  });

  it('distinguishes empty, missing, failed, and denied states and lazily opens CodeRunDetail', async () => {
    const codeRunId = '11111111-2222-3333-4444-555555555555';
    const artifactId = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
    const steps: RunStep[] = [
      {
        seq: 1,
        kind: 'tool_call',
        tool_detail: {
          tool: 'search_passages',
          call_id: 'c-denied',
          phase: 'call',
          status: 'called',
          arguments: { state: 'empty', data: {}, redacted: false, truncated: false },
        },
        created_at: '2026-07-02T08:00:00Z',
      },
      {
        seq: 2,
        kind: 'tool_result',
        tool_detail: {
          tool: 'search_passages',
          call_id: 'c-denied',
          phase: 'result',
          status: 'denied',
          error: 'approval_denied',
          denied_reason: 'approval_headless_unavailable',
          result: { state: 'missing', redacted: false, truncated: false },
        },
        created_at: '2026-07-02T08:00:01Z',
      },
      {
        seq: 3,
        kind: 'tool_result',
        tool_detail: {
          tool: 'run_python',
          call_id: 'c-py',
          phase: 'result',
          status: 'failed',
          error: 'code_execution_failed',
          summary: 'exit code 1',
          result: {
            state: 'present',
            data: { runId: codeRunId, exitCode: 1 },
            redacted: false,
            truncated: false,
          },
          references: [
            { kind: 'code_run', id: codeRunId, label: 'Code run' },
            { kind: 'artifact', id: artifactId, label: 'chart.png' },
          ],
        },
        created_at: '2026-07-02T08:00:02Z',
      },
    ];

    const user = userEvent.setup();
    renderViewer(steps);

    // Denied call with empty args + missing result
    await user.click(screen.getByRole('button', { name: /search_passages/i }));
    const deniedRegion = screen.getByRole('region', { name: /details for search_passages/i });
    expect(within(deniedRegion).getByText(/tool call denied/i)).toBeInTheDocument();
    expect(within(deniedRegion).getByText(/approval_headless_unavailable/)).toBeInTheDocument();
    expect(within(deniedRegion).getByText(/empty object \(\{\}\)/i)).toBeInTheDocument();
    expect(within(deniedRegion).getByText(/no structured result payload recorded/i)).toBeInTheDocument();

    // CodeRunDetail is NOT mounted until the user clicks "Inspect Code run"
    expect(codeRunDetailSpy).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: /run_python/i }));
    expect(codeRunDetailSpy).not.toHaveBeenCalled();

    const pyRegion = screen.getByRole('region', { name: /details for run_python/i });
    expect(within(pyRegion).getByText(/tool call failed/i)).toBeInTheDocument();
    expect(within(pyRegion).getByRole('link', { name: /chart\.png/i })).toHaveAttribute(
      'href',
      `/artifacts?artifact=${artifactId}`,
    );

    const inspectBtn = within(pyRegion).getByRole('button', { name: /inspect code run/i });
    await user.click(inspectBtn);
    expect(codeRunDetailSpy).toHaveBeenCalledWith(codeRunId);
    expect(screen.getByTestId('inline-code-run-detail')).toBeInTheDocument();
  });
});

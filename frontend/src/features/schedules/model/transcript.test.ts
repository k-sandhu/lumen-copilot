/**
 * Unit tests for the run transcript + citation mappers (#237, AC-2). Covers
 * assembling the answer from delta steps, folding steps into display items,
 * citation → passage, and the trace summary.
 */
import { describe, it, expect } from 'vitest';
import type { Citation, RunStep } from '@/api';
import {
  assembleAnswer,
  citationToPassage,
  formatByteCount,
  toTranscript,
  toTranscriptEntries,
  traceSummary,
} from './transcript';

const STEPS: RunStep[] = [
  { seq: 0, kind: 'delta', payload: { text: 'Hello ' }, created_at: 't' },
  { seq: 2, kind: 'delta', payload: { text: 'world' }, created_at: 't' },
  { seq: 1, kind: 'tool_call', payload: { name: 'search', args: { q: 'x' } }, created_at: 't' },
  { seq: 3, kind: 'tool_result', payload: { name: 'search', hits: 3 }, created_at: 't' },
  { seq: 4, kind: 'citation', payload: { snippet: 'a cited passage' }, created_at: 't' },
];

describe('assembleAnswer', () => {
  it('concatenates delta text in seq order', () => {
    expect(assembleAnswer(STEPS)).toBe('Hello world');
  });
  it('returns empty for no steps', () => {
    expect(assembleAnswer(undefined)).toBe('');
  });
});

describe('toTranscript', () => {
  it('folds non-delta steps into labelled items in seq order', () => {
    const items = toTranscript(STEPS);
    expect(items.map((i) => i.kind)).toEqual(['tool_call', 'tool_result', 'citation']);
    expect(items[0]?.label).toMatch(/Called search/);
    expect(items[1]?.label).toMatch(/Result from search/);
    expect(items[2]?.label).toMatch(/Passage cited/);
  });
  it('labels an error step', () => {
    const items = toTranscript([{ seq: 0, kind: 'error', payload: { code: 'boom' }, created_at: 't' }]);
    expect(items[0]?.label).toBe('Error');
    expect(items[0]?.detail).toMatch(/boom/);
  });
});

describe('citationToPassage', () => {
  it('highlights the whole snippet run', () => {
    const citation: Citation = {
      id: 'c1',
      document_id: 'd1',
      document_name: 'Q3.pdf',
      chunk_id: 'k1',
      snippet: 'the cited text',
      char_start: 0,
      char_end: 14,
    };
    expect(citationToPassage(citation)).toEqual({ runs: [{ text: 'the cited text', highlight: true }] });
  });
});

describe('traceSummary', () => {
  it('counts tool calls and citations', () => {
    const citations = [{ id: 'c1' }] as unknown as Citation[];
    expect(traceSummary(STEPS, citations)).toBe('1 tool call · 1 citation');
  });
  it('pluralizes correctly with zero', () => {
    expect(traceSummary([], [])).toBe('0 tool calls · 0 citations');
  });
});

describe('toTranscriptEntries (#599)', () => {
  it('pairs matching tool_call and tool_result steps by call_id and preserves structured tool_detail', () => {
    const codeRunId = '11111111-2222-3333-4444-555555555555';
    const steps: RunStep[] = [
      {
        seq: 1,
        kind: 'tool_call',
        payload: { callId: 'c1', tool: 'run_python', args: { code: 'print(1)' } },
        tool_detail: {
          tool: 'run_python',
          call_id: 'c1',
          phase: 'call',
          status: 'called',
          risk_tier: 'T2',
          requires_approval: true,
          summary: 'code=print(1)',
          arguments: {
            state: 'present',
            data: { code: 'print(1)' },
            redacted: false,
            truncated: false,
            original_bytes: 19,
            retained_bytes: 19,
          },
        },
        created_at: '2026-07-02T08:00:00Z',
      },
      {
        seq: 2,
        kind: 'tool_result',
        payload: { callId: 'c1', tool: 'run_python', ok: true, durationMs: 140 },
        tool_detail: {
          tool: 'run_python',
          call_id: 'c1',
          phase: 'result',
          status: 'ok',
          duration_ms: 140,
          hit_count: 0,
          summary: 'Python exited 0',
          result: {
            state: 'truncated',
            data: { runId: codeRunId },
            redacted: false,
            truncated: true,
            original_bytes: 12000,
            retained_bytes: 1024,
          },
          references: [{ kind: 'code_run', id: codeRunId, label: 'Code run' }],
        },
        created_at: '2026-07-02T08:00:01Z',
      },
    ];

    const entries = toTranscriptEntries(steps);
    expect(entries).toHaveLength(1);
    const tool = entries[0];
    expect(tool?.kind).toBe('tool');
    if (tool?.kind === 'tool') {
      expect(tool.tool).toBe('run_python');
      expect(tool.callId).toBe('c1');
      expect(tool.status).toBe('ok');
      expect(tool.durationMs).toBe(140);
      expect(tool.riskTier).toBe('T2');
      expect(tool.requiresApproval).toBe(true);
      expect(tool.arguments.state).toBe('present');
      expect(tool.arguments.formattedJson).toContain('"code": "print(1)"');
      expect(tool.result?.state).toBe('truncated');
      expect(tool.result?.originalBytes).toBe(12000);
      expect(tool.result?.retainedBytes).toBe(1024);
      expect(tool.references).toEqual([{ kind: 'code_run', id: codeRunId, label: 'Code run' }]);
    }
  });

  it('distinguishes empty, missing, redacted, failed, and denied states cleanly', () => {
    const steps: RunStep[] = [
      {
        seq: 0,
        kind: 'tool_call',
        tool_detail: {
          tool: 'search_passages',
          call_id: 'c-empty',
          phase: 'call',
          status: 'called',
          arguments: { state: 'empty', data: {}, redacted: false, truncated: false },
        },
        created_at: 't0',
      },
      {
        seq: 1,
        kind: 'tool_result',
        tool_detail: {
          tool: 'search_passages',
          call_id: 'c-empty',
          phase: 'result',
          status: 'denied',
          error: 'tool_not_permitted',
          denied_reason: 'tool_policy_disabled',
          result: { state: 'missing', redacted: false, truncated: false },
        },
        created_at: 't1',
      },
      {
        seq: 2,
        kind: 'citation',
        payload: { redacted: true, documentName: '', snippet: '' },
        created_at: 't2',
      },
      {
        seq: 3,
        kind: 'error',
        payload: { code: 'tool_failure', detail: 'A tool failed.' },
        created_at: 't3',
      },
    ];

    const entries = toTranscriptEntries(steps);
    expect(entries.map((e) => e.kind)).toEqual(['tool', 'citation', 'error']);
    const tool = entries[0];
    if (tool?.kind === 'tool') {
      expect(tool.status).toBe('denied');
      expect(tool.error).toBe('tool_not_permitted');
      expect(tool.deniedReason).toBe('tool_policy_disabled');
      expect(tool.arguments.state).toBe('empty');
      expect(tool.result?.state).toBe('missing');
    }
    const citation = entries[1];
    if (citation?.kind === 'citation') {
      expect(citation.redacted).toBe(true);
    }
    expect(formatByteCount(14200)).toBe('14,200');
  });
});

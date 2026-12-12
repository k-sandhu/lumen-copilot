/**
 * Transcript + citation presentation for the run-detail view (#237 AC-2, #599).
 * Pure mappers from the wire `RunStep[]` / `Citation` to display-ready shapes
 * for `RunTranscriptViewer` and `SourceInspector` — kept out of JSX so the
 * components stay presentational and every state is unit-testable.
 *
 * A run's persisted `steps` are the durable analogue of the WS envelope stream
 * (ADR-0015 §2): `delta` text, `tool_call` / `tool_result` turns, `citation`
 * passages, and `error` steps, ordered by `seq`. For tool steps, this module
 * consumes the server-authored `step.tool_detail` contract (#599) and pairs
 * matching `tool_call` + `tool_result` steps by `call_id` while keeping
 * unpaired or legacy steps intact.
 */
import type { SourcePassage } from '@/ui';
import type {
  Citation,
  RunStep,
  ToolPayloadDetail,
  ToolPayloadState,
  ToolStepDetail,
  ToolStepReference,
} from '@/api';

/** A concatenated assistant answer, assembled from the ordered `delta` steps. */
export function assembleAnswer(steps: RunStep[] | undefined): string {
  if (!steps) return '';
  return steps
    .filter((s) => s.kind === 'delta')
    .sort((a, b) => a.seq - b.seq)
    .map((s) => extractText(s.payload))
    .join('');
}

/** Best-effort text extraction from a delta step payload. */
function extractText(payload: Record<string, unknown> | undefined): string {
  if (!payload) return '';
  const text = payload.text ?? payload.content ?? payload.delta;
  return typeof text === 'string' ? text : '';
}

/** A display-ready transcript step (legacy flat shape kept for callers/tests). */
export interface TranscriptItem {
  seq: number;
  kind: RunStep['kind'];
  /** A short label, e.g. "Called search" or "Passage cited". */
  label: string;
  /** A monospace detail (tool args/result, error code), when present. */
  detail?: string;
}

const TOOL_NAME_KEYS = ['name', 'tool', 'tool_name'] as const;

/** Map the ordered steps to flat display items (tool calls, citations, errors). */
export function toTranscript(steps: RunStep[] | undefined): TranscriptItem[] {
  if (!steps) return [];
  return [...steps]
    .sort((a, b) => a.seq - b.seq)
    .filter((s) => s.kind !== 'delta')
    .map((s) => {
      switch (s.kind) {
        case 'tool_call':
          return {
            seq: s.seq,
            kind: s.kind,
            label: `Called ${s.tool_detail?.tool ?? toolName(s.payload) ?? 'a tool'}`,
            detail: payloadDetail(s.payload),
          };
        case 'tool_result':
          return {
            seq: s.seq,
            kind: s.kind,
            label: `Result from ${s.tool_detail?.tool ?? toolName(s.payload) ?? 'a tool'}`,
            detail: payloadDetail(s.payload),
          };
        case 'citation':
          return {
            seq: s.seq,
            kind: s.kind,
            label: 'Passage cited',
            detail: citationSnippet(s.payload),
          };
        case 'error':
          return { seq: s.seq, kind: s.kind, label: 'Error', detail: payloadDetail(s.payload) };
        default:
          return { seq: s.seq, kind: s.kind, label: s.kind };
      }
    });
}

/** Structured, server-redacted payload state for a tool input or result (#599). */
export interface ToolPayloadView {
  state: ToolPayloadState;
  /** Pretty-printed safe JSON string when structured data is present. */
  formattedJson?: string;
  redacted: boolean;
  redactedFields: string[];
  truncated: boolean;
  originalBytes?: number;
  retainedBytes?: number;
}

/** One tool invocation entry (paired call + result when correlated by `callId`). */
export interface ToolTranscriptEntry {
  kind: 'tool';
  id: string;
  seq: number;
  resultSeq?: number;
  callId?: string;
  tool: string;
  status: 'called' | 'ok' | 'failed' | 'denied';
  durationMs?: number;
  riskTier?: 'T0' | 'T1' | 'T2' | 'T3';
  requiresApproval?: boolean;
  hitCount?: number;
  error?: string;
  deniedReason?: string;
  /** Safe single-line summary for collapsed display (never raw "{"). */
  summary?: string;
  calledAt?: string;
  finishedAt?: string;
  arguments: ToolPayloadView;
  result: ToolPayloadView | null;
  references: ToolStepReference[];
}

export interface CitationTranscriptEntry {
  kind: 'citation';
  id: string;
  seq: number;
  documentName?: string;
  snippet?: string;
  redacted: boolean;
  createdAt: string;
}

export interface ErrorTranscriptEntry {
  kind: 'error';
  id: string;
  seq: number;
  code?: string;
  message?: string;
  formattedJson?: string;
  createdAt: string;
}

export type TranscriptEntry =
  | ToolTranscriptEntry
  | CitationTranscriptEntry
  | ErrorTranscriptEntry;

/** Format a byte count with consistent US thousands separators for `tabular-nums`. */
export function formatByteCount(bytes: number): string {
  return bytes.toLocaleString('en-US');
}

/**
 * Fold ordered `RunStep[]` into rich, inspectable `TranscriptEntry[]` (#599).
 *
 * `tool_call` and `tool_result` steps sharing a `call_id` are paired into one
 * expandable tool entry preserving dispatch order (`seq`). Unpaired or legacy
 * steps remain faithfully represented without dropping data.
 */
export function toTranscriptEntries(steps: RunStep[] | undefined): TranscriptEntry[] {
  if (!steps || steps.length === 0) return [];
  const sorted = [...steps].sort((a, b) => a.seq - b.seq);
  const entries: TranscriptEntry[] = [];
  const openCallsByCallId = new Map<string, ToolTranscriptEntry>();

  for (const step of sorted) {
    if (step.kind === 'delta') continue;

    if (step.kind === 'tool_call') {
      const detail = step.tool_detail ?? undefined;
      const callId = detail?.call_id ?? readString(step.payload, 'callId');
      const tool = detail?.tool ?? toolName(step.payload) ?? 'tool';
      const argsView = detail?.arguments
        ? payloadDetailToView(detail.arguments)
        : fallbackArgsView(step.payload);
      const summary = detail?.summary ?? fallbackArgsSummary(step.payload);
      const entry: ToolTranscriptEntry = {
        kind: 'tool',
        id: `tool-call-${step.seq}`,
        seq: step.seq,
        ...(callId ? { callId } : {}),
        tool,
        status: detail?.status ?? 'called',
        ...(detail?.risk_tier ? { riskTier: detail.risk_tier } : {}),
        ...(typeof detail?.requires_approval === 'boolean'
          ? { requiresApproval: detail.requires_approval }
          : {}),
        ...(summary ? { summary } : {}),
        calledAt: step.created_at,
        arguments: argsView,
        result: null,
        references: detail?.references ? [...detail.references] : [],
      };
      entries.push(entry);
      if (callId && !openCallsByCallId.has(callId)) {
        openCallsByCallId.set(callId, entry);
      }
      continue;
    }

    if (step.kind === 'tool_result') {
      const detail = step.tool_detail ?? undefined;
      const callId = detail?.call_id ?? readString(step.payload, 'callId');
      const tool = detail?.tool ?? toolName(step.payload) ?? 'tool';
      const resultView = detail?.result
        ? payloadDetailToView(detail.result)
        : fallbackResultView(step.payload);
      const status = deriveResultStatus(detail, step.payload);
      const durationMs = detail?.duration_ms ?? readNonNegInt(step.payload, 'durationMs');
      const hitCount = detail?.hit_count ?? readNonNegInt(step.payload, 'hitCount');
      const error = detail?.error ?? readString(step.payload, 'error');
      const deniedReason = detail?.denied_reason ?? readString(step.payload, 'deniedReason');
      const summary =
        detail?.summary ??
        readString(step.payload, 'summary') ??
        (error ? error : undefined) ??
        (hitCount !== undefined ? `${hitCount} ${hitCount === 1 ? 'hit' : 'hits'}` : undefined);
      const refs = detail?.references ? [...detail.references] : [];

      const existing = callId ? openCallsByCallId.get(callId) : undefined;
      if (existing && existing.result === null) {
        existing.resultSeq = step.seq;
        existing.status = status;
        existing.finishedAt = step.created_at;
        existing.result = resultView;
        if (tool !== 'tool' && existing.tool === 'tool') existing.tool = tool;
        if (durationMs !== undefined) existing.durationMs = durationMs;
        if (hitCount !== undefined) existing.hitCount = hitCount;
        if (error !== undefined) existing.error = error;
        if (deniedReason !== undefined) existing.deniedReason = deniedReason;
        if (summary !== undefined) existing.summary = summary;
        if (detail?.risk_tier && !existing.riskTier) existing.riskTier = detail.risk_tier;
        if (
          typeof detail?.requires_approval === 'boolean' &&
          existing.requiresApproval === undefined
        ) {
          existing.requiresApproval = detail.requires_approval;
        }
        if (refs.length > 0) {
          existing.references = mergeReferences(existing.references, refs);
        }
        openCallsByCallId.delete(callId!);
      } else {
        entries.push({
          kind: 'tool',
          id: `tool-result-${step.seq}`,
          seq: step.seq,
          resultSeq: step.seq,
          ...(callId ? { callId } : {}),
          tool,
          status,
          ...(durationMs !== undefined ? { durationMs } : {}),
          ...(detail?.risk_tier ? { riskTier: detail.risk_tier } : {}),
          ...(typeof detail?.requires_approval === 'boolean'
            ? { requiresApproval: detail.requires_approval }
            : {}),
          ...(hitCount !== undefined ? { hitCount } : {}),
          ...(error !== undefined ? { error } : {}),
          ...(deniedReason !== undefined ? { deniedReason } : {}),
          ...(summary !== undefined ? { summary } : {}),
          finishedAt: step.created_at,
          arguments: {
            state: 'missing',
            redacted: false,
            redactedFields: [],
            truncated: false,
          },
          result: resultView,
          references: refs,
        });
      }
      continue;
    }

    if (step.kind === 'citation') {
      const redacted = step.payload?.redacted === true;
      const documentName = readString(step.payload, 'documentName');
      const snippet = citationSnippet(step.payload);
      entries.push({
        kind: 'citation',
        id: `citation-${step.seq}`,
        seq: step.seq,
        ...(documentName ? { documentName } : {}),
        ...(snippet ? { snippet } : {}),
        redacted,
        createdAt: step.created_at,
      });
      continue;
    }

    if (step.kind === 'error') {
      const code = readString(step.payload, 'code');
      const message =
        readString(step.payload, 'detail') ??
        readString(step.payload, 'message') ??
        readString(step.payload, 'title');
      const formattedJson = payloadDetail(step.payload);
      entries.push({
        kind: 'error',
        id: `error-${step.seq}`,
        seq: step.seq,
        ...(code ? { code } : {}),
        ...(message ? { message } : {}),
        ...(formattedJson ? { formattedJson } : {}),
        createdAt: step.created_at,
      });
    }
  }

  return entries;
}

function payloadDetailToView(detail: ToolPayloadDetail): ToolPayloadView {
  const formattedJson =
    detail.data !== undefined && detail.state !== 'missing'
      ? safePrettyJson(detail.data)
      : undefined;
  return {
    state: detail.state,
    ...(formattedJson !== undefined ? { formattedJson } : {}),
    redacted: detail.redacted,
    redactedFields: detail.redacted_fields ? [...detail.redacted_fields] : [],
    truncated: detail.truncated,
    ...(typeof detail.original_bytes === 'number' ? { originalBytes: detail.original_bytes } : {}),
    ...(typeof detail.retained_bytes === 'number' ? { retainedBytes: detail.retained_bytes } : {}),
  };
}

function fallbackArgsView(payload: Record<string, unknown> | undefined): ToolPayloadView {
  const args = payload?.args;
  if (args === undefined || args === null) {
    return { state: 'missing', redacted: false, redactedFields: [], truncated: false };
  }
  if (isRecord(args)) {
    if (Object.keys(args).length === 0) {
      return {
        state: 'empty',
        formattedJson: '{}',
        redacted: false,
        redactedFields: [],
        truncated: false,
      };
    }
    const formatted = safePrettyJson(args);
    return {
      state: 'present',
      ...(formatted !== undefined ? { formattedJson: formatted } : {}),
      redacted: false,
      redactedFields: [],
      truncated: false,
    };
  }
  const formatted = safePrettyJson({ value: args });
  return {
    state: 'present',
    ...(formatted !== undefined ? { formattedJson: formatted } : {}),
    redacted: false,
    redactedFields: [],
    truncated: false,
  };
}

function fallbackResultView(payload: Record<string, unknown> | undefined): ToolPayloadView {
  if (!payload) {
    return { state: 'missing', redacted: false, redactedFields: [], truncated: false };
  }
  const nested = payload.payload;
  if (nested !== undefined && nested !== null) {
    if (isRecord(nested) && Object.keys(nested).length === 0) {
      return {
        state: 'empty',
        formattedJson: '{}',
        redacted: false,
        redactedFields: [],
        truncated: false,
      };
    }
    const formatted = safePrettyJson(nested);
    return {
      state: 'present',
      ...(formatted !== undefined ? { formattedJson: formatted } : {}),
      redacted: false,
      redactedFields: [],
      truncated: false,
    };
  }
  const framing = new Set([
    'callId',
    'tool',
    'name',
    'tool_name',
    'ok',
    'hitCount',
    'summary',
    'error',
    'deniedReason',
    'durationMs',
    'payloadMeta',
  ]);
  const extras: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(payload)) {
    if (!framing.has(k)) extras[k] = v;
  }
  if (Object.keys(extras).length === 0) {
    return { state: 'missing', redacted: false, redactedFields: [], truncated: false };
  }
  const formatted = safePrettyJson(extras);
  return {
    state: 'present',
    ...(formatted !== undefined ? { formattedJson: formatted } : {}),
    redacted: false,
    redactedFields: [],
    truncated: false,
  };
}

function fallbackArgsSummary(payload: Record<string, unknown> | undefined): string | undefined {
  const args = payload?.args;
  if (!isRecord(args)) return undefined;
  const keys = Object.keys(args);
  if (keys.length === 0) return 'no arguments';
  const preview = keys.slice(0, 3).join(', ');
  return keys.length > 3 ? `${preview} (+${keys.length - 3} more)` : preview;
}

function deriveResultStatus(
  detail: ToolStepDetail | undefined,
  payload: Record<string, unknown> | undefined,
): 'called' | 'ok' | 'failed' | 'denied' {
  if (detail?.status) return detail.status;
  const ok = payload?.ok !== false;
  const error = readString(payload, 'error');
  const deniedReason = readString(payload, 'deniedReason');
  if (ok && !error) return 'ok';
  if (deniedReason || (error && error.toLowerCase().includes('denied'))) return 'denied';
  if (error === 'tool_not_permitted') return 'denied';
  return 'failed';
}

function mergeReferences(
  existing: ToolStepReference[],
  incoming: ToolStepReference[],
): ToolStepReference[] {
  const seen = new Set(existing.map((r) => `${r.kind}:${r.id}`));
  const merged = [...existing];
  for (const ref of incoming) {
    const key = `${ref.kind}:${ref.id}`;
    if (!seen.has(key)) {
      seen.add(key);
      merged.push(ref);
    }
  }
  return merged;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function readString(
  payload: Record<string, unknown> | undefined,
  key: string,
): string | undefined {
  const val = payload?.[key];
  return typeof val === 'string' && val.trim().length > 0 ? val.trim() : undefined;
}

function readNonNegInt(
  payload: Record<string, unknown> | undefined,
  key: string,
): number | undefined {
  const val = payload?.[key];
  return typeof val === 'number' && Number.isInteger(val) && val >= 0 ? val : undefined;
}

function safePrettyJson(value: unknown): string | undefined {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return undefined;
  }
}

function toolName(payload: Record<string, unknown> | undefined): string | undefined {
  if (!payload) return undefined;
  for (const key of TOOL_NAME_KEYS) {
    const v = payload[key];
    if (typeof v === 'string' && v.length > 0) return v;
  }
  return undefined;
}

function citationSnippet(payload: Record<string, unknown> | undefined): string | undefined {
  const snippet = payload?.snippet;
  return typeof snippet === 'string' ? snippet : undefined;
}

function payloadDetail(payload: Record<string, unknown> | undefined): string | undefined {
  if (!payload || Object.keys(payload).length === 0) return undefined;
  return safePrettyJson(payload);
}

/**
 * Split a citation's snippet into a highlighted `SourcePassage` for the kit's
 * SourceInspector. The snippet IS the cited passage; `char_start`/`char_end` are
 * document-absolute offsets, so we highlight the whole snippet run (the passage
 * the answer used), matching how chat renders a citation.
 */
export function citationToPassage(citation: Citation): SourcePassage {
  return { runs: [{ text: citation.snippet, highlight: true }] };
}

/** A count summary for the Transcript header, e.g. "2 tool calls · 3 citations". */
export function traceSummary(steps: RunStep[] | undefined, citations: Citation[] | undefined): string {
  const toolCalls = (steps ?? []).filter((s) => s.kind === 'tool_call').length;
  const citeCount = citations?.length ?? 0;
  const parts: string[] = [];
  parts.push(`${toolCalls} tool call${toolCalls === 1 ? '' : 's'}`);
  parts.push(`${citeCount} citation${citeCount === 1 ? '' : 's'}`);
  return parts.join(' · ');
}

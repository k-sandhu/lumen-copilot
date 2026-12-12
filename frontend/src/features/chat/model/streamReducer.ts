/**
 * Pure reducer that folds the chat answer-stream WS envelopes into renderable UI
 * state. Kept pure (no React, no socket) so the full stream lifecycle — including
 * the terminal `error` and citation/tool side-band events — is unit-testable in
 * isolation (root §9; frontend/AGENTS.md "every state").
 *
 * Lifecycle (websocket-envelopes.schema.json x-chatStream):
 *   start(ChatStartData)
 *     -> ( delta(ChatTokenDelta)
 *        | event:tool_call(ChatToolCall)
 *        | event:tool_result(ChatToolResult)
 *        | event:citation(ChatCitation) )*
 *     -> done(ChatDoneData) | error(Problem)
 *
 * Ordering: envelopes carry a monotonic `seq` per streamId. We ignore any
 * envelope whose seq we've already applied (duplicate / out-of-order on
 * reconnect) so a redelivered token never double-appends.
 */
import {
  dedupeUiBlocks,
  parseChatUiBlockEventData,
  uiBlockFromWsEvent,
  type ChatAskUser,
  type ChatCancelledData,
  type ChatCitation,
  type ChatDoneData,
  type ChatStartData,
  type ChatStep,
  type ChatSuggestions,
  type ChatToolCall,
  type ChatToolResult,
  type ChatWebCitation,
  type CodeOutput,
  type CodeResult,
  type SandboxOutputCaptureStatus,
  type CodeRunStatus,
  type UiBlock,
  type WsEnvelope,
  type WsProblem,
} from '@/api';
import { isSafeHttpUrl } from './citation';

export type StreamPhase = 'idle' | 'streaming' | 'done' | 'error' | 'cancelled';

/** The latest retrieval-tool activity, surfaced as "searching documents…". */
export interface ToolActivity {
  callId: string;
  tool: ChatToolCall['tool'];
  /** 'running' after tool_call; 'done' once the matching tool_result arrives. */
  status: 'running' | 'done';
  /** Hit count from the tool_result (absent while running). */
  hitCount?: number;
  summary?: string;
  /**
   * Whether the call succeeded (#377). Absent on the live stream (a relayed
   * tool_result is implicitly ok); false on a persisted governance denial or
   * tool failure — rendered as a danger badge.
   */
  ok?: boolean;
}

/**
 * A sandbox code run in flight on the chat stream (#232), assembled live from the
 * `code_output` chunks and finalized by the single `code_result`. The full record
 * (code, resource usage) is fetched after-the-fact from GET /code-runs/{runId} —
 * the stream carries only the id + streamed output + terminal outcome, so the
 * inspector shows something the instant a run starts, then backfills.
 */
export interface CodeRunActivity {
  /** The code_runs.id — the key to GET /code-runs/{id} for the full record. */
  runId: string;
  /** The originating run_python tool_call, when correlated. */
  callId?: string;
  /** Reusable environment identity/generation, once the result supplies it. */
  sandboxSessionId?: string | null;
  sandboxGeneration?: number | null;
  /**
   * 'running' until the code_result arrives, then its terminal status. `queued` is
   * never seen on the stream (output only flows once running), so the live start
   * state is 'running'.
   */
  status: CodeRunStatus;
  /** stdout accumulated from code_output chunks. */
  stdout: string;
  /** stderr accumulated from code_output chunks. */
  stderr: string;
  /** Exit code from the code_result; null/absent until it finishes (or if killed). */
  exitCode?: number | null;
  /** Wall-clock duration (ms) from the code_result; absent until it finishes. */
  durationMs?: number | null;
  /** Committed output file identities from the terminal event. */
  artifactIds: string[];
  outputCaptureStatus?: SandboxOutputCaptureStatus;
}

export interface StreamState {
  phase: StreamPhase;
  /** Accumulated assistant answer text (may be empty until the first delta). */
  text: string;
  /** Passage-level citations collected from event:citation (INV-3). */
  citations: ChatCitation[];
  webCitations: ChatWebCitation[];
  /** Retrieval-tool activity, in arrival order (for "searching…" UX). */
  tools: ToolActivity[];
  /** Sandbox code runs on this stream, in first-seen order (the inspector, #232). */
  codeRuns: CodeRunActivity[];
  /** Evidence-bound presentation blocks committed on this stream (ADR-0041, #1069). */
  uiBlocks: UiBlock[];
  /**
   * Live run-phase steps (spec 0006 #429), upserted by `key` in first-seen
   * order — a re-`started` key (think, once per turn) updates its row in place.
   * Transient: exists only while the stream state does.
   */
  steps: ChatStep[];
  /**
   * The current turn's live narration (event:narration, ADR-0016 §6 #414):
   * accumulated text + the turn it belongs to. Transient — reset when a new
   * turn's narration starts; never part of `text` (the persisted answer).
   */
  narration: { turn: number; text: string } | null;
  /** The clarifying question this turn ended with (event:ask_user), if any. */
  askUser: ChatAskUser | null;
  /** Follow-up suggestions for the settled answer (event:suggestions), if any. */
  suggestions: ChatSuggestions | null;
  /** start.data, once the stream opens. */
  start: ChatStartData | null;
  /** done.data, on terminal success. */
  done: ChatDoneData | null;
  /** cancelled.data, on terminal user cancellation (#574). */
  cancelled: ChatCancelledData | null;
  /** The problem from a terminal WS error envelope (INV-* / disconnect). */
  problem: WsProblem | null;
  /** Highest applied seq, for dedupe / ordering. -1 before any envelope. */
  lastSeq: number;
}

export const initialStreamState: StreamState = {
  phase: 'idle',
  text: '',
  citations: [],
  webCitations: [],
  tools: [],
  codeRuns: [],
  uiBlocks: [],
  steps: [],
  narration: null,
  askUser: null,
  suggestions: null,
  start: null,
  done: null,
  cancelled: null,
  problem: null,
  lastSeq: -1,
};

/**
 * A synthetic terminal used by the hook when the socket drops without a `done`
 * or `error` envelope (unexpected disconnect → terminal with retry, AC-5).
 */
export const DISCONNECT_PROBLEM: WsProblem = {
  title: 'Connection lost',
  status: 0,
  detail: 'The answer stream disconnected before it finished.',
  code: 'stream_disconnected',
};

function asCitation(data: unknown): ChatCitation | null {
  if (typeof data !== 'object' || data === null) return null;
  const c = data as Record<string, unknown>;
  if (typeof c.id !== 'string') return null;
  if (typeof c.charStart !== 'number' || typeof c.charEnd !== 'number') return null;
  const hasTimeStart = c.timeStartMs !== undefined;
  const hasTimeEnd = c.timeEndMs !== undefined;
  const hasTranscriptSegment = c.transcriptSegmentId !== undefined;
  const hasSpeakerId = c.speakerId !== undefined;
  const hasSpeakerName = c.speakerName !== undefined;
  const hasMediaMetadata = hasTranscriptSegment || hasSpeakerId || hasSpeakerName;
  if (hasTimeStart !== hasTimeEnd) return null;
  if (hasMediaMetadata && !hasTimeStart) return null;
  if (
    hasTimeStart &&
    (typeof c.timeStartMs !== 'number' ||
      typeof c.timeEndMs !== 'number' ||
      !Number.isInteger(c.timeStartMs) ||
      !Number.isInteger(c.timeEndMs) ||
      c.timeStartMs < 0 ||
      c.timeEndMs <= c.timeStartMs)
  ) {
    return null;
  }
  if (hasTranscriptSegment && typeof c.transcriptSegmentId !== 'string') return null;
  if (hasSpeakerId && typeof c.speakerId !== 'string') return null;
  if (hasSpeakerName && typeof c.speakerName !== 'string') return null;
  // A corpus-document citation carries a `documentId`; a web citation (#221)
  // carries a `url` instead (and no document_id — INV-3). Accept EITHER shape so
  // web citations survive the reducer; the renderer classifies by URL presence
  // (see model/citation.ts). Everything else stays required.
  if (typeof c.documentId !== 'string') return null;
  // Preserve any additive web fields (url/webTitle) verbatim — they ride through
  // the reducer to fromWsCitation. The cast is honest: the shape is a superset.
  return data as ChatCitation;
}

function asWebCitation(data: unknown): ChatWebCitation | null {
  if (typeof data !== 'object' || data === null) return null;
  const c = data as Record<string, unknown>;
  if (typeof c.id !== 'string' || typeof c.handle !== 'string' || !/^W[1-9][0-9]*$/.test(c.handle))
    return null;
  if (typeof c.url !== 'string' || !isSafeHttpUrl(c.url)) return null;
  if (typeof c.title !== 'string' || typeof c.snippet !== 'string') return null;
  return data as ChatWebCitation;
}

function asToolCall(data: unknown): ChatToolCall | null {
  if (typeof data !== 'object' || data === null) return null;
  const t = data as Record<string, unknown>;
  if (typeof t.callId !== 'string' || typeof t.tool !== 'string') return null;
  return data as ChatToolCall;
}

function asToolResult(data: unknown): ChatToolResult | null {
  if (typeof data !== 'object' || data === null) return null;
  const t = data as Record<string, unknown>;
  if (typeof t.callId !== 'string' || typeof t.hitCount !== 'number') return null;
  return data as ChatToolResult;
}

function asCodeOutput(data: unknown): CodeOutput | null {
  if (typeof data !== 'object' || data === null) return null;
  const c = data as Record<string, unknown>;
  if (typeof c.runId !== 'string') return null;
  if (c.stream !== 'stdout' && c.stream !== 'stderr') return null;
  if (typeof c.text !== 'string') return null;
  return data as CodeOutput;
}

function asCodeResult(data: unknown): CodeResult | null {
  if (typeof data !== 'object' || data === null) return null;
  const c = data as Record<string, unknown>;
  if (typeof c.runId !== 'string' || !Array.isArray(c.artifactIds)) return null;
  if (
    c.status !== 'succeeded' &&
    c.status !== 'failed' &&
    c.status !== 'timeout' &&
    c.status !== 'killed' &&
    c.status !== 'denied'
  )
    return null;
  const { outputCaptureStatus: _capture, ...result } = data as CodeResult;
  const capture = c.outputCaptureStatus;
  const artifacts = c.artifactIds.filter(
    (id): id is string => typeof id === 'string' && id.length > 0 && id !== c.runId,
  );
  return {
    ...result,
    ...(capture === 'complete' ||
    capture === 'partial' ||
    capture === 'failed' ||
    capture === 'not_attempted'
      ? { outputCaptureStatus: capture }
      : {}),
    artifactIds: capture === 'failed' || capture === 'not_attempted' ? [] : [...new Set(artifacts)],
  };
}

/**
 * Fold a code_output chunk into the code-run list — creating the run (as
 * 'running') on its first chunk, or appending to the matching stream buffer.
 */
function applyCodeOutput(runs: CodeRunActivity[], out: CodeOutput): CodeRunActivity[] {
  const existing = runs.find((r) => r.runId === out.runId);
  if (!existing) {
    return [
      ...runs,
      {
        runId: out.runId,
        ...(out.callId !== undefined ? { callId: out.callId } : {}),
        status: 'running',
        stdout: out.stream === 'stdout' ? out.text : '',
        stderr: out.stream === 'stderr' ? out.text : '',
        artifactIds: [],
      },
    ];
  }
  return runs.map((r) =>
    r.runId === out.runId
      ? {
          ...r,
          stdout: out.stream === 'stdout' ? r.stdout + out.text : r.stdout,
          stderr: out.stream === 'stderr' ? r.stderr + out.text : r.stderr,
        }
      : r,
  );
}

/**
 * Fold the single code_result into the code-run list — finalizing the run's
 * status/exit/duration/artifacts. A code_result with no preceding code_output
 * (e.g. a `denied` run that never ran) still creates the run so it's inspectable
 * (never a blank pane — AC-2).
 */
function applyCodeResult(runs: CodeRunActivity[], res: CodeResult): CodeRunActivity[] {
  const finalize = (r: CodeRunActivity): CodeRunActivity => ({
    ...r,
    status: res.status,
    exitCode: res.exitCode ?? null,
    durationMs: res.durationMs ?? null,
    artifactIds: res.artifactIds,
    ...(res.outputCaptureStatus !== undefined
      ? { outputCaptureStatus: res.outputCaptureStatus }
      : {}),
    sandboxSessionId: res.sandboxSessionId ?? null,
    sandboxGeneration: res.sandboxGeneration ?? null,
  });
  if (!runs.some((r) => r.runId === res.runId)) {
    return [
      ...runs,
      finalize({
        runId: res.runId,
        ...(res.callId !== undefined ? { callId: res.callId } : {}),
        status: res.status,
        stdout: '',
        stderr: '',
        artifactIds: [],
      }),
    ];
  }
  return runs.map((r) => (r.runId === res.runId ? finalize(r) : r));
}

function asStep(data: unknown): ChatStep | null {
  if (typeof data !== 'object' || data === null) return null;
  const s = data as Record<string, unknown>;
  if (typeof s.key !== 'string' || typeof s.label !== 'string') return null;
  if (s.state !== 'started' && s.state !== 'completed') return null;
  return data as ChatStep;
}

function asAskUser(data: unknown): ChatAskUser | null {
  if (typeof data !== 'object' || data === null) return null;
  const a = data as Record<string, unknown>;
  if (typeof a.messageId !== 'string' || typeof a.question !== 'string') return null;
  if (!Array.isArray(a.options) || a.options.length === 0) return null;
  const labelled = a.options.every(
    (o) =>
      typeof o === 'object' && o !== null && typeof (o as { label?: unknown }).label === 'string',
  );
  return labelled ? (data as ChatAskUser) : null;
}

function asSuggestions(data: unknown): ChatSuggestions | null {
  if (typeof data !== 'object' || data === null) return null;
  const s = data as Record<string, unknown>;
  if (typeof s.messageId !== 'string' || !Array.isArray(s.suggestions)) return null;
  const items = s.suggestions.filter((x): x is string => typeof x === 'string' && x.trim() !== '');
  if (items.length === 0) return null;
  return { messageId: s.messageId, suggestions: items };
}

/** Upsert one step by `key` (first-seen order; a restarted key updates in place). */
function applyStep(steps: ChatStep[], step: ChatStep): ChatStep[] {
  if (!steps.some((s) => s.key === step.key)) return [...steps, step];
  return steps.map((s) => (s.key === step.key ? step : s));
}

function deltaText(data: unknown): string | null {
  if (typeof data !== 'object' || data === null) return null;
  const d = data as Record<string, unknown>;
  return typeof d.text === 'string' ? d.text : null;
}

/** Fold one envelope into the stream state. Pure; returns a new state object. */
export function reduceStream(state: StreamState, envelope: WsEnvelope): StreamState {
  // Already terminal — ignore stragglers after done/error, with ONE exception:
  // a `done` that declared `pendingSuggestions` (#489) accepts exactly one
  // post-terminal `event:suggestions`. It attaches the follow-ups WITHOUT
  // un-settling the terminal (phase stays 'done'); a second suggestions event,
  // any other post-terminal envelope, and any post-`error` envelope are still
  // ignored by identity (so useReducer bails out and nothing re-renders).
  if (state.phase === 'done' || state.phase === 'error' || state.phase === 'cancelled') {
    if (
      state.phase === 'done' &&
      state.done?.pendingSuggestions === true &&
      state.suggestions === null &&
      envelope.type === 'event' &&
      envelope.name === 'suggestions' &&
      envelope.seq > state.lastSeq
    ) {
      const suggestions = asSuggestions(envelope.data);
      if (!suggestions) return state;
      return { ...state, lastSeq: envelope.seq, suggestions };
    }
    return state;
  }
  // Dedupe / out-of-order guard: only apply strictly-newer envelopes.
  if (envelope.seq <= state.lastSeq) return state;

  const base = { ...state, lastSeq: envelope.seq };

  switch (envelope.type) {
    case 'start':
      return {
        ...base,
        phase: 'streaming',
        start: (envelope.data ?? null) as unknown as ChatStartData | null,
      };

    case 'delta': {
      const text = deltaText(envelope.data);
      if (text === null) return base;
      return { ...base, phase: 'streaming', text: base.text + text };
    }

    case 'event': {
      if (envelope.name === 'answer_retract') {
        // Clear the uncommitted answer and its citations. Consuming the seq
        // keeps an older replay from clearing a later answer.
        return { ...base, text: '', citations: [], webCitations: [] };
      }
      if (envelope.name === 'citation') {
        const citation = asCitation(envelope.data);
        if (!citation) return base;
        // Dedupe citations by id (a reconnect may resend).
        if (base.citations.some((c) => c.id === citation.id)) return base;
        return { ...base, citations: [...base.citations, citation] };
      }
      if (envelope.name === 'web_citation') {
        const citation = asWebCitation(envelope.data);
        if (!citation) return base;
        if (base.webCitations.some((c) => c.id === citation.id)) return base;
        return { ...base, webCitations: [...base.webCitations, citation] };
      }
      if (envelope.name === 'narration') {
        const d = envelope.data as { text?: unknown; turn?: unknown } | undefined;
        // The frozen ChatNarration contract: text string + integer turn >= 1.
        // A malformed payload still CONSUMES its seq (return base, like every
        // adjacent malformed-event path) so a same-seq replay cannot re-apply.
        if (
          d &&
          typeof d.text === 'string' &&
          typeof d.turn === 'number' &&
          Number.isInteger(d.turn) &&
          d.turn >= 1
        ) {
          const sameTurn = base.narration?.turn === d.turn;
          return {
            ...base,
            narration: {
              turn: d.turn,
              text: (sameTurn && base.narration ? base.narration.text : '') + d.text,
            },
          };
        }
        return base;
      }
      if (envelope.name === 'tool_call') {
        const call = asToolCall(envelope.data);
        if (!call) return base;
        const tools: ToolActivity[] = [
          ...base.tools,
          { callId: call.callId, tool: call.tool, status: 'running' },
        ];
        return { ...base, tools };
      }
      if (envelope.name === 'tool_result') {
        const result = asToolResult(envelope.data);
        if (!result) return base;
        // The wire's ok/error are additive (absent ⇒ ok, CC-7). A denied/failed
        // call surfaces live as a danger badge (#377) — same failure text the
        // persisted trace renders, so live and reloaded turns never contradict.
        const failed = result.ok === false;
        const summary =
          result.summary ?? (failed ? `failed (${result.error ?? 'error'})` : undefined);
        const tools = base.tools.map((t) =>
          t.callId === result.callId
            ? {
                ...t,
                status: 'done' as const,
                hitCount: result.hitCount,
                ...(result.ok !== undefined ? { ok: result.ok } : {}),
                ...(summary !== undefined ? { summary } : {}),
              }
            : t,
        );
        return { ...base, tools };
      }
      if (envelope.name === 'code_output') {
        const out = asCodeOutput(envelope.data);
        if (!out) return base;
        return { ...base, codeRuns: applyCodeOutput(base.codeRuns, out) };
      }
      if (envelope.name === 'code_result') {
        const res = asCodeResult(envelope.data);
        if (!res) return base;
        return { ...base, codeRuns: applyCodeResult(base.codeRuns, res) };
      }
      if (envelope.name === 'step') {
        const step = asStep(envelope.data);
        if (!step) return base;
        return { ...base, steps: applyStep(base.steps, step) };
      }
      if (envelope.name === 'ask_user') {
        const ask = asAskUser(envelope.data);
        if (!ask) return base;
        // At most one per stream (spec 0006); a replayed event just re-sets it.
        return { ...base, askUser: ask };
      }
      if (envelope.name === 'suggestions') {
        const suggestions = asSuggestions(envelope.data);
        if (!suggestions) return base;
        return { ...base, suggestions };
      }
      if (envelope.name === 'ui_block') {
        try {
          const validated = parseChatUiBlockEventData(envelope.data);
          const block = uiBlockFromWsEvent(validated);
          return { ...base, uiBlocks: dedupeUiBlocks([...base.uiBlocks, block]) };
        } catch {
          // Malformed or unverified ui_block payloads are dropped (INV-3/INV-8)
          // while consuming seq so a replay cannot re-apply.
          return base;
        }
      }
      // Unknown side-band event — ignore but keep the stream healthy.
      return base;
    }

    case 'done':
      return {
        ...base,
        phase: 'done',
        done: (envelope.data ?? null) as unknown as ChatDoneData | null,
      };

    case 'error':
      return { ...base, phase: 'error', problem: envelope.problem };

    case 'cancelled':
      // The HTTP acknowledgement can resolve before a WebSocket retraction.
      return {
        ...base,
        phase: 'cancelled',
        text: '',
        citations: [],
        webCitations: [],
        uiBlocks: [],
        cancelled: (envelope.data ?? null) as unknown as ChatCancelledData | null,
      };

    default:
      return base;
  }
}

/** Apply a synthetic terminal (used on unexpected disconnect — AC-5). */
export function terminateWithDisconnect(state: StreamState): StreamState {
  if (state.phase === 'done' || state.phase === 'error' || state.phase === 'cancelled')
    return state;
  return { ...state, phase: 'error', problem: DISCONNECT_PROBLEM };
}

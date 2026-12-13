/**
 * The scrollable conversation pane (AC-1/AC-2). Renders persisted messages from
 * the server, then the live streaming assistant turn (token text, tool activity,
 * citations) when one is in flight. Implements every state: loading, empty,
 * error (retry), populated, and streaming-in-progress.
 *
 * Trust-signal re-skin (#89): for each assistant turn it derives the model-badge
 * label (from the models registry), the RetrievalTrace summary/steps, and the
 * per-source freshness — all from data the turn ALREADY has (citations, tools,
 * model id, timestamps); no contract change.
 *
 * Render hygiene (#495): the persisted list and the live turn are SEPARATE
 * memoised components. `PersistedMessages` derives each row once per message per
 * DATA change (a `useMemo` keyed on messages+models) and is `memo`-isolated from
 * the `live` object, so a streaming answer — which mints a fresh `live` on every
 * delta — never re-renders a single historical bubble (AC-1) and never re-derives
 * a persisted row (AC-2). The streaming bubble lives in `LiveTurn`, which is the
 * only thing that re-renders per delta.
 *
 * Autoscroll follows new content but YIELDS to the user when they scroll up
 * (frontend/AGENTS.md "Streaming UX"). On a stream error / disconnect it shows a
 * terminal banner with a Retry affordance (AC-5).
 */
import { Fragment, memo, useEffect, useLayoutEffect, useMemo, useRef } from 'react';
import { ApiError, dedupeUiBlocks, isUiBlock } from '@/api';
import type {
  AnswerLimit,
  AskUserQuestion,
  ChatAskUser,
  ChatModelInfo,
  ChatStep,
  Message,
  UiBlock,
  WsProblem,
} from '@/api';
import { ScrollArea } from '@/components/ScrollArea';
import { Icon, type IconName, type TraceStep } from '@/ui';
import { MessageBubble, type SourceMeta } from './MessageBubble';
import { SuggestionChips } from './SuggestionChips';
import {
  fromRestCitation,
  fromRestWebCitation,
  fromWsCitation,
  fromWsWebCitation,
  type UiCitation,
} from '../model/citation';
import {
  buildRetrievalSummary,
  modelBadgeLabel,
  relativeTime,
  toolActivityFromInvocations,
  usedWebSearch,
} from '../model/presentation';
import type { StreamPhase, ToolActivity, CodeRunActivity } from '../model/streamReducer';
import type { ChatCitation, ChatWebCitation } from '@/api';
import { canForkAnswer, type ForkAnswerTarget } from '../model/useForkAnswer';
import type { useConversationHistory } from '../model/useConversationHistory';

export interface LiveAnswer {
  phase: StreamPhase;
  text: string;
  citations: ChatCitation[];
  webCitations?: ChatWebCitation[];
  tools: ToolActivity[];
  /** Sandbox code runs on the in-flight turn (#232), with live stdout/stderr. */
  codeRuns: CodeRunActivity[];
  /** Evidence-bound presentation blocks committed on the in-flight turn (ADR-0041, #1069). */
  uiBlocks?: UiBlock[];
  /** Live run-phase steps (spec 0006 #429) — transient, stream-only. */
  steps: ChatStep[];
  /**
   * The current tool-calling turn's live narration (event:narration,
   * ADR-0016 §6 #414) — transient muted status; never part of the answer.
   */
  narration: string | null;
  /** The clarifying question the turn ended with (spec 0006 #429), if any. */
  askUser: ChatAskUser | null;
  problem: WsProblem | null;
  model?: string | undefined;
  limit?: AnswerLimit | null | undefined;
}

/** The WS ask_user payload as the REST question shape the bubble renders. */
function questionFromAskUser(ask: ChatAskUser): AskUserQuestion {
  return {
    question: ask.question,
    options: ask.options,
    allow_free_text: ask.allowFreeText,
  };
}

export interface ChatThreadProps {
  messages: Message[];
  /** Model registry, for resolving a model id → friendly badge label. */
  models?: ChatModelInfo[];
  isLoading: boolean;
  isError: boolean;
  error: unknown;
  onRetryLoad: () => void;
  /** The in-flight assistant turn, or null when idle. */
  live: LiveAnswer | null;
  /** Retry the last send after a stream error / disconnect (AC-5). */
  onRetryStream: () => void;
  onOpenCitation: (citation: UiCitation, meta?: SourceMeta) => void;
  /**
   * Send arbitrary text as a new user message (spec 0006 #429) — the reuse seam
   * for clarifying-question options and suggestion chips. Absent ⇒ both render
   * inert (e.g. read-only contexts).
   */
  onSendText?: ((text: string) => void) | undefined;
  /** Prefill the composer draft without sending (e.g. empty-thread starter cards). */
  onPrefillDraft?: ((text: string) => void) | undefined;
  /** True while a send/stream is in flight — options/chips render but can't fire. */
  sendBusy?: boolean;
  /** Follow-up suggestions for the latest settled answer (spec 0006 #429). */
  suggestions?: string[];
  onForkAnswer?: ((target: ForkAnswerTarget) => void) | undefined;
  continuedHistory?: ReturnType<typeof useConversationHistory>;
  answerVisitKey?: string | undefined;
  deniedHistory?: string;
}

/** Friendly model label from the registry, falling back to the id's tail. */
function labelForModel(
  modelId: string | undefined,
  models: ChatModelInfo[] | undefined,
): string | undefined {
  const friendly = models?.find((m) => m.id === modelId)?.label;
  return modelBadgeLabel(modelId, friendly) ?? undefined;
}

/** Shared empty tool list — persisted turns feed no live tools into the trace. */
const NO_TOOLS: ToolActivity[] = [];
/** Shared empty UI block list so memoised bubbles keep stable props (#495). */
const NO_UI_BLOCKS: UiBlock[] = [];

const EMPTY_THREAD_STARTERS: { label: string; prompt: string; icon: IconName }[] = [
  {
    label: 'Summarize recent files',
    prompt: 'Summarize the key points from my most recent documents.',
    icon: 'file-text',
  },
  {
    label: 'Extract action items',
    prompt: 'List the open questions and action items across my permitted sources.',
    icon: 'check',
  },
  {
    label: 'Draft with citations',
    prompt: 'Draft a concise executive brief and cite every source passage.',
    icon: 'sparkles',
  },
];

/** One persisted row's fully-derived render inputs — computed once per data change. */
interface DerivedRow {
  id: string;
  answerLabel: string | undefined;
  message: Message;
  isLast: boolean;
  modelLabel: string | undefined;
  citations: UiCitation[];
  traceSummary: string | undefined;
  traceSteps: TraceStep[];
  tools: ToolActivity[];
  codeRunIds: string[];
  uiBlocks: UiBlock[];
  chosenAnswer: string | undefined;
  answeredAt: string | undefined;
  showNoCitationsNotice: boolean;
  webUsed: boolean;
}

interface PersistedMessagesProps {
  messages: Message[];
  models: ChatModelInfo[] | undefined;
  /** True when a live turn is in flight — gates clarifying-question activation. */
  hasLive: boolean;
  /** True while a send/stream is in flight — options render but can't fire. */
  sendBusy: boolean;
  onOpenCitation: (citation: UiCitation, meta?: SourceMeta) => void;
  onSendText: ((text: string) => void) | undefined;
  onForkAnswer: ((target: ForkAnswerTarget) => void) | undefined;
  focusedAnswerId: string | undefined;
}

/**
 * The persisted conversation, rendered as memoised bubbles (#495). Every
 * per-message derivation (citations, tool activity, retrieval trace, freshness,
 * model label) is computed ONCE in a `useMemo` keyed on `messages`+`models`, so
 * it re-runs only when that data changes — never on a streaming delta (AC-2).
 *
 * The component is `memo`-wrapped and takes only `hasLive` (a boolean), not the
 * `live` object, so a streaming answer that re-renders `ChatThread` on every
 * token leaves this subtree — and every historical `MessageBubble` — untouched
 * (AC-1). Only `MessageBubble`'s own `memo` then decides per-row re-renders, and
 * with the derived references stable it holds.
 */
const PersistedMessages = memo(function PersistedMessages({
  messages,
  models,
  hasLive,
  sendBusy,
  onOpenCitation,
  onSendText,
  onForkAnswer,
  focusedAnswerId,
}: PersistedMessagesProps) {
  const rows = useMemo<DerivedRow[]>(() => {
    let answerNumber = 0;
    return messages.map((message, index) => {
      const isAssistant = message.role === 'assistant';
      const answerLabel = isAssistant ? `Answer ${++answerNumber}` : undefined;
      const citations: UiCitation[] = [
        ...(message.citations ?? []).map(fromRestCitation),
        ...(message.web_citations ?? []).map(fromRestWebCitation).filter((c) => c !== null),
      ];
      // The persisted governed tool trace (#377), rendered through the SAME
      // ToolActivity badges as a live turn — an answer's tool activity stays
      // visible after reload, not only in the audit log.
      const tools = isAssistant
        ? toolActivityFromInvocations(message.tool_invocations ?? [])
        : NO_TOOLS;
      const trace = isAssistant
        ? buildRetrievalSummary(citations, NO_TOOLS)
        : { summary: '', steps: [], hasContent: false };
      // An answered question highlights the choice from the FOLLOWING user turn.
      const nextMessage = messages[index + 1];
      const chosenAnswer =
        message.question && nextMessage?.role === 'user' ? nextMessage.content : undefined;
      const rawUiBlocks = isAssistant ? (message.ui_blocks ?? []) : [];
      const validatedUiBlocks =
        rawUiBlocks.length > 0 ? dedupeUiBlocks(rawUiBlocks.filter(isUiBlock)) : NO_UI_BLOCKS;
      const uiBlocks = validatedUiBlocks.length > 0 ? validatedUiBlocks : NO_UI_BLOCKS;
      return {
        id: message.id,
        answerLabel,
        message,
        isLast: index === messages.length - 1,
        modelLabel: isAssistant ? labelForModel(message.model, models) : undefined,
        citations,
        // No per-source date on the "Sources used" cards (#387): the citation
        // wire carries no document modified/indexed time, and the message time
        // is the ANSWER's age — beneath a filename it reads as document
        // provenance, the misreading the #120 GUARD keeps out of the viewer.
        // That age lives in the footer instead, labelled "answered <ago>".
        traceSummary: isAssistant && trace.hasContent ? trace.summary : undefined,
        traceSteps: trace.steps,
        tools,
        codeRunIds: isAssistant
          ? (message.tool_invocations ?? []).flatMap((invocation) =>
              invocation.tool_name === 'run_python' &&
              typeof invocation.code_run_id === 'string' &&
              invocation.code_run_id.length > 0
                ? [invocation.code_run_id]
                : [],
            )
          : [],
        uiBlocks,
        chosenAnswer,
        // The footer's "answered <ago>" (#120) is the message/answer time — when
        // this answer was produced, never presented as source provenance.
        answeredAt:
          isAssistant && message.finish_reason !== 'cancelled'
            ? (relativeTime(message.created_at) ?? undefined)
            : undefined,
        showNoCitationsNotice: isAssistant && citations.length === 0,
        // Web usage on a persisted turn is derived from citations only — the
        // persisted trace records that web_search RAN, while the disclosure means
        // "web results were used"; a run with no web citation stays conservative.
        webUsed: isAssistant && usedWebSearch(citations, NO_TOOLS),
      };
    });
  }, [messages, models]);

  return (
    <>
      {rows.map((row) => {
        const message = row.message;
        const answerLabel = onForkAnswer || focusedAnswerId ? row.answerLabel : undefined;
        // Clarifying-question wiring (spec 0006 #429): options are clickable only
        // on the conversation's LAST message with nothing in flight.
        const questionActive = row.isLast && !hasLive && !sendBusy && onSendText !== undefined;
        return (
          <Fragment key={row.id}>
            <MessageBubble
              role={message.role}
              content={message.content}
              answerId={answerLabel || focusedAnswerId === message.id ? message.id : undefined}
              answerLabel={answerLabel}
              focusedOrigin={focusedAnswerId === message.id}
              onFork={
                answerLabel && onForkAnswer && canForkAnswer(message)
                  ? () => onForkAnswer({ messageId: message.id, label: answerLabel })
                  : undefined
              }
              forkDisabled={Boolean(onForkAnswer && sendBusy)}
              limit={message.limit}
              model={message.model}
              modelLabel={row.modelLabel}
              citations={row.citations}
              traceSummary={row.traceSummary}
              traceSteps={row.traceSteps}
              tools={row.tools}
              codeRunIds={row.codeRunIds}
              uiBlocks={row.uiBlocks}
              question={message.question}
              questionActive={questionActive}
              chosenAnswer={row.chosenAnswer}
              onChooseOption={onSendText}
              answeredAt={row.answeredAt}
              showNoCitationsNotice={row.showNoCitationsNotice}
              webUsed={row.webUsed}
              onOpenCitation={onOpenCitation}
            />
            {message.finish_reason === 'cancelled' && (
              <div role="status" className="lc-thread__banner" data-testid="message-cancelled">
                <p>Stopped by you — this is the partial answer as it stood when you stopped it.</p>
              </div>
            )}
          </Fragment>
        );
      })}
    </>
  );
});

interface LiveTurnProps {
  live: LiveAnswer;
  models: ChatModelInfo[] | undefined;
  onOpenCitation: (citation: UiCitation, meta?: SourceMeta) => void;
  onSendText: ((text: string) => void) | undefined;
  onRetryStream: () => void;
  retryDisabled: boolean;
}

/**
 * The single in-flight streaming turn (#495). Isolated from the persisted list so
 * that a delta re-renders ONLY this bubble. It rebuilds its citations/trace on
 * every delta by design — that is the turn actually being written — but that cost
 * is O(1 turn), not O(thread).
 */
const LiveTurn = memo(function LiveTurn({
  live,
  models,
  onOpenCitation,
  onSendText,
  onRetryStream,
  retryDisabled,
}: LiveTurnProps) {
  const liveCitations: UiCitation[] = [
    ...live.citations.map(fromWsCitation),
    ...(live.webCitations ?? []).map(fromWsWebCitation).filter((c) => c !== null),
  ];
  const trace = buildRetrievalSummary(liveCitations, live.tools);
  // Once the runtime reports the answer settled (finalize/suggest phases, spec
  // 0006), the text is final: drop the caret + live region even though suggestion
  // generation still runs.
  const answerSettled = live.steps.some((s) => s.key === 'finalize');
  const liveQuestion = live.askUser ? questionFromAskUser(live.askUser) : undefined;
  // Transient narration (#414): shown only while the answer is still streaming and
  // there is no answer text yet — the model narrating its tool work. Cleared
  // naturally once deltas arrive or the stream settles; never in the message body.
  const showNarration =
    live.phase === 'streaming' && !answerSettled && !live.text && !!live.narration;
  return (
    <>
      {showNarration && (
        <div
          className="chat-narration text-sm italic text-muted-foreground px-4 py-1"
          role="status"
          aria-live="polite"
          data-testid="live-narration"
        >
          {live.narration}
        </div>
      )}
      <MessageBubble
        role="assistant"
        // A question turn streams no deltas — the question text IS the turn's
        // content (matches what persists, spec 0006).
        content={live.text || (live.askUser?.question ?? '')}
        limit={live.phase === 'done' ? live.limit : null}
        model={live.model}
        modelLabel={labelForModel(live.model, models)}
        citations={liveCitations}
        traceSummary={trace.hasContent ? trace.summary : undefined}
        traceSteps={trace.steps}
        tools={live.tools}
        codeRuns={live.codeRuns}
        uiBlocks={live.uiBlocks ?? NO_UI_BLOCKS}
        steps={live.steps}
        question={liveQuestion}
        // The just-asked question is answerable the moment the stream settles; the
        // composer stays available as the free-text path.
        questionActive={live.phase === 'done' && live.askUser !== null && onSendText !== undefined}
        onChooseOption={onSendText}
        streaming={live.phase === 'streaming' && !answerSettled}
        // A just-settled live answer was produced now → "answered Just now".
        answeredAt={live.phase === 'done' ? 'Just now' : undefined}
        showNoCitationsNotice={live.phase === 'done' && liveCitations.length === 0 && !live.askUser}
        // The disclosure only shows on a settled turn (E3-12) — while streaming, a
        // web lookup may still be in flight.
        webUsed={live.phase === 'done' && usedWebSearch(liveCitations, live.tools)}
        onOpenCitation={onOpenCitation}
      />
      {live.phase === 'cancelled' && (
        <div role="status" className="lc-thread__banner" data-testid="stream-cancelled">
          <p>Stopped by you — the partial answer above is kept as-is.</p>
        </div>
      )}
      {live.phase === 'error' && (
        <div role="alert" className="lc-thread__banner">
          <p>{live.problem?.detail ?? live.problem?.title ?? 'The answer stream failed.'}</p>
          <button
            type="button"
            onClick={onRetryStream}
            disabled={retryDisabled}
            className="lc-confirm__btn self-start"
          >
            Retry
          </button>
        </div>
      )}
    </>
  );
});

export function ChatThread({
  messages,
  models,
  isLoading,
  isError,
  error,
  onRetryLoad,
  live,
  onRetryStream,
  onOpenCitation,
  onSendText,
  onPrefillDraft,
  sendBusy = false,
  suggestions = [],
  onForkAnswer,
  continuedHistory,
  answerVisitKey,
  deniedHistory,
}: ChatThreadProps) {
  const endRef = useRef<HTMLDivElement | null>(null);
  const viewportRef = useRef<HTMLDivElement | null>(null);
  // Whether autoscroll is "stuck" to the bottom (user hasn't scrolled up).
  const stickRef = useRef(true);
  const appliedOrigin = useRef<string>();
  const originId = continuedHistory?.target;
  const focusKey = originId ? `${answerVisitKey ?? ''}:${originId}` : undefined;
  const seekingOrigin = continuedHistory?.seeking ?? false;

  // Track whether the user is near the bottom; if they scroll up, stop following.
  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;

    const onScroll = () => {
      const distanceFromBottom = viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight;
      stickRef.current = distanceFromBottom < 80;
    };

    viewport.addEventListener('scroll', onScroll, { passive: true });
    return () => viewport.removeEventListener('scroll', onScroll);
  }, []);

  // Total streamed code-run output length — a scalar that grows as stdout/stderr
  // chunks arrive, so autoscroll follows live code output too (#232 AC-3), not
  // just answer tokens. Kept out of the render path (#495): memoised on the
  // codeRuns array, so it recomputes only when a code_output actually arrives.
  const codeOutputLen = useMemo(
    () => live?.codeRuns.reduce((sum, r) => sum + r.stdout.length + r.stderr.length, 0) ?? 0,
    [live?.codeRuns],
  );

  // Follow new content only while stuck to the bottom. Guard scrollIntoView —
  // it is not implemented in jsdom (tests) and may be absent in older runtimes.
  //
  // This effect stays synchronous (its call cadence is asserted immediately after
  // render in ChatThread.test.tsx). It no longer runs a layout pass PER DELTA:
  // `useChatStream` batches incoming text deltas and commits once per animation
  // frame (#493), so this component re-renders — and this autoscroll runs — at the
  // flush cadence, not the provider chunk rate. The final flush (and the terminal
  // commit) still change `live?.text` / `live?.phase`, so the view lands at the
  // bottom when the stream ends (#493 AC-5).
  useLayoutEffect(() => {
    if (
      stickRef.current &&
      !seekingOrigin &&
      (!focusKey || appliedOrigin.current === focusKey) &&
      typeof endRef.current?.scrollIntoView === 'function'
    ) {
      endRef.current.scrollIntoView({ block: 'end' });
    }
  }, [
    messages.length,
    focusKey,
    seekingOrigin,
    live?.text,
    live?.tools.length,
    live?.citations.length,
    live?.codeRuns.length,
    live?.uiBlocks?.length,
    codeOutputLen,
    live?.phase,
    // Spec 0006 surfaces: follow step updates, a question's options, and chips.
    live?.steps,
    live?.askUser,
    suggestions.length,
  ]);

  useLayoutEffect(() => {
    if (!focusKey || appliedOrigin.current === focusKey) return;
    stickRef.current = false;
    const frame = requestAnimationFrame(() => {
      const node = document.getElementById(`chat-answer-${originId}`);
      if (!node || !viewportRef.current?.contains(node)) return;
      appliedOrigin.current = focusKey;
      node.scrollIntoView?.({ block: 'center' });
      node.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [focusKey, originId]);

  // Reset stickiness whenever a fresh stream starts.
  useEffect(() => {
    if (live?.phase === 'streaming') stickRef.current = true;
  }, [live?.phase]);

  const showEmpty =
    !isLoading && !isError && !deniedHistory && messages.length === 0 && live === null;

  return (
    <ScrollArea viewportRef={viewportRef}>
      <div
        className={`lc-thread${showEmpty ? ' lc-thread--empty' : ''}`}
        // The ScrollArea viewport is the scroller; this just lays out content.
      >
        {isLoading && (
          <p role="status" className="lc-thread__status">
            Loading conversation…
          </p>
        )}

        {isError && (
          <div role="alert" className="lc-thread__banner">
            <p>{error instanceof ApiError ? error.displayMessage : 'Could not load this chat.'}</p>
            <button type="button" onClick={onRetryLoad} className="lc-confirm__btn self-start">
              Retry
            </button>
          </div>
        )}

        {showEmpty && (
          <div className="lc-thread-empty">
            <div className="lc-thread-empty__head">
              <h2 className="lc-thread-empty__title">Start a grounded conversation</h2>
              <p className="lc-thread-empty__sub">
                Ask a question to start. Type <code>@</code> to pin documents — answers cite the
                sources they draw from.
              </p>
            </div>
            <div className="lc-thread-empty__starters" role="group" aria-label="Starter prompts">
              {EMPTY_THREAD_STARTERS.map((starter) => (
                <button
                  key={starter.label}
                  type="button"
                  className="lc-thread-empty__starter"
                  disabled={sendBusy}
                  onClick={() => onPrefillDraft?.(starter.prompt)}
                >
                  <Icon name={starter.icon} className="lc-thread-empty__starter-icon" />
                  <span className="lc-thread-empty__starter-text">
                    <span className="lc-thread-empty__starter-label">{starter.label}</span>
                    <span className="lc-thread-empty__starter-prompt">{starter.prompt}</span>
                  </span>
                  <Icon name="arrow-up-right" className="lc-thread-empty__starter-arrow" />
                </button>
              ))}
            </div>
          </div>
        )}

        {seekingOrigin && (
          <p role="status" className="lc-thread__status">
            Finding the original answer…
          </p>
        )}
        {(deniedHistory || (continuedHistory?.originMissing && !continuedHistory.moreError)) && (
          <p role="status" className="lc-thread__banner">
            {deniedHistory ?? 'The original answer is unavailable.'}
          </p>
        )}
        <PersistedMessages
          messages={messages}
          models={models}
          hasLive={live !== null}
          sendBusy={sendBusy}
          onOpenCitation={onOpenCitation}
          onSendText={onSendText}
          onForkAnswer={onForkAnswer}
          focusedAnswerId={originId}
        />
        {continuedHistory?.moreError && (
          <div role="alert" className="lc-thread__banner">
            <p>
              {continuedHistory.lostAccess
                ? 'This conversation is unavailable.'
                : 'Could not load more of the conversation.'}
            </p>
            {!continuedHistory.lostAccess && (
              <button
                type="button"
                className="lc-confirm__btn self-start"
                onClick={continuedHistory.retry}
              >
                Retry history
              </button>
            )}
          </div>
        )}
        {continuedHistory?.canContinue && !seekingOrigin && !continuedHistory.moreError && (
          <button
            type="button"
            className="lc-thread__load-history"
            disabled={continuedHistory.moreLoading}
            onClick={continuedHistory.loadMore}
          >
            {continuedHistory.moreLoading ? 'Loading history…' : 'Load more history'}
          </button>
        )}

        {live && (
          <LiveTurn
            live={live}
            models={models}
            onOpenCitation={onOpenCitation}
            onSendText={onSendText}
            onRetryStream={onRetryStream}
            retryDisabled={sendBusy}
          />
        )}

        {/* Follow-up chips (spec 0006 #429): under the latest settled answer;
            clicking sends the question. Never shown mid-stream. */}
        {onSendText && suggestions.length > 0 && live?.phase !== 'streaming' && (
          <SuggestionChips suggestions={suggestions} disabled={sendBusy} onPick={onSendText} />
        )}

        <div ref={endRef} />
      </div>
    </ScrollArea>
  );
}

/**
 * One chat turn (user or assistant), rendered as an avatar + turn-row matching
 * the canonical chat design (docs/wireframes/chat.html, DESIGN.md §1/§6) on the
 * production token system (issue #136). Assistant content is ALWAYS rendered
 * through the sanitized markdown pipeline (frontend/AGENTS.md "Rendered, never
 * raw") — never a raw string, never dangerouslySetInnerHTML.
 *
 * Trust-signal layout (#89/#120): an assistant turn carries a model badge, a
 * collapsible RetrievalTrace ("Looked at N sources · M passages · K excluded"),
 * a "Sources used" strip where each cited source shows its number (kit
 * CitationChip → opens the SourceInspector), a FreshnessPill, and a
 * PermissionPill (honest by construction: the backend only returns sources the
 * caller may see — spec 0004 INV-2 — and a source redacted on read shows
 * "No access", never "You have access" — #566). A zero-citation answer still says so
 * honestly. Research-limit disclosures render the server's code-built sentence
 * directly beneath the answer (spec 0028, #833).
 *
 * Pure/presentational: streaming state, tool activity, citation collection, and
 * trust-signal derivation are owned by the hook/parent; this component renders
 * what it is given.
 */
import { memo, useCallback } from 'react';
import { MarkdownView } from '@/lib/markdown';
import { FreshnessPill, Icon, PermissionPill, RetrievalTrace, type TraceStep } from '@/ui';
import type {
  AnswerLimit,
  AskUserQuestion,
  ChatStep,
  MessageRole,
  UiBlock,
  UiBlockCitationRef,
} from '@/api';
import { hostOf, isSafeHttpUrl, type UiCitation } from '../model/citation';
import { groupCitationsByDocument, partitionCitations } from '../model/presentation';
import { ToolActivity } from './ToolActivity';
import { AnswerFooter } from './AnswerFooter';
import { AskUserOptions } from './AskUserOptions';
import { StepTimeline } from './StepTimeline';
import { UiBlockList } from './uiBlocks/UiBlockRenderer';
import { CodeRunPanel } from '@/features/codeRuns';
import { artifactHref } from '@/features/artifacts';
import { formatMediaTimestamp } from '@/lib/mediaTime';
import type { ToolActivity as ToolActivityItem, CodeRunActivity } from '../model/streamReducer';

/**
 * Per-source freshness, keyed by documentId, derived by the parent. Only ever
 * the DOCUMENT's own provenance (modified/indexed time) — never the answer's
 * age, which beneath a filename reads as source freshness (#387, #120 GUARD).
 * The chat wire carries no per-document date today, so the thread passes none.
 */
export interface SourceMeta {
  /** Relative recency label of the document itself, e.g. "2d ago". */
  freshness?: string;
  /** True when the source is past its freshness window (amber). */
  stale?: boolean;
}

export interface MessageBubbleProps {
  role: MessageRole;
  content: string;
  answerId?: string | undefined;
  answerLabel?: string | undefined;
  focusedOrigin?: boolean;
  onFork?: (() => void) | undefined;
  forkDisabled?: boolean;
  model?: string | undefined;
  /** Friendly model label for the badge (falls back to `model`). */
  modelLabel?: string | undefined;
  citations: UiCitation[];
  /** Per-documentId freshness/staleness for the sources strip. */
  sourceMeta?: Record<string, SourceMeta>;
  /** Retrieval-trace summary line, e.g. "Looked at 3 sources · 1,204 passages". */
  traceSummary?: string;
  /** Retrieval-trace steps (shown when the trace is expanded). */
  traceSteps?: TraceStep[];
  /** Live tool activity (assistant streaming turn only). */
  tools?: ToolActivityItem[];
  /** Live sandbox executions assembled from the chat transport. */
  codeRuns?: CodeRunActivity[];
  /** Execution IDs supplied by matching persisted tool invocations. */
  codeRunIds?: string[];
  /** Evidence-bound presentation blocks (tables, charts, KPIs, redacted shells). */
  uiBlocks?: UiBlock[];
  /** True while this assistant turn is still streaming (shows a caret). */
  streaming?: boolean;
  /** The server's complete, code-built research limitation, when a ceiling ended the turn. */
  limit?: AnswerLimit | null | undefined;
  /**
   * Live run-phase steps (spec 0006 #429) — the streaming turn only. Rendered
   * as a timeline while no answer text has arrived (the pre-token void), then
   * dropped: flowing text is its own progress signal.
   */
  steps?: ChatStep[];
  /** The clarifying question this turn ended with, if any (spec 0006 #429). */
  question?: AskUserQuestion | undefined;
  /** Whether the question's options are clickable (last message, nothing in flight). */
  questionActive?: boolean;
  /** The following user turn's text — highlights the chosen option on answered questions. */
  chosenAnswer?: string | undefined;
  /** Send an option label as the next user message (spec 0006 #429). */
  onChooseOption?: ((label: string) => void) | undefined;
  /**
   * When the answer was produced (e.g. "2d ago"), for the footer's
   * "answered <ago>" signal. Derived from the message timestamp; omitted if none.
   * This is the ANSWER time, not source freshness/last-indexed (#120 GUARD).
   */
  answeredAt?: string | undefined;
  /** True once a completed assistant turn produced zero citations (AC-5). */
  showNoCitationsNotice?: boolean;
  /**
   * True when this answer used web search (#221, E3-12) — a web citation was
   * present or the `web_search` tool ran. Drives the "web sources were used"
   * disclosure. Only meaningful on a settled assistant turn.
   */
  webUsed?: boolean;
  /** Open the citation in the inspector; `meta` carries the source's freshness. */
  onOpenCitation: (citation: UiCitation, meta?: SourceMeta) => void;
}

const EMPTY_UI_BLOCKS: UiBlock[] = [];

function MessageBubbleComponent({
  role,
  content,
  answerId,
  answerLabel,
  focusedOrigin,
  onFork,
  forkDisabled = false,
  model,
  modelLabel,
  citations,
  sourceMeta,
  traceSummary,
  traceSteps,
  tools = [],
  codeRuns = [],
  codeRunIds = [],
  uiBlocks = EMPTY_UI_BLOCKS,
  streaming = false,
  limit,
  steps = [],
  question,
  questionActive = false,
  chosenAnswer,
  onChooseOption,
  answeredAt,
  showNoCitationsNotice = false,
  webUsed = false,
  onOpenCitation,
}: MessageBubbleProps) {
  const liveExecutions = new Map(codeRuns.map((run) => [run.runId, run]));
  const executionIds = [...new Set([...liveExecutions.keys(), ...codeRunIds])];
  const isUser = role === 'user';
  const badge = !isUser ? (modelLabel ?? model) : undefined;
  // Web citations render distinctly from corpus-document citations (#221 AC-2).
  const { web: webCitations, documents: docCitations } = partitionCitations(citations);

  const handleUiBlockCitation = useCallback(
    (ref: UiBlockCitationRef): boolean => {
      const matched = citations.find(
        (c) =>
          (c.handle && c.handle === ref.handle) ||
          (c.kind === 'document' &&
            ((ref.document_id !== undefined && c.documentId === ref.document_id) ||
              (ref.chunk_id !== undefined && c.chunkId === ref.chunk_id))),
      );
      if (matched) {
        onOpenCitation(
          matched,
          matched.kind === 'document' ? sourceMeta?.[matched.documentId] : undefined,
        );
        return true;
      }
      return false;
    },
    [citations, onOpenCitation, sourceMeta],
  );

  return (
    <article
      className={`lc-turn ${isUser ? 'lc-turn--user' : 'lc-turn--assistant'}`}
      id={answerId ? `chat-answer-${answerId}` : undefined}
      tabIndex={answerId ? -1 : undefined}
      aria-label={answerLabel ?? `${role} message`}
      aria-current={focusedOrigin ? 'location' : undefined}
      data-highlighted={focusedOrigin ? 'true' : undefined}
    >
      <div className="lc-turn__who">
        {isUser ? (
          <div className="lc-turn__avatar" aria-hidden="true">
            <Icon name="user" />
          </div>
        ) : (
          <div className="lc-turn__logo" aria-hidden="true">
            <Icon name="sparkles" />
          </div>
        )}
      </div>

      <div className="lc-turn__body">
        <div className="lc-turn__name">
          {isUser ? 'You' : 'Lumen'}
          {!isUser && badge && (
            <span className="lc-model-badge" title={model ? `Answered by ${model}` : undefined}>
              <Icon name="database" />
              {badge}
            </span>
          )}
        </div>

        {isUser ? (
          // User input is plain text — render literally, no markdown surprises.
          <div className="lc-turn__text">{content}</div>
        ) : (
          <>
            {/* Live run-phase timeline (spec 0006): only in the pre-token void —
                once answer text flows, the text itself shows progress. */}
            {streaming && content.length === 0 && steps.length > 0 && (
              <StepTimeline steps={steps} />
            )}

            {tools.length > 0 && <ToolActivity tools={tools} />}

            {traceSummary && (
              <div className="mb-2">
                <RetrievalTrace summary={traceSummary} steps={traceSteps ?? []} />
              </div>
            )}

            {/* While streaming, the answer is a polite, non-atomic live region so
                a screen reader announces tokens as they arrive (without spamming
                on every token, and without re-announcing the whole answer). A
                settled turn drops the live-region attributes so the finished
                answer isn't read out a second time. */}
            <div
              className="min-w-0 break-words"
              {...(streaming
                ? {
                    role: 'log',
                    'aria-live': 'polite' as const,
                    'aria-atomic': false,
                    'aria-label': 'Assistant answer',
                  }
                : {})}
            >
              <MarkdownView
                className="lc-answer"
                streaming={streaming}
                resolveCitationHandle={(handle) => {
                  const citation = citations.find((c) => c.handle === handle);
                  return citation
                    ? {
                        title: citation.kind === 'web' ? citation.webTitle : citation.documentName,
                        onClick: () =>
                          onOpenCitation(
                            citation,
                            citation.kind === 'document'
                              ? sourceMeta?.[citation.documentId]
                              : undefined,
                          ),
                      }
                    : undefined;
                }}
              >
                {content}
              </MarkdownView>
              {streaming && <span className="lc-caret" aria-hidden="true" />}
            </div>

            {role === 'assistant' && !streaming && limit && (
              <p role="note" className="mt-3 text-sm text-foreground-muted">
                {limit.message}
              </p>
            )}

            {uiBlocks.length > 0 && (
              <UiBlockList blocks={uiBlocks} onSelectCitation={handleUiBlockCitation} />
            )}

            {/* Clarifying-question options (spec 0006 #429): clickable while this
                is the conversation's last turn, inert (chosen highlighted) after. */}
            {question && (
              <AskUserOptions
                question={question}
                active={questionActive}
                chosenAnswer={chosenAnswer}
                onChoose={onChooseOption}
              />
            )}

            {/* Sandbox code runs (#232, E3-7): computed results separated from the
                narrative, each inspectable (code + streamed output + result +
                artifacts). Rendered after the answer so the prose leads. */}
            {executionIds.length > 0 && (
              <div className="mt-1" aria-label="Code runs">
                {executionIds.map((id) => {
                  const activity = liveExecutions.get(id);
                  return (
                    <CodeRunPanel
                      key={id}
                      runId={id}
                      {...(activity ? { activity } : {})}
                      resolveArtifactHref={artifactHref}
                    />
                  );
                })}
              </div>
            )}

            {docCitations.length > 0 && (
              <>
                <p className="lc-sources__label">Sources used</p>
                {/* One card per DOCUMENT (#248): a grounded answer often cites
                    several passages of the same file, so grouping avoids listing
                    the document N times. Each passage keeps its FLAT number so the
                    inline [n] markers still line up. */}
                <ol className="lc-sources">
                  {groupCitationsByDocument(docCitations).map((group) => {
                    const meta = sourceMeta?.[group.documentId];
                    return (
                      <li key={group.documentId} className="lc-source-row">
                        <span className="lc-source-row__main">
                          {/* A revoked source keeps its place in the list: the
                              answer was genuinely grounded in it, and quietly
                              dropping the row would make the claim look
                              unsourced (#536). */}
                          <span
                            className={
                              group.redacted
                                ? 'lc-source-row__title lc-source-row__title--redacted'
                                : 'lc-source-row__title'
                            }
                            title={group.redacted ? undefined : group.documentName}
                          >
                            {group.redacted ? 'Source no longer available' : group.documentName}
                          </span>
                          {meta?.freshness && (
                            <span className="lc-source-row__sub">
                              <FreshnessPill label={meta.freshness} stale={meta.stale ?? false} />
                            </span>
                          )}
                        </span>
                        {/* One button per cited passage, numbered by its flat
                            index so it reads as the numbered reference and opens
                            that passage in the inspector. */}
                        <span
                          className="lc-source-row__passages"
                          role="group"
                          aria-label={
                            group.redacted
                              ? 'Cited passages from a source you can no longer access'
                              : `Cited passages from ${group.documentName}`
                          }
                        >
                          {group.passages.map((p) => {
                            // Groups contain corpus citations. Keep this guard at
                            // the display boundary so web evidence can never be
                            // mistaken for a document/media source.
                            if (p.citation.kind !== 'document') return null;
                            return (
                              <button
                                key={p.citation.id}
                                type="button"
                                className="lc-source-row__num-btn"
                                disabled={group.redacted}
                                aria-label={
                                  group.redacted
                                    ? `Citation ${p.number}: source no longer available`
                                    : `Citation ${p.number}: ${group.documentName}${
                                        p.citation.timeStartMs !== undefined
                                          ? ` at ${formatMediaTimestamp(p.citation.timeStartMs)}`
                                          : ''
                                      }`
                                }
                                onClick={() => onOpenCitation(p.citation, meta)}
                              >
                                {p.number}
                                {p.citation.timeStartMs !== undefined ? (
                                  <span className="ml-1 font-mono text-[0.65rem]">
                                    · {formatMediaTimestamp(p.citation.timeStartMs)}
                                  </span>
                                ) : null}
                              </button>
                            );
                          })}
                        </span>
                        {/* Honest by construction: the backend re-checks INV-2 on
                            every READ, not just when the citation was written
                            (#536), so a source shown with its name is one this
                            user may still see — and one they may not comes back
                            stripped, flagged, and rendered as unavailable —
                            with a "No access" pill, never the green granted one
                            beside text saying the source is gone (#566). */}
                        <PermissionPill level={group.redacted ? 'denied' : 'granted'} />
                      </li>
                    );
                  })}
                </ol>
              </>
            )}

            {webCitations.length > 0 && (
              <WebSources citations={webCitations} onOpen={onOpenCitation} />
            )}

            {/* "Web sources were used" disclosure (#221, E3-12): discloses which
                modes an answer used, shown on a settled turn that ran web search. */}
            {webUsed && (
              <p className="lc-web-disclosure" role="note">
                <Icon name="globe" />
                Web sources were used for this answer.
              </p>
            )}

            {/* A clarifying question makes no claims — the zero-citation notice
                would be noise under it (spec 0006 INV-3 posture). */}
            {showNoCitationsNotice && !question && (
              <p className="lc-no-sources">No sources were cited for this answer.</p>
            )}

            {/*
              Answer-bubble footer (#120) — only on a settled assistant turn (not
              while streaming, and only once content exists). "Permission-checked"
              shows when the answer is grounded in ≥1 cited source (honest: never a
              bare claim).
            */}
            {/* No footer under a clarifying question — thumbs/copy on a question
                the user is about to answer reads as clutter (spec 0006). */}
            {!streaming && content.length > 0 && !question && (
              <AnswerFooter
                answerText={content}
                permissionChecked={citations.length > 0}
                answeredAt={answeredAt}
              />
            )}
            {onFork && answerLabel && (
              <button
                type="button"
                className="lc-turn__fork"
                aria-label={`Fork from here, ${answerLabel.toLowerCase()}`}
                disabled={forkDisabled}
                onClick={onFork}
              >
                <Icon name="arrow-up-right" />
                Fork from here
              </button>
            )}
          </>
        )}
      </div>
    </article>
  );
}

/**
 * Web citations, rendered DISTINCTLY from corpus-document sources (#221 AC-2):
 * each shows the page title, its host, the cited
 * snippet, and an external-link that opens the page in a new tab with
 * `rel="noopener noreferrer"`. Clicking the row opens the web-source inspector
 * pane (host + snippet + safe link) — the same click-through corpus sources get.
 * A URL that isn't safe http(s) renders no outbound link (never an unsafe link).
 */
function WebSources({
  citations,
  onOpen,
}: {
  citations: Extract<UiCitation, { kind: 'web' }>[];
  onOpen: (citation: UiCitation) => void;
}) {
  return (
    <>
      <p className="lc-sources__label">Web sources</p>
      <ul className="lc-web-sources" aria-label="Web sources">
        {citations.map((citation) => {
          const host = hostOf(citation.url);
          const title = citation.webTitle ?? host ?? 'Web result';
          const safeHref = isSafeHttpUrl(citation.url) ? citation.url : undefined;
          return (
            <li key={citation.id} className="lc-web-source">
              <button
                type="button"
                className="lc-web-source__btn"
                aria-label={`Web source: ${title}`}
                onClick={() => onOpen(citation)}
              >
                <span className="lc-web-source__icon" aria-hidden="true">
                  <Icon name="globe" className="lc-web-source__globe" />
                </span>
                <span className="lc-web-source__main">
                  <span className="lc-web-source__title">{title}</span>
                  {host ? <span className="lc-web-source__host">{host}</span> : null}
                  {citation.snippet.trim() ? (
                    <span className="lc-web-source__snippet">{citation.snippet}</span>
                  ) : null}
                </span>
              </button>
              {safeHref ? (
                <a
                  className="lc-web-source__link"
                  href={safeHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  aria-label={`Open ${title} in a new tab`}
                >
                  <Icon name="link" />
                </a>
              ) : null}
            </li>
          );
        })}
      </ul>
    </>
  );
}

export const MessageBubble = memo(MessageBubbleComponent);

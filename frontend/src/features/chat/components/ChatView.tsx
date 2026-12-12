/**
 * Chat feature root (issue #50) — orchestrates the whole slice on top of the #48
 * app shell: history sidebar, conversation thread, composer + model picker, the
 * live answer stream, and the citation document viewer. It owns the wiring; the
 * pieces are presentational/hook-driven and individually tested.
 *
 * Flow (AC-1/2/3): pick or create a session → choose a model → send a message
 * (POST .../messages) → subscribe to the returned stream_id over WS → render
 * delta/tool/citation live → on `done`, reload messages from the server. AC-4:
 * the sidebar lists/creates/renames/deletes sessions. AC-5: a WS error or
 * disconnect is terminal with a Retry; a zero-citation answer is shown honestly.
 *
 * #380: given a `sessionRoute` (from the route element), the open session is
 * the one in the URL (`/c/:sessionId`), so a reload reopens it; selecting,
 * creating, and deleting chats move the URL. `/chat` restores the last open chat.
 * A session the server answers 404 for (missing, or not the caller's — the two
 * are indistinguishable by design, INV-1/INV-2) falls back to the empty state
 * with a notice. Without a `sessionRoute` the view is store-only, as before.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { ApiError } from '@/api';
import type { ChatModelInfo, SendMessageRequest } from '@/api';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { Icon, type IconName } from '@/ui';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';
import { usePreferences, useUpdatePreferences } from '@/features/preferences';
import { useModels } from '@/features/models';
import { useChatStore, type ViewerTarget } from '../model/chatStore';
import { availabilityFromEffectiveScope, modesFromEffectiveScope } from '../model/presentation';
import { fromRestCitation, type UiCitation } from '../model/citation';
import '../chat.css';
import {
  useChatSession,
  useCreateSession,
  useMessages,
  useSendMessage,
  useUpdateSession,
} from '../model/queries';
import { chatAnswerPath, type SessionRoute } from '../model/sessionRoute';
import { useChatStream } from '../model/useChatStream';
import { useConversationHistory } from '../model/useConversationHistory';
import { useForkAnswer } from '../model/useForkAnswer';
import { useQueryClient } from '@tanstack/react-query';
import { chatKeys } from '../model/queries';
import { ArtifactPanel, artifactKeys } from '@/features/artifacts';
import { codeRunKeys, isTerminalCodeRun } from '@/features/codeRuns';
import { HistorySidebar } from './HistorySidebar';
import { ChatThread, type LiveAnswer } from './ChatThread';
import { Composer, type PinnedDocument } from './Composer';
import { ContextMeter } from './ContextMeter';
import { ContextPanel } from './ContextPanel';
import { DocumentViewer } from './DocumentViewer';
import { WebSourceView } from './WebSourceView';
import { SandboxSessionControl } from './SandboxSessionControl';

function rejectedModel(error: unknown): boolean {
  return error instanceof ApiError && error.problem?.code === 'unknown_model';
}

// Stable empty collections so a prop keeps its identity while its query loads (a
// fresh `[]` each render would defeat the memoised child it feeds, #495).
const EMPTY_MODELS: ChatModelInfo[] = [];

const WELCOME_CARDS: {
  title: string;
  description: string;
  icon: IconName;
  prompt: string;
}[] = [
  {
    title: 'Grounded in Spaces',
    description: 'Search uploaded files and connected sources using your exact permissions.',
    icon: 'inbox',
    prompt: 'Summarize the key takeaways from my latest Spaces documents',
  },
  {
    title: 'Verified citations',
    description: 'Every claim links to its source passage so you can inspect and verify.',
    icon: 'shield-check',
    prompt: 'Find the most important decisions across my files and cite each source',
  },
  {
    title: 'Code & artifacts',
    description: 'Run Python analysis in a sandbox and generate downloadable reports or charts.',
    icon: 'package',
    prompt: 'Analyze the numbers in my recent documents and create a summary table',
  },
];

export interface ChatViewProps {
  /** The URL binding for the open session (#380); omitted → store-only. */
  sessionRoute?: SessionRoute;
}

function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

export function ChatView({ sessionRoute }: ChatViewProps = {}) {
  const storeSessionId = useChatStore((s) => s.activeSessionId);
  const openSession = useChatStore((s) => s.openSession);
  const closeSession = useChatStore((s) => s.closeSession);
  const setDraft = useChatStore((s) => s.setDraft);
  const clearDraft = useChatStore((s) => s.clearDraft);
  const storeStreamId = useChatStore((s) => s.activeStreamId);
  const routedSessionId = sessionRoute?.sessionId;
  const navigateSession = sessionRoute?.navigate;
  // The URL wins when routed; at `/chat` the store's last open session shows while
  // the effect below moves the URL to it.
  const activeSessionId = routedSessionId ?? storeSessionId;
  // A stream id belongs to the store's session: during the one render where the
  // URL has already moved on (browser back/forward), don't hand the previous
  // conversation's stream to the next one.
  const activeStreamId = storeSessionId === activeSessionId ? storeStreamId : null;
  const startStream = useChatStore((s) => s.startStream);
  const endStream = useChatStore((s) => s.endStream);
  const viewer = useChatStore((s) => (s.activeSessionId === activeSessionId ? s.viewer : null));
  const openViewer = useChatStore((s) => s.openViewer);
  const closeViewer = useChatStore((s) => s.closeViewer);
  const panel = useChatStore((s) => (s.activeSessionId === activeSessionId ? s.panel : null));
  const openPanel = useChatStore((s) => s.openPanel);
  const closePanel = useChatStore((s) => s.closePanel);
  // The artifact the artifacts pane focuses when opened from the context panel
  // (spec 0007 AC-3); null = the pane's own list default.
  const [artifactFocus, setArtifactFocus] = useState<{
    sessionId: string;
    artifactId: string;
  } | null>(null);

  const models = useModels();
  const queryClient = useQueryClient();

  // URL → store (#380). Runs when the URL's session changes: a deep link /
  // reload / back-forward opens that session; `/chat` with a session still open in
  // the store (navigating away and back) moves the URL to it.
  useEffect(() => {
    if (routedSessionId === undefined || !navigateSession) return;
    const open = useChatStore.getState().activeSessionId;
    if (routedSessionId !== null) {
      if (routedSessionId !== open) openSession(routedSessionId);
    } else if (open !== null) {
      navigateSession(open, { replace: true });
    }
  }, [routedSessionId, navigateSession, openSession]);

  // Missing or not the caller's (the server's non-disclosing 404): fall back to
  // the empty state and forget the id so `/chat` does not bounce back to it. Same
  // query key as the conversation's own session read — no extra request.
  const sessionQuery = useChatSession(activeSessionId);
  const unavailable = activeSessionId !== null && isNotFound(sessionQuery.error);
  useEffect(() => {
    if (unavailable && useChatStore.getState().activeSessionId === activeSessionId) {
      closeSession();
    }
  }, [unavailable, activeSessionId, closeSession]);

  // Stable identity so nothing downstream of `ActiveSession` churns when this
  // component re-renders (#495 — the same rule the callbacks inside
  // `ActiveSession` follow). `queryClient` is stable for the provider's lifetime.
  const refreshArtifactLists = useCallback(() => {
    if (!activeSessionId) return;
    void queryClient.invalidateQueries({ queryKey: artifactKeys.sessionLists(activeSessionId) });
    void queryClient.invalidateQueries({ queryKey: artifactKeys.globalLists });
  }, [activeSessionId, queryClient]);
  const onDoneReload = useCallback(() => {
    if (!activeSessionId) return;
    void queryClient.invalidateQueries({ queryKey: chatKeys.messages(activeSessionId) });
    // A settled answer moved the token accounting (spec 0007 AC-1).
    void queryClient.invalidateQueries({ queryKey: chatKeys.usage(activeSessionId) });
    // Also recover from a missed result and pick up committed write_file output.
    refreshArtifactLists();
  }, [activeSessionId, queryClient, refreshArtifactLists]);

  // BE2-7: the follow-up suggestion is generated AFTER the terminal, so its
  // token spend lands after the `done` refresh above — the meter would otherwise
  // keep showing the pre-suggestion total until something else invalidated it.
  // Re-read usage once the suggestions window has settled (delivered or expired).
  const onSuggestionsSettled = useCallback(() => {
    if (!activeSessionId) return;
    void queryClient.invalidateQueries({ queryKey: chatKeys.usage(activeSessionId) });
  }, [activeSessionId, queryClient]);

  // At narrow widths the subrail is an off-canvas drawer (see chat.css); this
  // drives it. Selecting/creating a session closes the drawer so the narrow-width
  // flow lands back on the conversation.
  const [historyOpen, setHistoryOpen] = useState(false);
  const openAndClose = useCallback(
    (id: string) => {
      // Open in the store first (resets stream/viewer synchronously), then move
      // the URL; the URL effect then finds them already in agreement.
      openSession(id);
      if (navigateSession && id !== routedSessionId) navigateSession(id);
      setHistoryOpen(false);
    },
    [openSession, navigateSession, routedSessionId],
  );

  const createSession = useCreateSession();
  const createSessionMutate = createSession.mutate;
  const creationScope = usePrincipalAbortScope();
  const handleStartChat = useCallback(
    (initialPrompt?: string) => {
      const signal = creationScope.current?.signal;
      if (!signal || signal.aborted) return;
      createSessionMutate(
        { body: {}, signal },
        {
          onSuccess: (session) => {
            if (signal.aborted) return;
            if (initialPrompt) setDraft(session.id, initialPrompt);
            openAndClose(session.id);
          },
        },
      );
    },
    [creationScope, createSessionMutate, setDraft, openAndClose],
  );

  return (
    <div className="lc-chat">
      <WorkspacePanel
        as="aside"
        workspace="chat"
        panel="history"
        label="Chat history"
        maxWideWidth={0.28}
        clampParentHeight
        className="lc-chat__subrail"
        data-open={historyOpen ? 'true' : 'false'}
      >
        <ErrorBoundary label="Chat history">
          <HistorySidebar
            activeSessionId={activeSessionId}
            onSelect={openAndClose}
            onCreated={openAndClose}
            onDeleted={(id) => {
              clearDraft(id);
              if (id !== activeSessionId) return;
              closeSession();
              navigateSession?.(null, { replace: true });
            }}
          />
        </ErrorBoundary>
      </WorkspacePanel>

      {historyOpen && (
        <button
          type="button"
          className="lc-chat__subrail-scrim"
          aria-label="Close chat history"
          onClick={() => setHistoryOpen(false)}
        />
      )}

      <div className="lc-chat__main">
        {/* Narrow-width only (hidden on desktop via chat.css): opens the history
            drawer so chats stay reachable when the subrail is off-canvas. */}
        <div className="lc-chat__mobilebar">
          <button
            type="button"
            className="lc-chat__historytrigger"
            aria-label="Open chat history"
            aria-expanded={historyOpen}
            onClick={() => setHistoryOpen(true)}
          >
            <Icon name="message-square" />
            Chats
          </button>
        </div>

        {activeSessionId && !unavailable ? (
          <ErrorBoundary label="Conversation">
            <ActiveSession
              key={activeSessionId}
              sessionId={activeSessionId}
              models={models.data?.items}
              modelsLoading={models.isPending}
              retryModels={models.refetch}
              requestedAnswer={sessionRoute?.answerId}
              answerVisitKey={sessionRoute?.visitKey}
              openFork={navigateSession ? openAndClose : undefined}
              activeStreamId={activeStreamId}
              startStream={startStream}
              endStream={endStream}
              openViewer={openViewer}
              refreshArtifactLists={refreshArtifactLists}
              onDoneReload={onDoneReload}
              onSuggestionsSettled={onSuggestionsSettled}
            />
          </ErrorBoundary>
        ) : (
          <div className="lc-chat-empty">
            <div className="lc-empty-hero lc-chat-empty__card">
              <div className="lc-chat-empty__logo" aria-hidden="true">
                <Icon name="sparkles" />
              </div>
              <div className="lc-chat-empty__head">
                <h2 className="lc-chat-empty__title">Ask across your work</h2>
                <p className="lc-chat-empty__sub">
                  Pick a chat from the sidebar or start a new one. Every answer is grounded in your
                  permitted sources and cited so you can verify it.
                </p>
              </div>
              {unavailable && (
                // Deliberately one message for "deleted", "never existed", and
                // "someone else's": the 404 does not say which (INV-1/INV-2).
                <p role="status" className="lc-chat-empty__notice">
                  This chat isn’t available. It may have been deleted, or the link may be wrong.
                </p>
              )}
              {createSession.isError && (
                <p role="alert" className="lc-chat-empty__error">
                  Couldn’t start a new chat. Try again.
                </p>
              )}
              <div className="lc-empty-hero__actions">
                <button
                  type="button"
                  className="lc-btn-primary"
                  disabled={createSession.isPending}
                  onClick={() => handleStartChat()}
                >
                  <Icon name="plus" />
                  {createSession.isPending ? 'Creating…' : 'Start conversation'}
                </button>
                <a className="lc-btn-secondary" href="/databases">
                  <Icon name="database" /> Ask a database
                </a>
              </div>
              <div className="lc-empty-hero__grid lc-chat-empty__grid">
                {WELCOME_CARDS.map((card) => (
                  <button
                    key={card.title}
                    type="button"
                    className="lc-empty-hero__tile lc-chat-empty__tile"
                    disabled={createSession.isPending}
                    onClick={() => handleStartChat(card.prompt)}
                  >
                    <span className="lc-empty-hero__tile-head">
                      <span className="lc-chat-empty__tile-icon" aria-hidden="true">
                        <Icon name={card.icon} />
                      </span>
                      <span>{card.title}</span>
                      <Icon name="arrow-up-right" className="lc-chat-empty__tile-arrow" />
                    </span>
                    <p>{card.description}</p>
                  </button>
                ))}
              </div>
              <div className="lc-chat-empty__trust" aria-label="Workspace guarantees">
                <span className="lc-chat-empty__badge">
                  <Icon name="shield-check" /> Permissioned retrieval
                </span>
                <span className="lc-chat-empty__badge">
                  <Icon name="file-text" /> Inline citations
                </span>
                <span className="lc-chat-empty__badge">
                  <Icon name="eye" /> Audit logged
                </span>
              </div>
            </div>
          </div>
        )}
      </div>

      {viewer && (
        <button
          type="button"
          className="lc-chat__scrim"
          aria-label="Close source"
          onClick={closeViewer}
        />
      )}

      {/* Context / artifacts panes (spec 0007 #432) — same aside slot as the
          citation inspector (the store keeps them mutually exclusive). */}
      {panel && activeSessionId && (
        <button
          type="button"
          className="lc-chat__scrim"
          aria-label="Close panel"
          onClick={closePanel}
        />
      )}
      {panel === 'context' && activeSessionId && (
        <WorkspacePanel
          as="aside"
          workspace="chat"
          panel="context"
          label="Context"
          widthEdge="start"
          maxWideWidth={0.38}
          clampParentHeight
          className="lc-chat__inspector"
        >
          <ErrorBoundary label="Context panel">
            <ContextPanel
              sessionId={activeSessionId}
              onOpenCitation={(c) => {
                const citation = fromRestCitation(c);
                openViewer({
                  kind: 'document',
                  id: citation.id,
                  ...(citation.handle !== undefined ? { handle: citation.handle } : {}),
                  documentId: citation.documentId,
                  documentName: citation.documentName,
                  charStart: citation.charStart,
                  charEnd: citation.charEnd,
                  ...(citation.timeStartMs !== undefined
                    ? { timeStartMs: citation.timeStartMs }
                    : {}),
                  ...(citation.timeEndMs !== undefined ? { timeEndMs: citation.timeEndMs } : {}),
                  ...(citation.transcriptSegmentId !== undefined
                    ? { transcriptSegmentId: citation.transcriptSegmentId }
                    : {}),
                  ...(citation.speakerId !== undefined ? { speakerId: citation.speakerId } : {}),
                  ...(citation.speakerName !== undefined
                    ? { speakerName: citation.speakerName }
                    : {}),
                  snippet: citation.snippet,
                });
              }}
              onOpenArtifact={(id) => {
                setArtifactFocus({ sessionId: activeSessionId, artifactId: id });
                openPanel('artifacts');
              }}
              onClose={closePanel}
            />
          </ErrorBoundary>
        </WorkspacePanel>
      )}
      {panel === 'artifacts' && activeSessionId && (
        <WorkspacePanel
          as="aside"
          workspace="chat"
          panel="artifacts"
          label="Conversation artifacts"
          widthEdge="start"
          maxWideWidth={0.38}
          clampParentHeight
          className="lc-chat__inspector lc-chat__inspector--artifacts"
        >
          <ErrorBoundary label="Artifacts">
            <div className="lc-ctxpanel__head">
              <h2 className="lc-ctxpanel__title" id="chat-artifacts-heading">
                <Icon name="package" />
                Conversation artifacts
              </h2>
              <button
                type="button"
                className="lc-ctxpanel__close"
                aria-label="Close artifacts"
                onClick={() => {
                  setArtifactFocus(null);
                  closePanel();
                }}
              >
                <Icon name="x" />
              </button>
            </div>
            <div className="lc-chat__artifactsbody">
              <ArtifactPanel
                key={activeSessionId}
                sessionId={activeSessionId}
                headingId="chat-artifacts-heading"
                {...(artifactFocus?.sessionId === activeSessionId
                  ? { initialArtifactId: artifactFocus.artifactId }
                  : {})}
              />
            </div>
          </ErrorBoundary>
        </WorkspacePanel>
      )}

      {viewer && (
        <WorkspacePanel
          as="aside"
          workspace="chat"
          panel={viewer.kind === 'web' ? 'web-source' : 'citation'}
          label={viewer.kind === 'web' ? 'Web source' : 'Cited document'}
          widthEdge="start"
          maxWideWidth={0.38}
          clampParentHeight
          className="lc-chat__inspector"
        >
          {viewer.kind === 'web' ? (
            // A web citation (#221): render the web-source pane (host + snippet +
            // safe external link), NOT the document-bytes viewer — a web result
            // has no corpus document to fetch (INV-3).
            <ErrorBoundary label="Web source">
              <WebSourceView citation={viewer} onClose={closeViewer} />
            </ErrorBoundary>
          ) : (
            <ErrorBoundary label="Document viewer">
              <DocumentViewer
                citation={{
                  id: viewer.id,
                  kind: 'document',
                  ...(viewer.handle ? { handle: viewer.handle } : {}),
                  documentId: viewer.documentId,
                  documentName: viewer.documentName,
                  chunkId: '',
                  snippet: viewer.snippet,
                  charStart: viewer.charStart,
                  charEnd: viewer.charEnd,
                  ...(viewer.timeStartMs !== undefined ? { timeStartMs: viewer.timeStartMs } : {}),
                  ...(viewer.timeEndMs !== undefined ? { timeEndMs: viewer.timeEndMs } : {}),
                  ...(viewer.transcriptSegmentId !== undefined
                    ? { transcriptSegmentId: viewer.transcriptSegmentId }
                    : {}),
                  ...(viewer.speakerId !== undefined ? { speakerId: viewer.speakerId } : {}),
                  ...(viewer.speakerName !== undefined ? { speakerName: viewer.speakerName } : {}),
                }}
                // No source owner / last-modified / last-indexed is on the chat
                // wire, and the answer/message time is the answer's age, not the
                // source's — so the viewer shows "Not available" rather than
                // present the answer time as source provenance (#120 GUARD).
                onClose={closeViewer}
              />
            </ErrorBoundary>
          )}
        </WorkspacePanel>
      )}
    </div>
  );
}

interface ActiveSessionProps {
  sessionId: string;
  models: ChatModelInfo[] | undefined;
  modelsLoading: boolean;
  requestedAnswer?: string | undefined;
  answerVisitKey?: string | undefined;
  openFork?: ((sessionId: string) => void) | undefined;
  retryModels: () => void;
  activeStreamId: string | null;
  startStream: (streamId: string) => void;
  endStream: () => void;
  openViewer: (target: ViewerTarget) => void;
  refreshArtifactLists: () => void;
  onDoneReload: () => void;
  /** Called once the post-terminal suggestions window settles (BE2-7). */
  onSuggestionsSettled: () => void;
}

function ActiveSession({
  sessionId,
  models,
  modelsLoading,
  requestedAnswer,
  answerVisitKey,
  openFork,
  retryModels,
  activeStreamId,
  startStream,
  endStream,
  openViewer,
  refreshArtifactLists,
  onDoneReload,
  onSuggestionsSettled,
}: ActiveSessionProps) {
  const openingOrigin = requestedAnswer !== undefined;
  const routedVisit = Boolean(openFork);
  const messages = useMessages(sessionId, routedVisit);
  const checkingHistory =
    routedVisit &&
    !messages.isError &&
    (!messages.isFetchedAfterMount || (openingOrigin && messages.isFetching));
  const historyDenied =
    routedVisit &&
    messages.error instanceof ApiError &&
    [401, 403, 404].includes(messages.error.status);
  const continuedHistory = useConversationHistory(
    sessionId,
    messages.isSuccess && !checkingHistory ? messages.data : undefined,
    requestedAnswer,
    answerVisitKey,
  );
  const fork = useForkAnswer(sessionId, openFork);
  const send = useSendMessage(sessionId);
  const updateSession = useUpdateSession();
  const prefs = usePreferences();
  const setDefaultPref = useUpdatePreferences();

  // #495 INVARIANT — every callback that reaches the persisted render path must
  // depend on the STABLE `mutate` function, never on the `useMutation` RESULT.
  // TanStack returns `{ ...result, mutate, mutateAsync }`: a brand-new wrapper
  // object on EVERY render, while `mutate`/`mutateAsync` keep their identity for
  // the observer's lifetime. Closing over the result object makes `doSend` — and
  // therefore `onSend`, which every `MessageBubble` receives as `onChooseOption`
  // — change on every streamed delta, which silently defeats `PersistedMessages`'
  // memo and re-renders the whole thread per token. Pinned by
  // `ChatViewRenderHygiene.test.tsx`, which drives deltas through this wiring.
  const sendMutate = send.mutate;

  // The unsent composer text for THIS session (#381): read once on mount (the
  // view remounts per session, key=sessionId) and written back on every change.
  // Not a subscription — typing must not re-render the conversation.
  const [initialDraft] = useState(() => useChatStore.getState().drafts[sessionId] ?? '');
  const [draftPrefill, setDraftPrefill] = useState<{ text: string; seq: number } | null>(null);
  const onPrefillDraft = useCallback((text: string) => {
    setDraftPrefill((prev) => ({ text, seq: (prev?.seq ?? 0) + 1 }));
  }, []);
  const setDraft = useChatStore((s) => s.setDraft);
  const onDraftChange = useCallback(
    (text: string) => setDraft(sessionId, text),
    [setDraft, sessionId],
  );
  const updateSessionMutate = updateSession.mutate;
  const setDefaultPrefMutate = setDefaultPref.mutate;

  // The selected model: default until the user changes it (AC-3). The session
  // model is persisted via PATCH when changed.
  const selection =
    updateSession.isPending || updateSession.isError
      ? updateSession.variables?.body.model
      : undefined;

  // The knowledge modes on display are the session's server-authoritative
  // effective scope (#581): hydrated from GET /chat/sessions/{id} (the pinned
  // assistant version), never seeded from an assistant's mutable head or from
  // launch-time client state — so WEB survives reload and reopening from
  // history. It is not adjustable in chat (`adjustable: false`), so the
  // composer renders it read-only; while the query loads (or fails) NO modes
  // are claimed, rather than guessing an ad-hoc default.
  const sessionQuery = useChatSession(sessionId);
  const forkOrigin =
    openFork &&
    sessionQuery.isSuccess &&
    sessionQuery.isFetchedAfterMount &&
    !sessionQuery.isFetching &&
    messages.isSuccess &&
    !checkingHistory &&
    !continuedHistory.lostAccess
      ? sessionQuery.data.fork_origin
      : undefined;
  const effectiveScope = sessionQuery.data ? (sessionQuery.data.effective_scope ?? null) : null;
  const modes = useMemo(
    () => (sessionQuery.isSuccess ? modesFromEffectiveScope(effectiveScope) : []),
    [sessionQuery.isSuccess, effectiveScope],
  );
  const availability = useMemo(
    () => availabilityFromEffectiveScope(effectiveScope),
    [effectiveScope],
  );
  const refetchSession = sessionQuery.refetch;
  const onRetryScope = useCallback(() => void refetchSession(), [refetchSession]);
  // Remember the last request so a stream error/disconnect can be retried (AC-5).
  const lastSendRef = useRef<SendMessageRequest | null>(null);

  // Session creation resolves the account preference server-side. A saved
  // conversation must never inherit a new default when it is reopened.
  const savedModel = selection ?? sessionQuery.data?.model;
  const rejected = rejectedModel(send.error) || rejectedModel(updateSession.error);
  const staleChoice =
    (rejectedModel(send.error) && savedModel === send.variables?.model) ||
    rejectedModel(updateSession.error);
  const canChoose =
    sessionQuery.isSuccess && !sessionQuery.isFetching && !!models?.length && !modelsLoading;
  const model =
    canChoose && !staleChoice && savedModel && models?.some((m) => m.id === savedModel)
      ? savedModel
      : '';
  useEffect(() => {
    if (rejected) retryModels();
  }, [rejected, retryModels]);

  // Persist the currently-selected model as the caller's default for new chats.
  const onSetDefaultModel = useCallback(() => {
    if (model) setDefaultPrefMutate({ default_model_id: model });
  }, [model, setDefaultPrefMutate]);

  // The assistant messageId we're waiting for the server reload to surface. The
  // live answer stays rendered until the persisted message arrives, so the turn
  // never flickers out between `done` and the GET .../messages refetch (AC-2).
  const [pendingDoneId, setPendingDoneId] = useState<string | null>(null);

  // Follow-up suggestions for the latest settled answer (spec 0006 #429).
  // Captured OUT of the stream state so the chips survive the done→reload
  // stream retirement; cleared on the next send and on session switch.
  const [followUps, setFollowUps] = useState<string[]>([]);

  // Documents pinned into retrieval scope via @-mentions (spec 0007 #432).
  // Sticky for the conversation until unpinned; ActiveSession remounts per
  // session (key=sessionId), so pins never leak across sessions.
  const [pinnedDocs, setPinnedDocs] = useState<PinnedDocument[]>([]);
  const pinDocument = useCallback((doc: PinnedDocument) => {
    setPinnedDocs((current) =>
      current.some((d) => d.id === doc.id) ? current : [...current, doc],
    );
  }, []);
  const unpinDocument = useCallback((id: string) => {
    setPinnedDocs((current) => current.filter((d) => d.id !== id));
  }, []);

  const stream = useChatStream({
    streamId: activeStreamId,
    onDone: () => onDoneReload(),
    onCancelled: () => onDoneReload(),
  });

  const queryClient = useQueryClient();
  const settledCodeRuns = useRef(new Set<string>());
  useEffect(() => {
    if (!stream.codeRuns.length) settledCodeRuns.current.clear();
    let filesCommitted = false;
    for (const run of stream.codeRuns) {
      if (!isTerminalCodeRun(run.status) || settledCodeRuns.current.has(run.runId)) continue;
      settledCodeRuns.current.add(run.runId);
      void queryClient.invalidateQueries({ queryKey: codeRunKeys.detail(run.runId) });
      if (run.artifactIds.length) filesCommitted = true;
    }
    if (filesCommitted) refreshArtifactLists();
  }, [queryClient, refreshArtifactLists, stream.codeRuns]);

  useEffect(() => {
    // Delivery can fail after a write committed; refresh persisted artifacts on
    // error as well as done without relying on tool_result's pre-commit event.
    if (stream.phase === 'error') onDoneReload();
  }, [stream.phase, onDoneReload]);

  useEffect(() => {
    // Promote suggestions only once the stream settled successfully (#434
    // review, finding 1): the event arrives before the backend transaction
    // commits, so a suggestions → terminal-error sequence must leave neither
    // chips nor ghost. An error clears anything already promoted.
    if (stream.phase === 'done' && stream.suggestions) {
      setFollowUps(stream.suggestions.suggestions);
    } else if (stream.phase === 'error' || stream.phase === 'cancelled') {
      setFollowUps([]);
    }
  }, [stream.phase, stream.suggestions]);

  useEffect(() => {
    setFollowUps([]);
  }, [sessionId]);

  // Capture the done messageId once the stream settles successfully.
  useEffect(() => {
    if (stream.phase === 'done' && stream.done) setPendingDoneId(stream.done.messageId);
    // A cancelled partial retires the same way (#574): once the reload
    // carries the persisted stopped message, the live bubble stands down.
    if (stream.phase === 'cancelled' && stream.cancelled)
      setPendingDoneId(stream.cancelled.messageId);
  }, [stream.phase, stream.done, stream.cancelled]);

  // BE2-7 — persisted-bubble retirement and SOCKET lifetime are separate. The
  // live bubble is retired the moment the authoritative server copy arrives (as
  // before), but that must not end the subscription: a `done(pendingSuggestions)`
  // keeps the socket open for the trailing `event:suggestions` (#489), and the
  // reload reliably beats it. Calling `endStream()` here — as this effect used
  // to — unmounted `useChatStream` and closed the socket, so the suggestion was
  // dropped and the usage query cached the pre-suggestion total. This holds the
  // stream id (hence the hook) until the window settles; `retiredStreamId` is
  // compared against the ACTIVE id, so a new turn self-clears it.
  const [retiredStreamId, setRetiredStreamId] = useState<string | null>(null);
  const liveRetired = retiredStreamId !== null && retiredStreamId === activeStreamId;

  // When the server reload includes the persisted assistant message, retire the
  // live turn — the authoritative server copy now renders it.
  const reloadedIds = messages.data?.items;
  useEffect(() => {
    if (!pendingDoneId || !reloadedIds) return;
    if (reloadedIds.some((m) => m.id === pendingDoneId)) {
      setPendingDoneId(null);
      setRetiredStreamId(activeStreamId);
    }
  }, [pendingDoneId, reloadedIds, activeStreamId]);

  // Retire the SUBSCRIPTION only once the retired turn has nothing outstanding:
  // `awaitingSuggestions` is true exactly while the hook holds the socket open
  // for the post-terminal suggestion, and false again the instant it is
  // delivered, the grace elapses, or the stream is cancelled.
  const awaitingSuggestions = stream.awaitingSuggestions;
  useEffect(() => {
    if (!liveRetired || awaitingSuggestions) return;
    endStream();
  }, [liveRetired, awaitingSuggestions, endStream]);

  // The suggestion's own token spend is recorded after the terminal, so refresh
  // usage when the window closes (BE2-7) — the `done` refresh saw the pre-
  // suggestion total. Only fires for turns that actually awaited a suggestion.
  const awaitedSuggestionsRef = useRef(false);
  useEffect(() => {
    if (awaitingSuggestions) {
      awaitedSuggestionsRef.current = true;
      return;
    }
    if (!awaitedSuggestionsRef.current) return;
    awaitedSuggestionsRef.current = false;
    onSuggestionsSettled();
  }, [awaitingSuggestions, onSuggestionsSettled]);

  // Memoised so its identity only changes when a stream field actually changes
  // (#495). A stable `live` lets ChatThread's memoised subtrees skip re-rendering
  // when ActiveSession re-renders for a reason unrelated to the stream.
  const live: LiveAnswer | null = useMemo(
    () =>
      activeStreamId && !liveRetired
        ? {
            phase: stream.phase,
            text: stream.text,
            citations: stream.citations,
            webCitations: stream.webCitations,
            tools: stream.tools,
            codeRuns: stream.codeRuns,
            steps: stream.steps,
            narration: stream.narration?.text ?? null,
            askUser: stream.askUser,
            problem: stream.problem,
            model: stream.start?.model ?? model,
            limit: stream.done?.limit ?? null,
          }
        : null,
    [
      activeStreamId,
      liveRetired,
      stream.phase,
      stream.text,
      stream.citations,
      stream.webCitations,
      stream.tools,
      stream.codeRuns,
      stream.steps,
      stream.narration,
      stream.askUser,
      stream.problem,
      stream.start,
      stream.done,
      model,
    ],
  );

  const doSend = useCallback(
    (req: SendMessageRequest) => {
      lastSendRef.current = req;
      // A new question supersedes the previous turn's follow-ups (spec 0006).
      setFollowUps([]);
      sendMutate(req, {
        onSuccess: (res) => startStream(res.stream_id),
      });
    },
    [sendMutate, startStream],
  );

  const onSend = useCallback(
    (content: string) => {
      if (!model) return;
      const req: SendMessageRequest = {
        content,
        model,
        // Pinned documents ride every send while present (spec 0007 #432).
        ...(pinnedDocs.length > 0 ? { document_ids: pinnedDocs.map((d) => d.id) } : {}),
      };
      doSend(req);
    },
    [doSend, model, pinnedDocs],
  );

  const onRetryStream = useCallback(() => {
    if (model && lastSendRef.current) doSend({ ...lastSendRef.current, model });
  }, [doSend, model]);

  // Depend on `stream.cancel` (stable across renders — useChatStream memoises it)
  // not the whole `stream` result (a fresh object every render), so `onStop` keeps
  // a stable identity per delta and does not defeat Composer's memo (#495).
  const cancelStream = stream.cancel;
  // Stop (#574/#279): cancel server-side and KEEP the live partial visible
  // (marked cancelled) - deliberately no endStream() here, which used to
  // erase the partial while the backend finished and persisted the full
  // answer. The persisted stopped message retires the bubble on reload.
  const onStop = useCallback(() => {
    cancelStream();
  }, [cancelStream]);

  // Opening a citation forwards only what the citation wire provides about the
  // source; the answer-time `meta` is NOT source provenance and is intentionally
  // not forwarded as freshness/last-indexed (#120). The discriminated citation
  // variant selects the document or web source pane. Stable
  // identity (useCallback) so it does not defeat every MessageBubble's memo (the
  // single highest-leverage prop on the render path, #495).
  const onOpenCitation = useCallback(
    (c: UiCitation) => {
      if (c.kind === 'web')
        openViewer({
          kind: 'web',
          id: c.id,
          handle: c.handle,
          url: c.url,
          webTitle: c.webTitle,
          snippet: c.snippet,
        });
      else
        openViewer({
          kind: 'document',
          id: c.id,
          ...(c.handle ? { handle: c.handle } : {}),
          documentId: c.documentId,
          documentName: c.documentName,
          charStart: c.charStart,
          charEnd: c.charEnd,
          snippet: c.snippet,
          ...(c.timeStartMs !== undefined ? { timeStartMs: c.timeStartMs } : {}),
          ...(c.timeEndMs !== undefined ? { timeEndMs: c.timeEndMs } : {}),
          ...(c.transcriptSegmentId !== undefined
            ? { transcriptSegmentId: c.transcriptSegmentId }
            : {}),
          ...(c.speakerId !== undefined ? { speakerId: c.speakerId } : {}),
          ...(c.speakerName !== undefined ? { speakerName: c.speakerName } : {}),
        });
    },
    [openViewer],
  );

  const refetchMessages = messages.refetch;
  const onRetryLoad = useCallback(() => void refetchMessages(), [refetchMessages]);

  const onModelChange = useCallback(
    (next: string) => {
      // Persist as the session default (best-effort; per-turn override still set).
      updateSessionMutate({ sessionId, body: { model: next } });
    },
    [sessionId, updateSessionMutate],
  );

  const streaming = live?.phase === 'streaming' || live?.phase === 'idle' || stream.stopping;
  const busy = send.isPending || streaming === true;

  // Bash-style composer recall (spec 0006 AC-5): the caller's own previous
  // messages in this conversation, newest first, with consecutive duplicates
  // collapsed (readline convention — research pass) so Up never shows the
  // same entry twice in a row.
  const historyEntries = useMemo(() => {
    const newestFirst = continuedHistory.items
      .filter((m) => m.role === 'user')
      .map((m) => m.content)
      .reverse();
    return newestFirst.filter((entry, i) => i === 0 || entry !== newestFirst[i - 1]);
  }, [continuedHistory.items]);

  const openPanel = useChatStore((s) => s.openPanel);

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <h1 className="sr-only">{sessionQuery.data?.title?.trim() || 'Conversation'}</h1>
      {/* Conversation toolbar (spec 0007): the context meter + panel toggles. */}
      <div className="lc-chat__toolbar">
        <ContextMeter sessionId={sessionId} />
        <SandboxSessionControl sessionId={sessionId} />
        <div className="lc-chat__toolbar-spacer" />
        <button
          type="button"
          className="lc-chat__toolbtn"
          onClick={() => openPanel('context')}
          disabled={checkingHistory || historyDenied || continuedHistory.lostAccess}
          aria-label="Open conversation context"
        >
          <Icon name="list" />
          Context
        </button>
        <button
          type="button"
          className="lc-chat__toolbtn"
          onClick={() => openPanel('artifacts')}
          aria-label="Open conversation artifacts"
        >
          <Icon name="package" />
          Artifacts
        </button>
      </div>
      {forkOrigin && (
        <div className="lc-chat__fork-origin">
          <span>Forked conversation</span>
          <Link to={chatAnswerPath(forkOrigin.session_id, forkOrigin.message_id)}>
            Go to original answer <Icon name="arrow-up-right" />
          </Link>
        </div>
      )}
      <div className="min-h-0 flex-1">
        <ChatThread
          messages={continuedHistory.items}
          models={models}
          isLoading={messages.isLoading || checkingHistory}
          isError={messages.isError && !historyDenied}
          error={routedVisit ? undefined : messages.error}
          onRetryLoad={onRetryLoad}
          live={live}
          onRetryStream={onRetryStream}
          onSendText={onSend}
          onPrefillDraft={onPrefillDraft}
          sendBusy={busy || !model}
          suggestions={followUps}
          onOpenCitation={onOpenCitation}
          onForkAnswer={fork.ask}
          continuedHistory={continuedHistory}
          answerVisitKey={answerVisitKey}
          deniedHistory={
            historyDenied
              ? openingOrigin
                ? 'The original answer is unavailable.'
                : "This chat isn't available."
              : undefined
          }
        />
      </div>
      <ConfirmDialog
        open={Boolean(fork.target)}
        title="Fork from this answer?"
        description={`Create a separate conversation through ${fork.target?.label.toLowerCase() ?? 'this answer'}. The current conversation stays intact.`}
        tone="primary"
        confirmLabel={fork.error?.retry ? 'Retry fork' : 'Create fork'}
        confirmationDisabled={busy || fork.error?.retry === false}
        busy={fork.pending}
        busyLabel="Creating fork…"
        error={fork.error?.message}
        onConfirm={() => {
          if (!busy && fork.error?.retry !== false) void fork.confirm();
        }}
        onCancel={fork.clear}
      />

      <div className="lc-composer-wrap">
        {/* Knowledge-scope state (#581): loading/error are surfaced, never
            silently replaced with a guessed ad-hoc default. */}
        {sessionQuery.isPending && (
          <p role="status" className="lc-composer mb-2 text-center text-xs text-foreground-muted">
            Loading knowledge scope…
          </p>
        )}
        {sessionQuery.isError && (
          <div role="alert" className="lc-composer mb-2 text-center text-xs text-danger">
            Could not load this chat&apos;s knowledge scope.{' '}
            <button type="button" onClick={onRetryScope} className="underline">
              Retry
            </button>
          </div>
        )}
        {sessionQuery.isSuccess && effectiveScope && (
          <p className="lc-composer mb-2 text-center text-xs text-foreground-muted">
            Knowledge scope is set by this assistant&apos;s published version and can&apos;t be
            changed in chat.
          </p>
        )}
        {stream.cancelError && (
          <p role="alert" className="lc-composer mb-2 text-center text-xs text-danger">
            {stream.cancelError}{' '}
            <button type="button" onClick={onStop} className="underline">
              Retry Stop
            </button>
          </p>
        )}
        {stream.stopping && (
          <p role="status" className="text-center text-xs">
            Stopping…
          </p>
        )}
        {send.isError && (
          <p role="alert" className="lc-composer mb-2 text-center text-xs text-danger">
            {rejectedModel(send.error) ? (
              <>
                Message not sent.{' '}
                <button
                  type="button"
                  disabled={!model || busy}
                  className="underline"
                  onClick={onRetryStream}
                >
                  Retry message
                </button>
              </>
            ) : send.error instanceof ApiError ? (
              send.error.displayMessage
            ) : (
              'Could not send message.'
            )}
          </p>
        )}
        {!modelsLoading && !models?.length && (
          <p role="alert" className="lc-composer mb-2 text-center text-xs text-danger">
            No models available.{' '}
            <button type="button" onClick={() => retryModels()} className="underline">
              Retry models
            </button>
          </p>
        )}
        {canChoose && !model && (
          <p role="status" className="lc-composer mb-2 text-center text-xs text-foreground-muted">
            Your saved model is unavailable. Choose a model to continue.{' '}
            <button type="button" className="underline" onClick={() => retryModels()}>
              Refresh models
            </button>
          </p>
        )}
        {updateSession.isError && !rejectedModel(updateSession.error) && (
          <p role="alert" className="lc-composer mb-2 text-center text-xs text-danger">
            Couldn’t save this model. You can still use it in this chat.{' '}
            <button
              type="button"
              disabled={!model}
              onClick={() => onModelChange(model)}
              className="underline"
            >
              Retry saving
            </button>
          </p>
        )}
        <Composer
          models={models ?? EMPTY_MODELS}
          model={model}
          onModelChange={onModelChange}
          busy={busy}
          streaming={streaming === true}
          stopping={stream.stopping}
          onSend={onSend}
          onStop={onStop}
          disabled={checkingHistory || historyDenied || continuedHistory.lostAccess}
          modelDisabled={!canChoose || updateSession.isPending}
          defaultModelId={prefs.data?.default_model_id ?? null}
          onSetDefaultModel={onSetDefaultModel}
          settingDefault={setDefaultPref.isPending}
          modes={modes}
          modeAvailability={availability}
          modesReadOnly
          ghostSuggestion={!busy ? (followUps[0] ?? null) : null}
          historyEntries={historyEntries}
          pinnedDocuments={pinnedDocs}
          onPinDocument={pinDocument}
          onUnpinDocument={unpinDocument}
          initialDraft={initialDraft}
          prefill={draftPrefill}
          onDraftChange={onDraftChange}
        />
      </div>
    </div>
  );
}

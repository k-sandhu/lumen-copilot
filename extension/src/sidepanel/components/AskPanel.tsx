import { useCallback, useEffect, useRef, useState } from 'react';
import { LumenApiError } from '../../shared/authClient';
import { buildDocumentAppUrl, isSafeExternalUrl } from '../../shared/origin';
import { buildPromptWithPageContext } from '../../shared/pageContextFormat';
import type {
  ChatCitation,
  ChatWebCitation,
  ExtensionStateSnapshot,
  ExtractedPageContext,
  PendingSidePanelAction,
} from '../../shared/types';
import type { SidePanelBridge } from '../bridge';
import type { StreamHandle } from '../../shared/apiClient';

interface ChatTurn {
  readonly id: string;
  readonly role: 'user' | 'assistant';
  readonly content: string;
  readonly ephemeralPageHost?: string;
  readonly ephemeralCharCount?: number;
  readonly citations: readonly ChatCitation[];
  readonly webCitations: readonly ChatWebCitation[];
  readonly streaming?: boolean;
  readonly statusText?: string;
  readonly cancelled?: boolean;
}

export interface AskPanelProps {
  readonly state: ExtensionStateSnapshot;
  readonly bridge: SidePanelBridge;
  readonly pendingAction: PendingSidePanelAction | null;
  readonly onPendingActionHandled: () => void;
  readonly onRequireAuth: () => void;
}

export function AskPanel({
  state,
  bridge,
  pendingAction,
  onPendingActionHandled,
  onRequireAuth,
}: AskPanelProps) {
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [turns, setTurns] = useState<ChatTurn[]>([]);
  const [input, setInput] = useState('');
  const [includePageContext, setIncludePageContext] = useState(false);
  const [pageContext, setPageContext] = useState<ExtractedPageContext | null>(null);
  const [extracting, setExtracting] = useState(false);
  const [contextError, setContextError] = useState<string | null>(null);
  const [chatError, setChatError] = useState<string | null>(null);
  const [activeStreamId, setActiveStreamId] = useState<string | null>(null);
  const [isSending, setIsSending] = useState(false);

  const streamHandleRef = useRef<StreamHandle | null>(null);
  const policyAllowsCapture = state.policy.pageContextCaptureAllowed;

  useEffect(() => {
    if (!policyAllowsCapture) {
      setIncludePageContext(false);
      setPageContext(null);
    }
  }, [policyAllowsCapture]);

  useEffect(() => {
    return () => {
      streamHandleRef.current?.close();
    };
  }, []);

  const capturePageContext = useCallback(async (): Promise<ExtractedPageContext | null> => {
    if (!policyAllowsCapture) {
      setContextError(
        state.policy.pageContextDisabledReason ??
          'Page context capture is disabled by administrator policy.',
      );
      return null;
    }
    setExtracting(true);
    setContextError(null);
    try {
      const captured = await bridge.extractActivePage();
      setPageContext(captured);
      return captured;
    } catch (error) {
      const msg =
        error instanceof Error ? error.message : 'Unable to capture active page context.';
      setContextError(msg);
      setPageContext(null);
      return null;
    } finally {
      setExtracting(false);
    }
  }, [bridge, policyAllowsCapture, state.policy.pageContextDisabledReason]);

  const handleTogglePageContext = async (checked: boolean) => {
    if (!policyAllowsCapture) {
      return;
    }
    setIncludePageContext(checked);
    setContextError(null);
    if (checked) {
      const captured = await capturePageContext();
      if (!captured) {
        setIncludePageContext(false);
      }
    } else {
      setPageContext(null);
    }
  };

  const sendPrompt = useCallback(
    async (rawQuery: string, forceIncludeContext?: boolean) => {
      const trimmed = rawQuery.trim();
      if (!trimmed || isSending) {
        return;
      }
      if (!state.serverConfig || !state.authenticated) {
        onRequireAuth();
        return;
      }

      const config = state.serverConfig;
      const wantsContext =
        policyAllowsCapture && (forceIncludeContext ?? includePageContext);

      setChatError(null);
      setIsSending(true);

      let attachedContext: ExtractedPageContext | null = null;
      if (wantsContext) {
        attachedContext = pageContext ?? (await capturePageContext());
      }

      const userTurnId = `user-${Date.now()}`;
      const assistantTurnId = `asst-${Date.now()}`;
      setTurns((prev) => [
        ...prev,
        {
          id: userTurnId,
          role: 'user',
          content: trimmed,
          ephemeralPageHost: attachedContext?.host,
          ephemeralCharCount: attachedContext?.charCount,
          citations: [],
          webCitations: [],
        },
        {
          id: assistantTurnId,
          role: 'assistant',
          content: '',
          citations: [],
          webCitations: [],
          streaming: true,
          statusText: 'Searching enterprise corpus…',
        },
      ]);
      setInput('');

      try {
        let activeSessionId = sessionId;
        if (!activeSessionId) {
          const created = await bridge.createChatSession(config, trimmed.slice(0, 80));
          activeSessionId = created.id;
          setSessionId(created.id);
        }

        const wireContent = buildPromptWithPageContext(trimmed, attachedContext);
        const sent = await bridge.sendMessage(config, activeSessionId, wireContent);
        setActiveStreamId(sent.stream_id);

        streamHandleRef.current?.close();
        streamHandleRef.current = await bridge.subscribeToChatStream(config, sent.stream_id, {
          onDelta(text) {
            setTurns((prev) =>
              prev.map((turn) =>
                turn.id === assistantTurnId
                  ? { ...turn, content: turn.content + text, statusText: undefined }
                  : turn,
              ),
            );
          },
          onCitation(citation) {
            setTurns((prev) =>
              prev.map((turn) =>
                turn.id === assistantTurnId
                  ? {
                      ...turn,
                      citations: turn.citations.some((c) => c.id === citation.id)
                        ? turn.citations
                        : [...turn.citations, citation],
                    }
                  : turn,
              ),
            );
          },
          onWebCitation(citation) {
            setTurns((prev) =>
              prev.map((turn) =>
                turn.id === assistantTurnId
                  ? {
                      ...turn,
                      webCitations: turn.webCitations.some((c) => c.id === citation.id)
                        ? turn.webCitations
                        : [...turn.webCitations, citation],
                    }
                  : turn,
              ),
            );
          },
          onRetract() {
            setTurns((prev) =>
              prev.map((turn) =>
                turn.id === assistantTurnId
                  ? { ...turn, content: '', citations: [], webCitations: [] }
                  : turn,
              ),
            );
          },
          onStatus(statusText) {
            setTurns((prev) =>
              prev.map((turn) =>
                turn.id === assistantTurnId ? { ...turn, statusText } : turn,
              ),
            );
          },
          onDone() {
            setTurns((prev) =>
              prev.map((turn) =>
                turn.id === assistantTurnId
                  ? { ...turn, streaming: false, statusText: undefined }
                  : turn,
              ),
            );
            setActiveStreamId(null);
            setIsSending(false);
          },
          onCancelled() {
            setTurns((prev) =>
              prev.map((turn) =>
                turn.id === assistantTurnId
                  ? { ...turn, streaming: false, cancelled: true, statusText: undefined }
                  : turn,
              ),
            );
            setActiveStreamId(null);
            setIsSending(false);
          },
          onError(error) {
            setChatError(error.message);
            setTurns((prev) =>
              prev.map((turn) =>
                turn.id === assistantTurnId
                  ? { ...turn, streaming: false, statusText: undefined }
                  : turn,
              ),
            );
            setActiveStreamId(null);
            setIsSending(false);
          },
        });
      } catch (error) {
        const apiError = error instanceof LumenApiError ? error : null;
        if (apiError?.status === 401) {
          onRequireAuth();
        }
        setChatError(error instanceof Error ? error.message : 'Failed to send message.');
        setTurns((prev) => prev.filter((turn) => turn.id !== assistantTurnId));
        setActiveStreamId(null);
        setIsSending(false);
      }
    },
    [
      bridge,
      capturePageContext,
      includePageContext,
      isSending,
      onRequireAuth,
      pageContext,
      policyAllowsCapture,
      sessionId,
      state.authenticated,
      state.serverConfig,
    ],
  );

  useEffect(() => {
    if (!pendingAction) {
      return;
    }
    setInput(pendingAction.prompt);
    if (pendingAction.includePageContext && policyAllowsCapture) {
      setIncludePageContext(true);
      void capturePageContext();
    }
    onPendingActionHandled();
  }, [capturePageContext, onPendingActionHandled, pendingAction, policyAllowsCapture]);

  const handleStopStream = async () => {
    if (!activeStreamId || !state.serverConfig) {
      return;
    }
    streamHandleRef.current?.close();
    try {
      await bridge.cancelStream(state.serverConfig, activeStreamId);
    } catch {
      // Ignore cancel errors if stream already completed
    } finally {
      setActiveStreamId(null);
      setIsSending(false);
      setTurns((prev) =>
        prev.map((turn) =>
          turn.streaming ? { ...turn, streaming: false, cancelled: true } : turn,
        ),
      );
    }
  };

  const handleNewChat = () => {
    streamHandleRef.current?.close();
    setSessionId(null);
    setTurns([]);
    setChatError(null);
    setActiveStreamId(null);
    setIsSending(false);
  };

  const handleOpenCorpusCitation = (citation: ChatCitation) => {
    if (!state.serverConfig) {
      return;
    }
    const url = buildDocumentAppUrl(state.serverConfig.serverOrigin, citation.documentId);
    if (url) {
      bridge.openExternalUrl(url);
    }
  };

  const handleOpenWebCitation = (citation: ChatWebCitation) => {
    if (isSafeExternalUrl(citation.url)) {
      bridge.openExternalUrl(citation.url);
    }
  };

  return (
    <div className="sp-panel" role="tabpanel" id="panel-ask" aria-labelledby="tab-ask">
      <div className="sp-context-bar">
        <div className="sp-row">
          <label
            className={`sp-checkbox ${!policyAllowsCapture ? 'sp-checkbox--disabled' : ''}`}
          >
            <input
              type="checkbox"
              checked={includePageContext && policyAllowsCapture}
              disabled={!policyAllowsCapture || extracting}
              onChange={(e) => void handleTogglePageContext(e.target.checked)}
            />
            <span>Include current page context</span>
          </label>
          <span className="sp-pill sp-pill--ephemeral">Ephemeral</span>
        </div>

        {!policyAllowsCapture && (
          <div className="sp-muted" role="status">
            {state.policy.pageContextDisabledReason ??
              'Disabled by tenant administrator policy.'}
          </div>
        )}

        {includePageContext && pageContext && (
          <div className="sp-context-meta">
            <span className="tnum">
              Active tab: <strong>{pageContext.host}</strong> · {pageContext.charCount} chars
              {pageContext.truncated ? ' (truncated)' : ''}
              {pageContext.redactedCount > 0
                ? ` · ${pageContext.redactedCount} secret(s) scrubbed`
                : ''}
            </span>
            <button
              type="button"
              className="sp-btn sp-btn--sm"
              onClick={() => void capturePageContext()}
              disabled={extracting}
            >
              {extracting ? 'Reading…' : 'Refresh'}
            </button>
          </div>
        )}

        {contextError && (
          <div className="sp-alert sp-alert--warn" role="alert">
            {contextError}
          </div>
        )}
      </div>

      <div className="sp-scroll" aria-live="polite">
        {turns.length === 0 ? (
          <div className="sp-card sp-card--muted">
            <div className="sp-section-title">Ask Lumen Copilot</div>
            <p className="sp-muted" style={{ margin: '0 0 10px 0' }}>
              Answers are grounded in your permitted enterprise sources with inline citations.
              Enable active-page context above to include visible text from this tab as ephemeral
              context.
            </p>
            <div className="sp-row sp-row--start">
              <button
                type="button"
                className="sp-btn sp-btn--sm"
                disabled={!policyAllowsCapture || isSending}
                onClick={() =>
                  void sendPrompt(
                    'Summarize this page and connect it to relevant internal documents.',
                    true,
                  )
                }
              >
                Summarize this page
              </button>
              <button
                type="button"
                className="sp-btn sp-btn--sm"
                disabled={isSending}
                onClick={() => setInput('What do our internal docs say about ')}
              >
                Check company policy
              </button>
            </div>
          </div>
        ) : (
          turns.map((turn) => (
            <article
              key={turn.id}
              className={`sp-msg sp-msg--${turn.role}`}
              aria-label={turn.role === 'user' ? 'Your question' : 'Lumen answer'}
            >
              <div className="sp-msg-role">
                <span>{turn.role === 'user' ? 'You' : 'Lumen'}</span>
                {turn.ephemeralPageHost && (
                  <span className="sp-pill sp-pill--ephemeral tnum">
                    Ephemeral page: {turn.ephemeralPageHost}
                  </span>
                )}
                {turn.streaming && <span className="sp-muted">Streaming…</span>}
                {turn.cancelled && <span className="sp-pill sp-pill--warn">Stopped</span>}
              </div>

              {turn.statusText && !turn.content && (
                <div className="sp-muted">{turn.statusText}</div>
              )}

              {turn.content && <div className="sp-msg-body">{turn.content}</div>}

              {(turn.citations.length > 0 || turn.webCitations.length > 0) && (
                <div className="sp-citations" aria-label="Citations">
                  {turn.citations.map((citation, idx) => (
                    <button
                      key={citation.id}
                      type="button"
                      className="sp-citation-btn"
                      title={citation.snippet}
                      onClick={() => handleOpenCorpusCitation(citation)}
                    >
                      <span className="sp-citation-handle">
                        {citation.handle ?? `S${idx + 1}`}
                      </span>
                      <span className="sp-citation-label">{citation.documentName}</span>
                    </button>
                  ))}
                  {turn.webCitations.map((citation) => (
                    <button
                      key={citation.id}
                      type="button"
                      className="sp-citation-btn"
                      title={citation.snippet}
                      onClick={() => handleOpenWebCitation(citation)}
                    >
                      <span className="sp-citation-handle">{citation.handle}</span>
                      <span className="sp-citation-label">{citation.title}</span>
                    </button>
                  ))}
                </div>
              )}
            </article>
          ))
        )}

        {chatError && (
          <div className="sp-alert sp-alert--danger" role="alert">
            {chatError}
          </div>
        )}
      </div>

      <form
        className="sp-composer"
        onSubmit={(e) => {
          e.preventDefault();
          void sendPrompt(input);
        }}
      >
        <label htmlFor="lumen-ask-input" className="sp-label" style={{ marginBottom: 0 }}>
          Question
        </label>
        <textarea
          id="lumen-ask-input"
          className="sp-textarea"
          placeholder={
            includePageContext
              ? 'Ask about this page + company knowledge…'
              : 'Ask your enterprise knowledge base…'
          }
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault();
              void sendPrompt(input);
            }
          }}
        />
        <div className="sp-row">
          <button
            type="button"
            className="sp-btn sp-btn--sm"
            onClick={handleNewChat}
            disabled={turns.length === 0 && !sessionId}
          >
            New chat
          </button>
          <div className="sp-row">
            {activeStreamId ? (
              <button
                type="button"
                className="sp-btn sp-btn--danger sp-btn--sm"
                onClick={() => void handleStopStream()}
              >
                Stop
              </button>
            ) : (
              <button
                type="submit"
                className="sp-btn sp-btn--primary"
                disabled={isSending || input.trim().length === 0}
              >
                Ask Lumen
              </button>
            )}
          </div>
        </div>
      </form>
    </div>
  );
}

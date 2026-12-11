/**
 * Chat UI state (Zustand) — ONLY genuine client-side state (frontend/AGENTS.md).
 * Server data (sessions, messages, models) lives in TanStack Query and is NEVER
 * mirrored here. This holds: which session is open, the in-flight answer stream
 * id, the per-turn model override, the citation viewer target, and the unsent
 * composer draft per session (#381).
 *
 * Only the drafts are persisted — to principal-scoped sessionStorage, so a typed
 * question survives in-app navigation AND a reload, but is wiped on logout or a
 * principal switch (`lib/principalScopedState`) and never outlives the tab.
 */
import { create } from 'zustand';
import { createJSONStorage, persist } from 'zustand/middleware';
import {
  principalScopedSessionStorage,
  registerPrincipalScopedReset,
} from '@/lib/principalScopedState';

/** The (principal-scoped) sessionStorage name the drafts persist under. */
export const CHAT_DRAFTS_STORAGE_KEY = 'chat-drafts';

/**
 * What the citation viewer is currently showing (AC-2 click-through). It carries
 * only what the chat/citation wire actually provides about the source (its id,
 * name, cited span, and optional player-relative media time/speaker). It
 * deliberately holds no freshness/last-indexed label: neither a media offset nor
 * the answer/message time says when the source was indexed, so the viewer never
 * presents either as indexing provenance (#120 GUARD).
 */
export interface DocumentViewerTarget {
  kind: 'document';
  id: string;
  handle?: string | null;
  documentId: string;
  documentName: string;
  charStart: number;
  charEnd: number;
  snippet: string;
  timeStartMs?: number;
  timeEndMs?: number;
  transcriptSegmentId?: string;
  speakerId?: string;
  speakerName?: string;
}

/** Public web source target; deliberately carries no corpus document identity. */
export interface WebViewerTarget {
  kind: 'web';
  id: string;
  handle: string;
  url: string;
  webTitle: string;
  snippet: string;
}

export type ViewerTarget = DocumentViewerTarget | WebViewerTarget;

interface ChatUiState {
  /** The open session, or null when none is selected (empty state). */
  activeSessionId: string | null;
  /** The answer stream currently being consumed, or null when idle. */
  activeStreamId: string | null;
  /** Per-turn model override (picker); null = use the session default. */
  pendingModel: string | null;
  /** The citation the viewer pane is opened on, or null when closed. */
  viewer: ViewerTarget | null;
  /**
   * The open side panel (spec 0007 #432): the conversation's context summary
   * or its artifacts viewer. Mutually exclusive with the citation viewer (one
   * aside slot); null when closed.
   */
  panel: 'context' | 'artifacts' | null;
  /**
   * Unsent composer text per session id (#381). Absent ⇒ empty. Cleared when the
   * draft is sent (the composer empties) or the session is deleted.
   */
  drafts: Readonly<Record<string, string>>;

  /**
   * Open a session. Its knowledge scope is NOT client state (#581): the
   * session query hydrates `effective_scope` from the server's pinned
   * assistant version, so nothing is seeded here from an assistant's head.
   */
  openSession: (sessionId: string) => void;
  closeSession: () => void;
  startStream: (streamId: string) => void;
  endStream: () => void;
  setPendingModel: (model: string | null) => void;
  openViewer: (target: ViewerTarget) => void;
  closeViewer: () => void;
  openPanel: (panel: 'context' | 'artifacts') => void;
  closePanel: () => void;
  /** Record a session's unsent composer text; `''` removes it. */
  setDraft: (sessionId: string, text: string) => void;
  /** Drop a session's draft (e.g. the session was deleted). */
  clearDraft: (sessionId: string) => void;
}

type PersistedDrafts = Pick<ChatUiState, 'drafts'>;

function withoutKey(drafts: Readonly<Record<string, string>>, key: string) {
  if (!(key in drafts)) return drafts;
  const next = { ...drafts };
  delete next[key];
  return next;
}

/** Accept only a plain `{ [sessionId]: string }` from storage; anything else ⇒ `{}`. */
function sanitizeDrafts(value: unknown): Record<string, string> {
  if (typeof value !== 'object' || value === null) return {};
  const drafts = (value as { drafts?: unknown }).drafts;
  if (typeof drafts !== 'object' || drafts === null || Array.isArray(drafts)) return {};
  const clean: Record<string, string> = {};
  for (const [id, text] of Object.entries(drafts)) {
    if (typeof text === 'string' && text !== '') clean[id] = text;
  }
  return clean;
}

export const useChatStore = create<ChatUiState>()(
  persist<ChatUiState, [], [], PersistedDrafts>(
    (set) => ({
      activeSessionId: null,
      activeStreamId: null,
      pendingModel: null,
      viewer: null,
      panel: null,
      drafts: {},

      // Opening a session ends any in-flight stream and clears the viewer.
      openSession: (sessionId) =>
        set({
          activeSessionId: sessionId,
          activeStreamId: null,
          viewer: null,
          panel: null,
        }),
      closeSession: () =>
        set({
          activeSessionId: null,
          activeStreamId: null,
          viewer: null,
          panel: null,
        }),
      startStream: (streamId) => set({ activeStreamId: streamId }),
      endStream: () => set({ activeStreamId: null }),
      setPendingModel: (model) => set({ pendingModel: model }),
      // Viewer and panel share the single aside slot — opening one closes the other.
      openViewer: (target) => set({ viewer: target, panel: null }),
      closeViewer: () => set({ viewer: null }),
      openPanel: (panel) => set({ panel, viewer: null }),
      closePanel: () => set({ panel: null }),
      setDraft: (sessionId, text) =>
        set((state) =>
          text === ''
            ? { drafts: withoutKey(state.drafts, sessionId) }
            : state.drafts[sessionId] === text
              ? state
              : { drafts: { ...state.drafts, [sessionId]: text } },
        ),
      clearDraft: (sessionId) => set((state) => ({ drafts: withoutKey(state.drafts, sessionId) })),
    }),
    {
      name: CHAT_DRAFTS_STORAGE_KEY,
      storage: createJSONStorage(() => principalScopedSessionStorage()),
      partialize: (state) => ({ drafts: state.drafts }),
      merge: (persisted, current) => ({ ...current, drafts: sanitizeDrafts(persisted) }),
    },
  ),
);

// A principal transition (logout / switch user) wipes every draft in memory;
// the shared reset then removes the persisted copy (#381).
registerPrincipalScopedReset(() => useChatStore.setState({ drafts: {} }));

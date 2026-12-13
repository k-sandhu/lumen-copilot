/**
 * The chat session URL (#380): the open conversation lives at
 * `/c/:sessionId`, so a reload, bookmark, or shared link reopens it. `/chat` is the
 * chat workspace with no conversation in the URL (it restores the last open
 * one, else the empty state).
 *
 * Kept router-agnostic: `ChatView` takes a {@link SessionRoute} from its route
 * element (`routes/App.tsx`) instead of calling router hooks itself, so the
 * view still renders outside a router (component tests).
 */

/** The Assistant workspace and the route pattern for one conversation. */
export const CHAT_WORKSPACE_PATH = '/chat';
export const CHAT_SESSION_ROUTE = '/c/:sessionId';

/** The URL of one conversation. */
export function chatSessionPath(sessionId: string): string {
  return `/c/${encodeURIComponent(sessionId)}`;
}

export function chatAnswerPath(sessionId: string, messageId: string): string {
  return `${chatSessionPath(sessionId)}?answer=${encodeURIComponent(messageId)}`;
}

/** The URL ↔ open-session binding a route element hands to `ChatView`. */
export interface SessionRoute {
  /** The session id in the URL, or null at `/chat`. */
  sessionId: string | null;
  /** Exact persisted answer requested by a conversation-origin link. */
  answerId?: string;
  /** One focus action per history entry, including same-session navigation. */
  visitKey?: string;
  /** Go to a conversation's URL (`null` → `/chat`). */
  navigate: (sessionId: string | null, options?: { replace?: boolean; answerId?: string }) => void;
}

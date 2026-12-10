/**
 * The chat session URL (#380): the open conversation lives at
 * `/c/:sessionId`, so a reload, bookmark, or shared link reopens it. `/` is the
 * chat workspace with no conversation in the URL (it restores the last open
 * one, else the empty state).
 *
 * Kept router-agnostic: `ChatView` takes a {@link SessionRoute} from its route
 * element (`routes/App.tsx`) instead of calling router hooks itself, so the
 * view still renders outside a router (component tests).
 */

/** The route pattern the chat feature contributes for one conversation. */
export const CHAT_SESSION_ROUTE = '/c/:sessionId';

/** The URL of one conversation. */
export function chatSessionPath(sessionId: string): string {
  return `/c/${encodeURIComponent(sessionId)}`;
}

/** The URL ↔ open-session binding a route element hands to `ChatView`. */
export interface SessionRoute {
  /** The session id in the URL, or null at `/`. */
  sessionId: string | null;
  /** Go to a conversation's URL (`null` → `/`). */
  navigate: (sessionId: string | null, options?: { replace?: boolean }) => void;
}

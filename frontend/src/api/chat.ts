/**
 * Typed chat calls — part of the api/ boundary (ADR-0004). The ONLY place the
 * SPA performs chat HTTP. Conforms to the frozen contract (contracts/openapi.yaml
 * §chat). The assistant answer itself rides the WebSocket envelope stream
 * (api/ws.ts + features/chat); these are the REST request/response calls:
 *
 *   GET    /chat/sessions                     → ChatSessionList (history sidebar)
 *   POST   /chat/sessions                     → ChatSession      (new chat)
 *   GET    /chat/sessions/{id}                → ChatSession
 *   PATCH  /chat/sessions/{id}                → ChatSession       (rename / model)
 *   DELETE /chat/sessions/{id}                → 204               (delete)
 *   GET    /chat/sessions/{id}/messages       → MessageList       (reload history)
 *   POST   /chat/sessions/{id}/messages       → SendMessageResponse (+ stream_id)
 *
 * Tenancy/permission (spec 0004): every resource is implicitly scoped to the
 * caller's tenant + ownership; a cross-tenant / not-permitted id returns 404
 * (INV-1/INV-2), surfaced as an ApiError the caller branches on.
 */
import { request } from './client';
import type {
  CancelStreamResponse,
  ChatMessageSearchResult,
  ChatSession,
  ChatSessionCreate,
  ChatSessionList,
  ChatSessionUpdate,
  MessageList,
  SendMessageRequest,
  SessionUsage,
  SendMessageResponse,
  SandboxSession,
} from './types';

export interface PageParams {
  cursor?: string;
  limit?: number;
}

function pageQuery(params?: PageParams): string {
  if (!params) return '';
  const q = new URLSearchParams();
  if (params.cursor) q.set('cursor', params.cursor);
  if (params.limit !== undefined) q.set('limit', String(params.limit));
  const s = q.toString();
  return s ? `?${s}` : '';
}

/** List the caller's chat sessions (history sidebar). */
export function listChatSessions(
  params?: PageParams,
  signal?: AbortSignal,
): Promise<ChatSessionList> {
  return request<ChatSessionList>(`/chat/sessions${pageQuery(params)}`, {
    cache: 'no-store',
    signal,
  });
}

/** Search the caller's own message bodies (#977). */
export function searchChatMessages(
  query: string,
  params?: { limit?: number; offset?: number },
  signal?: AbortSignal,
): Promise<ChatMessageSearchResult> {
  const q = new URLSearchParams({ q: query });
  if (params?.limit !== undefined) q.set('limit', String(params.limit));
  if (params?.offset !== undefined) q.set('offset', String(params.offset));
  return request<ChatMessageSearchResult>(`/chat/messages/search?${q.toString()}`, {
    cache: 'no-store',
    signal,
  });
}

/** Start a new chat session. */
export function createChatSession(
  body: ChatSessionCreate,
  signal?: AbortSignal,
): Promise<ChatSession> {
  return request<ChatSession>('/chat/sessions', { method: 'POST', json: body, signal });
}

/** Get a chat session by id (404 if not yours / cross-tenant — INV-1/INV-2). */
export function getChatSession(sessionId: string, signal?: AbortSignal): Promise<ChatSession> {
  return request<ChatSession>(`/chat/sessions/${sessionId}`, { signal, cache: 'no-store' });
}

/** Copy the authorized prefix through a persisted answer. This never sends a turn. */
export function forkChatSession(
  sessionId: string,
  messageId: string,
  signal: AbortSignal,
): Promise<ChatSession> {
  return request<ChatSession>(
    `/chat/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/fork`,
    { method: 'POST', cache: 'no-store', signal },
  );
}

/** Rename a session or change its default model. */
export function updateChatSession(
  sessionId: string,
  body: ChatSessionUpdate,
): Promise<ChatSession> {
  return request<ChatSession>(`/chat/sessions/${sessionId}`, { method: 'PATCH', json: body });
}

/** Delete a chat session and its messages. */
export function deleteChatSession(sessionId: string): Promise<void> {
  return request<void>(`/chat/sessions/${sessionId}`, { method: 'DELETE' });
}

/** Inspect the reusable Python environment attached to one visible chat. */
export function getSandboxSession(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SandboxSession> {
  return request<SandboxSession>(`/chat/sessions/${sessionId}/sandbox`, { signal });
}

/** Destroy all mutable state and start a clean sandbox generation. */
export function resetSandboxSession(sessionId: string): Promise<SandboxSession> {
  return request<SandboxSession>(`/chat/sessions/${sessionId}/sandbox/reset`, {
    method: 'POST',
  });
}

/** Close and destroy the chat's reusable sandbox. */
export function closeSandboxSession(sessionId: string): Promise<void> {
  return request<void>(`/chat/sessions/${sessionId}/sandbox`, { method: 'DELETE' });
}

/** Message history for a session (oldest → newest). */
export function listMessages(
  sessionId: string,
  params?: PageParams,
  signal?: AbortSignal,
): Promise<MessageList> {
  return request<MessageList>(`/chat/sessions/${sessionId}/messages${pageQuery(params)}`, {
    signal,
    cache: 'no-store',
  });
}

/**
 * Send a user message. The persisted user message + a `stream_id` come back
 * (202); the caller then subscribes to that id on the WS envelope stream for the
 * assistant answer. `model` overrides the session default for this turn;
 * `collection_ids` scopes retrieval (omitted = all permitted docs);
 * `document_ids` pins retrieval to specific documents (spec 0007 #432).
 */
export function sendMessage(
  sessionId: string,
  body: SendMessageRequest,
): Promise<SendMessageResponse> {
  return request<SendMessageResponse>(`/chat/sessions/${sessionId}/messages`, {
    method: 'POST',
    json: body,
  });
}

/**
 * Cancel an in-flight answer stream (#574, spec 0028). Owner-checked and
 * idempotent server-side: repeated calls and calls after completion are
 * safe no-ops. The producer persists the partial already streamed (marked
 * cancelled) and settles the WS stream with one `cancelled` terminal.
 */
export function cancelChatStream(streamId: string): Promise<CancelStreamResponse> {
  return request<CancelStreamResponse>(`/chat/streams/${streamId}/cancel`, { method: 'POST' });
}

/** Token/context accounting for a session — the context meter (spec 0007 #432). */
export function getSessionUsage(sessionId: string, signal?: AbortSignal): Promise<SessionUsage> {
  return request<SessionUsage>(`/chat/sessions/${sessionId}/usage`, { signal });
}

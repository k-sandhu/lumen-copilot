import { LumenApiError, parseErrorResponse, type FetchLike, type NativeAuthClient } from './authClient';
import type {
  CancelStreamResponse,
  ChatCitation,
  ChatSession,
  ChatWebCitation,
  SearchResponse,
  SendMessageResponse,
  ServerConfig,
  WsEnvelope,
} from './types';

const VALID_ENVELOPE_TYPES = new Set(['start', 'delta', 'event', 'done', 'error', 'cancelled']);

export interface WebSocketLike {
  onopen: ((ev: Event) => unknown) | null;
  onmessage: ((ev: MessageEvent) => unknown) | null;
  onerror: ((ev: Event) => unknown) | null;
  onclose: ((ev: CloseEvent) => unknown) | null;
  close(code?: number, reason?: string): void;
}

export type WebSocketFactory = (url: string) => WebSocketLike;

export function parseWsEnvelope(raw: string): WsEnvelope {
  const parsed: unknown = JSON.parse(raw);
  if (!parsed || typeof parsed !== 'object') {
    throw new Error('WebSocket envelope is not an object');
  }
  const obj = parsed as Record<string, unknown>;
  if (typeof obj.type !== 'string' || !VALID_ENVELOPE_TYPES.has(obj.type)) {
    throw new Error(`Unknown WebSocket envelope type: ${String(obj.type)}`);
  }
  if (typeof obj.streamId !== 'string' || typeof obj.seq !== 'number') {
    throw new Error('WebSocket envelope missing streamId or seq');
  }
  return parsed as WsEnvelope;
}

export function buildChatWsUrl(config: ServerConfig, streamId: string, accessToken: string): string {
  const base = config.wsBaseUrl.replace(/\/+$/, '');
  return `${base}/chat/${encodeURIComponent(streamId)}?access_token=${encodeURIComponent(accessToken)}`;
}

export interface SearchQueryOptions {
  readonly query: string;
  readonly limit?: number;
  readonly source?: string;
  readonly type?: string;
  readonly cursor?: string;
  readonly signal?: AbortSignal;
}

export interface ChatStreamCallbacks {
  readonly onStart?: (data: { sessionId?: string; messageId?: string; model?: string }) => void;
  readonly onDelta?: (text: string) => void;
  readonly onCitation?: (citation: ChatCitation) => void;
  readonly onWebCitation?: (citation: ChatWebCitation) => void;
  readonly onRetract?: () => void;
  readonly onStatus?: (statusText: string) => void;
  readonly onDone?: (data?: Record<string, unknown>) => void;
  readonly onCancelled?: () => void;
  readonly onError?: (error: LumenApiError) => void;
}

export interface StreamHandle {
  close(): void;
}

export interface LumenApiClientOptions {
  readonly config: ServerConfig;
  readonly authClient: NativeAuthClient;
  readonly fetchFn?: FetchLike;
  readonly wsFactory?: WebSocketFactory;
}

/**
 * Typed Lumen Copilot REST + WebSocket client for the Side Panel.
 *
 * - Sends `Authorization: Bearer <jwt>` and `credentials: 'omit'` on every REST call.
 * - Retries once on 401 after single-flight token refresh.
 * - Preserves typed 401/403/404/422 errors without leaking cross-tenant details.
 */
export class LumenApiClient {
  private readonly config: ServerConfig;
  private readonly authClient: NativeAuthClient;
  private readonly fetchFn: FetchLike;
  private readonly wsFactory: WebSocketFactory;

  constructor(options: LumenApiClientOptions) {
    this.config = options.config;
    this.authClient = options.authClient;
    this.fetchFn = options.fetchFn ?? ((input, init) => fetch(input, init));
    this.wsFactory = options.wsFactory ?? ((url) => new WebSocket(url));
  }

  private async requestJson<T>(
    path: string,
    init: {
      method: 'GET' | 'POST' | 'PATCH' | 'DELETE';
      body?: unknown;
      signal?: AbortSignal;
    },
    allowRetry = true,
  ): Promise<T> {
    const token = await this.authClient.getValidAccessToken(this.config);
    const headers: Record<string, string> = {
      Accept: 'application/json',
      Authorization: `Bearer ${token}`,
    };
    if (init.body !== undefined) {
      headers['Content-Type'] = 'application/json';
    }

    const response = await this.fetchFn(`${this.config.apiBaseUrl}${path}`, {
      method: init.method,
      credentials: 'omit',
      headers,
      body: init.body !== undefined ? JSON.stringify(init.body) : undefined,
      signal: init.signal,
    });

    if (response.status === 401 && allowRetry) {
      await this.authClient.refreshSession(this.config);
      return this.requestJson<T>(path, init, false);
    }

    if (!response.ok) {
      throw await parseErrorResponse(response);
    }

    if (response.status === 204) {
      return undefined as T;
    }

    return (await response.json()) as T;
  }

  /** Instant permission-trimmed enterprise corpus search (`GET /api/v1/search`). */
  async search(options: SearchQueryOptions): Promise<SearchResponse> {
    const trimmed = options.query.trim();
    if (!trimmed) {
      throw new LumenApiError('Search query must not be empty.', 422, { code: 'empty_query' });
    }
    const params = new URLSearchParams();
    params.set('q', trimmed);
    params.set('limit', String(options.limit ?? 15));
    if (options.source) {
      params.set('source', options.source);
    }
    if (options.type) {
      params.set('type', options.type);
    }
    if (options.cursor) {
      params.set('cursor', options.cursor);
    }
    return this.requestJson<SearchResponse>(`/search?${params.toString()}`, {
      method: 'GET',
      signal: options.signal,
    });
  }

  /** Create a new Lumen chat session (`POST /api/v1/chat/sessions`). */
  async createChatSession(title?: string, model?: string): Promise<ChatSession> {
    const body: Record<string, unknown> = {};
    if (title) {
      body.title = title.slice(0, 200);
    }
    if (model) {
      body.model = model;
    }
    return this.requestJson<ChatSession>('/chat/sessions', {
      method: 'POST',
      body,
    });
  }

  /** Send a chat turn (`POST /api/v1/chat/sessions/{id}/messages` -> 202 + `stream_id`). */
  async sendMessage(sessionId: string, content: string): Promise<SendMessageResponse> {
    return this.requestJson<SendMessageResponse>(
      `/chat/sessions/${encodeURIComponent(sessionId)}/messages`,
      {
        method: 'POST',
        body: { content },
      },
    );
  }

  /** Request server-side stream cancellation (`POST /api/v1/chat/streams/{stream_id}/cancel`). */
  async cancelStream(streamId: string): Promise<CancelStreamResponse> {
    return this.requestJson<CancelStreamResponse>(
      `/chat/streams/${encodeURIComponent(streamId)}/cancel`,
      {
        method: 'POST',
      },
    );
  }

  /** Subscribe to `/ws/chat/{stream_id}` and dispatch typed Lumen envelopes. */
  async subscribeToChatStream(
    streamId: string,
    callbacks: ChatStreamCallbacks,
  ): Promise<StreamHandle> {
    const token = await this.authClient.getValidAccessToken(this.config);
    const url = buildChatWsUrl(this.config, streamId, token);
    const socket = this.wsFactory(url);
    let settled = false;
    let manuallyClosed = false;

    socket.onmessage = (event) => {
      const raw = typeof event.data === 'string' ? event.data : '';
      let envelope: WsEnvelope;
      try {
        envelope = parseWsEnvelope(raw);
      } catch {
        return;
      }

      switch (envelope.type) {
        case 'start':
          callbacks.onStart?.(envelope.data ?? {});
          break;
        case 'delta':
          if (typeof envelope.data?.text === 'string') {
            callbacks.onDelta?.(envelope.data.text);
          }
          break;
        case 'event':
          this.handleSideBandEvent(envelope.name, envelope.data, callbacks);
          break;
        case 'done':
          settled = true;
          callbacks.onDone?.(envelope.data);
          break;
        case 'cancelled':
          settled = true;
          callbacks.onCancelled?.();
          break;
        case 'error':
          settled = true;
          callbacks.onError?.(
            new LumenApiError(
              envelope.problem.detail || envelope.problem.title || 'Stream error',
              envelope.problem.status || 500,
              { code: envelope.problem.code, detail: envelope.problem.detail },
            ),
          );
          break;
      }
    };

    socket.onerror = () => {
      if (!settled && !manuallyClosed) {
        settled = true;
        callbacks.onError?.(
          new LumenApiError('Lost connection to Lumen answer stream.', 503, {
            code: 'ws_error',
          }),
        );
      }
    };

    socket.onclose = () => {
      if (!settled && !manuallyClosed) {
        settled = true;
        callbacks.onError?.(
          new LumenApiError('Answer stream closed before completion.', 503, {
            code: 'ws_closed',
          }),
        );
      }
    };

    return {
      close() {
        manuallyClosed = true;
        socket.close();
      },
    };
  }

  private handleSideBandEvent(
    name: string,
    data: unknown,
    callbacks: ChatStreamCallbacks,
  ): void {
    if (name === 'citation' && data && typeof data === 'object') {
      callbacks.onCitation?.(data as ChatCitation);
      return;
    }
    if (name === 'web_citation' && data && typeof data === 'object') {
      callbacks.onWebCitation?.(data as ChatWebCitation);
      return;
    }
    if (name === 'answer_retract') {
      callbacks.onRetract?.();
      return;
    }
    if (name === 'step' || name === 'narration') {
      if (typeof data === 'string') {
        callbacks.onStatus?.(data);
      } else if (data && typeof data === 'object') {
        const obj = data as Record<string, unknown>;
        const label =
          (typeof obj.label === 'string' && obj.label) ||
          (typeof obj.message === 'string' && obj.message) ||
          (typeof obj.phase === 'string' && obj.phase);
        if (label) {
          callbacks.onStatus?.(label);
        }
      }
    }
  }
}

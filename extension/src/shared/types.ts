/**
 * Shared wire, policy, storage, and runtime messaging types for the Lumen Copilot
 * Manifest V3 Browser Extension.
 *
 * REST & WebSocket shapes mirror `contracts/openapi.yaml` and
 * `contracts/websocket-envelopes.schema.json` exactly.
 */

export interface ServerConfig {
  readonly serverOrigin: string;
  readonly apiBaseUrl: string;
  readonly wsBaseUrl: string;
  readonly allowLocalDev: boolean;
}

export interface NativeTokenResponse {
  readonly access_token: string;
  readonly refresh_token: string;
  readonly token_type: 'bearer';
  readonly expires_in: number;
  readonly device_id: string;
}

export interface NativeAuthorizeResponse {
  readonly code: string;
  readonly expires_in: number;
  readonly state: string | null;
}

export interface CurrentUser {
  readonly id: string;
  readonly email: string;
  readonly tenant_id: string;
  readonly tenant_name: string;
  readonly roles: readonly string[];
  readonly created_at: string;
  readonly logo_url?: string | null;
  readonly avatar_url?: string | null;
}

export interface AuthSession {
  readonly accessToken: string;
  readonly refreshToken: string;
  readonly expiresAtMs: number;
  readonly deviceId: string;
  readonly serverOrigin: string;
  readonly user: CurrentUser | null;
}

export interface ManagedExtensionPolicy {
  readonly ServerUrl?: string;
  readonly DisablePageContextCapture?: boolean;
  readonly AllowLocalDev?: boolean;
}

export interface TenantExtensionPolicy {
  readonly allowPageContextCapture: boolean;
  readonly reason?: string;
}

export interface EffectiveExtensionPolicy {
  readonly pageContextCaptureAllowed: boolean;
  readonly pageContextDisabledReason: string | null;
  readonly lockedServerOrigin: string | null;
  readonly allowLocalDevAllowed: boolean;
}

export interface MatchSpan {
  readonly start: number;
  readonly end: number;
}

export interface SearchResult {
  readonly id: string;
  readonly title: string;
  readonly snippet: string;
  readonly match_spans: readonly MatchSpan[];
  readonly why_matched: string;
  readonly source: string;
  readonly type: string;
  readonly permission: string;
  readonly last_indexed: string;
  readonly owner?: string | null;
  readonly document_id?: string | null;
  readonly document_kind?: string | null;
  readonly score?: number | null;
}

export interface SearchCitation {
  readonly result_id: string;
  readonly snippet?: string | null;
  readonly char_start?: number | null;
  readonly char_end?: number | null;
}

export interface DirectAnswer {
  readonly text: string;
  readonly citations: readonly SearchCitation[];
}

export interface SearchResponse {
  readonly query: string;
  readonly results: readonly SearchResult[];
  readonly hidden_count: number;
  readonly direct_answer?: DirectAnswer | null;
  readonly next_cursor?: string | null;
}

export interface ChatSession {
  readonly id: string;
  readonly title: string;
  readonly model: string;
  readonly owner_id: string;
  readonly message_count: number;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface ChatCitation {
  readonly id: string;
  readonly handle?: string | null;
  readonly documentId: string;
  readonly documentName: string;
  readonly chunkId: string;
  readonly snippet: string;
  readonly charStart: number;
  readonly charEnd: number;
  readonly score?: number;
}

export interface ChatWebCitation {
  readonly id: string;
  readonly handle: string;
  readonly url: string;
  readonly title: string;
  readonly snippet: string;
}

export interface SendMessageResponse {
  readonly message: {
    readonly id: string;
    readonly session_id: string;
    readonly role: 'user' | 'assistant';
    readonly content: string;
    readonly created_at: string;
  };
  readonly stream_id: string;
}

export interface CancelStreamResponse {
  readonly stream_id: string;
  readonly status: 'cancelled' | 'already_completed';
  readonly terminal: Record<string, unknown>;
}

export interface ProblemDetail {
  readonly title: string;
  readonly status: number;
  readonly detail?: string;
  readonly code?: string;
}

export type WsEnvelope =
  | {
      readonly type: 'start';
      readonly streamId: string;
      readonly seq: number;
      readonly ts?: string;
      readonly data?: {
        readonly sessionId?: string;
        readonly messageId?: string;
        readonly model?: string;
      };
    }
  | {
      readonly type: 'delta';
      readonly streamId: string;
      readonly seq: number;
      readonly ts?: string;
      readonly data: { readonly text: string };
    }
  | {
      readonly type: 'event';
      readonly streamId: string;
      readonly seq: number;
      readonly ts?: string;
      readonly name: string;
      readonly data?: unknown;
    }
  | {
      readonly type: 'done';
      readonly streamId: string;
      readonly seq: number;
      readonly ts?: string;
      readonly data?: Record<string, unknown>;
    }
  | {
      readonly type: 'cancelled';
      readonly streamId: string;
      readonly seq: number;
      readonly ts?: string;
      readonly data: {
        readonly messageId: string;
        readonly finishReason: 'cancelled';
        readonly citationCount: number;
      };
    }
  | {
      readonly type: 'error';
      readonly streamId: string;
      readonly seq: number;
      readonly ts?: string;
      readonly problem: ProblemDetail;
    };

export interface ExtractedPageContext {
  readonly title: string;
  readonly url: string;
  readonly host: string;
  readonly selectedText: string;
  readonly text: string;
  readonly charCount: number;
  readonly truncated: boolean;
  readonly redactedCount: number;
  readonly capturedAt: string;
}

export interface PendingSidePanelAction {
  readonly kind: 'ask-selection' | 'summarize-page';
  readonly prompt: string;
  readonly includePageContext: boolean;
  readonly selectionText?: string;
  readonly createdAt: string;
}

export type ExtensionRuntimeRequest =
  | { readonly type: 'LUMEN_GET_STATE' }
  | { readonly type: 'LUMEN_SET_SERVER'; readonly origin: string; readonly allowLocalDev: boolean }
  | { readonly type: 'LUMEN_START_PKCE_LOGIN' }
  | { readonly type: 'LUMEN_PASSWORD_LOGIN'; readonly email: string; readonly password: string }
  | { readonly type: 'LUMEN_REFRESH_TOKEN' }
  | { readonly type: 'LUMEN_SIGN_OUT'; readonly revokeAllDeviceTokens?: boolean }
  | { readonly type: 'LUMEN_CLEAR_LOCAL_STATE' }
  | { readonly type: 'LUMEN_EXTRACT_ACTIVE_PAGE' }
  | { readonly type: 'LUMEN_CONSUME_PENDING_ACTION' };

export interface ExtensionStateSnapshot {
  readonly serverConfig: ServerConfig | null;
  readonly policy: EffectiveExtensionPolicy;
  readonly authenticated: boolean;
  readonly user: CurrentUser | null;
  readonly deviceId: string;
  readonly accessToken: string | null;
  readonly expiresAtMs: number | null;
}

export type ExtensionRuntimeResponse<T = unknown> =
  | { readonly ok: true; readonly data: T }
  | { readonly ok: false; readonly error: string; readonly status?: number; readonly code?: string };

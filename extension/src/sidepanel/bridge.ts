import {
  LumenApiClient,
  type ChatStreamCallbacks,
  type SearchQueryOptions,
  type StreamHandle,
} from '../shared/apiClient';
import { LumenApiError, NativeAuthClient } from '../shared/authClient';
import { ExtensionStorage } from '../shared/storage';
import type {
  CancelStreamResponse,
  ChatSession,
  ExtensionRuntimeRequest,
  ExtensionRuntimeResponse,
  ExtensionStateSnapshot,
  ExtractedPageContext,
  PendingSidePanelAction,
  SearchResponse,
  SendMessageResponse,
  ServerConfig,
} from '../shared/types';

export interface SidePanelBridge {
  getState(): Promise<ExtensionStateSnapshot>;
  setServer(origin: string, allowLocalDev: boolean): Promise<ExtensionStateSnapshot>;
  probeHealth(config: ServerConfig): Promise<{ ok: boolean; status: number }>;
  startPkceLogin(): Promise<ExtensionStateSnapshot>;
  loginWithPassword(email: string, password: string): Promise<ExtensionStateSnapshot>;
  signOut(): Promise<ExtensionStateSnapshot>;
  clearLocalState(): Promise<ExtensionStateSnapshot>;
  extractActivePage(): Promise<ExtractedPageContext>;
  consumePendingAction(): Promise<PendingSidePanelAction | null>;
  search(config: ServerConfig, options: SearchQueryOptions): Promise<SearchResponse>;
  createChatSession(config: ServerConfig, title?: string): Promise<ChatSession>;
  sendMessage(
    config: ServerConfig,
    sessionId: string,
    content: string,
  ): Promise<SendMessageResponse>;
  cancelStream(config: ServerConfig, streamId: string): Promise<CancelStreamResponse>;
  subscribeToChatStream(
    config: ServerConfig,
    streamId: string,
    callbacks: ChatStreamCallbacks,
  ): Promise<StreamHandle>;
  openExternalUrl(url: string): void;
}

async function sendRuntimeMessage<T>(request: ExtensionRuntimeRequest): Promise<T> {
  if (typeof chrome === 'undefined' || !chrome.runtime?.sendMessage) {
    throw new LumenApiError('Extension runtime messaging is unavailable.', 500, {
      code: 'runtime_unavailable',
    });
  }
  const response = (await chrome.runtime.sendMessage(request)) as
    | ExtensionRuntimeResponse<T>
    | undefined;
  if (!response) {
    throw new LumenApiError('No response from Lumen background worker.', 500, {
      code: 'no_worker_response',
    });
  }
  if (!response.ok) {
    throw new LumenApiError(response.error, response.status ?? 500, { code: response.code });
  }
  return response.data;
}

export function createChromeSidePanelBridge(): SidePanelBridge {
  const storage = new ExtensionStorage();
  const authClient = new NativeAuthClient({ storage });

  const makeApiClient = (config: ServerConfig) =>
    new LumenApiClient({ config, authClient });

  return {
    getState: () => sendRuntimeMessage<ExtensionStateSnapshot>({ type: 'LUMEN_GET_STATE' }),
    setServer: (origin, allowLocalDev) =>
      sendRuntimeMessage<ExtensionStateSnapshot>({
        type: 'LUMEN_SET_SERVER',
        origin,
        allowLocalDev,
      }),
    probeHealth: (config) => authClient.probeHealth(config),
    startPkceLogin: () =>
      sendRuntimeMessage<ExtensionStateSnapshot>({ type: 'LUMEN_START_PKCE_LOGIN' }),
    loginWithPassword: (email, password) =>
      sendRuntimeMessage<ExtensionStateSnapshot>({
        type: 'LUMEN_PASSWORD_LOGIN',
        email,
        password,
      }),
    signOut: () => sendRuntimeMessage<ExtensionStateSnapshot>({ type: 'LUMEN_SIGN_OUT' }),
    clearLocalState: () =>
      sendRuntimeMessage<ExtensionStateSnapshot>({ type: 'LUMEN_CLEAR_LOCAL_STATE' }),
    extractActivePage: () =>
      sendRuntimeMessage<ExtractedPageContext>({ type: 'LUMEN_EXTRACT_ACTIVE_PAGE' }),
    consumePendingAction: () =>
      sendRuntimeMessage<PendingSidePanelAction | null>({
        type: 'LUMEN_CONSUME_PENDING_ACTION',
      }),
    search: (config, options) => makeApiClient(config).search(options),
    createChatSession: (config, title) => makeApiClient(config).createChatSession(title),
    sendMessage: (config, sessionId, content) =>
      makeApiClient(config).sendMessage(sessionId, content),
    cancelStream: (config, streamId) => makeApiClient(config).cancelStream(streamId),
    subscribeToChatStream: (config, streamId, callbacks) =>
      makeApiClient(config).subscribeToChatStream(streamId, callbacks),
    openExternalUrl: (url) => {
      if (typeof chrome !== 'undefined' && chrome.tabs?.create) {
        void chrome.tabs.create({ url });
        return;
      }
      window.open(url, '_blank', 'noopener,noreferrer');
    },
  };
}

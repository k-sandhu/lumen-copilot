import { isExtractableUrl } from '../content/extractorCore';
import { LumenApiError, NativeAuthClient, type WebAuthFlowLauncher } from '../shared/authClient';
import { deriveServerConfig } from '../shared/origin';
import { readManagedPolicy, resolveEffectivePolicy } from '../shared/policy';
import { ExtensionStorage } from '../shared/storage';
import type {
  EffectiveExtensionPolicy,
  ExtensionRuntimeRequest,
  ExtensionRuntimeResponse,
  ExtensionStateSnapshot,
  ExtractedPageContext,
  ManagedExtensionPolicy,
  PendingSidePanelAction,
  ServerConfig,
} from '../shared/types';

export const CONTEXT_MENU_IDS = {
  askSelection: 'lumen-ask-selection',
  summarizePage: 'lumen-summarize-page',
} as const;

export const COMMAND_IDS = {
  summarizeActivePage: 'summarize-active-page',
} as const;

export interface ActiveTabSnapshot {
  readonly id?: number;
  readonly url?: string;
  readonly windowId?: number;
}

export interface BackgroundPlatformAdapter {
  readonly readManagedPolicy: () => Promise<ManagedExtensionPolicy>;
  readonly getRedirectUri: () => string;
  readonly webAuthLauncher: WebAuthFlowLauncher;
  readonly getActiveTab: () => Promise<ActiveTabSnapshot | null>;
  readonly executePageExtractor: (tabId: number) => Promise<ExtractedPageContext>;
  readonly openSidePanel?: (windowId?: number) => Promise<void>;
  readonly requestOriginPermission?: (origin: string) => Promise<boolean>;
}

export interface ServiceWorkerControllerOptions {
  readonly storage: ExtensionStorage;
  readonly authClient: NativeAuthClient;
  readonly platform: BackgroundPlatformAdapter;
}

/**
 * Pure, testable MV3 service worker controller.
 *
 * Owns:
 * - Server URL configuration & enterprise policy enforcement (`chrome.storage.managed`).
 * - PKCE OAuth login, password login (local dev), token refresh, and sign-out.
 * - On-demand active-tab page extraction (strictly policy-gated and URL-checked).
 * - Context menu ("Ask Lumen about selection", "Summarize this page") and shortcut handoff.
 */
export class ServiceWorkerController {
  private readonly storage: ExtensionStorage;
  private readonly authClient: NativeAuthClient;
  private readonly platform: BackgroundPlatformAdapter;

  constructor(options: ServiceWorkerControllerOptions) {
    this.storage = options.storage;
    this.authClient = options.authClient;
    this.platform = options.platform;
  }

  async resolvePolicyAndServer(): Promise<{
    policy: EffectiveExtensionPolicy;
    serverConfig: ServerConfig | null;
  }> {
    const [managed, tenantPolicy, storedConfig] = await Promise.all([
      this.platform.readManagedPolicy(),
      this.storage.getTenantPolicy(),
      this.storage.getServerConfig(),
    ]);

    const policy = resolveEffectivePolicy(managed, tenantPolicy);

    if (policy.lockedServerOrigin) {
      const lockedConfig = deriveServerConfig(policy.lockedServerOrigin, {
        allowLocalDev: policy.allowLocalDevAllowed,
      });
      return { policy, serverConfig: lockedConfig };
    }

    return { policy, serverConfig: storedConfig };
  }

  async getStateSnapshot(): Promise<ExtensionStateSnapshot> {
    const [{ policy, serverConfig }, session, deviceId] = await Promise.all([
      this.resolvePolicyAndServer(),
      this.storage.getAuthSession(),
      this.storage.getOrCreateDeviceId(),
    ]);

    const sessionMatchesServer =
      Boolean(session && serverConfig && session.serverOrigin === serverConfig.serverOrigin);

    return {
      serverConfig,
      policy,
      authenticated: sessionMatchesServer,
      user: sessionMatchesServer ? (session?.user ?? null) : null,
      deviceId,
      accessToken: sessionMatchesServer ? (session?.accessToken ?? null) : null,
      expiresAtMs: sessionMatchesServer ? (session?.expiresAtMs ?? null) : null,
    };
  }

  async handleContextMenuAction(
    menuItemId: string,
    info: { selectionText?: string },
    tab?: ActiveTabSnapshot,
  ): Promise<PendingSidePanelAction | null> {
    const { policy } = await this.resolvePolicyAndServer();
    const allowPageContext = policy.pageContextCaptureAllowed;

    let action: PendingSidePanelAction | null = null;
    if (menuItemId === CONTEXT_MENU_IDS.askSelection) {
      const selected = (info.selectionText ?? '').trim();
      action = {
        kind: 'ask-selection',
        prompt: selected
          ? `Explain and check against company knowledge:\n\n"${selected.slice(0, 1000)}"`
          : 'Explain the selected passage in context of our company knowledge.',
        includePageContext: allowPageContext,
        selectionText: selected || undefined,
        createdAt: new Date().toISOString(),
      };
    } else if (menuItemId === CONTEXT_MENU_IDS.summarizePage) {
      action = {
        kind: 'summarize-page',
        prompt:
          'Summarize this page and highlight any relevant context or policies from our company knowledge base.',
        includePageContext: allowPageContext,
        createdAt: new Date().toISOString(),
      };
    }

    if (action) {
      await this.storage.setPendingAction(action);
      if (this.platform.openSidePanel) {
        await this.platform.openSidePanel(tab?.windowId);
      }
    }

    return action;
  }

  async handleCommand(command: string, tab?: ActiveTabSnapshot): Promise<void> {
    if (command === COMMAND_IDS.summarizeActivePage) {
      await this.handleContextMenuAction(CONTEXT_MENU_IDS.summarizePage, {}, tab);
    }
  }

  async handleMessage(request: ExtensionRuntimeRequest): Promise<ExtensionRuntimeResponse> {
    try {
      switch (request.type) {
        case 'LUMEN_GET_STATE': {
          const snapshot = await this.getStateSnapshot();
          return { ok: true, data: snapshot };
        }

        case 'LUMEN_SET_SERVER': {
          const { policy, serverConfig: prev } = await this.resolvePolicyAndServer();
          if (policy.lockedServerOrigin && request.origin.trim() !== policy.lockedServerOrigin) {
            return {
              ok: false,
              error: `Server URL is locked by enterprise policy to ${policy.lockedServerOrigin}.`,
              status: 403,
              code: 'server_locked',
            };
          }
          if (request.allowLocalDev && !policy.allowLocalDevAllowed) {
            return {
              ok: false,
              error: 'Local development HTTP origins are disabled by enterprise policy.',
              status: 403,
              code: 'local_dev_disabled',
            };
          }

          const nextConfig = deriveServerConfig(request.origin, {
            allowLocalDev: request.allowLocalDev,
          });

          if (this.platform.requestOriginPermission) {
            const granted = await this.platform.requestOriginPermission(nextConfig.serverOrigin);
            if (!granted) {
              return {
                ok: false,
                error: `Host permission was not granted for ${nextConfig.serverOrigin}.`,
                status: 403,
                code: 'origin_permission_denied',
              };
            }
          }

          await this.storage.setServerConfig(nextConfig);
          if (prev && prev.serverOrigin !== nextConfig.serverOrigin) {
            await this.storage.clearAuthSession();
          }
          return { ok: true, data: await this.getStateSnapshot() };
        }

        case 'LUMEN_START_PKCE_LOGIN': {
          const { serverConfig } = await this.resolvePolicyAndServer();
          if (!serverConfig) {
            return {
              ok: false,
              error: 'Configure your Lumen Copilot server URL before signing in.',
              status: 400,
              code: 'server_not_configured',
            };
          }
          const redirectUri = this.platform.getRedirectUri();
          await this.authClient.loginWithPkce(
            serverConfig,
            redirectUri,
            this.platform.webAuthLauncher,
          );
          return { ok: true, data: await this.getStateSnapshot() };
        }

        case 'LUMEN_PASSWORD_LOGIN': {
          const { serverConfig } = await this.resolvePolicyAndServer();
          if (!serverConfig) {
            return {
              ok: false,
              error: 'Configure your Lumen Copilot server URL before signing in.',
              status: 400,
              code: 'server_not_configured',
            };
          }
          await this.authClient.loginWithPassword(serverConfig, request.email, request.password);
          return { ok: true, data: await this.getStateSnapshot() };
        }

        case 'LUMEN_REFRESH_TOKEN': {
          const { serverConfig } = await this.resolvePolicyAndServer();
          if (!serverConfig) {
            return {
              ok: false,
              error: 'No Lumen server configured.',
              status: 400,
              code: 'server_not_configured',
            };
          }
          await this.authClient.refreshSession(serverConfig);
          return { ok: true, data: await this.getStateSnapshot() };
        }

        case 'LUMEN_SIGN_OUT': {
          const { serverConfig } = await this.resolvePolicyAndServer();
          if (serverConfig) {
            await this.authClient.logout(serverConfig, Boolean(request.revokeAllDeviceTokens));
          } else {
            await this.storage.clearAuthSession();
          }
          return { ok: true, data: await this.getStateSnapshot() };
        }

        case 'LUMEN_CLEAR_LOCAL_STATE': {
          await this.storage.clearAll();
          return { ok: true, data: await this.getStateSnapshot() };
        }

        case 'LUMEN_EXTRACT_ACTIVE_PAGE': {
          const { policy } = await this.resolvePolicyAndServer();
          if (!policy.pageContextCaptureAllowed) {
            return {
              ok: false,
              error:
                policy.pageContextDisabledReason ??
                'Page context capture is disabled by administrator policy.',
              status: 403,
              code: 'page_context_disabled',
            };
          }
          const activeTab = await this.platform.getActiveTab();
          if (!activeTab || typeof activeTab.id !== 'number') {
            return {
              ok: false,
              error: 'No active browser tab is available.',
              status: 404,
              code: 'no_active_tab',
            };
          }
          if (!activeTab.url || !isExtractableUrl(activeTab.url)) {
            return {
              ok: false,
              error:
                'Cannot capture page context on browser internal or restricted pages (only http/https tabs are supported).',
              status: 403,
              code: 'restricted_tab_url',
            };
          }
          const extracted = await this.platform.executePageExtractor(activeTab.id);
          return { ok: true, data: extracted };
        }

        case 'LUMEN_CONSUME_PENDING_ACTION': {
          const action = await this.storage.consumePendingAction();
          return { ok: true, data: action };
        }
      }
    } catch (error) {
      if (error instanceof LumenApiError) {
        return {
          ok: false,
          error: error.message,
          status: error.status,
          code: error.code,
        };
      }
      const message = error instanceof Error ? error.message : 'Unexpected extension error.';
      return { ok: false, error: message };
    }
  }
}

export function createChromePlatformAdapter(): BackgroundPlatformAdapter {
  return {
    readManagedPolicy,
    getRedirectUri: () => {
      if (typeof chrome !== 'undefined' && chrome.identity?.getRedirectURL) {
        return chrome.identity.getRedirectURL('lumen-auth');
      }
      return 'https://extension.invalid/lumen-auth';
    },
    webAuthLauncher: {
      async launch(authUrl: string): Promise<string> {
        if (typeof chrome === 'undefined' || !chrome.identity?.launchWebAuthFlow) {
          throw new LumenApiError(
            'Browser identity flow is unavailable in this environment.',
            501,
            { code: 'identity_unavailable' },
          );
        }
        const callbackUrl = await chrome.identity.launchWebAuthFlow({
          url: authUrl,
          interactive: true,
        });
        if (!callbackUrl) {
          throw new LumenApiError('Sign-in was cancelled before completion.', 401, {
            code: 'auth_cancelled',
          });
        }
        return callbackUrl;
      },
    },
    async getActiveTab(): Promise<ActiveTabSnapshot | null> {
      const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
      const active = tabs[0];
      if (!active) {
        return null;
      }
      return { id: active.id, url: active.url, windowId: active.windowId };
    },
    async executePageExtractor(tabId: number): Promise<ExtractedPageContext> {
      const results = await chrome.scripting.executeScript({
        target: { tabId },
        files: ['pageExtractor.js'],
      });
      const first = results[0]?.result as ExtractedPageContext | undefined;
      if (!first || typeof first.url !== 'string') {
        throw new Error(
          'Unable to capture this tab. Click the Lumen toolbar icon or press Ctrl+Shift+L on the tab to grant one-time page access.',
        );
      }
      return first;
    },
    async openSidePanel(windowId?: number): Promise<void> {
      if (typeof chrome === 'undefined' || !chrome.sidePanel?.open) {
        return;
      }
      if (typeof windowId === 'number') {
        await chrome.sidePanel.open({ windowId });
      }
    },
    async requestOriginPermission(origin: string): Promise<boolean> {
      if (typeof chrome === 'undefined' || !chrome.permissions?.request) {
        return true;
      }
      return chrome.permissions.request({ origins: [`${origin}/*`] });
    },
  };
}

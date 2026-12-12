import { describe, expect, it, vi } from 'vitest';
import { NativeAuthClient } from '../shared/authClient';
import { ExtensionStorage, MemoryStorageBackend } from '../shared/storage';
import type { ExtractedPageContext, ManagedExtensionPolicy } from '../shared/types';
import {
  CONTEXT_MENU_IDS,
  ServiceWorkerController,
  type ActiveTabSnapshot,
  type BackgroundPlatformAdapter,
} from './serviceWorkerCore';

function createFixture(overrides?: {
  managedPolicy?: ManagedExtensionPolicy;
  activeTab?: ActiveTabSnapshot | null;
  extractedPage?: ExtractedPageContext;
  requestOriginPermission?: (origin: string) => Promise<boolean>;
}) {
  const storage = new ExtensionStorage(new MemoryStorageBackend(), new MemoryStorageBackend());
  const authClient = new NativeAuthClient({ storage, fetchFn: vi.fn() });
  const openSidePanel = vi.fn(async () => undefined);
  const executePageExtractor = vi.fn(
    async () =>
      overrides?.extractedPage ?? {
        title: 'Design Spec',
        url: 'https://docs.acme.com/spec',
        host: 'docs.acme.com',
        selectedText: '',
        text: 'Visible readable content.',
        charCount: 25,
        truncated: false,
        redactedCount: 0,
        capturedAt: '2026-12-12T00:00:00Z',
      },
  );

  const platform: BackgroundPlatformAdapter = {
    readManagedPolicy: async () => overrides?.managedPolicy ?? {},
    getRedirectUri: () => 'https://ext-id.chromiumapp.org/lumen-auth',
    webAuthLauncher: { launch: vi.fn() },
    getActiveTab: async () =>
      overrides?.activeTab !== undefined
        ? overrides.activeTab
        : { id: 7, url: 'https://docs.acme.com/spec', windowId: 3 },
    executePageExtractor,
    openSidePanel,
    requestOriginPermission: overrides?.requestOriginPermission ?? (async () => true),
  };

  const controller = new ServiceWorkerController({ storage, authClient, platform });
  return { controller, storage, openSidePanel, executePageExtractor };
}

describe('ServiceWorkerController', () => {
  it('blocks active-page extraction when MDM DisablePageContextCapture is true (AC-N)', async () => {
    const { controller, executePageExtractor } = createFixture({
      managedPolicy: { DisablePageContextCapture: true },
    });

    const res = await controller.handleMessage({ type: 'LUMEN_EXTRACT_ACTIVE_PAGE' });
    expect(res.ok).toBe(false);
    if (!res.ok) {
      expect(res.status).toBe(403);
      expect(res.code).toBe('page_context_disabled');
    }
    expect(executePageExtractor).not.toHaveBeenCalled();
  });

  it('blocks active-page extraction when tenant admin policy disables capture (INV-4/INV-6)', async () => {
    const { controller, storage, executePageExtractor } = createFixture();
    await storage.setTenantPolicy({
      allowPageContextCapture: false,
      reason: 'Tenant DLP prohibits tab capture.',
    });

    const res = await controller.handleMessage({ type: 'LUMEN_EXTRACT_ACTIVE_PAGE' });
    expect(res.ok).toBe(false);
    if (!res.ok) {
      expect(res.status).toBe(403);
      expect(res.error).toContain('Tenant DLP prohibits tab capture.');
    }
    expect(executePageExtractor).not.toHaveBeenCalled();
  });

  it('refuses extraction on restricted browser schemes such as chrome://settings', async () => {
    const { controller, executePageExtractor } = createFixture({
      activeTab: { id: 4, url: 'chrome://settings/passwords', windowId: 1 },
    });

    const res = await controller.handleMessage({ type: 'LUMEN_EXTRACT_ACTIVE_PAGE' });
    expect(res.ok).toBe(false);
    if (!res.ok) {
      expect(res.status).toBe(403);
      expect(res.code).toBe('restricted_tab_url');
    }
    expect(executePageExtractor).not.toHaveBeenCalled();
  });

  it('enforces enterprise locked ServerUrl and blocks switching to arbitrary origins', async () => {
    const { controller } = createFixture({
      managedPolicy: { ServerUrl: 'https://lumen.corp.example' },
    });

    const stateRes = await controller.handleMessage({ type: 'LUMEN_GET_STATE' });
    expect(stateRes.ok).toBe(true);
    if (stateRes.ok) {
      const snap = stateRes.data as { serverConfig: { serverOrigin: string } | null };
      expect(snap.serverConfig?.serverOrigin).toBe('https://lumen.corp.example');
    }

    const changeRes = await controller.handleMessage({
      type: 'LUMEN_SET_SERVER',
      origin: 'https://evil.example',
      allowLocalDev: false,
    });
    expect(changeRes.ok).toBe(false);
    if (!changeRes.ok) {
      expect(changeRes.status).toBe(403);
      expect(changeRes.code).toBe('server_locked');
    }
  });

  it('handles context menus and forces includePageContext=false when policy disables capture', async () => {
    const { controller, openSidePanel } = createFixture({
      managedPolicy: { DisablePageContextCapture: true },
    });

    const action = await controller.handleContextMenuAction(
      CONTEXT_MENU_IDS.askSelection,
      { selectionText: 'Retention period is 7 years' },
      { id: 9, url: 'https://docs.acme.com/policy', windowId: 12 },
    );

    expect(action?.includePageContext).toBe(false);
    expect(action?.prompt).toContain('Retention period is 7 years');
    expect(openSidePanel).toHaveBeenCalledWith(12);

    const consumed = await controller.handleMessage({ type: 'LUMEN_CONSUME_PENDING_ACTION' });
    expect(consumed.ok).toBe(true);
    if (consumed.ok) {
      expect((consumed.data as { kind: string }).kind).toBe('ask-selection');
    }
  });

  it('clears auth session when server origin changes and wipes all state on LUMEN_CLEAR_LOCAL_STATE', async () => {
    const { controller, storage } = createFixture();
    await controller.handleMessage({
      type: 'LUMEN_SET_SERVER',
      origin: 'https://lumen-a.acme.com',
      allowLocalDev: false,
    });
    await storage.setAuthSession({
      accessToken: 'jwt-a',
      refreshToken: 'rt-a',
      expiresAtMs: Date.now() + 60_000,
      deviceId: 'ext-1',
      serverOrigin: 'https://lumen-a.acme.com',
      user: null,
    });

    await controller.handleMessage({
      type: 'LUMEN_SET_SERVER',
      origin: 'https://lumen-b.acme.com',
      allowLocalDev: false,
    });
    expect(await storage.getAuthSession()).toBeNull();

    await controller.handleMessage({ type: 'LUMEN_CLEAR_LOCAL_STATE' });
    expect(await storage.getServerConfig()).toBeNull();
  });
});

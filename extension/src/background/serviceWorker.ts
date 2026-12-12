import { NativeAuthClient } from '../shared/authClient';
import { ExtensionStorage } from '../shared/storage';
import type { ExtensionRuntimeRequest } from '../shared/types';
import {
  CONTEXT_MENU_IDS,
  createChromePlatformAdapter,
  ServiceWorkerController,
} from './serviceWorkerCore';

const storage = new ExtensionStorage();
const authClient = new NativeAuthClient({ storage });
const controller = new ServiceWorkerController({
  storage,
  authClient,
  platform: createChromePlatformAdapter(),
});

function registerContextMenus(): void {
  if (typeof chrome === 'undefined' || !chrome.contextMenus) {
    return;
  }
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: CONTEXT_MENU_IDS.askSelection,
      title: 'Ask Lumen about selection',
      contexts: ['selection'],
    });
    chrome.contextMenus.create({
      id: CONTEXT_MENU_IDS.summarizePage,
      title: 'Summarize this page',
      contexts: ['page'],
    });
  });
}

function configureSidePanelBehavior(): void {
  if (typeof chrome === 'undefined' || !chrome.sidePanel?.setPanelBehavior) {
    return;
  }
  void chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {
    // Ignore on browsers that manage panel behavior externally
  });
}

if (typeof chrome !== 'undefined') {
  chrome.runtime?.onInstalled?.addListener(() => {
    registerContextMenus();
    configureSidePanelBehavior();
  });

  chrome.runtime?.onStartup?.addListener(() => {
    configureSidePanelBehavior();
  });

  chrome.contextMenus?.onClicked?.addListener((info, tab) => {
    void controller.handleContextMenuAction(
      String(info.menuItemId),
      { selectionText: info.selectionText },
      tab ? { id: tab.id, url: tab.url, windowId: tab.windowId } : undefined,
    );
  });

  chrome.commands?.onCommand?.addListener((command, tab) => {
    void controller.handleCommand(
      command,
      tab ? { id: tab.id, url: tab.url, windowId: tab.windowId } : undefined,
    );
  });

  chrome.runtime?.onMessage?.addListener((message, _sender, sendResponse) => {
    if (!message || typeof message !== 'object' || typeof (message as { type?: unknown }).type !== 'string') {
      return false;
    }
    const req = message as ExtensionRuntimeRequest;
    if (!req.type.startsWith('LUMEN_')) {
      return false;
    }
    void controller.handleMessage(req).then(sendResponse);
    return true;
  });
}

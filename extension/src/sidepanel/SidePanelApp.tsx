import React, { useCallback, useEffect, useState } from 'react';
import type { ExtensionStateSnapshot, PendingSidePanelAction } from '../shared/types';
import type { SidePanelBridge } from './bridge';
import { AskPanel } from './components/AskPanel';
import { QuickSearchPanel } from './components/QuickSearchPanel';
import { SettingsPanel } from './components/SettingsPanel';

export type SidePanelTab = 'ask' | 'search' | 'settings';

const TAB_ORDER: readonly SidePanelTab[] = ['ask', 'search', 'settings'];

export interface SidePanelAppProps {
  readonly bridge: SidePanelBridge;
}

export function SidePanelApp({ bridge }: SidePanelAppProps) {
  const [activeTab, setActiveTab] = useState<SidePanelTab>('ask');
  const [state, setState] = useState<ExtensionStateSnapshot | null>(null);
  const [pendingAction, setPendingAction] = useState<PendingSidePanelAction | null>(null);
  const [bootError, setBootError] = useState<string | null>(null);

  const loadState = useCallback(async () => {
    try {
      const [snapshot, action] = await Promise.all([
        bridge.getState(),
        bridge.consumePendingAction(),
      ]);
      setState(snapshot);
      if (action) {
        setPendingAction(action);
        setActiveTab('ask');
      } else if (!snapshot.authenticated || !snapshot.serverConfig) {
        setActiveTab('settings');
      }
      setBootError(null);
    } catch (err) {
      setBootError(err instanceof Error ? err.message : 'Failed to initialize side panel.');
    }
  }, [bridge]);

  useEffect(() => {
    void loadState();
  }, [loadState]);

  const handleTabKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const idx = TAB_ORDER.indexOf(activeTab);
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      const next = TAB_ORDER[(idx + 1) % TAB_ORDER.length];
      if (next) setActiveTab(next);
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      const prev = TAB_ORDER[(idx - 1 + TAB_ORDER.length) % TAB_ORDER.length];
      if (prev) setActiveTab(prev);
    }
  };

  if (bootError) {
    return (
      <div className="sp-shell">
        <div className="sp-scroll">
          <div className="sp-alert sp-alert--danger" role="alert">
            {bootError}
          </div>
          <button type="button" className="sp-btn" onClick={() => void loadState()}>
            Retry
          </button>
        </div>
      </div>
    );
  }

  if (!state) {
    return (
      <div className="sp-shell">
        <div className="sp-empty">Loading Lumen Copilot…</div>
      </div>
    );
  }

  const connectionLabel = state.authenticated
    ? state.user?.tenant_name || state.serverConfig?.serverOrigin || 'Connected'
    : state.serverConfig
      ? 'Not signed in'
      : 'Not configured';

  return (
    <div className="sp-shell">
      <header className="sp-header">
        <div className="sp-brand">
          <span className="sp-mark" aria-hidden="true">
            L
          </span>
          <h1 className="sp-title">Lumen Copilot</h1>
        </div>
        <div className="sp-conn" title={connectionLabel}>
          <span
            className={`sp-dot ${
              state.authenticated ? 'sp-dot--ok' : state.serverConfig ? 'sp-dot--warn' : ''
            }`}
            aria-hidden="true"
          />
          <span>{connectionLabel}</span>
        </div>
      </header>

      <nav
        className="sp-tabs"
        role="tablist"
        aria-label="Lumen Side Panel views"
        onKeyDown={handleTabKeyDown}
      >
        <button
          id="tab-ask"
          type="button"
          role="tab"
          aria-selected={activeTab === 'ask'}
          aria-controls="panel-ask"
          className="sp-tab"
          onClick={() => setActiveTab('ask')}
        >
          Ask Page + Corpus
        </button>
        <button
          id="tab-search"
          type="button"
          role="tab"
          aria-selected={activeTab === 'search'}
          aria-controls="panel-search"
          className="sp-tab"
          onClick={() => setActiveTab('search')}
        >
          Quick Search
        </button>
        <button
          id="tab-settings"
          type="button"
          role="tab"
          aria-selected={activeTab === 'settings'}
          aria-controls="panel-settings"
          className="sp-tab"
          onClick={() => setActiveTab('settings')}
        >
          Settings
        </button>
      </nav>

      <main className="sp-main">
        {activeTab === 'ask' && (
          <AskPanel
            state={state}
            bridge={bridge}
            pendingAction={pendingAction}
            onPendingActionHandled={() => setPendingAction(null)}
            onRequireAuth={() => setActiveTab('settings')}
          />
        )}
        {activeTab === 'search' && (
          <QuickSearchPanel
            state={state}
            bridge={bridge}
            onRequireAuth={() => setActiveTab('settings')}
          />
        )}
        {activeTab === 'settings' && (
          <SettingsPanel state={state} bridge={bridge} onStateChange={setState} />
        )}
      </main>
    </div>
  );
}

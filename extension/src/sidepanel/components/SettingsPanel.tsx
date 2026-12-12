import React, { useEffect, useState } from 'react';
import type { ExtensionStateSnapshot } from '../../shared/types';
import type { SidePanelBridge } from '../bridge';

export interface SettingsPanelProps {
  readonly state: ExtensionStateSnapshot;
  readonly bridge: SidePanelBridge;
  readonly onStateChange: (next: ExtensionStateSnapshot) => void;
}

export function SettingsPanel({ state, bridge, onStateChange }: SettingsPanelProps) {
  const [serverInput, setServerInput] = useState(state.serverConfig?.serverOrigin ?? '');
  const [allowLocalDev, setAllowLocalDev] = useState(state.serverConfig?.allowLocalDev ?? false);
  const [showPasswordLogin, setShowPasswordLogin] = useState(false);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [statusMessage, setStatusMessage] = useState<{
    kind: 'ok' | 'danger';
    text: string;
  } | null>(null);

  useEffect(() => {
    if (state.serverConfig?.serverOrigin) {
      setServerInput(state.serverConfig.serverOrigin);
      setAllowLocalDev(state.serverConfig.allowLocalDev);
    }
  }, [state.serverConfig]);

  const serverLocked = Boolean(state.policy.lockedServerOrigin);

  const handleSaveServer = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setStatusMessage(null);
    try {
      const next = await bridge.setServer(serverInput, allowLocalDev);
      onStateChange(next);
      setStatusMessage({
        kind: 'ok',
        text: `Connected server set to ${next.serverConfig?.serverOrigin ?? serverInput}.`,
      });
    } catch (err) {
      setStatusMessage({
        kind: 'danger',
        text: err instanceof Error ? err.message : 'Invalid server URL.',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleTestConnection = async () => {
    if (!state.serverConfig) {
      setStatusMessage({ kind: 'danger', text: 'Save a server URL first.' });
      return;
    }
    setBusy(true);
    setStatusMessage(null);
    try {
      const result = await bridge.probeHealth(state.serverConfig);
      setStatusMessage(
        result.ok
          ? { kind: 'ok', text: `Server healthy (HTTP ${result.status}).` }
          : { kind: 'danger', text: `Server responded with HTTP ${result.status}.` },
      );
    } catch (err) {
      setStatusMessage({
        kind: 'danger',
        text: err instanceof Error ? err.message : 'Unable to reach Lumen server.',
      });
    } finally {
      setBusy(false);
    }
  };

  const handlePkceSignIn = async () => {
    setBusy(true);
    setStatusMessage(null);
    try {
      const next = await bridge.startPkceLogin();
      onStateChange(next);
      setStatusMessage({
        kind: 'ok',
        text: `Signed in${next.user ? ` as ${next.user.email}` : ''}.`,
      });
    } catch (err) {
      setStatusMessage({
        kind: 'danger',
        text: err instanceof Error ? err.message : 'PKCE sign-in failed.',
      });
    } finally {
      setBusy(false);
    }
  };

  const handlePasswordSignIn = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setStatusMessage(null);
    try {
      const next = await bridge.loginWithPassword(email, password);
      setPassword('');
      onStateChange(next);
      setStatusMessage({
        kind: 'ok',
        text: `Signed in${next.user ? ` as ${next.user.email}` : ''}.`,
      });
    } catch (err) {
      setStatusMessage({
        kind: 'danger',
        text: err instanceof Error ? err.message : 'Sign-in failed.',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleSignOut = async () => {
    setBusy(true);
    setStatusMessage(null);
    try {
      const next = await bridge.signOut();
      onStateChange(next);
      setStatusMessage({ kind: 'ok', text: 'Signed out and revoked extension tokens.' });
    } catch (err) {
      setStatusMessage({
        kind: 'danger',
        text: err instanceof Error ? err.message : 'Sign-out failed.',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleClearLocalState = async () => {
    setBusy(true);
    setStatusMessage(null);
    try {
      const next = await bridge.clearLocalState();
      setServerInput(next.serverConfig?.serverOrigin ?? '');
      onStateChange(next);
      setStatusMessage({ kind: 'ok', text: 'Cleared all local extension storage and tokens.' });
    } catch (err) {
      setStatusMessage({
        kind: 'danger',
        text: err instanceof Error ? err.message : 'Failed to clear local state.',
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="sp-panel"
      role="tabpanel"
      id="panel-settings"
      aria-labelledby="tab-settings"
    >
      <div className="sp-scroll">
        {statusMessage && (
          <div className={`sp-alert sp-alert--${statusMessage.kind}`} role="status">
            {statusMessage.text}
          </div>
        )}

        <section className="sp-card">
          <h2 className="sp-section-title">Lumen Server</h2>
          <form onSubmit={(e) => void handleSaveServer(e)}>
            <div className="sp-field">
              <label htmlFor="lumen-server-url" className="sp-label">
                Server origin (HTTPS required)
              </label>
              <input
                id="lumen-server-url"
                type="url"
                className="sp-input mono"
                placeholder="https://lumen.acme.com"
                value={serverInput}
                disabled={serverLocked || busy}
                onChange={(e) => setServerInput(e.target.value)}
              />
            </div>

            {state.policy.allowLocalDevAllowed && !serverLocked && (
              <div className="sp-field">
                <label className="sp-checkbox">
                  <input
                    type="checkbox"
                    checked={allowLocalDev}
                    disabled={busy}
                    onChange={(e) => setAllowLocalDev(e.target.checked)}
                  />
                  <span>Allow http://localhost loopback (local dev)</span>
                </label>
              </div>
            )}

            {serverLocked && (
              <p className="sp-muted" style={{ margin: '0 0 8px 0' }}>
                Server URL is locked by browser enterprise policy.
              </p>
            )}

            <div className="sp-row sp-row--start">
              {!serverLocked && (
                <button type="submit" className="sp-btn sp-btn--primary" disabled={busy}>
                  Save server
                </button>
              )}
              <button
                type="button"
                className="sp-btn"
                disabled={busy || !state.serverConfig}
                onClick={() => void handleTestConnection()}
              >
                Test connection
              </button>
            </div>
          </form>
        </section>

        <section className="sp-card">
          <h2 className="sp-section-title">Account & Authentication</h2>
          {state.authenticated ? (
            <>
              <div className="sp-field">
                <div style={{ fontWeight: 600 }}>
                  {state.user?.email ?? 'Authenticated user'}
                </div>
                {state.user?.tenant_name && (
                  <div className="sp-muted">Tenant: {state.user.tenant_name}</div>
                )}
                <div className="sp-muted mono" style={{ fontSize: 11 }}>
                  Device: {state.deviceId}
                </div>
              </div>
              <div className="sp-row sp-row--start">
                <button
                  type="button"
                  className="sp-btn"
                  disabled={busy}
                  onClick={() => void handleSignOut()}
                >
                  Sign out
                </button>
                <button
                  type="button"
                  className="sp-btn sp-btn--danger"
                  disabled={busy}
                  onClick={() => void handleClearLocalState()}
                >
                  Clear local state
                </button>
              </div>
            </>
          ) : (
            <>
              <p className="sp-muted" style={{ margin: '0 0 10px 0' }}>
                Authenticate via OAuth2 PKCE (S256). Tokens are isolated to extension storage and
                browser cookies from other tabs are never read.
              </p>
              <div className="sp-row sp-row--start">
                <button
                  type="button"
                  className="sp-btn sp-btn--primary"
                  disabled={busy || !state.serverConfig}
                  onClick={() => void handlePkceSignIn()}
                >
                  Sign in with Browser (PKCE)
                </button>
                <button
                  type="button"
                  className="sp-btn sp-btn--sm"
                  disabled={busy || !state.serverConfig}
                  onClick={() => setShowPasswordLogin((v) => !v)}
                >
                  {showPasswordLogin ? 'Hide password login' : 'Use email & password'}
                </button>
              </div>

              {showPasswordLogin && (
                <>
                  <hr className="sp-divider" />
                  <form onSubmit={(e) => void handlePasswordSignIn(e)}>
                    <div className="sp-field">
                      <label htmlFor="lumen-login-email" className="sp-label">
                        Email
                      </label>
                      <input
                        id="lumen-login-email"
                        type="email"
                        className="sp-input"
                        autoComplete="username"
                        value={email}
                        onChange={(e) => setEmail(e.target.value)}
                        required
                      />
                    </div>
                    <div className="sp-field">
                      <label htmlFor="lumen-login-password" className="sp-label">
                        Password
                      </label>
                      <input
                        id="lumen-login-password"
                        type="password"
                        className="sp-input"
                        autoComplete="current-password"
                        value={password}
                        onChange={(e) => setPassword(e.target.value)}
                        required
                      />
                    </div>
                    <button type="submit" className="sp-btn sp-btn--primary" disabled={busy}>
                      Sign in
                    </button>
                  </form>
                </>
              )}

              <hr className="sp-divider" />
              <button
                type="button"
                className="sp-btn sp-btn--danger sp-btn--sm"
                disabled={busy}
                onClick={() => void handleClearLocalState()}
              >
                Clear local state
              </button>
            </>
          )}
        </section>

        <section className="sp-card sp-card--muted">
          <h2 className="sp-section-title">Security & Policy</h2>
          <div className="sp-row" style={{ marginBottom: 6 }}>
            <span className="sp-muted">Active-page capture</span>
            <span
              className={`sp-pill ${
                state.policy.pageContextCaptureAllowed ? 'sp-pill--ok' : 'sp-pill--warn'
              }`}
            >
              {state.policy.pageContextCaptureAllowed ? 'Opt-in allowed' : 'Disabled by policy'}
            </span>
          </div>
          <div className="sp-row">
            <span className="sp-muted">Background tab scraping</span>
            <span className="sp-pill sp-pill--ok">Never enabled</span>
          </div>
        </section>
      </div>
    </div>
  );
}

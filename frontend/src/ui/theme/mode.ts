/**
 * Appearance MODE axis (ADR-0007 §2): the light / dark / system preference, its
 * persistence, and its `prefers-color-scheme` resolution. The other axes (theme,
 * accent, density) and the single writer that reflects the resolved state onto
 * <html> ([data-theme], [data-mode], and the legacy `.dark` class kept in
 * lock-step for Tailwind dark: variants) live in theme/appearance.ts (#134).
 *
 * Persisted per-device in localStorage under ONE key, `lumen.mode` (#382). The
 * pre-#382 `stores/ui.ts` toggle wrote a second, dueling key (`lumen.theme`) that
 * resolved differently on cold load vs. in-session; it is now read only as a
 * one-time migration fallback and then removed (see retireLegacyModeKey).
 * "system" tracks the OS live via a matchMedia listener.
 *
 * Writing to <html> is owned by theme/appearance.ts (the single writer); the
 * pre-paint copy of that logic lives inline in index.html and is pinned equal to
 * it by appearanceBoot.test.ts.
 */

export type ThemeMode = 'light' | 'dark' | 'system';
export type ResolvedMode = 'light' | 'dark';

/** The default theme identity (Aurora). */
export const THEME_NAME = 'aurora';
const MODE_KEY = 'lumen.mode';
/** Retired pre-#382 light|dark key from stores/ui.ts — migration input only. */
const LEGACY_MODE_KEY = 'lumen.theme';

const DARK_QUERY = '(prefers-color-scheme: dark)';

function canMatchMedia(): boolean {
  return typeof window !== 'undefined' && typeof window.matchMedia === 'function';
}

export function systemPrefersDark(): boolean {
  return canMatchMedia() && window.matchMedia(DARK_QUERY).matches;
}

function isThemeMode(v: string | null): v is ThemeMode {
  return v === 'light' || v === 'dark' || v === 'system';
}

/**
 * The persisted mode preference, defaulting to "system". `lumen.mode` is
 * authoritative; only when it is absent/invalid does a legacy explicit
 * `lumen.theme` (light|dark) stand in, so an old explicit choice is not lost.
 */
export function readStoredMode(): ThemeMode {
  if (typeof localStorage === 'undefined') return 'system';
  const stored = localStorage.getItem(MODE_KEY);
  if (isThemeMode(stored)) return stored;
  const legacy = localStorage.getItem(LEGACY_MODE_KEY);
  if (legacy === 'light' || legacy === 'dark') return legacy;
  return 'system';
}

/**
 * Collapse the retired `lumen.theme` key into `lumen.mode` once (#382): carry a
 * legacy explicit choice over only when `lumen.mode` holds nothing valid, then
 * delete the legacy key so storage has exactly one mode source of truth.
 */
export function retireLegacyModeKey(): void {
  if (typeof localStorage === 'undefined') return;
  if (localStorage.getItem(LEGACY_MODE_KEY) === null) return;
  if (!isThemeMode(localStorage.getItem(MODE_KEY))) storeMode(readStoredMode());
  localStorage.removeItem(LEGACY_MODE_KEY);
}

export function storeMode(mode: ThemeMode): void {
  if (typeof localStorage === 'undefined') return;
  localStorage.setItem(MODE_KEY, mode);
}

/** Collapse the preference to a concrete light|dark, honoring the OS for system. */
export function resolveMode(mode: ThemeMode): ResolvedMode {
  if (mode === 'system') return systemPrefersDark() ? 'dark' : 'light';
  return mode;
}

/**
 * Subscribe to OS color-scheme changes. The callback fires only while the
 * preference is "system" (the caller passes a getter so we always read the
 * current preference). Returns an unsubscribe fn.
 */
export function subscribeToSystem(onChange: () => void): () => void {
  if (!canMatchMedia()) return () => {};
  const mql = window.matchMedia(DARK_QUERY);
  const handler = (): void => onChange();
  // addEventListener is the modern API; older Safari only has addListener.
  if (typeof mql.addEventListener === 'function') {
    mql.addEventListener('change', handler);
    return () => mql.removeEventListener('change', handler);
  }
  mql.addListener(handler);
  return () => mql.removeListener(handler);
}

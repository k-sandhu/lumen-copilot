import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useThemeMode } from './useThemeMode';
import { useAppearance } from './useAppearance';
import { applyStoredAppearance } from './appearance';

function mql(prefersDark: boolean, listeners: Set<() => void>): MediaQueryList {
  return {
    matches: prefersDark,
    media: '(prefers-color-scheme: dark)',
    onchange: null,
    addEventListener: (_: string, cb: () => void) => listeners.add(cb),
    removeEventListener: (_: string, cb: () => void) => listeners.delete(cb),
    addListener: (cb: () => void) => listeners.add(cb),
    removeListener: (cb: () => void) => listeners.delete(cb),
    dispatchEvent: () => false,
  } as unknown as MediaQueryList;
}

/** Stub the OS scheme; `flip` changes it and fires the change event, like a real OS. */
function stubMatchMedia(prefersDark: boolean) {
  const listeners = new Set<() => void>();
  const fn = vi.fn().mockReturnValue(mql(prefersDark, listeners));
  window.matchMedia = fn;
  return {
    flip: (dark: boolean) => {
      fn.mockReturnValue(mql(dark, listeners));
      listeners.forEach((l) => l());
    },
  };
}

/** Simulate a cold boot: the engine reads storage and wires the OS listener. */
function boot(): void {
  applyStoredAppearance();
}

describe('useThemeMode', () => {
  beforeEach(() => {
    localStorage.clear();
    const root = document.documentElement;
    root.removeAttribute('data-theme');
    root.removeAttribute('data-mode');
    root.classList.remove('dark');
  });
  afterEach(() => vi.restoreAllMocks());

  it('reflects the persisted preference applied at boot', () => {
    stubMatchMedia(false);
    localStorage.setItem('lumen.mode', 'dark');
    boot();
    const { result } = renderHook(() => useThemeMode());
    expect(result.current.mode).toBe('dark');
    expect(result.current.resolved).toBe('dark');
    expect(document.documentElement.getAttribute('data-mode')).toBe('dark');
    expect(document.documentElement.classList.contains('dark')).toBe(true);
  });

  it('persists + re-applies when the mode changes', () => {
    stubMatchMedia(false);
    boot();
    const { result } = renderHook(() => useThemeMode());
    act(() => result.current.setMode('light'));
    expect(localStorage.getItem('lumen.mode')).toBe('light');
    expect(document.documentElement.getAttribute('data-mode')).toBe('light');
  });

  it('never clobbers the chosen theme when the mode changes (#382)', () => {
    stubMatchMedia(false);
    localStorage.setItem('lumen.themeName', 'graphite');
    boot();
    const { result } = renderHook(() => useThemeMode());
    act(() => result.current.setMode('dark'));
    expect(document.documentElement.getAttribute('data-theme')).toBe('graphite');
    expect(localStorage.getItem('lumen.themeName')).toBe('graphite');
  });

  it('shares one state with useAppearance — no per-hook drift (#382)', () => {
    stubMatchMedia(false);
    boot();
    const mode = renderHook(() => useThemeMode());
    const appearance = renderHook(() => useAppearance());
    act(() => appearance.result.current.setMode('dark'));
    expect(mode.result.current.mode).toBe('dark');
    expect(mode.result.current.resolved).toBe('dark');
  });

  it('follows the OS live while the preference is "system" — and re-renders (#382)', () => {
    const os = stubMatchMedia(false);
    boot();
    const { result } = renderHook(() => useThemeMode());
    expect(result.current.resolved).toBe('light');
    act(() => os.flip(true));
    // The rendered label must follow <html>, not a stale snapshot.
    expect(document.documentElement.classList.contains('dark')).toBe(true);
    expect(result.current.resolved).toBe('dark');
  });

  it('does not track the OS once an explicit mode is chosen', () => {
    const os = stubMatchMedia(false);
    boot();
    const { result } = renderHook(() => useThemeMode());
    act(() => result.current.setMode('light'));
    act(() => os.flip(true));
    expect(result.current.resolved).toBe('light');
    expect(document.documentElement.getAttribute('data-mode')).toBe('light');
  });
});

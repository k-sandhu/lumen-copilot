/**
 * Issue #382 — the resolved appearance must be a pure function of the persisted
 * setting, applied BEFORE first paint, and identical before and after a reload.
 *
 * index.html carries a tiny blocking inline script (#lumen-appearance-boot) that
 * stamps [data-theme]/[data-mode]/.dark onto <html> before the stylesheet paints
 * (the module bundle is deferred, so without it a dark-mode user sees a light
 * flash). That script cannot import the TS engine, so these tests pin it to the
 * engine: for every persisted state × OS preference, the boot script must
 * produce exactly what `applyStoredAppearance()` produces. The engine stays the
 * single source of truth; the boot script is a provably-equal pre-paint copy.
 */
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { applyStoredAppearance, THEMES } from './appearance';

const here = dirname(fileURLToPath(import.meta.url));
const indexHtml = readFileSync(join(here, '..', '..', '..', 'index.html'), 'utf8');

function bootScriptSource(): string {
  const match = indexHtml.match(/<script id="lumen-appearance-boot">([\s\S]*?)<\/script>/);
  if (!match?.[1]) throw new Error('index.html has no #lumen-appearance-boot inline script');
  return match[1];
}

function stubOs(prefersDark: boolean): void {
  window.matchMedia = vi.fn().mockReturnValue({
    matches: prefersDark,
    media: '(prefers-color-scheme: dark)',
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  } as unknown as MediaQueryList);
}

const root = (): HTMLElement => document.documentElement;

function resetDom(): void {
  root().removeAttribute('data-theme');
  root().removeAttribute('data-mode');
  root().removeAttribute('style');
  root().className = '';
}

interface Snapshot {
  theme: string | null;
  mode: string | null;
  dark: boolean;
}

function snapshot(): Snapshot {
  return {
    theme: root().getAttribute('data-theme'),
    mode: root().getAttribute('data-mode'),
    dark: root().classList.contains('dark'),
  };
}

function runBootScript(): Snapshot {
  resetDom();
  // eslint-disable-next-line @typescript-eslint/no-implied-eval -- executing the shipped inline script verbatim is the point of this test
  new Function(bootScriptSource())();
  return snapshot();
}

function runEngine(): Snapshot {
  resetDom();
  applyStoredAppearance();
  return snapshot();
}

type Stored = Record<string, string>;

function seed(stored: Stored): void {
  localStorage.clear();
  for (const [k, v] of Object.entries(stored)) localStorage.setItem(k, v);
}

beforeEach(() => {
  localStorage.clear();
  resetDom();
});
afterEach(() => vi.restoreAllMocks());

describe('index.html pre-paint appearance boot (#382)', () => {
  it('ships a blocking inline boot script in <head>, before any stylesheet or module', () => {
    const head = indexHtml.slice(0, indexHtml.indexOf('</head>'));
    expect(head).toContain('<script id="lumen-appearance-boot">');
    const boot = head.indexOf('lumen-appearance-boot');
    const firstModule = indexHtml.indexOf('type="module"');
    expect(boot).toBeGreaterThan(-1);
    expect(firstModule === -1 || boot < firstModule).toBe(true);
  });

  const STATES: Array<[string, Stored]> = [
    ['nothing stored', {}],
    ['explicit light', { 'lumen.mode': 'light' }],
    ['explicit dark', { 'lumen.mode': 'dark' }],
    ['system', { 'lumen.mode': 'system' }],
    ['garbage mode', { 'lumen.mode': 'neon' }],
    ['unknown theme', { 'lumen.themeName': 'neon', 'lumen.mode': 'dark' }],
    // The exact state from the #382 report: two dueling mode-ish keys.
    [
      'issue #382 dueling keys',
      { 'lumen.mode': 'system', 'lumen.theme': 'dark', 'lumen.themeName': 'graphite' },
    ],
    ['legacy-only dark', { 'lumen.theme': 'dark' }],
    ['legacy-only light', { 'lumen.theme': 'light' }],
    ['legacy garbage', { 'lumen.theme': 'blue' }],
    ...THEMES.map((t): [string, Stored] => [
      `theme ${t.id}`,
      { 'lumen.themeName': t.id, 'lumen.mode': 'light' },
    ]),
  ];

  for (const [label, stored] of STATES) {
    for (const prefersDark of [false, true]) {
      it(`boot script == engine for ${label} (OS ${prefersDark ? 'dark' : 'light'})`, () => {
        stubOs(prefersDark);
        seed(stored);
        const boot = runBootScript();
        seed(stored);
        const engine = runEngine();
        expect(boot).toEqual(engine);
        // Never a half-applied state: the class and the attribute agree.
        expect(boot.dark).toBe(boot.mode === 'dark');
      });
    }
  }

  it('resolves the #382 state from lumen.mode alone — the legacy key never wins', () => {
    stubOs(false); // OS light
    seed({ 'lumen.mode': 'system', 'lumen.theme': 'dark', 'lumen.themeName': 'graphite' });
    expect(runBootScript()).toEqual({ theme: 'graphite', mode: 'light', dark: false });
  });

  it('is stable across reloads: same storage → same render, boot after boot', () => {
    stubOs(true);
    seed({ 'lumen.mode': 'system', 'lumen.theme': 'light', 'lumen.themeName': 'sunset' });
    const first = runEngine(); // first load (engine also migrates/cleans storage)
    const reload = runBootScript(); // the next cold load's pre-paint result
    const reloadEngine = runEngine();
    expect(reload).toEqual(first);
    expect(reloadEngine).toEqual(first);
    expect(first).toEqual({ theme: 'sunset', mode: 'dark', dark: true });
  });

  it('never throws when storage is unavailable (private mode / blocked storage)', () => {
    stubOs(true);
    const spy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('SecurityError');
    });
    expect(() => runBootScript()).not.toThrow();
    spy.mockRestore();
  });
});

describe('legacy lumen.theme key retirement (#382)', () => {
  it('migrates a legacy-only explicit choice into lumen.mode once, then drops the key', () => {
    stubOs(false);
    seed({ 'lumen.theme': 'dark' });
    expect(runEngine()).toMatchObject({ mode: 'dark', dark: true });
    expect(localStorage.getItem('lumen.mode')).toBe('dark');
    expect(localStorage.getItem('lumen.theme')).toBeNull();
  });

  it('drops the legacy key without consulting it when lumen.mode is already set', () => {
    stubOs(false);
    seed({ 'lumen.mode': 'system', 'lumen.theme': 'dark' });
    expect(runEngine()).toMatchObject({ mode: 'light', dark: false });
    expect(localStorage.getItem('lumen.mode')).toBe('system');
    expect(localStorage.getItem('lumen.theme')).toBeNull();
  });
});

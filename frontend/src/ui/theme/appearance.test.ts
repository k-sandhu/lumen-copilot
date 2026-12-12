/**
 * Appearance engine tests (issue #134) — persistence, defaults, validation, the
 * <html> reflection (theme/mode/accent/density), and the shared store.
 */
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { beforeEach, describe, expect, it } from 'vitest';
import {
  ACCENTS,
  DENSITIES,
  THEMES,
  applyAppearance,
  applyStoredAppearance,
  getAppearance,
  readAppearance,
  setAppearance,
  storeAppearance,
  subscribeAppearance,
} from './appearance';

const root = (): HTMLElement => document.documentElement;

beforeEach(() => {
  localStorage.clear();
  root().removeAttribute('data-theme');
  root().removeAttribute('data-mode');
  root().removeAttribute('style');
  root().className = '';
  applyStoredAppearance(); // reset the shared store to persisted defaults
});

describe('appearance catalog', () => {
  it('offers Pacific alongside the original themes, accents and densities', () => {
    expect(THEMES.map((t) => t.id)).toEqual([
      'aurora',
      'graphite',
      'meridian',
      'indigo',
      'sunset',
      'forest',
      'slate',
      'pacific',
    ]);
    expect(ACCENTS).toHaveLength(7);
    expect(ACCENTS.every((a) => /^\d{1,3} \d{1,3} \d{1,3}$/.test(a.rgb))).toBe(true);
    expect(DENSITIES.map((d) => d.id)).toEqual(['compact', 'cozy', 'comfortable']);
  });
});

describe('persistence', () => {
  it('defaults to aurora / system / cozy with no stored prefs', () => {
    expect(readAppearance()).toMatchObject({
      theme: 'aurora',
      mode: 'system',
      accent: null,
      density: 'cozy',
    });
  });

  it('persists and round-trips every axis', () => {
    storeAppearance({ theme: 'forest', mode: 'dark', accent: '34 197 94', density: 'compact' });
    expect(readAppearance()).toMatchObject({
      theme: 'forest',
      mode: 'dark',
      accent: '34 197 94',
      density: 'compact',
    });
  });

  it('clears the accent key when reset to the theme default', () => {
    storeAppearance({ theme: 'aurora', mode: 'light', accent: '34 197 94', density: 'cozy' });
    storeAppearance({ theme: 'aurora', mode: 'light', accent: null, density: 'cozy' });
    expect(localStorage.getItem('lumen.accent')).toBeNull();
  });

  it('ignores a malformed stored accent and an unknown theme', () => {
    localStorage.setItem('lumen.accent', 'red');
    localStorage.setItem('lumen.themeName', 'neon');
    expect(readAppearance().accent).toBeNull();
    expect(readAppearance().theme).toBe('aurora');
  });
});

describe('applyAppearance reflects onto <html>', () => {
  it('sets theme, mode, the dark class, and the density multipliers', () => {
    applyAppearance({ theme: 'forest', mode: 'dark', accent: null, density: 'comfortable' });
    expect(root().getAttribute('data-theme')).toBe('forest');
    expect(root().getAttribute('data-mode')).toBe('dark');
    expect(root().classList.contains('dark')).toBe(true);
    expect(root().style.getPropertyValue('--fs')).toBe('1.08');
    expect(root().style.getPropertyValue('--space')).toBe('1.28');
    expect(root().style.getPropertyValue('--radius')).toBe('1.1');
  });

  it('overrides --c-accent (a triple, so both layers follow) and clears it on reset', () => {
    applyAppearance({ theme: 'aurora', mode: 'light', accent: '34 197 94', density: 'cozy' });
    expect(root().style.getPropertyValue('--c-accent')).toBe('34 197 94');
    expect(root().style.getPropertyValue('--accent-contrast')).toBe('#ffffff');

    applyAppearance({ theme: 'aurora', mode: 'light', accent: null, density: 'cozy' });
    expect(root().style.getPropertyValue('--c-accent')).toBe('');
    expect(root().style.getPropertyValue('--accent-contrast')).toBe('');
  });
});

describe('shared store', () => {
  it('updates the snapshot, reflects to <html>, and notifies subscribers', () => {
    const seen: string[] = [];
    const unsub = subscribeAppearance(() => seen.push(getAppearance().theme));

    setAppearance({ theme: 'sunset' });

    expect(getAppearance().theme).toBe('sunset');
    expect(root().getAttribute('data-theme')).toBe('sunset');
    expect(seen).toContain('sunset');

    setAppearance({ density: 'compact' });
    expect(getAppearance()).toMatchObject({ theme: 'sunset', density: 'compact' });

    unsub();
  });
});

// ── WCAG AA contrast & 200% root-font zoom regression guards ──────────────
type Rgb = readonly [number, number, number];

function relLum([r, g, b]: Rgb): number {
  const lin = (v: number): number => {
    const c = v / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

function contrastRatio(a: Rgb, b: Rgb): number {
  const [hi, lo] = [relLum(a), relLum(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}

function mixSrgb(a: Rgb, b: Rgb, p: number): Rgb {
  return [a[0] * p + b[0] * (1 - p), a[1] * p + b[1] * (1 - p), a[2] * p + b[2] * (1 - p)];
}

function parseTriple(s: string): Rgb {
  const parts = s.trim().split(/\s+/).map(Number);
  return [parts[0] ?? 0, parts[1] ?? 0, parts[2] ?? 0];
}

function parseHex(hex: string): Rgb {
  const h = hex.replace('#', '');
  return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
}

describe('accent overrides, light semantics, and WCAG 1.4.4 rem zoom guards', () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const tokensCss = readFileSync(join(here, '..', '..', 'styles', 'tokens.css'), 'utf8');

  function cssBlock(selector: string): string {
    const start = tokensCss.indexOf(`${selector} {`);
    if (start < 0) throw new Error(`missing selector ${selector}`);
    return tokensCss.slice(start, tokensCss.indexOf('}', start));
  }

  function tokenTriple(body: string, name: string): Rgb {
    const m = new RegExp(`--c-${name}:\\s*(\\d+ \\d+ \\d+);`).exec(body);
    if (!m?.[1]) throw new Error(`missing --c-${name}`);
    return parseTriple(m[1]);
  }

  function tokenHex(body: string, name: string): Rgb {
    const m = new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6});`).exec(body);
    if (!m?.[1]) throw new Error(`missing --${name}`);
    return parseHex(m[1]);
  }

  it('keeps every accent override >= 4.5:1 on buttons and --accent-weak in all 7 themes x light/dark', () => {
    const darkMixMatch =
      /--accent-strong:\s*color-mix\(in srgb,\s*var\(--accent\),\s*var\(--text\)\s*(\d+)%\);/.exec(
        cssBlock("[data-mode='dark']"),
      );
    const lightMixMatch =
      /--accent-strong:\s*color-mix\(in srgb,\s*var\(--accent\),\s*var\(--text\)\s*(\d+)%\);/.exec(
        cssBlock("[data-mode='light']"),
      );
    const darkMix = Number(darkMixMatch?.[1] ?? 0) / 100;
    const lightMix = Number(lightMixMatch?.[1] ?? 0) / 100;
    expect(darkMix).toBeGreaterThanOrEqual(0.42);
    expect(lightMix).toBeGreaterThanOrEqual(0.22);

    const failures: string[] = [];
    for (const acc of ACCENTS) {
      const rgb = parseTriple(acc.rgb);
      const btnRatio = contrastRatio([255, 255, 255], rgb);
      if (btnRatio < 4.5) failures.push(`${acc.id} white-on-accent ${btnRatio.toFixed(2)}`);

      for (const theme of THEMES) {
        for (const mode of ['light', 'dark'] as const) {
          const body = cssBlock(`[data-theme='${theme.id}'][data-mode='${mode}']`);
          const surface = tokenTriple(body, 'surface');
          const text = tokenTriple(body, 'foreground');
          const accentWeak = mixSrgb(rgb, surface, 0.13);
          const accentStrong = mixSrgb(text, rgb, mode === 'dark' ? darkMix : lightMix);
          const ratio = contrastRatio(accentStrong, accentWeak);
          if (ratio < 4.5) {
            failures.push(`${theme.id}/${mode}+${acc.id} ${ratio.toFixed(2)}:1`);
          }
        }
      }
    }
    expect(failures).toEqual([]);
  });

  it('keeps light-mode semantic pills >= 4.5:1 on *-weak and bg-*/15 over every light surface', () => {
    const light = cssBlock("[data-mode='light']");
    const ok = tokenTriple(light, 'ok');
    const warn = tokenTriple(light, 'warn');
    const danger = tokenTriple(light, 'danger');
    const info = tokenHex(light, 'info');

    expect(contrastRatio(ok, tokenHex(light, 'ok-weak'))).toBeGreaterThanOrEqual(4.5);
    expect(contrastRatio(warn, tokenHex(light, 'warn-weak'))).toBeGreaterThanOrEqual(4.5);
    expect(contrastRatio(danger, tokenHex(light, 'danger-weak'))).toBeGreaterThanOrEqual(4.5);
    expect(contrastRatio(info, tokenHex(light, 'info-weak'))).toBeGreaterThanOrEqual(4.5);

    const failures: string[] = [];
    for (const theme of THEMES) {
      const body = cssBlock(`[data-theme='${theme.id}'][data-mode='light']`);
      const surfaces: Array<[string, Rgb]> = [
        ['surface', tokenTriple(body, 'surface')],
        ['surface-muted', tokenTriple(body, 'surface-muted')],
      ];
      for (const [sname, srgb] of surfaces) {
        for (const [kname, krgb] of [
          ['ok', ok],
          ['warn', warn],
          ['danger', danger],
        ] as const) {
          const bg15 = mixSrgb(krgb, srgb, 0.15);
          const ratio = contrastRatio(krgb, bg15);
          if (ratio < 4.5) {
            failures.push(`${theme.id} ${kname} on ${sname}/15 ${ratio.toFixed(2)}:1`);
          }
        }
      }
    }
    expect(failures).toEqual([]);
  });

  it('uses rem (never px) for all font-size declarations in ui-kit, shell, and appearance CSS', () => {
    const files = [
      join(here, '..', '..', 'styles', 'ui-kit.css'),
      join(here, '..', '..', 'routes', 'shell', 'shell.css'),
      join(here, '..', '..', 'routes', 'shell', 'appearance.css'),
    ];
    const offenders: string[] = [];
    for (const file of files) {
      const css = readFileSync(file, 'utf8');
      for (const match of css.matchAll(/font-size\s*:\s*([^;]+);/g)) {
        const value = (match[1] ?? '').trim();
        if (/\dpx\b/.test(value) || value.includes('--fs')) {
          offenders.push(`${file}: font-size: ${value}`);
        }
      }
    }
    expect(offenders).toEqual([]);
  });
});

/**
 * Issue #779 — small accent text (links like the 14px/400 "Back to assistant")
 * must meet WCAG 2.2 SC 1.4.3 AA for normal text: contrast >= 4.5:1, in EVERY
 * theme x mode, against every neutral surface accent text actually sits on.
 *
 * Accent text appears on: --c-surface (cards, panes), --c-surface-muted (the
 * not-found card, muted panels), --bg (page canvas), --surface-3 (hover/active
 * rows), --surface-inset (inputs/wells), and --accent-weak (selected pills/chips,
 * derived in tokens.css as color-mix(in srgb, accent 13%, surface)). The ratio is
 * computed from the shipped tokens.css itself, so a palette edit that regresses
 * any pair fails here. Formula: WCAG 2.2 relative luminance + contrast ratio.
 */
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { THEMES } from '@/ui/theme/appearance';

const here = dirname(fileURLToPath(import.meta.url));
const tokensCss = readFileSync(join(here, 'tokens.css'), 'utf8');

const AA_NORMAL_TEXT = 4.5;

type Rgb = readonly [number, number, number];

function relativeLuminance([r, g, b]: Rgb): number {
  const lin = (v: number): number => {
    const c = v / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

function contrastRatio(a: Rgb, b: Rgb): number {
  const [hi, lo] = [relativeLuminance(a), relativeLuminance(b)].sort((x, y) => y - x) as [
    number,
    number,
  ];
  return (hi + 0.05) / (lo + 0.05);
}

/** color-mix(in srgb, a p, b) — a straight per-channel mix of the encoded values. */
function mixSrgb(a: Rgb, b: Rgb, p: number): Rgb {
  return [0, 1, 2].map((i) => Math.round(a[i]! * p + b[i]! * (1 - p))) as unknown as Rgb;
}

function hexToRgb(hex: string): Rgb {
  const h = hex.replace('#', '');
  return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16)) as unknown as Rgb;
}

function block(theme: string, mode: string): string {
  const selector = `[data-theme='${theme}'][data-mode='${mode}'] {`;
  const start = tokensCss.indexOf(selector);
  if (start < 0) throw new Error(`tokens.css has no ${selector}`);
  return tokensCss.slice(start, tokensCss.indexOf('}', start));
}

function triple(body: string, name: string): Rgb {
  const m = new RegExp(`--c-${name}:\\s*(\\d+) (\\d+) (\\d+);`).exec(body);
  if (!m) throw new Error(`missing --c-${name}`);
  return [Number(m[1]), Number(m[2]), Number(m[3])];
}

function hex(body: string, name: string): Rgb {
  const m = new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6});`).exec(body);
  if (!m?.[1]) throw new Error(`missing --${name}`);
  return hexToRgb(m[1]);
}

const CASES = THEMES.flatMap((t) => (['light', 'dark'] as const).map((mode) => [t.id, mode]));

describe('accent text contrast — WCAG AA 4.5:1 for small text (#779)', () => {
  it('implements the WCAG contrast formula correctly (reference pairs)', () => {
    expect(contrastRatio([0, 0, 0], [255, 255, 255])).toBeCloseTo(21, 5);
    expect(contrastRatio([255, 255, 255], [255, 255, 255])).toBeCloseTo(1, 5);
    // Tailwind sky-600 (the pre-#779 Graphite light accent) on white: a widely
    // published 4.10:1 — and lower still on Graphite's muted card surface.
    expect(contrastRatio([2, 132, 199], [255, 255, 255])).toBeCloseTo(4.1, 2);
    expect(contrastRatio([2, 132, 199], [247, 248, 250])).toBeCloseTo(3.85, 2);
  });

  it.each(CASES)('%s/%s accent clears 4.5:1 on every surface it sits on', (theme, mode) => {
    const body = block(theme, mode);
    const accent = triple(body, 'accent');
    const surface = triple(body, 'surface');
    const backgrounds: Record<string, Rgb> = {
      '--c-surface': surface,
      '--c-surface-muted': triple(body, 'surface-muted'),
      '--bg': hex(body, 'bg'),
      '--surface-3': hex(body, 'surface-3'),
      '--surface-inset': hex(body, 'surface-inset'),
      '--accent-weak': mixSrgb(accent, surface, 0.13),
    };
    const failures = Object.entries(backgrounds)
      .map(([name, bg]) => [name, contrastRatio(accent, bg)] as const)
      .filter(([, ratio]) => ratio < AA_NORMAL_TEXT)
      .map(([name, ratio]) => `${name} ${ratio.toFixed(2)}:1`);
    expect(failures, `accent rgb(${accent.join(',')}) fails on`).toEqual([]);
  });

  it.each(THEMES.map((t) => t.id))(
    '%s light keeps white-on-accent (filled buttons) at 4.5:1 too',
    (theme) => {
      const accent = triple(block(theme, 'light'), 'accent');
      expect(contrastRatio(accent, [255, 255, 255])).toBeGreaterThanOrEqual(AA_NORMAL_TEXT);
    },
  );

  it('keeps the appearance-gallery swatches in step with the shipped accents', () => {
    for (const t of THEMES) {
      for (const mode of ['light', 'dark'] as const) {
        expect(hexToRgb(t[mode].accent), `${t.id}/${mode}`).toEqual(
          triple(block(t.id, mode), 'accent'),
        );
      }
    }
  });
});

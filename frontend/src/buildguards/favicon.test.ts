/**
 * Issue #367 — the app must ship a favicon so browsers never log a 404 for
 * `/favicon.ico`. Modern browsers use the `<link rel="icon">` from index.html;
 * clients that ignore it still probe `/favicon.ico` by convention, so that path
 * must resolve to a real icon too. Vite serves (dev) and copies (build) every
 * file under `public/` at the site root, so a file there === a 200 at that URL.
 */
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const frontend = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const indexHtml = readFileSync(join(frontend, 'index.html'), 'utf8');
const publicDir = join(frontend, 'public');

function iconLinks(): Array<{ rel: string; href: string; type: string | null }> {
  return [...indexHtml.matchAll(/<link\b[^>]*>/g)]
    .map((m) => m[0])
    .filter((tag) => /\brel="(?:shortcut )?icon"/.test(tag))
    .map((tag) => ({
      rel: /\brel="([^"]+)"/.exec(tag)?.[1] ?? '',
      href: /\bhref="([^"]+)"/.exec(tag)?.[1] ?? '',
      type: /\btype="([^"]+)"/.exec(tag)?.[1] ?? null,
    }));
}

describe('favicon (#367)', () => {
  it('declares an SVG icon in index.html <head>', () => {
    const head = indexHtml.slice(0, indexHtml.indexOf('</head>'));
    expect(head).toMatch(/<link\b[^>]*rel="icon"/);
    expect(iconLinks()).toContainEqual({
      rel: 'icon',
      href: '/favicon.svg',
      type: 'image/svg+xml',
    });
  });

  it('every declared icon resolves to a real file served from public/', () => {
    const links = iconLinks();
    expect(links.length).toBeGreaterThan(0);
    for (const { href } of links) {
      expect(href.startsWith('/')).toBe(true);
      expect(existsSync(join(publicDir, href.slice(1)))).toBe(true);
    }
  });

  it('ships a well-formed SVG icon', () => {
    const svg = readFileSync(join(publicDir, 'favicon.svg'), 'utf8');
    const doc = new DOMParser().parseFromString(svg, 'image/svg+xml');
    expect(doc.getElementsByTagName('parsererror')).toHaveLength(0);
    expect(doc.documentElement.tagName).toBe('svg');
    expect(doc.documentElement.getAttribute('viewBox')).toBe('0 0 32 32');
  });

  it('serves the conventional /favicon.ico as a real ICO (no 404 for probing clients)', () => {
    const ico = readFileSync(join(publicDir, 'favicon.ico'));
    // ICONDIR header: reserved=0, type=1 (icon), count>=1.
    expect(ico.readUInt16LE(0)).toBe(0);
    expect(ico.readUInt16LE(2)).toBe(1);
    expect(ico.readUInt16LE(4)).toBeGreaterThanOrEqual(1);
  });
});

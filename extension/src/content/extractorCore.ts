import { sanitizePageUrl } from '../shared/pageContextFormat';
import type { ExtractedPageContext } from '../shared/types';

export const DEFAULT_MAX_PAGE_CHARS = 12_000;
export const DEFAULT_MAX_SELECTION_CHARS = 4_000;

export interface ExtractPageOptions {
  readonly maxChars?: number;
  readonly maxSelectionChars?: number;
  readonly urlOverride?: string;
}

const EXCLUDED_SELECTOR = [
  'script',
  'style',
  'noscript',
  'template',
  'iframe',
  'frame',
  'frameset',
  'object',
  'embed',
  'svg',
  'canvas',
  'audio',
  'video',
  'head',
  'meta',
  'link',
  'input',
  'textarea',
  'select',
  'option',
  '[hidden]',
  '[aria-hidden="true"]',
  '[data-lumen-ignore]',
  '[data-private]',
  '[autocomplete*="password" i]',
  '[autocomplete*="cc-" i]',
  '[autocomplete*="one-time-code" i]',
].join(',');

const SECRET_PATTERNS: readonly { readonly regex: RegExp; readonly replacement: string }[] = [
  {
    regex: /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----/g,
    replacement: '[REDACTED_PRIVATE_KEY]',
  },
  {
    regex: /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g,
    replacement: '[REDACTED_JWT]',
  },
  {
    regex: /\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}/gi,
    replacement: '$1 [REDACTED]',
  },
  {
    regex:
      /\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}|glpat-[A-Za-z0-9_-]{20,})\b/g,
    replacement: '[REDACTED_SECRET]',
  },
  {
    regex:
      /\b(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|client[_-]?secret|password|passwd|secret[_-]?key)\s*([:=])\s*["']?[^\s"';,]{8,}["']?/gi,
    replacement: '$1$2 [REDACTED]',
  },
];

/**
 * Only standard web pages (`http:` / `https:`) are eligible for on-demand extraction.
 * Restricted browser internal pages, extensions, local files, and data URLs are refused.
 */
export function isExtractableUrl(rawUrl: string): boolean {
  if (!rawUrl) {
    return false;
  }
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:';
  } catch {
    return false;
  }
}

/** Scrub credentials, tokens, private keys, and API keys from extracted text. */
export function scrubSensitiveText(raw: string): { text: string; redactedCount: number } {
  let text = raw;
  let redactedCount = 0;

  for (const { regex, replacement } of SECRET_PATTERNS) {
    regex.lastIndex = 0;
    text = text.replace(regex, (...args) => {
      redactedCount += 1;
      // Handle `$1` / `$2` capture substitutions cleanly
      return replacement.replace(/\$(\d+)/g, (_m, idx: string) => {
        const group = args[Number(idx)];
        return typeof group === 'string' ? group : '';
      });
    });
  }

  return { text, redactedCount };
}

function normalizeWhitespace(raw: string): string {
  return raw
    .replace(/\r\n?/g, '\n')
    .replace(/[ \t\f\v]+/g, ' ')
    .replace(/ *\n */g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function isHiddenElement(el: Element, win?: Window | null): boolean {
  if (el instanceof HTMLElement) {
    const inlineDisplay = el.style.display?.trim().toLowerCase();
    const inlineVisibility = el.style.visibility?.trim().toLowerCase();
    if (inlineDisplay === 'none' || inlineVisibility === 'hidden') {
      return true;
    }
  }
  if (win && typeof win.getComputedStyle === 'function') {
    try {
      const computed = win.getComputedStyle(el);
      if (computed.display === 'none' || computed.visibility === 'hidden') {
        return true;
      }
    } catch {
      // Ignore cross-realm style access issues
    }
  }
  return false;
}

function isNodeInsideFormInput(node: Node | null): boolean {
  let current: Node | null = node;
  while (current) {
    if (current.nodeType === 1) {
      const tag = (current as Element).tagName.toUpperCase();
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') {
        return true;
      }
    }
    current = current.parentNode;
  }
  return false;
}

function readSafeSelection(win?: Window | null): string {
  if (!win || typeof win.getSelection !== 'function') {
    return '';
  }
  const selection = win.getSelection();
  if (!selection || selection.rangeCount === 0) {
    return '';
  }
  if (isNodeInsideFormInput(selection.anchorNode) || isNodeInsideFormInput(selection.focusNode)) {
    return '';
  }
  return selection.toString() ?? '';
}

function pickContentRoot(doc: Document): Element | null {
  const candidates = doc.querySelectorAll('main, article, [role="main"]');
  let best: Element | null = null;
  let bestLen = 0;

  candidates.forEach((el) => {
    const len = (el.textContent ?? '').trim().length;
    if (len > bestLen) {
      bestLen = len;
      best = el;
    }
  });

  if (best && bestLen >= 120) {
    return best;
  }
  return doc.body;
}

function cloneAndSanitizeSubtree(sourceRoot: Element, win?: Window | null): Element {
  // Identify hidden elements on the live DOM before cloning (since detached clones lack computed styles)
  const hiddenMarkers = new WeakSet<Element>();
  const sourceElements = sourceRoot.querySelectorAll('*');
  sourceElements.forEach((el) => {
    if (isHiddenElement(el, win)) {
      hiddenMarkers.add(el);
    }
  });

  const clone = sourceRoot.cloneNode(true) as Element;
  const cloneElements = clone.querySelectorAll('*');

  // Remove hidden nodes matched by index correspondence before structural mutations
  const toRemove: Element[] = [];
  for (let i = 0; i < sourceElements.length && i < cloneElements.length; i += 1) {
    const srcEl = sourceElements[i];
    const cloneEl = cloneElements[i];
    if (srcEl && cloneEl && hiddenMarkers.has(srcEl)) {
      toRemove.push(cloneEl);
    }
  }
  for (const el of toRemove) {
    el.remove();
  }

  // Strip excluded / sensitive elements (password inputs, hidden inputs, scripts, iframes, etc.)
  clone.querySelectorAll(EXCLUDED_SELECTOR).forEach((el) => el.remove());

  return clone;
}

function extractTextWithBlockBreaks(root: Element): string {
  const blockTags = new Set([
    'P',
    'DIV',
    'SECTION',
    'ARTICLE',
    'MAIN',
    'HEADER',
    'FOOTER',
    'NAV',
    'ASIDE',
    'LI',
    'UL',
    'OL',
    'TR',
    'TABLE',
    'H1',
    'H2',
    'H3',
    'H4',
    'H5',
    'H6',
    'PRE',
    'BLOCKQUOTE',
    'BR',
    'HR',
  ]);

  const chunks: string[] = [];
  const walk = (node: Node): void => {
    if (node.nodeType === 3) {
      const value = node.nodeValue ?? '';
      if (value.trim().length > 0) {
        chunks.push(value);
      }
      return;
    }
    if (node.nodeType !== 1) {
      return;
    }
    const el = node as Element;
    const isBlock = blockTags.has(el.tagName.toUpperCase());
    if (isBlock) {
      chunks.push('\n');
    }
    el.childNodes.forEach((child) => walk(child));
    if (isBlock) {
      chunks.push('\n');
    }
  };

  walk(root);
  return normalizeWhitespace(chunks.join(' '));
}

/**
 * Extract clean, bounded, secret-scrubbed visible text from the active tab's DOM.
 *
 * Security guarantees (Issue #1133 AC-2 / AC-N):
 * - Invoked strictly on-demand (never runs automatically in the background).
 * - Never reads `<input type="password">`, `<input type="hidden">`, form field values,
 *   cookies, `localStorage`, or `sessionStorage`.
 * - Scrubs JWTs, Bearer tokens, API keys, private keys, and sensitive query parameters.
 * - Enforces hard character bounds and reports truncation cleanly.
 */
export function extractReadablePage(
  doc: Document,
  win?: Window | null,
  options: ExtractPageOptions = {},
): ExtractedPageContext {
  const rawUrl = options.urlOverride ?? doc.location?.href ?? '';
  if (!isExtractableUrl(rawUrl)) {
    throw new Error('Active tab URL is not eligible for page context extraction.');
  }

  const maxChars = Math.max(200, options.maxChars ?? DEFAULT_MAX_PAGE_CHARS);
  const maxSelectionChars = Math.max(100, options.maxSelectionChars ?? DEFAULT_MAX_SELECTION_CHARS);

  const sanitizedUrl = sanitizePageUrl(rawUrl);
  const host = new URL(sanitizedUrl).host;

  let totalRedactions = 0;

  const rawSelection = normalizeWhitespace(readSafeSelection(win));
  const scrubbedSelection = scrubSensitiveText(rawSelection);
  totalRedactions += scrubbedSelection.redactedCount;

  let selectedText = scrubbedSelection.text;
  let selectionTruncated = false;
  if (selectedText.length > maxSelectionChars) {
    selectedText = `${selectedText.slice(0, maxSelectionChars).trimEnd()}…`;
    selectionTruncated = true;
  }

  const root = pickContentRoot(doc);
  let bodyText = '';
  if (root) {
    const sanitizedClone = cloneAndSanitizeSubtree(root, win);
    const extracted = extractTextWithBlockBreaks(sanitizedClone);
    const scrubbedBody = scrubSensitiveText(extracted);
    totalRedactions += scrubbedBody.redactedCount;
    bodyText = scrubbedBody.text;
  }

  let bodyTruncated = false;
  if (bodyText.length > maxChars) {
    bodyText = `${bodyText.slice(0, maxChars).trimEnd()}…`;
    bodyTruncated = true;
  }

  const scrubbedTitle = scrubSensitiveText(normalizeWhitespace(doc.title ?? ''));
  totalRedactions += scrubbedTitle.redactedCount;

  return {
    title: scrubbedTitle.text || host,
    url: sanitizedUrl,
    host,
    selectedText,
    text: bodyText,
    charCount: bodyText.length + selectedText.length,
    truncated: bodyTruncated || selectionTruncated,
    redactedCount: totalRedactions,
    capturedAt: new Date().toISOString(),
  };
}

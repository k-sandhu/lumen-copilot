/**
 * Pure presentation helpers for the search slice (#84). No transport, no React —
 * just total functions that map the FROZEN wire shapes
 * (contracts/openapi.yaml §search; mirrored in api/types.ts) onto the trust-kit
 * component props. Kept pure so each mapping is unit-tested in isolation.
 */
import type { MatchSpan, PermissionState, ResultSource, SearchResult } from '@/api';
import type { IconName, PermissionLevel, SourcePassage } from '@/ui';

/**
 * Map the wire `permission` (allowed | restricted) onto the kit's
 * {@link PermissionLevel}. The wire never returns a fully-hidden result — those
 * are counted in `hidden_count`, not listed — so `denied` is unreachable here;
 * the trim notice surfaces hidden results instead (spec 0004 INV-2).
 */
export function toPermissionLevel(permission: PermissionState): PermissionLevel {
  return permission === 'restricted' ? 'restricted' : 'granted';
}

/** Human label for the permission pill, distinct per state. */
export function permissionLabel(permission: PermissionState): string {
  return permission === 'restricted' ? 'Restricted · content withheld' : 'You have access';
}

/**
 * Split a snippet into highlighted / plain runs from the matched character
 * spans, for `<mark>`-based highlighting. Spans are clamped to the snippet
 * bounds, sorted, and overlaps merged so the runs always tile the string exactly
 * once (no dropped or duplicated characters) regardless of the server's ordering.
 */
export function toPassageRuns(snippet: string, spans: MatchSpan[]): SourcePassage {
  const len = snippet.length;
  const clean = spans
    .map((s) => ({
      start: Math.max(0, Math.min(s.start, len)),
      end: Math.max(0, Math.min(s.end, len)),
    }))
    .filter((s) => s.end > s.start)
    .sort((a, b) => a.start - b.start);

  // Merge overlapping / adjacent spans so runs never double-count a character.
  const merged: MatchSpan[] = [];
  for (const span of clean) {
    const last = merged[merged.length - 1];
    if (last && span.start <= last.end) {
      last.end = Math.max(last.end, span.end);
    } else {
      merged.push({ ...span });
    }
  }

  if (merged.length === 0) {
    return { runs: snippet ? [{ text: snippet }] : [] };
  }

  const runs: SourcePassage['runs'] = [];
  let cursor = 0;
  for (const span of merged) {
    if (span.start > cursor) runs.push({ text: snippet.slice(cursor, span.start) });
    runs.push({ text: snippet.slice(span.start, span.end), highlight: true });
    cursor = span.end;
  }
  if (cursor < len) runs.push({ text: snippet.slice(cursor) });
  return { runs };
}

/** Milliseconds in each coarse bucket, largest first, for relative formatting. */
const UNITS: Array<{ ms: number; one: string; many: (n: number) => string }> = [
  { ms: 365 * 24 * 3600_000, one: 'a year', many: (n) => `${n} years` },
  { ms: 30 * 24 * 3600_000, one: 'a month', many: (n) => `${n} months` },
  { ms: 7 * 24 * 3600_000, one: 'a week', many: (n) => `${n} weeks` },
  { ms: 24 * 3600_000, one: 'a day', many: (n) => `${n} days` },
  { ms: 3600_000, one: 'an hour', many: (n) => `${n} hours` },
  { ms: 60_000, one: 'a minute', many: (n) => `${n} minutes` },
];

/**
 * "Indexed 2 hours ago" style freshness label from an ISO timestamp. Returns
 * `Indexed just now` under a minute, and degrades gracefully (`Indexed recently`)
 * if the timestamp is unparseable — never throws, never shows a raw date string.
 */
export function freshnessLabel(isoTimestamp: string, now: number = Date.now()): string {
  const t = Date.parse(isoTimestamp);
  if (Number.isNaN(t)) return 'Indexed recently';
  const delta = now - t;
  if (delta < 60_000) return 'Indexed just now';
  for (const unit of UNITS) {
    if (delta >= unit.ms) {
      const n = Math.floor(delta / unit.ms);
      return `Indexed ${n === 1 ? unit.one : unit.many(n)} ago`;
    }
  }
  return 'Indexed just now';
}

/** Freshness window past which a result is flagged stale (amber). 90 days. */
export const STALE_AFTER_MS = 90 * 24 * 3600_000;

/** Whether a result is past its freshness window (drives the amber pill). */
export function isStale(isoTimestamp: string, now: number = Date.now()): boolean {
  const t = Date.parse(isoTimestamp);
  if (Number.isNaN(t)) return false;
  return now - t >= STALE_AFTER_MS;
}

/** Emoji glyph per source kind (legacy helper kept for compatibility). */
export function sourceGlyph(source: SearchResult['source']): string {
  switch (source) {
    case 'upload':
      return '📄';
    case 'chat':
      return '💬';
    case 'connector':
      return '🔌';
    default:
      return '📄';
  }
}

/** Consistent SVG icon name per source kind (replaces emoji in result rows). */
export function sourceIconName(source: SearchResult['source']): IconName {
  switch (source) {
    case 'upload':
      return 'file-text';
    case 'chat':
      return 'message-square';
    case 'connector':
      return 'plug';
    default:
      return 'file-text';
  }
}

/**
 * Human label per source kind. Mirrors the FROZEN `ResultSource` enum
 * (contracts/openapi.yaml §search) — the ONLY source kinds the backend serves:
 * uploaded documents, prior chat messages, and connected (web) sources. No
 * invented connectors (Slack/Jira/etc.) — those are not in the contract.
 */
export function sourceLabel(source: ResultSource): string {
  switch (source) {
    case 'upload':
      return 'Uploaded documents';
    case 'chat':
      return 'Chat messages';
    case 'connector':
      return 'Connected sources';
    default:
      return source;
  }
}

/** The source-kind filter options, in the order they should render. */
export const SOURCE_FILTERS: ResultSource[] = ['upload', 'chat', 'connector'];

/**
 * Tally how many of the current (permitted) results came from each source kind,
 * so the source facet can show honest, data-backed counts. Only source kinds the
 * server actually returned appear — never an invented connector with a faked count.
 */
export function sourceFacets(
  results: SearchResult[],
): Array<{ source: ResultSource; count: number }> {
  const counts = new Map<ResultSource, number>();
  for (const r of results) counts.set(r.source, (counts.get(r.source) ?? 0) + 1);
  return SOURCE_FILTERS.filter((s) => counts.has(s)).map((s) => ({
    source: s,
    count: counts.get(s) ?? 0,
  }));
}

/**
 * Tally the distinct content `type`s present in the current results (e.g.
 * "document", "message"). The wire `type` is a free-form string, so we derive the
 * available facet values from the data itself rather than hardcoding a list the
 * backend may not serve — never an invented "Code"/"Ticket" facet with a fake count.
 */
export function typeFacets(results: SearchResult[]): Array<{ type: string; count: number }> {
  const counts = new Map<string, number>();
  for (const r of results) {
    if (!r.type) continue;
    counts.set(r.type, (counts.get(r.type) ?? 0) + 1);
  }
  return [...counts.entries()]
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .map(([type, count]) => ({ type, count }));
}

/**
 * Parse the literal `[n]` citation markers a synthesized answer carries, splitting
 * the text into plain runs and citation markers. Each `[n]` becomes an inline,
 * clickable marker (1-based `n` indexing into the answer's `citations`); markers
 * that point past the available citations are left as plain text so the UI never
 * renders an un-resolvable citation. Returns only plain runs when the text has no
 * markers — the caller then falls back to a trailing marker row.
 */
export interface AnswerSegment {
  text: string;
  /** Present on a citation marker — the 1-based citation ordinal it references. */
  cite?: number;
}

const CITE_MARKER = /\[(\d{1,3})\]/g;

export function segmentAnswer(text: string, citationCount: number): AnswerSegment[] {
  const segments: AnswerSegment[] = [];
  let cursor = 0;
  for (const match of text.matchAll(CITE_MARKER)) {
    const ordinal = Number(match[1]);
    const at = match.index ?? 0;
    // Only treat it as a real citation marker when it resolves to a citation.
    if (ordinal < 1 || ordinal > citationCount) continue;
    if (at > cursor) segments.push({ text: text.slice(cursor, at) });
    segments.push({ text: match[0], cite: ordinal });
    cursor = at + match[0].length;
  }
  if (cursor < text.length) segments.push({ text: text.slice(cursor) });
  return segments;
}

/** Whether the answer text carries any resolvable inline `[n]` marker. */
export function hasInlineCitations(text: string, citationCount: number): boolean {
  return segmentAnswer(text, citationCount).some((s) => s.cite !== undefined);
}

/**
 * The trim-notice copy from `hidden_count`. Returns null when nothing was hidden
 * (so the notice is not rendered), else the exact "N results hidden — you don't
 * have access" disclosure (spec 0004 INV-2) — singular/plural aware.
 */
export function trimNotice(hiddenCount: number): string | null {
  if (hiddenCount <= 0) return null;
  const noun = hiddenCount === 1 ? 'result' : 'results';
  return `${hiddenCount} ${noun} hidden — you don't have access`;
}

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * Human-friendly owner label for a search result footer:
 * - `"You"` when the result belongs to the signed-in user (`owner === currentUserId`)
 * - `"Workspace member"` (with the raw UUID on `title`) when the backend returns a
 *   raw UUID instead of a display name/email
 * - Verbatim otherwise (real names like `"Maya Chen"` or emails like `"alice@acme.test"`).
 */
export function resultOwnerLabel(
  owner: string | null | undefined,
  currentUserId?: string,
): { label: string; title?: string } | null {
  if (!owner) return null;
  if (currentUserId && owner === currentUserId) {
    return { label: 'You' };
  }
  if (UUID_PATTERN.test(owner)) {
    return { label: 'Workspace member', title: owner };
  }
  return { label: owner };
}

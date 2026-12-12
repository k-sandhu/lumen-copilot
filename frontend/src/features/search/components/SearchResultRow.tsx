/**
 * SearchResultRow (#84) — one permission-trimmed ranked result. Built from the
 * trust-signal kit (`@/ui`): the matched snippet is `<mark>`-highlighted from the
 * server's `match_spans`, with the why-it-matched rationale, owner, a FreshnessPill
 * (amber when stale), and a PermissionPill. Every glance carries the trust signals
 * the mission requires — permission + freshness — without a click.
 *
 * Click-through (#375): when the caller supplies `onOpen` (i.e. the result
 * resolves to a document), the title renders as an "Open …" button so the found
 * document is one interaction away. The snippet stays plain text (selectable);
 * a row with no destination (no `document_id`) stays non-interactive.
 *
 * Presentational: all wire→prop mapping is done in `model/presentation.ts`, so
 * this component just composes kit primitives.
 */
import type { SearchResult } from '@/api';
import { FreshnessPill, Icon, PermissionPill } from '@/ui';
import {
  freshnessLabel,
  isStale,
  permissionLabel,
  resultOwnerLabel,
  sourceGlyph,
  toPassageRuns,
  toPermissionLevel,
} from '../model/presentation';
import { formatMediaTimestamp, validMediaTimeSpan } from '@/lib/mediaTime';

interface SearchResultRowProps {
  result: SearchResult;
  /** Signed-in user's id so their own results display "You" instead of a raw id. */
  currentUserId?: string;
  /** Opens the result's document (present only when it resolves to one, #375). */
  onOpen?: () => void;
}

export function SearchResultRow({ result, currentUserId, onOpen }: SearchResultRowProps) {
  const passage = toPassageRuns(result.snippet, result.match_spans);
  const fresh = freshnessLabel(result.last_indexed);
  const stale = isStale(result.last_indexed);
  const level = toPermissionLevel(result.permission);
  const owner = resultOwnerLabel(result.owner, currentUserId);
  const mediaSpan = validMediaTimeSpan(result.time_start_ms, result.time_end_ms);

  return (
    <article
      className={`lc-surface-card p-4 ${
        onOpen
          ? 'lc-surface-card--interactive hover:border-[var(--accent-line)] focus-within:border-[var(--accent-line)]'
          : ''
      }`}
      aria-label={`Result: ${result.title}`}
    >
      <div className="flex items-start gap-3.5">
        <span
          className="grid h-9 w-9 shrink-0 select-none place-items-center rounded-lg border border-border bg-[var(--surface-2)] text-base leading-none"
          aria-hidden="true"
        >
          {sourceGlyph(result.source)}
        </span>
        <div className="min-w-0 flex-1">
          <header className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
            {onOpen ? (
              // No `truncate` (overflow-hidden) on the h3 or button: the focus
              // ring is drawn OUTSIDE the button's border box and an
              // overflow-hidden ancestor would clip it (frontend/AGENTS.md
              // visible-focus bar). Ellipsis lives on the inner span only.
              <h3 className="min-w-0 text-sm font-semibold text-foreground">
                <button
                  type="button"
                  onClick={onOpen}
                  aria-label={`Open ${result.title}`}
                  className="inline-flex max-w-full items-center gap-1.5 rounded-sm text-left transition-colors hover:text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                >
                  <span className="min-w-0 truncate">{result.title}</span>
                  <Icon name="arrow-up-right" aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
                </button>
              </h3>
            ) : (
              <h3 className="min-w-0 truncate text-sm font-semibold text-foreground">
                {result.title}
              </h3>
            )}
            <span className="rounded-full border border-border bg-[var(--surface-3)] px-2 py-0.5 text-[11px] font-medium text-foreground-muted">
              {result.type}
            </span>
            {mediaSpan ? (
              <span className="rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] px-2 py-0.5 font-mono text-[11px] font-medium text-[var(--accent-strong)]">
                {formatMediaTimestamp(mediaSpan.startMs)}
              </span>
            ) : null}
          </header>

          <p className="mt-2 break-words text-sm leading-relaxed text-foreground-muted">
            {passage.runs.map((run, i) =>
              run.highlight ? (
                <mark
                  key={i}
                  className="rounded bg-[var(--accent-weak)] px-0.5 font-medium text-foreground"
                >
                  {run.text}
                </mark>
              ) : (
                <span key={i}>{run.text}</span>
              ),
            )}
          </p>

          {/* Why it matched — the rationale that makes ranking legible. */}
          <p className="mt-2.5 inline-flex items-center gap-1.5 text-xs text-foreground-muted">
            <Icon name="search" aria-hidden="true" />
            <span>
              <span className="font-medium text-foreground">Why it matched:</span>{' '}
              {result.why_matched}
            </span>
          </p>

          <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-border/70 pt-2.5">
            {owner ? (
              <span
                className="inline-flex items-center gap-1.5 text-xs text-foreground-muted"
                title={owner.title}
              >
                <Icon name="user" aria-hidden="true" />
                {owner.label}
              </span>
            ) : null}
            <FreshnessPill label={fresh} stale={stale} title={result.last_indexed} />
            <PermissionPill level={level} label={permissionLabel(result.permission)} />
          </div>
        </div>
      </div>
    </article>
  );
}

/**
 * Lazy loader for the syntax highlighter (#910).
 *
 * `MarkdownView` renders through the sanitize pipeline immediately and asks for
 * the highlighter only when the source contains a fence that names a language —
 * the only thing rehype-highlight (with `detect: false`, its default) ever
 * touches. The module is fetched once per page; every mounted view re-renders
 * when it arrives (via `useSyncExternalStore`), and later mounts get it
 * synchronously.
 */
import { useEffect, useSyncExternalStore } from 'react';
import type { Highlighter } from './markdownHighlight';

/**
 * A ``` or ~~~ fence (any length ≥ 3, any indentation/container prefix) followed
 * by an info string. Deliberately a superset of what CommonMark accepts — a
 * false positive only costs one early download; a false negative would leave a
 * block unhighlighted.
 */
const LANGUAGE_FENCE = /(?:```|~~~)[ \t]*[^\s`~]/;

/** Whether rehype-highlight could change the rendering of `source`. */
export function needsSyntaxHighlighting(source: string): boolean {
  return LANGUAGE_FENCE.test(source);
}

let loaded: Highlighter | null = null;
let inFlight: Promise<Highlighter | null> | null = null;
const listeners = new Set<() => void>();

/** Fetch the highlighter once; resolves `null` (and allows a retry) on failure. */
export function loadSyntaxHighlighter(): Promise<Highlighter | null> {
  if (loaded) return Promise.resolve(loaded);
  inFlight ??= import('./markdownHighlight').then(
    (mod) => {
      loaded = mod.highlightPlugin;
      for (const notify of listeners) notify();
      return loaded;
    },
    () => {
      // Chunk failed to load (offline, stale deploy): code stays readable but
      // plain. Clear the latch so the next view that needs it retries.
      inFlight = null;
      return null;
    },
  );
  return inFlight;
}

function subscribe(onChange: () => void): () => void {
  listeners.add(onChange);
  return () => {
    listeners.delete(onChange);
  };
}

function getSnapshot(): Highlighter | null {
  return loaded;
}

/**
 * The rehype highlight plugin once loaded, else `null`. Starts the load the
 * first time `source` needs highlighting.
 */
export function useSyntaxHighlighter(source: string): Highlighter | null {
  const highlighter = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const wanted = highlighter === null && needsSyntaxHighlighting(source);
  useEffect(() => {
    if (wanted) void loadSyntaxHighlighter();
  }, [wanted]);
  return highlighter;
}

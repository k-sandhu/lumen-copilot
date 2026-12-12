/**
 * Sanitized markdown renderer — the ONE markdown pipeline for the app
 * (frontend/AGENTS.md "Rendered, never raw"). Model/markdown output ALWAYS goes
 * through this: react-markdown + remark-gfm (tables, lists, strikethrough) +
 * rehype-sanitize (XSS-safe) + rehype-highlight (code highlighting). The
 * highlighter is loaded lazily (#910, `markdownHighlightLoader.ts`): code blocks
 * render plain first and re-render highlighted once it arrives.
 *
 * NEVER `dangerouslySetInnerHTML` raw content. Only lightly used today (the rail
 * welcome note), but it establishes the pattern the chat UI will reuse for
 * streamed assistant responses.
 */
import {
  Fragment,
  isValidElement,
  memo,
  useCallback,
  useDeferredValue,
  useRef,
  useState,
  type ComponentPropsWithoutRef,
  type ReactNode,
} from 'react';
import { Link } from 'react-router-dom';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize';
import type { Options as SanitizeSchema } from 'rehype-sanitize';
// rehype-highlight + highlight.js + its github-dark theme are NOT imported here
// (#910): they live in `markdownHighlight.ts`, reached only through the dynamic
// import in `markdownHighlightLoader.ts`, so the ~52 kB-gzip highlighter is not
// part of the `markdown` chunk every content screen downloads. Never import the
// theme from `main.tsx` either (FE-9: that put the pipeline on first paint).
import type { Highlighter } from './markdownHighlight';
import { useSyntaxHighlighter } from './markdownHighlightLoader';
import { cn } from './cn';
import { blockKey, splitStreamingBlocks } from './markdownBlocks';

// Extend the safe default schema to allow highlight.js class names on
// <code>/<span> (rehype-highlight emits `hljs-*` classes) and the disabled
// checkbox <input>s GFM emits for task lists (`- [x]`, used heavily in our
// docs' status markers). Everything else stays locked to the conservative
// default (no scripts, no event handlers).
const schema: SanitizeSchema = {
  ...defaultSchema,
  tagNames: [...(defaultSchema.tagNames ?? []), 'input'],
  attributes: {
    ...defaultSchema.attributes,
    a: [...(defaultSchema.attributes?.a ?? []), 'dataEvidenceHandle'],
    code: [...(defaultSchema.attributes?.code ?? []), ['className']],
    span: [...(defaultSchema.attributes?.span ?? []), ['className']],
    input: [...(defaultSchema.attributes?.input ?? []), 'type', 'checked', 'disabled'],
  },
};

export interface MarkdownProps {
  /** Raw markdown source (may be partial during streaming). */
  children: string;
  className?: string;
  /**
   * Optional: map a link href to an in-app route. Return a path to render a
   * client-side <Link> (the docs viewer uses this for doc-to-doc links); return
   * null to keep the default safe new-tab <a>. Omitted ⇒ every link opens in a
   * new tab — the chat behavior, unchanged.
   */
  resolveInternalLink?: (href: string) => string | null;
  /** Resolve a visible `[S#]` / `[W#]` evidence marker to its citation action. */
  resolveCitationHandle?: (handle: string) => { title: string; onClick: () => void } | undefined;
  /**
   * #494: while an answer is actively streaming, parse INCREMENTALLY — split the
   * source into settled blocks (each parsed once, memoised on content) plus one
   * trailing in-progress block that re-parses as deltas land. A settled turn (the
   * default, `streaming` false/absent) renders the whole document in one parse, so
   * the settled DOM is byte-identical to a one-shot render (AC-3). Every block
   * goes through the SAME sanitize pipeline, so the XSS posture is unchanged
   * (AC-4). Only the chat streaming bubble sets this; all other consumers keep the
   * whole-document path.
   */
  streaming?: boolean;
}

const NON_TEXT_MARKUP = new Set([
  'code',
  'inlineCode',
  'link',
  'linkReference',
  'image',
  'imageReference',
  'html',
]);

/** The narrow structural mdast fields this transform reads and writes. */
interface MarkdownAstNode {
  type: string;
  value?: string;
  url?: string;
  data?: { hProperties: { dataEvidenceHandle: string } };
  children?: MarkdownAstNode[];
}

interface MarkdownAstRoot extends MarkdownAstNode {
  type: 'root';
  children: MarkdownAstNode[];
}

/** Convert plain evidence tokens in mdast text nodes into safe synthetic links. */
function remarkEvidenceHandles() {
  return (tree: MarkdownAstRoot) => {
    const visit = (parent: MarkdownAstNode & { children: MarkdownAstNode[] }): void => {
      const rewritten: MarkdownAstNode[] = [];
      for (const child of parent.children) {
        if (child.type === 'text' && typeof child.value === 'string') {
          const matcher = /\[(S[1-9][0-9]*|W[1-9][0-9]*)\]/g;
          let cursor = 0;
          let match: RegExpExecArray | null;
          while ((match = matcher.exec(child.value)) !== null) {
            const start = match.index;
            const token = match[0];
            const handle = match[1];
            if (start > cursor)
              rewritten.push({ type: 'text', value: child.value.slice(cursor, start) });
            if (handle) {
              rewritten.push({
                type: 'link',
                url: `#lc-evidence:${handle}`,
                data: { hProperties: { dataEvidenceHandle: handle } },
                children: [{ type: 'text', value: token }],
              });
            }
            cursor = start + token.length;
          }
          if (cursor === 0) rewritten.push(child);
          else if (cursor < child.value.length) {
            rewritten.push({ type: 'text', value: child.value.slice(cursor) });
          }
          continue;
        }
        if (!NON_TEXT_MARKUP.has(child.type) && child.children)
          visit(child as MarkdownAstNode & { children: MarkdownAstNode[] });
        rewritten.push(child);
      }
      parent.children = rewritten;
    };
    visit(tree);
  };
}

/**
 * Recursively read the plain text out of a rendered markdown subtree. A fenced
 * block's text is split across the highlighted `<span>`s rehype-highlight emits,
 * so we walk the React children rather than assuming a single string child.
 */
function textOf(node: ReactNode): string {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(textOf).join('');
  if (isValidElement(node)) {
    return textOf((node.props as { children?: ReactNode }).children);
  }
  return '';
}

/** Copy / check glyphs (the shared kit Icon set carries `check` but no `copy`). */
function CopyGlyph({ name }: { name: 'copy' | 'check' }): ReactNode {
  const common = {
    viewBox: '0 0 24 24',
    className: 'lc-icon',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 1.8,
    strokeLinecap: 'round' as const,
    strokeLinejoin: 'round' as const,
    'aria-hidden': true,
    focusable: false as const,
  };
  return name === 'copy' ? (
    <svg {...common}>
      <path d="M9 9h10v12H9V9Zm0 0V3h6l4 4M5 15H3V3h12v2" />
    </svg>
  ) : (
    <svg {...common}>
      <path d="m5 12 5 5 9-11" />
    </svg>
  );
}

/**
 * A fenced code block (the `pre` override) with a per-block Copy button. It owns
 * its own `copied` state in this CHILD component so the memoized `MarkdownView`
 * (and #166's memoization work) keeps holding — the parent never re-renders when
 * a single block's copy state flips. The copy idiom (clipboard write, transient
 * "copied", silent catch on denial) mirrors `AnswerFooter.onCopy` verbatim.
 */
function CodeBlock({ children, ...rest }: ComponentPropsWithoutRef<'pre'>) {
  const [copied, setCopied] = useState(false);
  const resetRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const onCopy = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(textOf(children));
      setCopied(true);
      if (resetRef.current) clearTimeout(resetRef.current);
      resetRef.current = setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard denied/unavailable: leave the icon unchanged — no false success.
      setCopied(false);
    }
  }, [children]);

  return (
    <div className="lc-codeblock">
      <button
        type="button"
        className={cn('lc-iconbtn lc-codeblock__copy', copied && 'lc-act-btn--ok')}
        aria-label={copied ? 'Code copied' : 'Copy code'}
        title={copied ? 'Copied' : 'Copy'}
        onClick={() => void onCopy()}
      >
        <CopyGlyph name={copied ? 'check' : 'copy'} />
      </button>
      <pre {...rest}>{children}</pre>
    </div>
  );
}

/**
 * The remark/rehype/sanitize/highlight render, split out and `memo`ized on the
 * `source` string so the (expensive) parse only re-runs when the source it is given
 * changes — not on every parent re-render. The `schema`, plugin order, and sanitize
 * step are unchanged from before.
 */
const MarkdownPipeline = memo(function MarkdownPipeline({
  source,
  highlighter,
  resolveInternalLink,
  resolveCitationHandle,
}: {
  source: string;
  /** rehype-highlight once lazily loaded (#910); `null` renders code plain. */
  highlighter: Highlighter | null;
  resolveInternalLink?: (href: string) => string | null;
  resolveCitationHandle?: MarkdownProps['resolveCitationHandle'];
}) {
  return (
    <Markdown
      // Order matters: sanitize AFTER gfm/highlight so their output is also cleaned.
      remarkPlugins={[remarkGfm, remarkEvidenceHandles]}
      rehypePlugins={
        highlighter ? [highlighter, [rehypeSanitize, schema]] : [[rehypeSanitize, schema]]
      }
      components={{
        img: ({ alt }) => <>{alt}</>,
        a: ({ children: linkChildren, href, node }) => {
          const marker = href?.match(/^#lc-evidence:(S[1-9][0-9]*|W[1-9][0-9]*)$/);
          if (marker?.[1] && node?.properties.dataEvidenceHandle === marker[1]) {
            const resolution = resolveCitationHandle?.(marker[1]);
            if (!resolution) return <>{linkChildren}</>;
            return (
              <button
                type="button"
                className="lc-cite"
                aria-label={`Citation ${marker[1]}: ${resolution.title}`}
                onClick={resolution.onClick}
              >
                {linkChildren}
              </button>
            );
          }
          const to = href ? (resolveInternalLink?.(href) ?? null) : null;
          // Internal doc link → client-side navigation inside the viewer.
          if (to !== null) return <Link to={to}>{linkChildren}</Link>;
          // External/unknown links open safely in a new tab; rel guards tab-nabbing.
          return (
            <a href={href} target="_blank" rel="noreferrer noopener">
              {linkChildren}
            </a>
          );
        },
        // Fenced code blocks (always wrapped in <pre>) get a per-block Copy
        // button. Inline `code` has no surrounding <pre>, so it is untouched
        // and renders as today.
        pre: CodeBlock,
      }}
    >
      {source}
    </Markdown>
  );
});

/**
 * The incremental streaming body (#494): render each SETTLED block through its own
 * `MarkdownPipeline` with a stable content-derived key so it parses exactly once
 * and never remounts as later text arrives (AC-2), plus one trailing pipeline for
 * the in-progress block that re-parses per delta. Because settled blocks carry
 * content keys — not array indices — a block that stays settled keeps its element
 * across flushes even if boundaries shift, so its (memoised) parse is reused. Every
 * block flows through the SAME `MarkdownPipeline`, so sanitisation, the link
 * override, and citation text are identical to the whole-document path (AC-4/AC-6).
 *
 * A single whole-document parse joins its top-level block elements with a `\n` text
 * node (`</p>\n<h2>`); parsing each block standalone drops those inter-block
 * separators. To keep the streamed DOM BYTE-identical to one-shot (AC-3, tested via
 * raw `innerHTML`), we re-insert exactly one `\n` text node BETWEEN adjacent blocks
 * (never before the first / after the last, matching the one-shot join). The
 * separator rides inside the following block's keyed Fragment, so content-keyed
 * blocks still reuse their memoised parse across flushes.
 */
function StreamingMarkdownBody({
  source,
  highlighter,
  resolveInternalLink,
  resolveCitationHandle,
}: {
  source: string;
  highlighter: Highlighter | null;
  resolveInternalLink?: (href: string) => string | null;
  resolveCitationHandle?: MarkdownProps['resolveCitationHandle'];
}) {
  const { settled, trailing } = splitStreamingBlocks(source);
  // Disambiguate identical settled blocks (e.g. two `---`) so keys stay unique.
  const seen = new Map<string, number>();
  const blocks = settled.map((block) => {
    const h = blockKey(block);
    const n = seen.get(h) ?? 0;
    seen.set(h, n + 1);
    return { key: n === 0 ? h : `${h}#${n}`, source: block };
  });
  if (trailing !== '') blocks.push({ key: '__trailing__', source: trailing });
  return (
    <>
      {blocks.map((block, i) => (
        <Fragment key={block.key}>
          {i > 0 && '\n'}
          <MarkdownPipeline
            source={block.source}
            highlighter={highlighter}
            resolveInternalLink={resolveInternalLink}
            resolveCitationHandle={resolveCitationHandle}
          />
        </Fragment>
      ))}
    </>
  );
}

function MarkdownViewComponent({
  children,
  className,
  resolveInternalLink,
  resolveCitationHandle,
  streaming,
}: MarkdownProps) {
  // #166: while an answer streams, `children` grows by one delta per token and the
  // full remark/rehype/sanitize/highlight pipeline re-runs each time (O(n^2) over a
  // long answer). `useDeferredValue` lets React keep the urgent updates (the caret,
  // surrounding layout) responsive and reuse the previously parsed markdown while it
  // re-renders the expensive pipeline at a lower priority, coalescing bursts of
  // deltas instead of blocking on every token. The deferred value always catches up
  // to the latest source — including the final value once the stream settles, so no
  // trailing tokens are dropped. `MarkdownPipeline` is memoized on `source`, so the
  // parse only fires when the (deferred) source actually changes.
  const source = useDeferredValue(children);
  // #910: null until the lazily-loaded highlighter arrives (requested only once a
  // language-tagged fence appears); then every block re-renders highlighted once.
  const highlighter = useSyntaxHighlighter(children);
  return (
    <div className={`prose-md ${className ?? ''}`.trim()}>
      {streaming ? (
        // #494: incremental per-block parse for the live bubble. Settle flips this
        // component out for the whole-document path below, whose DOM is identical
        // to a one-shot render (AC-3), so the hand-off is seamless.
        <StreamingMarkdownBody
          source={children}
          highlighter={highlighter}
          resolveInternalLink={resolveInternalLink}
          resolveCitationHandle={resolveCitationHandle}
        />
      ) : (
        <MarkdownPipeline
          source={source}
          highlighter={highlighter}
          resolveInternalLink={resolveInternalLink}
          resolveCitationHandle={resolveCitationHandle}
        />
      )}
    </div>
  );
}

/** Memoized so streaming re-renders only when the source text changes. */
export const MarkdownView = memo(MarkdownViewComponent);

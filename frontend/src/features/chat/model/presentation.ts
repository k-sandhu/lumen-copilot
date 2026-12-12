/**
 * Pure presentation helpers for the chat trust-signal re-skin (#89). No I/O, no
 * React — they derive the wireframe trust signals (DESIGN.md §1/§6, ADR-0007 §1)
 * from the chat/citation data the slice ALREADY has (no contract change): the
 * retrieval trace, freshness labels, the model badge label, and the
 * SourceInspector passage. Keeping the derivation out of JSX makes every edge
 * (zero citations, no tools, missing timestamps) unit-testable.
 */
import type { TraceStep } from '@/ui';
import type { SourcePassage } from '@/ui';
import type {
  ChatSession,
  ChatTool,
  EffectiveKnowledgeScope,
  KnowledgeMode,
  MessageToolInvocation,
} from '@/api';
import { kindOfCitation, type UiCitation } from './citation';
import type { ToolActivity } from './streamReducer';
import { MODEL_NOT_USED_REASON, type ModeAvailability } from './knowledgeModes';

const NUMBER_FORMAT = new Intl.NumberFormat('en-US');

/** Compact thousands formatting, e.g. 1204 → "1,204". */
function groupThousands(n: number): string {
  return NUMBER_FORMAT.format(n);
}

/**
 * Relative-time label from an ISO timestamp, e.g. "2h ago" / "Yesterday".
 * `now` is injectable so the output is deterministic in tests. Returns null for
 * an absent/unparseable timestamp so the caller can omit the pill entirely.
 */
export function relativeTime(iso: string | undefined, now: number = Date.now()): string | null {
  if (!iso) return null;
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return null;
  const seconds = Math.max(0, Math.round((now - then) / 1000));
  if (seconds < 45) return 'Just now';
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days === 1) return 'Yesterday';
  if (days < 7) return `${days}d ago`;
  const weeks = Math.round(days / 7);
  if (weeks < 5) return `${weeks}w ago`;
  const months = Math.round(days / 30);
  if (months < 12) return `${months}mo ago`;
  return `${Math.round(days / 365)}y ago`;
}

/**
 * A source is "stale" when its freshest evidence is older than this window
 * (mission "freshness" — surface evidence age, never hide it). 30 days.
 */
export const STALE_AFTER_MS = 30 * 24 * 60 * 60 * 1000;

export function isStale(iso: string | undefined, now: number = Date.now()): boolean {
  if (!iso) return false;
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return false;
  return now - then > STALE_AFTER_MS;
}

/**
 * The model badge label. The chat data carries a raw model id
 * (e.g. "anthropic/claude-opus-4.8"); the picker `label` is the friendly name.
 * Prefer the friendly label when we have one, else the trailing id segment.
 */
export function modelBadgeLabel(
  modelId: string | undefined,
  friendly?: string | undefined,
): string | null {
  if (friendly && friendly.trim()) return friendly;
  if (!modelId) return null;
  const tail = modelId.split('/').pop() ?? modelId;
  return tail;
}

export interface RetrievalSummary {
  /** One-line header, e.g. "Looked at 3 sources · 1,204 passages · 38 excluded". */
  summary: string;
  steps: TraceStep[];
  /** Whether there is anything worth showing (drives whether the trace renders). */
  hasContent: boolean;
}

/**
 * Build the RetrievalTrace from the data the turn already has: the distinct
 * cited documents (sources), the retrieval-tool hit counts (passages searched),
 * and — when present — an excluded count. Excluded candidates render muted so a
 * permission trim is visible, not hidden (mission filter #4).
 */
export function buildRetrievalSummary(
  citations: UiCitation[],
  tools: ToolActivity[],
  excludedCount = 0,
): RetrievalSummary {
  const sourceCount = new Set(citations.map((c) => (c.kind === 'document' ? c.documentId : c.id)))
    .size;
  const passageCount = tools.reduce((sum, t) => sum + (t.hitCount ?? 0), 0);

  // Only lead with the source count when there ARE cited sources. During
  // retrieval, passages arrive (hitCount > 0) BEFORE citation events populate,
  // and an answer can search passages yet cite nothing — in both cases leading
  // with "0 sources" reads as a contradiction next to "N passages" (#248). Omit
  // it instead; the empty-turn fallback below still reads "Looked at 0 sources".
  const parts: string[] = [];
  if (sourceCount > 0) {
    parts.push(`${sourceCount} ${sourceCount === 1 ? 'source' : 'sources'}`);
  }
  if (passageCount > 0) {
    parts.push(`${groupThousands(passageCount)} ${passageCount === 1 ? 'passage' : 'passages'}`);
  }
  if (excludedCount > 0) parts.push(`${groupThousands(excludedCount)} excluded`);

  const steps: TraceStep[] = [];
  for (const tool of tools) {
    if (tool.status !== 'done') continue;
    const n = tool.hitCount ?? 0;
    const label = tool.summary
      ? `Searched sources — ${tool.summary}`
      : `Searched sources — ${groupThousands(n)} ${n === 1 ? 'passage' : 'passages'}`;
    steps.push({ label });
  }
  if (sourceCount > 0) {
    steps.push({ label: `Cited ${sourceCount} ${sourceCount === 1 ? 'source' : 'sources'}` });
  }
  if (excludedCount > 0) {
    steps.push({
      label: `${groupThousands(excludedCount)} results excluded — you don't have access`,
      excluded: true,
    });
  }

  return {
    // With no sources, passages, or exclusions the parts are empty — fall back
    // to the honest empty-turn label rather than a bare "Looked at ".
    summary: parts.length ? `Looked at ${parts.join(' · ')}` : 'Looked at 0 sources',
    steps,
    hasContent: sourceCount > 0 || passageCount > 0 || excludedCount > 0,
  };
}

/** Human duration for a settled tool call, e.g. 12 → "12 ms", 1400 → "1.4 s". */
function formatToolDuration(ms: number): string {
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(1)} s`;
}

/**
 * Map the wire's persisted tool trace (#377) onto the SAME ToolActivity shape
 * the live stream renders, so a reloaded assistant message shows its tool
 * activity exactly like a live turn. Everything is settled (`status: 'done'`);
 * a success prefers the handler's persisted result line ("13 documents") and
 * falls back to the duration; a failure/denial carries the stable error code —
 * never invented detail (the wire stores no raw arguments).
 */
export function toolActivityFromInvocations(
  invocations: readonly MessageToolInvocation[],
): ToolActivity[] {
  return invocations.map((inv) => ({
    callId: inv.id,
    // Persisted names span the whole governed registry (run_python, MCP tools…);
    // the renderer falls back to the raw name for anything outside ChatTool.
    tool: inv.tool_name as ChatTool,
    status: 'done' as const,
    ok: inv.ok,
    summary: inv.ok
      ? (inv.result_summary ?? formatToolDuration(inv.duration_ms))
      : inv.error
        ? `failed (${inv.error})`
        : 'failed',
  }));
}

/** One document's cited passages, grouped for the "Sources used" strip (#248). */
export interface CitationGroup {
  documentId: string;
  documentName: string;
  /** The passages cited from this document, each with its FLAT 1-based number. */
  passages: { citation: UiCitation; number: number }[];
  /**
   * The reader no longer has access to this document (#536), so the server sent
   * the citation shell without its passage or filename. The group is still
   * rendered — the answer really was grounded — but as unavailable, and its
   * passages do not open, because there is nothing behind them to show.
   */
  redacted: boolean;
}

/**
 * Group citations by document for the "Sources used" strip, preserving
 * first-appearance order (#248). A grounded answer often cites several passages
 * of the SAME document; rendering one card per passage repeats the document N
 * times. Grouping shows one card per document with its passage numbers.
 *
 * The `number` is the citation's FLAT 1-based index across ALL citations (not a
 * per-group index), so it still matches any inline `[n]` marker the model wrote
 * in the answer — grouping is visual only; it never renumbers.
 */
export function groupCitationsByDocument(citations: UiCitation[]): CitationGroup[] {
  const documentCitations = citations.filter(
    (citation): citation is Extract<UiCitation, { kind: 'document' }> =>
      citation.kind === 'document',
  );
  const order: string[] = [];
  const byDoc = new Map<string, CitationGroup>();
  documentCitations.forEach((citation, i) => {
    let group = byDoc.get(citation.documentId);
    if (!group) {
      group = {
        documentId: citation.documentId,
        documentName: citation.documentName,
        passages: [],
        redacted: citation.redacted === true,
      };
      byDoc.set(citation.documentId, group);
      order.push(citation.documentId);
    }
    group.passages.push({ citation, number: i + 1 });
  });
  return order.map((id) => byDoc.get(id) as CitationGroup);
}

/**
 * Split a citation snippet into highlight runs for the SourceInspector. We
 * don't get sub-span offsets within the snippet from the wire, so the whole
 * cited passage is the highlight — which is exactly what was cited.
 */
export function passageFromCitation(citation: Pick<UiCitation, 'snippet'>): SourcePassage {
  const text = citation.snippet.trim();
  if (!text) return { runs: [] };
  return { runs: [{ text, highlight: true }] };
}

/** One label/value row of the source-inspector metadata grid (#120). */
export interface MetadataRow {
  label: string;
  value: string;
  /** True when the wire doesn't carry this field — rendered muted, never faked. */
  unknown: boolean;
}

/**
 * The values we genuinely have to drive the inspector metadata grid (#120). The
 * chat/citation wire (Citation / ChatCitation, spec 0004 INV-3) carries NONE of
 * these indexing-provenance fields: not the owner, not a last-modified date, and
 * not a last-indexed timestamp. Media citations can carry a player-relative
 * timestamp, but that locates a spoken passage; it says nothing about indexing
 * recency. The answer/message time likewise says only when the answer was
 * produced. Presenting either as "Last indexed" would fabricate provenance, so
 * every field here defaults to absent and `sourceMetadataRows` renders "Not
 * available" rather than invent a value.
 * A field lights up honestly only if a source ever actually carries it — which
 * requires it on the wire (a separate search-result contract carries indexing
 * metadata; the chat citation wire does not). See the regression test in
 * presentation.test.ts.
 */
export interface SourceMetadataInput {
  /** Source/document owner, when known (currently never on the chat wire). */
  owner?: string | undefined;
  /** Last-modified label, when known (currently never on the chat wire). */
  lastModified?: string | undefined;
  /**
   * Last-indexed label, when known (currently never on the chat wire — the
   * citation contract carries no indexing timestamp, so do not pass its media
   * offset or the answer/message time here; neither is source indexing).
   */
  lastIndexed?: string | undefined;
}

/** Shown for a field the wire doesn't carry — honest, never a fabricated value. */
export const METADATA_UNKNOWN = 'Not available';

/**
 * Build the source-inspector metadata grid rows (owner / last-modified /
 * last-indexed — the wireframe grid, DESIGN.md §6 / chat.html). Each row always
 * renders so the grid shape is stable; a field with no real data is flagged
 * `unknown` and shown as "Not available" rather than invented (GUARD #120: never
 * surface backend-unsupported data).
 */
export function sourceMetadataRows({
  owner,
  lastModified,
  lastIndexed,
}: SourceMetadataInput): MetadataRow[] {
  const row = (label: string, value: string | undefined): MetadataRow =>
    value && value.trim()
      ? { label, value, unknown: false }
      : { label, value: METADATA_UNKNOWN, unknown: true };
  return [
    row('Owner', owner),
    row('Last modified', lastModified),
    row('Last indexed', lastIndexed),
  ];
}

/* ── history-sidebar presentation (issue #136) ─────────────────────────────
 * The chat-history list groups sessions by recency (Today / Yesterday / …) and
 * shows an honest meta line under each title. Both are derived only from fields
 * the session wire actually carries (message_count, model, updated_at) — we
 * never fabricate a "sources" count the chat-session contract doesn't provide. */

/** Recency bucket label for a session, by calendar day. Ordered newest-first. */
export type DayBucket = 'Today' | 'Yesterday' | 'Previous 7 days' | 'Older';

const DAY_MS = 24 * 60 * 60 * 1000;

/** Midnight (local) of the day containing `ms`. */
function startOfDay(ms: number): number {
  const d = new Date(ms);
  d.setHours(0, 0, 0, 0);
  return d.getTime();
}

/**
 * Which recency bucket a timestamp falls in, by *calendar* day difference (so a
 * 9pm message and a 1am message the next morning read as "Yesterday", not "16h
 * ago"). Absent/unparseable timestamps and future dates fall back to "Today".
 */
export function dayBucket(iso: string | undefined, now: number = Date.now()): DayBucket {
  if (!iso) return 'Today';
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return 'Today';
  const diffDays = Math.round((startOfDay(now) - startOfDay(then)) / DAY_MS);
  if (diffDays <= 0) return 'Today';
  if (diffDays === 1) return 'Yesterday';
  if (diffDays <= 7) return 'Previous 7 days';
  return 'Older';
}

const BUCKET_ORDER: DayBucket[] = ['Today', 'Yesterday', 'Previous 7 days', 'Older'];

export interface SessionGroup {
  label: DayBucket;
  sessions: ChatSession[];
}

/**
 * Group sessions into recency buckets, newest-first within each bucket and
 * buckets in newest-first order. Empty buckets are dropped so the sidebar only
 * shows day headers that have content.
 */
export function groupSessionsByDay(
  sessions: ChatSession[],
  now: number = Date.now(),
): SessionGroup[] {
  const sorted = [...sessions].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
  const byBucket = new Map<DayBucket, ChatSession[]>();
  for (const s of sorted) {
    const bucket = dayBucket(s.updated_at, now);
    const list = byBucket.get(bucket) ?? [];
    list.push(s);
    byBucket.set(bucket, list);
  }
  return BUCKET_ORDER.filter((b) => byBucket.has(b)).map((label) => ({
    label,
    sessions: byBucket.get(label) ?? [],
  }));
}

/**
 * The one-line meta under a session title, e.g. "4 messages · opus · 2h ago".
 * Only fields the session wire carries are used (message_count, model id tail,
 * updated_at) — never a fabricated source count. Parts with no value are omitted.
 */
export function sessionMeta(session: ChatSession, now: number = Date.now()): string {
  const parts: string[] = [];
  const n = session.message_count;
  parts.push(n === 1 ? '1 message' : `${n} messages`);
  const model = modelBadgeLabel(session.model);
  if (model) parts.push(model);
  const updated = relativeTime(session.updated_at, now);
  if (updated) parts.push(updated);
  return parts.join(' · ');
}

/* ── knowledge modes + web disclosure (issue #221, epic E3-12) ──────────────
 * The composer surfaces which knowledge modes the next answer may draw on, and
 * a settled answer discloses which modes it actually used. Both are derived here
 * (pure) from the session scope + the turn's citations/tools so every edge (no
 * assistant scope, web disabled, no web result) is unit-testable off React. */

/** The default knowledge modes for an ad-hoc chat (no launching assistant). */
export const DEFAULT_CHAT_MODES: readonly KnowledgeMode[] = ['company', 'uploaded'] as const;

/**
 * The web toggle's reason string when web is not enabled for this session
 * (governed / off by default — ADR-0014). Shown on the disabled toggle so the
 * user learns WHY, never a silent no-op. The copy must name the REAL path to
 * web access — an ad-hoc chat has no per-chat web setting, so pointing at one
 * is a dead end (#378).
 */
export const WEB_DISABLED_REASON =
  'Web search is off for this chat. To use it, start a chat from an assistant that allows web access (Assistants → Start chat).';

/** Modes that can ever be active: `model` is never honoured (#581). */
function withoutModel(modes: readonly KnowledgeMode[]): KnowledgeMode[] {
  return modes.filter((m) => m !== 'model');
}

/**
 * The initial composer mode selection for a session. From an assistant we seed
 * the assistant's declared modes; an ad-hoc chat falls back to the corpus
 * default. WEB is only pre-selected if the assistant actually declared it.
 * `model` is dropped even if listed — answers are always grounded (#581).
 */
export function initialModes(scopeModes: readonly KnowledgeMode[] | undefined): KnowledgeMode[] {
  if (scopeModes && scopeModes.length > 0) return withoutModel(scopeModes);
  return [...DEFAULT_CHAT_MODES];
}

/**
 * The modes to display for a session, from its server-authoritative effective
 * scope (#581). A non-null scope is used as-is (minus `model`, defensively —
 * the server never sends it); a CONFIRMED ad-hoc session (`null` scope from
 * the server) falls back to the corpus default. Callers must not pass an
 * unloaded query's `undefined` here as if it were ad-hoc — loading is its own
 * state, which is exactly how web used to vanish on reload.
 */
export function modesFromEffectiveScope(scope: EffectiveKnowledgeScope | null): KnowledgeMode[] {
  if (scope) return withoutModel(scope.modes);
  return [...DEFAULT_CHAT_MODES];
}

/** Why a mode the pinned version excludes is disabled (#581). */
export const MODE_EXCLUDED_REASON =
  "Not included in this assistant's knowledge scope. The scope is set by the published assistant and can't be changed in chat.";

/**
 * Per-mode availability from the server effective scope (#581). For an
 * assistant-bound session a mode is available only when the pinned version
 * includes it; excluded modes are disabled WITH a reason. For an ad-hoc
 * session (`null`) web fails closed as before. `model` is never available.
 */
export function availabilityFromEffectiveScope(
  scope: EffectiveKnowledgeScope | null,
): Partial<Record<KnowledgeMode, ModeAvailability>> {
  if (!scope) return modeAvailability(undefined);
  const included = new Set(withoutModel(scope.modes));
  const entry = (mode: KnowledgeMode): ModeAvailability =>
    included.has(mode) ? { available: true } : { available: false, reason: MODE_EXCLUDED_REASON };
  return {
    company: entry('company'),
    uploaded: entry('uploaded'),
    web: entry('web'),
    model: { available: false, reason: MODEL_NOT_USED_REASON },
  };
}

/**
 * Per-mode availability for the composer control. WEB is available only when the
 * session's scope includes it; otherwise it is disabled WITH a reason (E3-12
 * negative / AC-3). `model` is never available (#581). Retrieval is still
 * permission-gated server-side (INV-2).
 */
export function modeAvailability(
  scopeModes: readonly KnowledgeMode[] | undefined,
): Partial<Record<KnowledgeMode, ModeAvailability>> {
  const webAllowed = (scopeModes ?? []).includes('web');
  return {
    web: webAllowed ? { available: true } : { available: false, reason: WEB_DISABLED_REASON },
    model: { available: false, reason: MODEL_NOT_USED_REASON },
  };
}

/**
 * Whether an answer used web search — the trigger for the "web sources were
 * used" disclosure (E3-12: answers disclose which modes were used). True when a
 * web citation is present, OR a `web_search` tool ran (a web lookup happened
 * even if it produced no citation). Purely derived from what the turn has.
 */
export function usedWebSearch(citations: UiCitation[], tools: ToolActivity[]): boolean {
  if (citations.some((c) => kindOfCitation(c) === 'web')) return true;
  return tools.some((t) => t.tool === 'web_search');
}

/**
 * Split citations into web vs corpus-document groups, preserving order. The
 * renderer shows each group distinctly (#221 AC-2). Classification is by URL
 * presence until the contract types it (see citation.ts TODO).
 */
export function partitionCitations(citations: UiCitation[]): {
  web: Extract<UiCitation, { kind: 'web' }>[];
  documents: Extract<UiCitation, { kind: 'document' }>[];
} {
  const web: Extract<UiCitation, { kind: 'web' }>[] = [];
  const documents: Extract<UiCitation, { kind: 'document' }>[] = [];
  for (const c of citations) {
    if (c.kind === 'web') web.push(c);
    else documents.push(c);
  }
  return { web, documents };
}

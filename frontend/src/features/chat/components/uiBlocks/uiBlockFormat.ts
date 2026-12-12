/**
 * Pure formatting, theme-token color resolution, citation matching, and
 * OWASP-hardened CSV export helpers for evidence-bound UI blocks (ADR-0041, #1070).
 */
import type {
  ChartColorToken,
  TableColumnDataType,
  UiBlockCellValue,
  UiBlockChartAccessibleTable,
  UiBlockCitationKind,
  UiBlockCitationRef,
  UiBlockKind,
  UiBlockRedactedReason,
} from '@/api';
import type { UiCitation } from '../../model/citation';

export const CITATION_KIND_LABELS: Record<UiBlockCitationKind, string> = {
  document_passage: 'Document passage',
  dataset_cell: 'Dataset cell',
  query_execution: 'SQL query execution',
  code_run: 'Sandbox computation',
  artifact: 'Verified artifact',
};

export const REDACTED_KIND_NOUN: Record<UiBlockKind, string> = {
  table: 'table',
  chart: 'chart',
  kpi_grid: 'KPI summary',
};

export const REDACTED_REASON_COPY: Record<UiBlockRedactedReason, string> = {
  permission_revoked: 'Access to the underlying source is no longer available.',
  source_expired: 'The underlying source has expired.',
  source_unavailable: 'The underlying source is currently unavailable.',
};

const NUMERIC_COLUMN_TYPES = new Set<TableColumnDataType>([
  'number',
  'integer',
  'decimal',
  'currency',
  'percent',
]);

/** True when a table column holds numeric data that should align right with tabular numerals. */
export function isNumericColumnType(dataType: TableColumnDataType): boolean {
  return NUMERIC_COLUMN_TYPES.has(dataType);
}

/** Format a verified cell value verbatim without inventing values for nulls. */
export function formatCellValue(value: UiBlockCellValue | undefined): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'boolean') return value ? 'True' : 'False';
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return '—';
    return value.toLocaleString('en-US', { maximumFractionDigits: 6 });
  }
  return value;
}

/** Resolve a contract `ChartColorToken` to a theme-aware CSS custom property. */
export function resolveChartColorToken(token: ChartColorToken | undefined, index: number): string {
  const effective: ChartColorToken =
    token ?? (['series_1', 'series_2', 'series_3', 'series_4'] as const)[index % 4] ?? 'series_1';
  switch (effective) {
    case 'series_1':
      return 'var(--lc-chart-series-1)';
    case 'series_2':
      return 'var(--lc-chart-series-2)';
    case 'series_3':
      return 'var(--lc-chart-series-3)';
    case 'series_4':
      return 'var(--lc-chart-series-4)';
    case 'accent':
      return 'var(--accent)';
    case 'muted':
      return 'var(--text-muted)';
    case 'positive':
      return 'var(--ok)';
    case 'negative':
      return 'var(--danger)';
    case 'warning':
      return 'var(--warn)';
  }
}

/**
 * Neutralize spreadsheet formula injection per OWASP CSV Injection guidance
 * (ADR-0041 §2): strip leading ASCII/Unicode whitespace & control chars when
 * inspecting the first meaningful character; if it is a formula trigger
 * (`=`, `+`, `-`, `@`, `|`, `%`), prefix with a single quote so spreadsheet
 * apps treat it as literal text.
 */
// eslint-disable-next-line no-control-regex
const FORMULA_TRIGGER_RE = /^[\u0000-\u0020\u00a0\u1680\u2000-\u200f\u2028-\u202f\ufeff]*[=+\-@|%]/;

export function neutralizeCsvField(raw: string): string {
  const safe = FORMULA_TRIGGER_RE.test(raw) ? `'${raw}` : raw;
  return `"${safe.replace(/"/g, '""')}"`;
}

/** Build an OWASP-hardened RFC-4180 CSV string from a chart's accessible table. */
export function buildAccessibleTableCsv(table: UiBlockChartAccessibleTable): string {
  const header = table.columns.map((col) =>
    neutralizeCsvField(col.unit ? `${col.label} (${col.unit})` : col.label),
  );
  const lines = [header.join(',')];
  for (const row of table.rows) {
    const cells = table.columns.map((col) => {
      const val = row.cells[col.key];
      if (val === null || val === undefined) return '""';
      if (typeof val === 'number') {
        return Number.isFinite(val) ? String(val) : '""';
      }
      if (typeof val === 'boolean') {
        return val ? 'true' : 'false';
      }
      return neutralizeCsvField(val);
    });
    lines.push(cells.join(','));
  }
  return lines.join('\r\n');
}

/** Convert an untrusted title into a safe ASCII filename slug. */
export function safeFilenameSlug(title: string, fallback: string): string {
  const slug = title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 48);
  return slug.length > 0 ? slug : fallback;
}

/** Trigger a local browser download for a generated Blob without leaking globals. */
export function triggerBlobDownload(blob: Blob, filename: string): void {
  if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return;
  const url = URL.createObjectURL(blob);
  try {
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = filename;
    anchor.rel = 'noopener noreferrer';
    document.body.appendChild(anchor);
    anchor.click();
    document.body.removeChild(anchor);
  } finally {
    URL.revokeObjectURL(url);
  }
}

/** Deduplicate citation references by `(handle, kind, ref_id)` preserving arrival order. */
export function dedupeCitationRefs(refs: readonly UiBlockCitationRef[]): UiBlockCitationRef[] {
  const seen = new Set<string>();
  const out: UiBlockCitationRef[] = [];
  for (const ref of refs) {
    const key = `${ref.handle}:${ref.kind}:${ref.ref_id}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(ref);
  }
  return out;
}

/** Find a matching turn-level `UiCitation` for a block citation ref, if any. */
export function matchUiCitation(
  ref: UiBlockCitationRef,
  citations: readonly UiCitation[] | undefined,
): UiCitation | undefined {
  if (!citations || citations.length === 0) return undefined;
  return citations.find((c) => {
    if (c.handle && c.handle === ref.handle) return true;
    if (c.kind === 'document' && ref.document_id && c.documentId === ref.document_id) return true;
    return false;
  });
}

/**
 * Formula-safe CSV serialization & download for verified analytical tables
 * (ADR-0041 §2, Issue #1069 AC-3/AC-N).
 *
 * Security invariants:
 * - OWASP CSV / Formula Injection neutralization: any untrusted string value
 *   (or header label) whose first character — or first non-whitespace/control
 *   character — is a spreadsheet formula operator (`=`, `+`, `-`, `@`, `\t`,
 *   `\r`, `\n`, or fullwidth Unicode equivalents `＝`, `＋`, `－`, `＠`) is
 *   prefixed with a single quote (`'`) so spreadsheet clients treat it strictly
 *   as literal text.
 * - Canonical RFC 4180 quoting: internal double-quotes are doubled (`""`), and
 *   fields containing commas, quotes, CR, or LF are wrapped in double-quotes to
 *   preserve an unambiguous single-field boundary.
 * - Pure, chat-runtime-free module so the SQL workspace (#1039) can reuse it
 *   directly.
 */
import type { TableUiBlock, UiBlockCellValue, UiBlockTableColumn, UiBlockTableRow } from '@/api';

/**
 * Leading characters that trigger formula execution or delimiter ambiguity in
 * Excel, LibreOffice Calc, and Google Sheets (OWASP CSV Injection + fullwidth
 * Unicode operator variants).
 */
const DANGEROUS_START_RE = /^[=+\-@\t\r\n\uFF1D\uFF0B\uFF0D\uFF20]/;

/**
 * Leading whitespace or ASCII control characters followed by a spreadsheet
 * formula operator (catches payloads like `"  =CMD|..."` or `"\u000b+1+1"`).
 */
// eslint-disable-next-line no-control-regex
const LEADING_WS_FORMULA_RE = /^[\s\u0000-\u001f\u007f-\u009f]+[=+\-@\uFF1D\uFF0B\uFF0D\uFF20]/;

/**
 * Neutralize a string cell or header against spreadsheet formula injection.
 * Always prefixes dangerous strings with a leading single quote (`'`).
 */
export function neutralizeCsvFormula(text: string): string {
  if (text.length === 0) return text;
  if (DANGEROUS_START_RE.test(text) || LEADING_WS_FORMULA_RE.test(text)) {
    return `'${text}`;
  }
  return text;
}

/**
 * RFC 4180 field encoding after formula-injection neutralization.
 *
 * - `null` / `undefined` → empty field `""` (unquoted empty cell).
 * - Finite `number` → canonical numeric encoding (negative numbers like `-42.5`
 *   are guaranteed numeric, never formula expressions).
 * - `boolean` → `true` / `false`.
 * - `string` → neutralized via `neutralizeCsvFormula` and RFC 4180 quoted when
 *   needed.
 */
export function encodeCsvCell(value: UiBlockCellValue | undefined): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'number') {
    return Number.isFinite(value) ? String(value) : '';
  }
  if (typeof value === 'boolean') {
    return value ? 'true' : 'false';
  }
  const safe = neutralizeCsvFormula(value);
  return quoteCsvField(safe);
}

/**
 * Quote a CSV field per RFC 4180 when it contains commas, double-quotes,
 * carriage returns, or line feeds.
 */
export function quoteCsvField(value: string): string {
  if (/[",\r\n]/.test(value)) {
    return `"${value.replace(/"/g, '""')}"`;
  }
  return value;
}

/**
 * Serialize table columns and rows into RFC 4180 formula-safe CSV text
 * (`\r\n` line endings). Column headers are neutralized with the exact same
 * OWASP formula guard as string cells.
 */
export function buildTableCsv(
  columns: readonly UiBlockTableColumn[],
  rows: readonly UiBlockTableRow[],
): string {
  const headerLine = columns
    .map((col) => {
      const label = col.unit ? `${col.label} (${col.unit})` : col.label;
      return quoteCsvField(neutralizeCsvFormula(label));
    })
    .join(',');

  const bodyLines = rows.map((row) =>
    columns.map((col) => encodeCsvCell(row.cells[col.key])).join(','),
  );

  return [headerLine, ...bodyLines].join('\r\n');
}

/**
 * Produce a safe download filename `<sanitized-title>.csv` from a table title.
 * Strips path separators, control characters, and unsafe punctuation; falls
 * back to `table.csv` if nothing remains.
 */
export function sanitizeCsvFilename(title: string): string {
  const slug = title
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/-+/g, '-')
    .replace(/^[-.]+|[-.]+$/g, '')
    .slice(0, 80);

  const base = slug.length > 0 ? slug : 'table';
  return base.endsWith('.csv') ? base : `${base}.csv`;
}

/**
 * Trigger an audited/governed browser download of a `TableUiBlock` as
 * `<sanitized-title>.csv`. Returns the generated filename and CSV content for
 * callers and tests.
 */
export function downloadTableCsv(
  block: Pick<TableUiBlock, 'title' | 'columns' | 'rows'>,
  rows: readonly UiBlockTableRow[] = block.rows,
): { filename: string; csv: string } {
  const csv = buildTableCsv(block.columns, rows);
  const filename = sanitizeCsvFilename(block.title);
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  try {
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.rel = 'noopener noreferrer';
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  } finally {
    URL.revokeObjectURL(url);
  }
  return { filename, csv };
}

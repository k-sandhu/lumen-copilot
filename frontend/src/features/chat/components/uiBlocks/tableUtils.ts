/**
 * Pure formatting, alignment, sorting, and pagination helpers for verified
 * analytical tables (Issue #1069, ADR-0041).
 *
 * Kept pure and independent of the chat runtime so the SQL workspace (#1039)
 * can reuse the same typed formatting and sorting semantics.
 */
import type {
  TableColumnDataType,
  TableSortDirection,
  UiBlockCellValue,
  UiBlockCitationKind,
  UiBlockTableColumn,
  UiBlockTableRow,
} from '@/api';

const NUMERIC_TYPES: ReadonlySet<TableColumnDataType> = new Set([
  'number',
  'integer',
  'decimal',
  'currency',
  'percent',
]);

const TEMPORAL_TYPES: ReadonlySet<TableColumnDataType> = new Set(['date', 'datetime']);

/** True for numeric columns that align right and use tabular numerals. */
export function isNumericColumnType(dataType: TableColumnDataType): boolean {
  return NUMERIC_TYPES.has(dataType);
}

/** True for numeric and temporal columns that require `tabular-nums`. */
export function isTabularColumnType(dataType: TableColumnDataType): boolean {
  return NUMERIC_TYPES.has(dataType) || TEMPORAL_TYPES.has(dataType);
}

/**
 * Format a verified cell value for display without rounding away exact
 * precision (ADR-0041 §1: exact typed values are preserved; null is distinct
 * from 0 or empty string).
 */
export function formatCellValue(
  value: UiBlockCellValue | undefined,
  column: UiBlockTableColumn,
): { text: string; isNull: boolean } {
  if (value === null || value === undefined) {
    return { text: '—', isNull: true };
  }

  if (typeof value === 'boolean') {
    return { text: value ? 'True' : 'False', isNull: false };
  }

  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      return { text: '—', isNull: true };
    }
    if (column.data_type === 'integer') {
      return {
        text: new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 }).format(value),
        isNull: false,
      };
    }
    if (column.data_type === 'percent') {
      const formatted = new Intl.NumberFormat('en-US', {
        maximumFractionDigits: 6,
      }).format(value);
      return { text: `${formatted}%`, isNull: false };
    }
    if (column.data_type === 'currency') {
      const currencyCode =
        column.unit && /^[A-Z]{3}$/.test(column.unit.trim()) ? column.unit.trim() : undefined;
      if (currencyCode) {
        try {
          return {
            text: new Intl.NumberFormat('en-US', {
              style: 'currency',
              currency: currencyCode,
              minimumFractionDigits: 2,
              maximumFractionDigits: 6,
            }).format(value),
            isNull: false,
          };
        } catch {
          // Fall through to plain numeric formatting if the unit isn't a valid ISO code.
        }
      }
      return {
        text: new Intl.NumberFormat('en-US', {
          minimumFractionDigits: 2,
          maximumFractionDigits: 6,
        }).format(value),
        isNull: false,
      };
    }
    return {
      text: new Intl.NumberFormat('en-US', { maximumFractionDigits: 10 }).format(value),
      isNull: false,
    };
  }

  // String values — keep exact verified text (dates/datetimes remain exact ISO
  // or server-formatted strings so timezone/precision is never distorted).
  return { text: value, isNull: false };
}

function toNumericComparable(value: UiBlockCellValue): number | null {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === 'string') {
    const cleaned = value.trim().replace(/[$,%\s,]/g, '');
    if (cleaned.length === 0) return null;
    const parsed = Number(cleaned);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function toTimestampComparable(value: UiBlockCellValue): number | null {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (trimmed.length === 0) return null;
    const ms = Date.parse(trimmed);
    return Number.isNaN(ms) ? null : ms;
  }
  return null;
}

const STRING_COLLATOR = new Intl.Collator('en-US', { numeric: true, sensitivity: 'base' });

/**
 * Typed comparator for two cell values in a column.
 * Always places `null`/`undefined` values at the end regardless of sort
 * direction so missing data never crowds the top of sorted results.
 */
export function compareCellValues(
  a: UiBlockCellValue | undefined,
  b: UiBlockCellValue | undefined,
  dataType: TableColumnDataType,
  direction: TableSortDirection,
): number {
  const aNull = a === null || a === undefined;
  const bNull = b === null || b === undefined;
  if (aNull && bNull) return 0;
  if (aNull) return 1;
  if (bNull) return -1;

  const mult = direction === 'asc' ? 1 : -1;

  if (NUMERIC_TYPES.has(dataType)) {
    const numA = toNumericComparable(a);
    const numB = toNumericComparable(b);
    if (numA !== null && numB !== null) {
      if (numA !== numB) return (numA - numB) * mult;
      return 0;
    }
    if (numA !== null) return -1;
    if (numB !== null) return 1;
  }

  if (TEMPORAL_TYPES.has(dataType)) {
    const tsA = toTimestampComparable(a);
    const tsB = toTimestampComparable(b);
    if (tsA !== null && tsB !== null) {
      if (tsA !== tsB) return (tsA - tsB) * mult;
      return 0;
    }
    if (tsA !== null) return -1;
    if (tsB !== null) return 1;
  }

  if (dataType === 'boolean') {
    const boolA = typeof a === 'boolean' ? (a ? 1 : 0) : a === 'true' ? 1 : 0;
    const boolB = typeof b === 'boolean' ? (b ? 1 : 0) : b === 'true' ? 1 : 0;
    if (boolA !== boolB) return (boolA - boolB) * mult;
    return 0;
  }

  return STRING_COLLATOR.compare(String(a), String(b)) * mult;
}

/**
 * Stable client-side sort of table rows by a column key and direction.
 * Ties preserve the original row order.
 */
export function sortTableRows(
  rows: readonly UiBlockTableRow[],
  column: UiBlockTableColumn | undefined,
  direction: TableSortDirection,
): UiBlockTableRow[] {
  if (!column) return [...rows];
  return rows
    .map((row, idx) => ({ row, idx }))
    .sort((left, right) => {
      const cmp = compareCellValues(
        left.row.cells[column.key],
        right.row.cells[column.key],
        column.data_type,
        direction,
      );
      return cmp !== 0 ? cmp : left.idx - right.idx;
    })
    .map((entry) => entry.row);
}

/** Human-readable label for a citation reference kind (for tooltips & ARIA). */
export function citationKindLabel(kind: UiBlockCitationKind): string {
  switch (kind) {
    case 'dataset_cell':
      return 'dataset cell';
    case 'query_execution':
      return 'query execution';
    case 'code_run':
      return 'code run';
    case 'artifact':
      return 'artifact';
    case 'document_passage':
      return 'document passage';
  }
}

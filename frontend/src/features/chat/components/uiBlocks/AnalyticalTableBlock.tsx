/**
 * Verified Analytical Table block (`UiBlock(kind="table")`) — Craft-First
 * Operate-mode inline DataGrid (ADR-0041, Issue #1069).
 *
 * Reusable by both Chat (`MessageBubble`) and the SQL workspace (#1039): holds
 * zero coupling to `chatStore`, `useChatStream`, or any chat-specific hooks.
 *
 * Features:
 * - Flat 1px hairline border (`var(--border)`), zero shadows/glows/eyebrows.
 * - `tabular-nums` alignment for numeric and temporal columns, responsive
 *   horizontal scroll container with sticky column headers.
 * - Accessible client-side sorting (typed numeric/date/boolean/string
 *   comparator, `aria-sort` on sortable headers).
 * - Client-side pagination (page size selector, prev/next, `tabular-nums` row
 *   range) plus server-slice completeness/truncation disclosure.
 * - Provenance badge (`Verbatim` vs `Derived`) and clickable citation pills.
 * - Formula-safe CSV export (OWASP CSV injection guard + RFC 4180 quoting).
 * - Minimal leak-free redacted shell when `block.status === 'redacted'`.
 */
import { useEffect, useId, useMemo, useState } from 'react';
import type {
  RedactedUiBlock,
  TableSortDirection,
  TableUiBlock,
  UiBlockCitationRef,
  UiBlockTableSort,
} from '@/api';
import { cn } from '@/lib/cn';
import { RedactedBlockShell } from './RedactedBlockShell';
import { downloadTableCsv } from './csvExport';
import {
  citationKindLabel,
  formatCellValue,
  isNumericColumnType,
  isTabularColumnType,
  sortTableRows,
} from './tableUtils';
import './uiBlocks.css';

const STANDARD_PAGE_SIZES = [10, 25, 50] as const;

export interface AnalyticalTableBlockProps {
  block: TableUiBlock | RedactedUiBlock;
  /**
   * Called when the user clicks a citation reference pill (e.g. `Q1`, `A1`, `S1`).
   * Return `true` if handled externally (e.g. opening the citation inspector) to
   * suppress the inline provenance detail strip.
   */
  onSelectCitation?: (ref: UiBlockCitationRef) => boolean | void;
  /**
   * Governed export gate (Issue #1059 / #1069 AC-3). Defaults to `true`; when
   * `false`, the CSV export control is disabled with an explanatory label.
   */
  exportAllowed?: boolean;
  /** Optional initial client page size (defaults to min(10, pagination.page_size)). */
  defaultPageSize?: number;
  className?: string;
}

function SortIcon({ direction }: { direction: TableSortDirection | null }) {
  return (
    <svg
      viewBox="0 0 24 24"
      className={cn('lc-icon lc-atable__sort-icon', direction && 'lc-atable__sort-icon--active')}
      aria-hidden="true"
      focusable="false"
    >
      {direction === 'asc' ? (
        <path d="m7 14 5-5 5 5" />
      ) : direction === 'desc' ? (
        <path d="m7 10 5 5 5-5" />
      ) : (
        <path d="m8 9 4-4 4 4M16 15l-4 4-4-4" />
      )}
    </svg>
  );
}

function DownloadIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      className="lc-icon lc-atable__btn-icon"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M12 3v12m0 0-4-4m4 4 4-4M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2" />
    </svg>
  );
}

export function AnalyticalTableBlock({
  block,
  onSelectCitation,
  exportAllowed = true,
  defaultPageSize,
  className,
}: AnalyticalTableBlockProps) {
  if (block.status === 'redacted') {
    return <RedactedBlockShell block={block} />;
  }

  return (
    <ActiveAnalyticalTable
      block={block}
      onSelectCitation={onSelectCitation}
      exportAllowed={exportAllowed}
      defaultPageSize={defaultPageSize}
      className={className}
    />
  );
}

interface ActiveAnalyticalTableProps {
  block: TableUiBlock;
  onSelectCitation?: ((ref: UiBlockCitationRef) => boolean | void) | undefined;
  exportAllowed: boolean;
  defaultPageSize?: number | undefined;
  className?: string | undefined;
}

function ActiveAnalyticalTable({
  block,
  onSelectCitation,
  exportAllowed,
  defaultPageSize,
  className,
}: ActiveAnalyticalTableProps) {
  const titleId = useId();
  const pageSizeSelectId = useId();

  const initialPageSize = useMemo(() => {
    const raw = defaultPageSize ?? Math.min(10, Math.max(1, block.pagination.page_size));
    return Math.max(1, Math.floor(raw));
  }, [defaultPageSize, block.pagination.page_size]);

  const pageSizeOptions = useMemo(() => {
    const unique = new Set<number>([...STANDARD_PAGE_SIZES, initialPageSize]);
    return [...unique].sort((a, b) => a - b);
  }, [initialPageSize]);

  const [sort, setSort] = useState<UiBlockTableSort | null>(() => block.sort ?? null);
  const [pageSize, setPageSize] = useState<number>(initialPageSize);
  const [page, setPage] = useState<number>(1);
  const [selectedCitation, setSelectedCitation] = useState<UiBlockCitationRef | null>(null);

  // Reset interactive state when a different block replaces this slot.
  useEffect(() => {
    setSort(block.sort ?? null);
    setPageSize(initialPageSize);
    setPage(1);
    setSelectedCitation(null);
  }, [block.block_id, block.sort, initialPageSize]);

  const activeSortColumn = useMemo(
    () => (sort ? block.columns.find((col) => col.key === sort.column_key) : undefined),
    [block.columns, sort],
  );

  const sortedRows = useMemo(
    () =>
      sort && activeSortColumn
        ? sortTableRows(block.rows, activeSortColumn, sort.direction)
        : block.rows,
    [block.rows, sort, activeSortColumn],
  );

  const totalLoadedRows = sortedRows.length;
  const totalPages = Math.max(1, Math.ceil(totalLoadedRows / pageSize));
  const currentPage = Math.min(page, totalPages);
  const startIndex = totalLoadedRows === 0 ? 0 : (currentPage - 1) * pageSize;
  const endIndex = Math.min(startIndex + pageSize, totalLoadedRows);

  const visibleRows = useMemo(
    () => sortedRows.slice(startIndex, endIndex),
    [sortedRows, startIndex, endIndex],
  );

  // Deduplicate citation pills by handle while preserving order.
  const uniqueCitationRefs = useMemo(() => {
    const seen = new Set<string>();
    const list: UiBlockCitationRef[] = [];
    for (const ref of block.citation_refs) {
      if (seen.has(ref.handle)) continue;
      seen.add(ref.handle);
      list.push(ref);
    }
    return list;
  }, [block.citation_refs]);

  const isTruncated = block.pagination.has_more || block.pagination.total_rows > block.rows.length;

  function handleSort(columnKey: string) {
    setSort((prev) => {
      if (prev && prev.column_key === columnKey) {
        return {
          column_key: columnKey,
          direction: prev.direction === 'asc' ? 'desc' : 'asc',
        };
      }
      return { column_key: columnKey, direction: 'asc' };
    });
    setPage(1);
  }

  function handlePageSizeChange(nextSize: number) {
    setPageSize(nextSize);
    setPage(1);
  }

  function handleExportCsv() {
    if (!exportAllowed || sortedRows.length === 0) return;
    downloadTableCsv(block, sortedRows);
  }

  function handleCitationClick(ref: UiBlockCitationRef) {
    const handledExternally = onSelectCitation?.(ref);
    if (handledExternally === true) {
      setSelectedCitation(null);
      return;
    }
    setSelectedCitation((prev) => (prev?.handle === ref.handle ? null : ref));
  }

  const provenanceLabel = block.provenance === 'verbatim' ? 'Verbatim' : 'Derived';
  const provenanceTooltip =
    block.provenance === 'verbatim'
      ? 'Values shown verbatim from the verified source dataset'
      : 'Values computed from verified source datasets';

  const rowRangeText =
    totalLoadedRows === 0
      ? '0 rows'
      : `Showing ${startIndex + 1}–${endIndex} of ${totalLoadedRows} ${totalLoadedRows === 1 ? 'row' : 'rows'}`;

  return (
    <section
      className={cn('lc-atable', className)}
      aria-labelledby={titleId}
      data-testid="analytical-table-block"
    >
      <header className="lc-atable__header">
        <div className="lc-atable__title-group">
          <div className="lc-atable__title-row">
            <h3 id={titleId} className="lc-atable__title">
              {block.title}
            </h3>
            <span
              className={cn(
                'lc-atable__provenance',
                block.provenance === 'verbatim'
                  ? 'lc-atable__provenance--verbatim'
                  : 'lc-atable__provenance--derived',
              )}
              title={provenanceTooltip}
            >
              {provenanceLabel}
            </span>
          </div>
          {block.subtitle && <p className="lc-atable__subtitle">{block.subtitle}</p>}
        </div>

        <div className="lc-atable__actions">
          <button
            type="button"
            className="lc-atable__export-btn"
            onClick={handleExportCsv}
            disabled={!exportAllowed || sortedRows.length === 0}
            aria-label={
              exportAllowed
                ? `Export ${block.title} as CSV`
                : `CSV export restricted for ${block.title}`
            }
            title={
              exportAllowed
                ? 'Download formula-safe CSV'
                : 'Export permission is required to download this table'
            }
          >
            <DownloadIcon />
            <span>Export CSV</span>
          </button>
        </div>
      </header>

      {isTruncated && (
        <div className="lc-atable__notice" role="status">
          <span>
            Showing {block.rows.length} of {block.pagination.total_rows} total rows in this verified
            slice.
          </span>
        </div>
      )}

      <div
        className="lc-atable__scroll"
        role="region"
        aria-label={`${block.title} data`}
        tabIndex={0}
      >
        <table className="lc-atable__table" aria-labelledby={titleId}>
          <caption className="sr-only">{block.title}</caption>
          <thead>
            <tr>
              {block.columns.map((col) => {
                const isSortable = col.sortable !== false;
                const isNumeric = isNumericColumnType(col.data_type);
                const isActive = sort?.column_key === col.key;
                const ariaSort: 'ascending' | 'descending' | 'none' | undefined = isSortable
                  ? isActive
                    ? sort.direction === 'asc'
                      ? 'ascending'
                      : 'descending'
                    : 'none'
                  : undefined;

                return (
                  <th
                    key={col.key}
                    scope="col"
                    aria-sort={ariaSort}
                    className={cn('lc-atable__th', isNumeric && 'lc-atable__th--num')}
                  >
                    {isSortable ? (
                      <button
                        type="button"
                        className="lc-atable__sort-btn"
                        onClick={() => handleSort(col.key)}
                        aria-label={`Sort by ${col.label}${col.unit ? ` (${col.unit})` : ''}`}
                      >
                        <span>
                          {col.label}
                          {col.unit ? (
                            <span className="lc-atable__col-unit"> ({col.unit})</span>
                          ) : null}
                        </span>
                        <SortIcon direction={isActive ? sort.direction : null} />
                      </button>
                    ) : (
                      <span className="lc-atable__th-static">
                        {col.label}
                        {col.unit ? (
                          <span className="lc-atable__col-unit"> ({col.unit})</span>
                        ) : null}
                      </span>
                    )}
                  </th>
                );
              })}
            </tr>
          </thead>

          <tbody className="lc-atable__tbody">
            {visibleRows.length === 0 ? (
              <tr>
                <td colSpan={block.columns.length} className="lc-atable__empty-cell">
                  No rows returned for this table.
                </td>
              </tr>
            ) : (
              visibleRows.map((row, idx) => (
                <tr key={row.row_index ?? startIndex + idx}>
                  {block.columns.map((col) => {
                    const formatted = formatCellValue(row.cells[col.key], col);
                    const isNumeric = isNumericColumnType(col.data_type);
                    const isTabular = isTabularColumnType(col.data_type);

                    return (
                      <td
                        key={col.key}
                        className={cn(
                          'lc-atable__td',
                          isNumeric && 'lc-atable__td--num',
                          !isNumeric && isTabular && 'lc-atable__td--tabular',
                          formatted.isNull && 'lc-atable__td--null',
                        )}
                        aria-label={formatted.isNull ? 'null' : undefined}
                      >
                        {formatted.text}
                      </td>
                    );
                  })}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      <footer className="lc-atable__footer">
        <span className="lc-atable__range" data-testid="table-row-range">
          {rowRangeText}
        </span>

        <div className="lc-atable__pager">
          <label className="lc-atable__pagesize" htmlFor={pageSizeSelectId}>
            <span>Rows</span>
            <select
              id={pageSizeSelectId}
              className="lc-atable__select"
              value={pageSize}
              onChange={(event) => handlePageSizeChange(Number(event.target.value))}
              aria-label="Rows per page"
            >
              {pageSizeOptions.map((size) => (
                <option key={size} value={size}>
                  {size}
                </option>
              ))}
            </select>
          </label>

          <span className="lc-atable__page-indicator" data-testid="table-page-indicator">
            Page {currentPage} of {totalPages}
          </span>

          <button
            type="button"
            className="lc-atable__page-btn"
            onClick={() => setPage((p) => Math.max(1, p - 1))}
            disabled={currentPage <= 1}
            aria-label="Previous page"
          >
            Previous
          </button>
          <button
            type="button"
            className="lc-atable__page-btn"
            onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
            disabled={currentPage >= totalPages}
            aria-label="Next page"
          >
            Next
          </button>
        </div>
      </footer>

      {uniqueCitationRefs.length > 0 && (
        <div className="lc-atable__citations" role="group" aria-label="Verified evidence citations">
          <span className="lc-atable__citations-label">Evidence</span>
          {uniqueCitationRefs.map((ref) => {
            const isSelected = selectedCitation?.handle === ref.handle;
            return (
              <button
                key={ref.handle}
                type="button"
                className="lc-atable__cite-pill"
                aria-pressed={isSelected}
                aria-label={`Inspect citation ${ref.handle} (${citationKindLabel(ref.kind)})`}
                onClick={() => handleCitationClick(ref)}
              >
                [{ref.handle}]
              </button>
            );
          })}
        </div>
      )}

      {selectedCitation && (
        <div className="lc-atable__cite-detail" role="region" aria-label="Citation provenance">
          <span className="lc-atable__cite-detail-text">
            <strong>[{selectedCitation.handle}]</strong> ·{' '}
            {citationKindLabel(selectedCitation.kind)}
            {selectedCitation.row_index !== undefined
              ? ` · Row ${selectedCitation.row_index + 1}`
              : ''}
          </span>
          <button
            type="button"
            className="lc-atable__cite-detail-close"
            onClick={() => setSelectedCitation(null)}
            aria-label="Dismiss citation details"
          >
            Close
          </button>
        </div>
      )}
    </section>
  );
}

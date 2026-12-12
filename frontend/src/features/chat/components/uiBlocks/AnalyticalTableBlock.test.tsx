/**
 * Comprehensive unit, accessibility, and security tests for verified analytical
 * tables in chat (Issue #1069, ADR-0041):
 * - Typed client-side sorting (`aria-sort`, numeric/date/string comparators, nulls last)
 * - Client-side pagination (page size selector, prev/next, `tabular-nums` row range)
 * - Numeric/date `tabular-nums` alignment & exact typed formatting (null vs 0)
 * - Provenance badges (`Verbatim` vs `Derived`) & clickable citation pills
 * - Redacted shell withholding (INV-2 / INV-3: zero leaked rows, headers, titles, or IDs)
 * - OWASP CSV formula-injection neutralization (`=CMD|...`, `+1+1`, `-1+1`, `@SUM(1+1)`,
 *   `\t`, `\r`, whitespace-prefixed & fullwidth Unicode operators) + RFC 4180 quoting
 * - Chat wiring (`reduceStream` for `event:ui_block`, `MessageBubble`, and `ChatThread`)
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type {
  ChatTableUiBlock,
  EventEnvelope,
  Message,
  RedactedUiBlock,
  TableUiBlock,
} from '@/api';
import { initialStreamState, reduceStream } from '../../model/streamReducer';
import type { UiCitation } from '../../model/citation';
import { MessageBubble } from '../MessageBubble';
import { ChatThread } from '../ChatThread';
import {
  AnalyticalTableBlock,
  UiBlockList,
  buildTableCsv,
  encodeCsvCell,
  neutralizeCsvFormula,
  sanitizeCsvFilename,
} from './index';

const UUID_1 = '11111111-1111-4111-8111-111111111111';
const UUID_2 = '22222222-2222-4222-8222-222222222222';
const UUID_3 = '33333333-3333-4333-8333-333333333333';
const UUID_4 = '44444444-4444-4444-8444-444444444444';
const UUID_5 = '55555555-5555-4555-8555-555555555555';
const UUID_6 = '66666666-6666-4666-8666-666666666666';
const UUID_7 = '77777777-7777-4777-8777-777777777777';

function makeTableBlock(overrides: Partial<TableUiBlock> = {}): TableUiBlock {
  return {
    schema_version: 1,
    block_id: UUID_1,
    kind: 'table',
    status: 'active',
    title: 'Q4 Regional Revenue',
    subtitle: 'Verified ledger snapshot',
    provenance: 'verbatim',
    citation_refs: [
      {
        handle: 'Q1',
        kind: 'dataset_cell',
        ref_id: UUID_4,
        dataset_ref: { dataset_id: UUID_2, revision_id: UUID_3 },
        row_index: 0,
        field_id: UUID_5,
      },
      {
        handle: 'A1',
        kind: 'code_run',
        ref_id: UUID_6,
      },
    ],
    evidence_handles: ['Q1', 'A1'],
    dataset_ref: { dataset_id: UUID_2, revision_id: UUID_3 },
    columns: [
      { field_id: UUID_5, key: 'region', label: 'Region', data_type: 'string', sortable: true },
      {
        field_id: UUID_6,
        key: 'revenue',
        label: 'Revenue',
        data_type: 'currency',
        unit: 'USD',
        sortable: true,
      },
      {
        field_id: UUID_7,
        key: 'closed_on',
        label: 'Closed On',
        data_type: 'date',
        sortable: true,
      },
      {
        key: 'notes',
        label: 'Notes',
        data_type: 'string',
        sortable: false,
      },
    ],
    rows: [
      {
        row_index: 0,
        cells: {
          region: 'EMEA',
          revenue: 900,
          closed_on: '2026-10-15',
          notes: 'Steady growth',
        },
      },
      {
        row_index: 1,
        cells: {
          region: 'APAC',
          revenue: 10000,
          closed_on: '2026-09-01',
          notes: 'Expansion quarter',
        },
      },
      {
        row_index: 2,
        cells: {
          region: 'North America',
          revenue: 2500,
          closed_on: '2026-11-20',
          notes: null,
        },
      },
      {
        row_index: 3,
        cells: {
          region: 'LATAM',
          revenue: null,
          closed_on: '2026-08-10',
          notes: 'Pending audit',
        },
      },
    ],
    pagination: { page: 1, page_size: 25, total_rows: 4, has_more: false, next_cursor: null },
    ...overrides,
  };
}

function makeRedactedBlock(
  reason: RedactedUiBlock['redacted_reason'] = 'permission_revoked',
): RedactedUiBlock {
  return {
    schema_version: 1,
    block_id: UUID_1,
    kind: 'table',
    status: 'redacted',
    redacted_reason: reason,
  };
}

function getColumnCellTexts(table: HTMLElement, colIndex: number): string[] {
  const rows = within(table).getAllByRole('row').slice(1); // skip header row
  return rows.map((row) => within(row).getAllByRole('cell')[colIndex]?.textContent ?? '');
}

describe('AnalyticalTableBlock', () => {
  it('renders numeric/date tabular-nums alignment, units, null vs 0, and provenance badges', () => {
    const block = makeTableBlock({
      provenance: 'verbatim',
      rows: [
        {
          row_index: 0,
          cells: {
            region: 'North America',
            revenue: 0,
            closed_on: '2026-10-01',
            notes: 'Zero rev',
          },
        },
        {
          row_index: 1,
          cells: { region: 'EMEA', revenue: null, closed_on: '2026-10-02', notes: null },
        },
      ],
      pagination: { page: 1, page_size: 25, total_rows: 2, has_more: false, next_cursor: null },
    });

    const { rerender } = render(<AnalyticalTableBlock block={block} />);

    expect(screen.getByRole('heading', { name: 'Q4 Regional Revenue' })).toBeInTheDocument();
    expect(screen.getByText('Verified ledger snapshot')).toBeInTheDocument();
    expect(screen.getByText('Verbatim')).toBeInTheDocument();
    expect(screen.getByText('(USD)')).toBeInTheDocument();

    const table = screen.getByRole('table', { name: 'Q4 Regional Revenue' });
    const headers = within(table).getAllByRole('columnheader');
    expect(headers[1]).toHaveClass('lc-atable__th--num');
    expect(headers[3]).not.toHaveAttribute('aria-sort'); // sortable: false

    const bodyRows = within(table).getAllByRole('row').slice(1);
    const firstRowCells = within(bodyRows[0]!).getAllByRole('cell');
    const secondRowCells = within(bodyRows[1]!).getAllByRole('cell');

    // Numeric currency cell has right-aligned tabular-nums class and preserves exact 0 ($0.00).
    expect(firstRowCells[1]).toHaveClass('lc-atable__td--num');
    expect(firstRowCells[1]).toHaveTextContent('$0.00');
    // Date cell carries tabular-nums class.
    expect(firstRowCells[2]).toHaveClass('lc-atable__td--tabular');
    expect(firstRowCells[2]).toHaveTextContent('2026-10-01');
    // Null cell is rendered distinctly as — with aria-label="null", never as $0.00.
    expect(secondRowCells[1]).toHaveClass('lc-atable__td--null');
    expect(secondRowCells[1]).toHaveTextContent('—');
    expect(secondRowCells[1]).toHaveAttribute('aria-label', 'null');

    // Derived provenance badge renders accurately.
    rerender(<AnalyticalTableBlock block={makeTableBlock({ provenance: 'derived' })} />);
    expect(screen.getByText('Derived')).toBeInTheDocument();
    expect(screen.queryByText('Verbatim')).not.toBeInTheDocument();
  });

  it('sorts client-side using typed numeric, date, and string comparators with aria-sort and nulls last', async () => {
    const user = userEvent.setup();
    render(<AnalyticalTableBlock block={makeTableBlock()} />);
    const table = screen.getByRole('table', { name: 'Q4 Regional Revenue' });

    const revenueHeader = within(table).getByRole('columnheader', { name: /revenue/i });
    expect(revenueHeader).toHaveAttribute('aria-sort', 'none');

    // Click Revenue → ascending numeric order (900 < 2500 < 10000, NOT string order '10000' < '2500' < '900'), null last.
    await user.click(within(revenueHeader).getByRole('button', { name: /sort by revenue/i }));
    expect(revenueHeader).toHaveAttribute('aria-sort', 'ascending');
    expect(getColumnCellTexts(table, 1)).toEqual(['$900.00', '$2,500.00', '$10,000.00', '—']);

    // Click Revenue again → descending numeric order, null STILL last.
    await user.click(within(revenueHeader).getByRole('button', { name: /sort by revenue/i }));
    expect(revenueHeader).toHaveAttribute('aria-sort', 'descending');
    expect(getColumnCellTexts(table, 1)).toEqual(['$10,000.00', '$2,500.00', '$900.00', '—']);

    // Click Closed On → ascending date order.
    const dateHeader = within(table).getByRole('columnheader', { name: /closed on/i });
    await user.click(within(dateHeader).getByRole('button', { name: /sort by closed on/i }));
    expect(dateHeader).toHaveAttribute('aria-sort', 'ascending');
    expect(revenueHeader).toHaveAttribute('aria-sort', 'none');
    expect(getColumnCellTexts(table, 2)).toEqual([
      '2026-08-10',
      '2026-09-01',
      '2026-10-15',
      '2026-11-20',
    ]);

    // Click Region → ascending alphabetical order.
    const regionHeader = within(table).getByRole('columnheader', { name: /region/i });
    await user.click(within(regionHeader).getByRole('button', { name: /sort by region/i }));
    expect(regionHeader).toHaveAttribute('aria-sort', 'ascending');
    expect(getColumnCellTexts(table, 0)).toEqual(['APAC', 'EMEA', 'LATAM', 'North America']);
  });

  it('paginates rows with page size selector, prev/next controls, tabular-nums range, and truncation disclosure', async () => {
    const user = userEvent.setup();
    const rows = Array.from({ length: 15 }, (_, idx) => ({
      row_index: idx,
      cells: {
        region: `Region ${String(idx + 1).padStart(2, '0')}`,
        revenue: (idx + 1) * 100,
        closed_on: `2026-10-${String((idx % 28) + 1).padStart(2, '0')}`,
        notes: `Row ${idx + 1}`,
      },
    }));

    const block = makeTableBlock({
      rows,
      pagination: { page: 1, page_size: 25, total_rows: 42, has_more: true, next_cursor: 'cur-2' },
    });

    render(<AnalyticalTableBlock block={block} />);

    // Truncation / completeness disclosure is surfaced honestly.
    expect(
      screen.getByText(/showing 15 of 42 total rows in this verified slice/i),
    ).toBeInTheDocument();

    // Default page size is 10 → Page 1 of 2, Showing 1–10 of 15 rows.
    expect(screen.getByTestId('table-row-range')).toHaveTextContent('Showing 1–10 of 15 rows');
    expect(screen.getByTestId('table-page-indicator')).toHaveTextContent('Page 1 of 2');
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Next page' })).toBeEnabled();

    const table = screen.getByRole('table', { name: 'Q4 Regional Revenue' });
    expect(within(table).getAllByRole('row')).toHaveLength(11); // 1 header + 10 rows

    // Next page → rows 11–15.
    await user.click(screen.getByRole('button', { name: 'Next page' }));
    expect(screen.getByTestId('table-row-range')).toHaveTextContent('Showing 11–15 of 15 rows');
    expect(screen.getByTestId('table-page-indicator')).toHaveTextContent('Page 2 of 2');
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Next page' })).toBeDisabled();
    expect(within(table).getAllByRole('row')).toHaveLength(6); // 1 header + 5 rows

    // Changing page size to 25 resets to Page 1 and shows all 15 rows.
    await user.selectOptions(screen.getByLabelText('Rows per page'), '25');
    expect(screen.getByTestId('table-row-range')).toHaveTextContent('Showing 1–15 of 15 rows');
    expect(screen.getByTestId('table-page-indicator')).toHaveTextContent('Page 1 of 1');
    expect(within(table).getAllByRole('row')).toHaveLength(16);
  });

  it('handles clickable citation reference pills cleanly', async () => {
    const user = userEvent.setup();
    const onSelectCitation = vi.fn();
    render(<AnalyticalTableBlock block={makeTableBlock()} onSelectCitation={onSelectCitation} />);

    const q1Button = screen.getByRole('button', { name: /inspect citation Q1/i });
    const a1Button = screen.getByRole('button', { name: /inspect citation A1/i });
    expect(q1Button).toHaveTextContent('[Q1]');
    expect(a1Button).toHaveTextContent('[A1]');

    await user.click(q1Button);
    expect(onSelectCitation).toHaveBeenCalledWith(
      expect.objectContaining({ handle: 'Q1', kind: 'dataset_cell', row_index: 0 }),
    );
    // Because onSelectCitation returned void (not externally handled), inline provenance opens.
    expect(screen.getByRole('region', { name: 'Citation provenance' })).toHaveTextContent(
      /\[Q1\].*dataset cell.*Row 1/i,
    );

    await user.click(screen.getByRole('button', { name: 'Dismiss citation details' }));
    expect(screen.queryByRole('region', { name: 'Citation provenance' })).not.toBeInTheDocument();
  });

  it('withholds all data in the redacted shell with zero row, column, title, or ID leakage (INV-2/INV-3)', () => {
    const { container, rerender } = render(
      <AnalyticalTableBlock block={makeRedactedBlock('permission_revoked')} />,
    );

    const shell = screen.getByTestId('redacted-ui-block');
    expect(shell).toHaveTextContent(/access to an underlying source was revoked/i);
    // Zero table DOM, zero export button, zero block UUID leaked.
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /export/i })).not.toBeInTheDocument();
    expect(container.textContent).not.toContain(UUID_1);
    expect(container.textContent).not.toContain('Q4 Regional Revenue');
    expect(container.textContent).not.toContain('EMEA');

    rerender(<AnalyticalTableBlock block={makeRedactedBlock('source_expired')} />);
    expect(screen.getByTestId('redacted-ui-block')).toHaveTextContent(/has expired/i);

    rerender(<AnalyticalTableBlock block={makeRedactedBlock('source_unavailable')} />);
    expect(screen.getByTestId('redacted-ui-block')).toHaveTextContent(/could not be verified/i);
  });

  it('disables CSV export when exportAllowed is false (#1059 governance gate)', async () => {
    const createUrl = vi.spyOn(URL, 'createObjectURL');
    render(<AnalyticalTableBlock block={makeTableBlock()} exportAllowed={false} />);

    const exportBtn = screen.getByRole('button', { name: /CSV export restricted/i });
    expect(exportBtn).toBeDisabled();
    expect(createUrl).not.toHaveBeenCalled();
    createUrl.mockRestore();
  });

  it('renders an honest empty state when a verified table has zero rows', () => {
    const emptyBlock = makeTableBlock({
      rows: [],
      pagination: { page: 1, page_size: 25, total_rows: 0, has_more: false, next_cursor: null },
    });
    render(<AnalyticalTableBlock block={emptyBlock} />);
    expect(screen.getByText('No rows returned for this table.')).toBeInTheDocument();
    expect(screen.getByTestId('table-row-range')).toHaveTextContent('0 rows');
    expect(screen.getByRole('button', { name: /export/i })).toBeDisabled();
  });
});

describe('Formula-safe CSV export (OWASP CSV injection guard)', () => {
  it('neutralizes leading =, +, -, @, tab, CR, whitespace-prefixed, and fullwidth operators', () => {
    expect(neutralizeCsvFormula("=CMD|' /C calc'!A0")).toBe("'=CMD|' /C calc'!A0");
    expect(neutralizeCsvFormula('+1+1')).toBe("'+1+1");
    expect(neutralizeCsvFormula('-1+1')).toBe("'-1+1");
    expect(neutralizeCsvFormula('@SUM(1+1)')).toBe("'@SUM(1+1)");
    expect(neutralizeCsvFormula('\t=2+2')).toBe("'\t=2+2");
    expect(neutralizeCsvFormula('\r=3+3')).toBe("'\r=3+3");
    expect(neutralizeCsvFormula('   =HYPERLINK("bad")')).toBe('\'   =HYPERLINK("bad")');
    expect(neutralizeCsvFormula('\uFF1D1+1')).toBe("'\uFF1D1+1");
    // Ordinary benign text is untouched.
    expect(neutralizeCsvFormula('North America')).toBe('North America');
    expect(neutralizeCsvFormula('')).toBe('');
  });

  it('applies RFC 4180 quoting and preserves canonical finite numbers', () => {
    expect(encodeCsvCell('Alpha, "Beta"')).toBe('"Alpha, ""Beta"""');
    expect(encodeCsvCell('=1+1,2')).toBe('"\'=1+1,2"');
    expect(encodeCsvCell(null)).toBe('');
    expect(encodeCsvCell(-42.5)).toBe('-42.5');
    expect(encodeCsvCell(true)).toBe('true');
  });

  it('neutralizes untrusted headers and hostile row payloads end-to-end on CSV download', async () => {
    const user = userEvent.setup();
    let capturedBlob: Blob | null = null;
    const createUrl = vi
      .spyOn(URL, 'createObjectURL')
      .mockImplementation((obj: Blob | MediaSource) => {
        capturedBlob = obj as Blob;
        return 'blob:test-csv';
      });
    const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    try {
      const hostileBlock = makeTableBlock({
        title: 'Q4 / Risk & Audit: Report!',
        columns: [
          { key: 'payload', label: '=HEADER_INJECT', data_type: 'string' },
          { key: 'formula', label: 'Formula', data_type: 'string' },
        ],
        rows: [
          { row_index: 0, cells: { payload: "=CMD|' /C calc'!A0", formula: '+1+1' } },
          { row_index: 1, cells: { payload: '-1+1', formula: '@SUM(1+1)' } },
          { row_index: 2, cells: { payload: '\t=2+2', formula: 'Safe, "quoted"\nline' } },
        ],
        pagination: { page: 1, page_size: 25, total_rows: 3, has_more: false, next_cursor: null },
      });

      const csv = buildTableCsv(hostileBlock.columns, hostileBlock.rows);
      const lines = csv.split('\r\n');
      expect(lines[0]).toBe("'=HEADER_INJECT,Formula");
      expect(lines[1]).toBe("'=CMD|' /C calc'!A0,'+1+1");
      expect(lines[2]).toBe("'-1+1,'@SUM(1+1)");
      expect(lines[3]).toBe('\'\t=2+2,"Safe, ""quoted""\nline"');

      expect(sanitizeCsvFilename(hostileBlock.title)).toBe('q4-risk-audit-report.csv');
      expect(sanitizeCsvFilename('   ///   ')).toBe('table.csv');

      render(<AnalyticalTableBlock block={hostileBlock} />);
      await user.click(
        screen.getByRole('button', { name: /export q4 \/ risk & audit: report! as csv/i }),
      );

      expect(createUrl).toHaveBeenCalledTimes(1);
      expect(clickSpy).toHaveBeenCalledTimes(1);
      expect(revokeUrl).toHaveBeenCalledWith('blob:test-csv');
      expect(capturedBlob).not.toBeNull();
      const blobText = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(reader.error);
        reader.readAsText(capturedBlob!);
      });
      expect(blobText).toBe(csv);
    } finally {
      createUrl.mockRestore();
      revokeUrl.mockRestore();
      clickSpy.mockRestore();
    }
  });
});

describe('Chat integration (streamReducer, MessageBubble, ChatThread)', () => {
  it('folds valid event:ui_block into StreamState, dedupes by block_id, drops invalid payloads, and preserves committed blocks on answer_retract', () => {
    const wsTableBlock: ChatTableUiBlock = {
      schemaVersion: 1,
      messageId: UUID_7,
      blockId: UUID_1,
      kind: 'table',
      status: 'active',
      title: 'Live Revenue Slice',
      provenance: 'verbatim',
      citationRefs: [
        {
          handle: 'Q1',
          kind: 'dataset_cell',
          refId: UUID_4,
          datasetRef: { datasetId: UUID_2, revisionId: UUID_3 },
          rowIndex: 0,
          fieldId: UUID_5,
        },
      ],
      datasetRef: { datasetId: UUID_2, revisionId: UUID_3 },
      columns: [
        { fieldId: UUID_5, key: 'region', label: 'Region', dataType: 'string' },
        { fieldId: UUID_6, key: 'revenue', label: 'Revenue', dataType: 'currency', unit: 'USD' },
      ],
      rows: [{ rowIndex: 0, cells: { region: 'North America', revenue: 5000 } }],
      pagination: { page: 1, pageSize: 25, totalRows: 1, hasMore: false, nextCursor: null },
    };

    const validEnv: EventEnvelope = {
      type: 'event',
      streamId: 'stream-1',
      seq: 1,
      name: 'ui_block',
      data: wsTableBlock,
    };
    const dupEnv: EventEnvelope = { ...validEnv, seq: 2 };
    const maliciousEnv: EventEnvelope = {
      type: 'event',
      streamId: 'stream-1',
      seq: 3,
      name: 'ui_block',
      data: { ...wsTableBlock, blockId: UUID_2, title: '<script>alert(1)</script>' },
    };
    const retractEnv: EventEnvelope = {
      type: 'event',
      streamId: 'stream-1',
      seq: 4,
      name: 'answer_retract',
      data: {},
    };

    const after = [validEnv, dupEnv, maliciousEnv, retractEnv].reduce(
      reduceStream,
      initialStreamState,
    );

    expect(after.uiBlocks).toHaveLength(1);
    expect(after.uiBlocks[0]).toMatchObject({
      block_id: UUID_1,
      kind: 'table',
      status: 'active',
      title: 'Live Revenue Slice',
    });
  });

  it('renders persisted Message.ui_blocks inside MessageBubble & ChatThread and wires matching citations to onOpenCitation', async () => {
    const user = userEvent.setup();
    const onOpenCitation = vi.fn();
    const docCitation: Extract<UiCitation, { kind: 'document' }> = {
      kind: 'document',
      id: 'cit-1',
      handle: 'S1',
      documentId: UUID_4,
      documentName: 'Q4-ledger.pdf',
      chunkId: UUID_5,
      snippet: 'Regional revenue summary',
      charStart: 0,
      charEnd: 24,
    };

    const block = makeTableBlock({
      citation_refs: [
        {
          handle: 'S1',
          kind: 'document_passage',
          ref_id: UUID_4,
          document_id: UUID_4,
          chunk_id: UUID_5,
        },
      ],
    });

    render(
      <MessageBubble
        role="assistant"
        content="Here is the verified breakdown."
        citations={[docCitation]}
        uiBlocks={[block, makeRedactedBlock('permission_revoked')]}
        onOpenCitation={onOpenCitation}
      />,
    );

    expect(screen.getByRole('table', { name: 'Q4 Regional Revenue' })).toBeInTheDocument();
    // Duplicate block_id in uiBlocks is deduped by UiBlockList (same UUID_1).
    expect(screen.queryByTestId('redacted-ui-block')).not.toBeInTheDocument();

    // Clicking [S1] in the table opens the matching corpus citation in the inspector.
    await user.click(screen.getByRole('button', { name: /inspect citation S1/i }));
    expect(onOpenCitation).toHaveBeenCalledWith(docCitation, undefined);
  });

  it('restores persisted table and redacted blocks on reload in ChatThread', () => {
    const persistedMessage: Message = {
      id: 'm-persisted',
      session_id: 's-1',
      role: 'assistant',
      content: 'Reloaded answer with table.',
      citations: [],
      ui_blocks: [
        makeTableBlock({ block_id: UUID_1 }),
        { ...makeRedactedBlock('permission_revoked'), block_id: UUID_2 },
      ],
      created_at: '2026-12-12T00:00:00Z',
    };

    render(
      <ChatThread
        messages={[persistedMessage]}
        isLoading={false}
        isError={false}
        error={null}
        onRetryLoad={() => {}}
        live={null}
        onRetryStream={() => {}}
        onOpenCitation={() => {}}
      />,
    );

    expect(screen.getByRole('table', { name: 'Q4 Regional Revenue' })).toBeInTheDocument();
    expect(screen.getByTestId('redacted-ui-block')).toHaveTextContent(/revoked/i);
  });

  it('UiBlockList returns null when empty', () => {
    const { container } = render(<UiBlockList blocks={[]} />);
    expect(container.firstChild).toBeNull();
  });
});

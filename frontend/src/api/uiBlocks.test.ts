/**
 * Unit & negative security tests for the frozen UI block contract
 * (`frontend/src/api/uiBlocks.ts`, ADR-0041, #1061).
 */
import { describe, expect, it } from 'vitest';
import {
  MAX_CHART_DATA_POINTS,
  MAX_CHART_SERIES,
  MAX_KPI_CARDS,
  MAX_TABLE_COLUMNS,
  MAX_TABLE_ROWS,
  MAX_UI_BLOCKS_PER_MESSAGE,
  UiBlockValidationError,
  dedupeUiBlocks,
  isChatUiBlockEventData,
  isUiBlock,
  parseChatUiBlockEventData,
  parseUiBlock,
  parseUiBlockEnvelope,
  uiBlockFromWsEvent,
  type ChartType,
  type ChartUiBlock,
  type ChatTableUiBlock,
  type KpiGridUiBlock,
  type RedactedUiBlock,
  type TableUiBlock,
  type WsEnvelope,
} from './index';

const UUID_1 = '11111111-1111-4111-8111-111111111111';
const UUID_2 = '22222222-2222-4222-8222-222222222222';
const UUID_3 = '33333333-3333-4333-8333-333333333333';
const UUID_4 = '44444444-4444-4444-8444-444444444444';
const UUID_5 = '55555555-5555-4555-8555-555555555555';
const UUID_6 = '66666666-6666-4666-8666-666666666666';

function sampleTableBlock(): TableUiBlock {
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
    ],
    evidence_handles: ['Q1', 'A1'],
    dataset_ref: { dataset_id: UUID_2, revision_id: UUID_3 },
    columns: [
      { field_id: UUID_5, key: 'region', label: 'Region', data_type: 'string', sortable: true },
      { field_id: UUID_6, key: 'revenue', label: 'Revenue', data_type: 'currency', unit: 'USD' },
    ],
    rows: [
      { row_index: 0, cells: { region: 'North America', revenue: 1250000.5 } },
      { row_index: 1, cells: { region: 'EMEA', revenue: null } },
    ],
    pagination: { page: 1, page_size: 25, total_rows: 2, has_more: false, next_cursor: null },
    sort: { column_key: 'revenue', direction: 'desc' },
    actions: [
      {
        id: 'drill-1',
        kind: 'drill_down',
        label: 'Inspect region',
        risk_tier: 'T0',
        requires_confirmation: false,
        target_ref: { dataset_id: UUID_2, revision_id: UUID_3, field_ids: [UUID_5] },
      },
      {
        id: 'refresh-1',
        kind: 'refresh_query',
        label: 'Refresh SQL',
        risk_tier: 'T2',
        requires_confirmation: true,
        confirmation_prompt: 'Re-run governed query against live data?',
        target_ref: { query_run_id: UUID_4 },
      },
      {
        id: 'sandbox-1',
        kind: 'open_in_sandbox',
        label: 'Analyze in Python',
        risk_tier: 'T1',
        requires_confirmation: false,
      },
    ],
  };
}

function sampleChartBlock(chartType: ChartType = 'bar'): ChartUiBlock {
  return {
    schema_version: 1,
    block_id: UUID_1,
    kind: 'chart',
    status: 'active',
    title: 'Monthly Active Accounts',
    provenance: 'derived',
    citation_refs: [
      {
        handle: 'R1',
        kind: 'code_run',
        ref_id: UUID_4,
      },
    ],
    dataset_ref: { dataset_id: UUID_2, revision_id: UUID_3 },
    chart_type: chartType,
    x_axis: { field: 'month', label: 'Month', type: 'temporal' },
    y_axis: {
      field: 'accounts',
      label: 'Accounts',
      type: 'quantitative',
      unit: 'accounts',
      zero_baseline: true,
    },
    series: [
      {
        id: 'active',
        label: 'Active',
        field: 'accounts',
        unit: 'accounts',
        color_token: 'series_1',
      },
      { id: 'new', label: 'New', field: 'new_accounts', unit: 'accounts', color_token: 'series_2' },
    ],
    data: [
      { month: '2026-01', accounts: 120, new_accounts: 15, row_index: 0 },
      { month: '2026-02', accounts: 145, new_accounts: 25, row_index: 1 },
    ],
    accessible_table: {
      caption: 'Monthly Active Accounts',
      summary: 'Active and new accounts by month.',
      columns: [
        { key: 'month', label: 'Month', data_type: 'string' },
        { key: 'accounts', label: 'Active', data_type: 'integer', unit: 'accounts' },
        { key: 'new_accounts', label: 'New', data_type: 'integer', unit: 'accounts' },
      ],
      rows: [
        { row_index: 0, cells: { month: '2026-01', accounts: 120, new_accounts: 15 } },
        { row_index: 1, cells: { month: '2026-02', accounts: 145, new_accounts: 25 } },
      ],
    },
  };
}

function sampleKpiBlock(): KpiGridUiBlock {
  return {
    schema_version: 1,
    block_id: UUID_1,
    kind: 'kpi_grid',
    status: 'active',
    title: 'Executive KPIs',
    provenance: 'verbatim',
    citation_refs: [
      { handle: 'S1', kind: 'document_passage', ref_id: UUID_4, document_id: UUID_5 },
    ],
    row_index: 0,
    cards: [
      {
        id: 'arr',
        label: 'ARR',
        formatted_value: '$12.4M',
        raw_value: '12400000.00',
        unit: 'USD',
        delta: { value: '+14.2%', direction: 'up', sentiment: 'positive', comparison_label: 'QoQ' },
      },
      {
        id: 'churn',
        label: 'Net Churn',
        formatted_value: 'N/A',
        raw_value: null,
        unit: '%',
      },
    ],
  };
}

function sampleWsTableEventData(): ChatTableUiBlock {
  return {
    schemaVersion: 1,
    messageId: UUID_6,
    blockId: UUID_1,
    kind: 'table',
    status: 'active',
    title: 'Q4 Regional Revenue',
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
      { key: 'revenue', label: 'Revenue', dataType: 'currency', unit: 'USD' },
    ],
    rows: [{ rowIndex: 0, cells: { region: 'North America', revenue: 1250000.5 } }],
    pagination: { page: 1, pageSize: 25, totalRows: 1, hasMore: false },
    sort: { columnKey: 'revenue', direction: 'desc' },
  };
}

describe('UI block contracts — positive validation & WS normalization', () => {
  it('accepts valid table, chart (all 5 marks), kpi_grid, and redacted blocks', () => {
    expect(isUiBlock(sampleTableBlock())).toBe(true);
    for (const mark of ['bar', 'line', 'area', 'pie', 'scatter'] as const) {
      expect(isUiBlock(sampleChartBlock(mark))).toBe(true);
    }
    expect(isUiBlock(sampleKpiBlock())).toBe(true);

    const redacted: RedactedUiBlock = {
      schema_version: 1,
      block_id: UUID_1,
      kind: 'table',
      status: 'redacted',
      redacted_reason: 'permission_revoked',
    };
    expect(parseUiBlock(redacted)).toEqual(redacted);
  });

  it('parses WS event:ui_block envelope, normalizes to REST UiBlock, and ignores other events', () => {
    const wsData = sampleWsTableEventData();
    expect(isChatUiBlockEventData(wsData)).toBe(true);

    const envelope: WsEnvelope = {
      type: 'event',
      streamId: 'stream-1',
      seq: 10,
      name: 'ui_block',
      data: wsData,
    };
    const parsed = parseUiBlockEnvelope(envelope);
    expect(parsed).toEqual(wsData);

    const normalized = uiBlockFromWsEvent(wsData);
    expect(normalized.kind).toBe('table');
    expect(normalized.status).toBe('active');
    if (normalized.kind === 'table' && normalized.status === 'active') {
      expect(normalized.dataset_ref.dataset_id).toBe(UUID_2);
      expect(normalized.pagination.page_size).toBe(25);
      expect(normalized.sort?.column_key).toBe('revenue');
    }

    // Forward-compatibility: non-ui_block event returns null.
    expect(
      parseUiBlockEnvelope({
        type: 'event',
        streamId: 'stream-1',
        seq: 11,
        name: 'future_event',
        data: { anything: true },
      }),
    ).toBeNull();
  });

  it('deduplicates blocks by block_id and caps at MAX_UI_BLOCKS_PER_MESSAGE', () => {
    const b1: KpiGridUiBlock = { ...sampleKpiBlock(), block_id: UUID_1 };
    const b2: KpiGridUiBlock = { ...sampleKpiBlock(), block_id: UUID_2 };
    const b3: KpiGridUiBlock = { ...sampleKpiBlock(), block_id: UUID_3 };
    const b4: KpiGridUiBlock = { ...sampleKpiBlock(), block_id: UUID_4 };
    const b5: KpiGridUiBlock = { ...sampleKpiBlock(), block_id: UUID_5 };
    const deduped = dedupeUiBlocks([b1, b1, b2, b3, b4, b5]);
    expect(deduped).toHaveLength(MAX_UI_BLOCKS_PER_MESSAGE);
    expect(deduped.map((b) => b.block_id)).toEqual([UUID_1, UUID_2, UUID_3, UUID_4]);
  });
});

describe('UI block contracts — negative security tests (INV-3, INV-7, INV-8)', () => {
  it('rejects uncited blocks and invalid provenance (INV-3)', () => {
    const table = sampleTableBlock();
    expect(() => parseUiBlock({ ...table, citation_refs: [] })).toThrow(UiBlockValidationError);
    expect(() => parseUiBlock({ ...table, provenance: 'invented' })).toThrow(
      UiBlockValidationError,
    );

    // Table without dataset_ref
    const { dataset_ref: _drop, ...noDataset } = table;
    void _drop;
    expect(() => parseUiBlock(noDataset)).toThrow(UiBlockValidationError);

    // dataset_cell citation missing field_id
    expect(() =>
      parseUiBlock({
        ...sampleKpiBlock(),
        citation_refs: [{ handle: 'Q1', kind: 'dataset_cell', ref_id: UUID_4 }],
      }),
    ).toThrow(UiBlockValidationError);

    // Redacted shell leaking title
    expect(() =>
      parseUiBlock({
        schema_version: 1,
        block_id: UUID_1,
        kind: 'table',
        status: 'redacted',
        redacted_reason: 'permission_revoked',
        title: 'Leaked Title',
      }),
    ).toThrow(UiBlockValidationError);
  });

  it('rejects T2/T3 actions without explicit confirmation and prompt (INV-7)', () => {
    const table = sampleTableBlock();
    expect(() =>
      parseUiBlock({
        ...table,
        actions: [
          {
            id: 'unconfirmed-t2',
            kind: 'refresh_query',
            label: 'Refresh',
            risk_tier: 'T2',
            requires_confirmation: false,
          },
        ],
      }),
    ).toThrow(UiBlockValidationError);

    expect(() =>
      parseUiBlock({
        ...table,
        actions: [
          {
            id: 'missing-prompt',
            kind: 'open_in_sandbox',
            label: 'Open',
            risk_tier: 'T1',
            requires_confirmation: true,
          },
        ],
      }),
    ).toThrow(UiBlockValidationError);
  });

  it.each([
    '<script>alert(1)</script>',
    '<svg onload=alert(1)>',
    '<img src=x onerror=alert(1)>',
    'javascript:alert(1)',
    'data:text/html,<script>1</script>',
    'onclick=evil()',
    'https://evil.example/leak',
    '//evil.example/pixel',
    'bad\u0000byte',
    'bidi\u202eoverride',
  ])('rejects XSS/HTML/script/URL payload: %s (INV-8)', (malicious) => {
    expect(() => parseUiBlock({ ...sampleTableBlock(), title: malicious })).toThrow(
      UiBlockValidationError,
    );
    expect(() =>
      parseUiBlock({
        ...sampleTableBlock(),
        rows: [{ row_index: 0, cells: { region: malicious, revenue: 1 } }],
      }),
    ).toThrow(UiBlockValidationError);
  });

  it('rejects extra properties, snake_case in WS payload, and cross-field violations (INV-8)', () => {
    // Extra expression field on chart
    expect(() => parseUiBlock({ ...sampleChartBlock(), expr: 'datum.accounts * 10' })).toThrow(
      UiBlockValidationError,
    );

    // Snake_case key inside camelCase WS event
    expect(() =>
      parseChatUiBlockEventData({
        ...sampleWsTableEventData(),
        schema_version: 1,
      }),
    ).toThrow(UiBlockValidationError);

    // Chart missing accessible_table or empty accessible rows
    const chart = sampleChartBlock();
    const { accessible_table: _at, ...noAccessible } = chart;
    void _at;
    expect(() => parseUiBlock(noAccessible)).toThrow(UiBlockValidationError);
    expect(() =>
      parseUiBlock({ ...chart, accessible_table: { ...chart.accessible_table, rows: [] } }),
    ).toThrow(UiBlockValidationError);

    // Chart x_axis.field collides with series field
    expect(() =>
      parseUiBlock({ ...chart, x_axis: { ...chart.x_axis, field: 'accounts' } }),
    ).toThrow(UiBlockValidationError);

    // Chart mixed y units
    expect(() =>
      parseUiBlock({
        ...chart,
        series: [
          { ...chart.series[0], unit: 'USD' },
          { ...chart.series[1], unit: 'EUR' },
        ],
      }),
    ).toThrow(UiBlockValidationError);

    // Table unknown column in row and sort
    const table = sampleTableBlock();
    expect(() => parseUiBlock({ ...table, rows: [{ cells: { ghost_col: 'x' } }] })).toThrow(
      UiBlockValidationError,
    );
    expect(() =>
      parseUiBlock({ ...table, sort: { column_key: 'ghost_col', direction: 'asc' } }),
    ).toThrow(UiBlockValidationError);

    // Non-finite numbers rejected
    expect(() =>
      parseUiBlock({
        ...table,
        rows: [{ row_index: 0, cells: { region: 'US', revenue: Number.NaN } }],
      }),
    ).toThrow(UiBlockValidationError);
  });

  it('enforces row, column, series, data point, KPI card, and byte ceiling bounds (INV-8)', () => {
    const table = sampleTableBlock();
    const tooManyCols = Array.from({ length: MAX_TABLE_COLUMNS + 1 }, (_, i) => ({
      key: `c${i}`,
      label: `C${i}`,
      data_type: 'string' as const,
    }));
    expect(() =>
      parseUiBlock({ ...table, columns: tooManyCols, rows: [], sort: undefined }),
    ).toThrow(UiBlockValidationError);

    const tooManyRows = Array.from({ length: MAX_TABLE_ROWS + 1 }, (_, i) => ({
      row_index: i,
      cells: { region: `R${i}`, revenue: i },
    }));
    expect(() => parseUiBlock({ ...table, rows: tooManyRows })).toThrow(UiBlockValidationError);

    const chart = sampleChartBlock();
    const tooManySeries = Array.from({ length: MAX_CHART_SERIES + 1 }, (_, i) => ({
      id: `s${i}`,
      label: `S${i}`,
      field: `f${i}`,
      unit: 'accounts',
    }));
    expect(() => parseUiBlock({ ...chart, series: tooManySeries, data: [] })).toThrow(
      UiBlockValidationError,
    );

    const tooManyPoints = Array.from({ length: MAX_CHART_DATA_POINTS + 1 }, (_, i) => ({
      month: `2026-${i}`,
      accounts: i,
      new_accounts: 1,
    }));
    expect(() => parseUiBlock({ ...chart, data: tooManyPoints })).toThrow(UiBlockValidationError);

    const kpi = sampleKpiBlock();
    const tooManyCards = Array.from({ length: MAX_KPI_CARDS + 1 }, (_, i) => ({
      id: `k${i}`,
      label: `M${i}`,
      formatted_value: `${i}`,
    }));
    expect(() => parseUiBlock({ ...kpi, cards: tooManyCards })).toThrow(UiBlockValidationError);

    // > 64 KiB payload rejected
    const wideCols = Array.from({ length: 10 }, (_, i) => ({
      key: `c${i}`,
      label: `Col ${i}`,
      data_type: 'string' as const,
    }));
    const bigRows = Array.from({ length: 10 }, (_, r) => ({
      row_index: r,
      cells: Object.fromEntries(Array.from({ length: 10 }, (_, c) => [`c${c}`, 'A'.repeat(800)])),
    }));
    expect(() =>
      parseUiBlock({
        ...table,
        columns: wideCols,
        rows: bigRows,
        pagination: { page: 1, page_size: 50, total_rows: 10, has_more: false },
        sort: undefined,
      }),
    ).toThrow(/exceeds limit/);
  });
});

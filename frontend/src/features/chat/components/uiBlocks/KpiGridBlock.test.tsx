/**
 * Unit, accessibility, and negative/security tests for `KpiGridBlock`,
 * `UiBlockRenderer`, and chat WS `event:ui_block` stream folding (ADR-0041, #1070).
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type {
  ChartUiBlock,
  KpiGridUiBlock,
  RedactedUiBlock,
  TableUiBlock,
  UiBlock,
  WsEnvelope,
} from '@/api';
import type { UiCitation } from '../../model/citation';
import { initialStreamState, reduceStream } from '../../model/streamReducer';
import { KpiGridBlock } from './KpiGridBlock';
import { UiBlockList } from './UiBlockRenderer';

const BLOCK_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const BLOCK_ID_2 = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
const REF_Q1 = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc';
const REF_A1 = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd';
const REF_S1 = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee';
const DOC_S1 = 'ffffffff-ffff-4fff-8fff-ffffffffffff';

function makeKpiBlock(overrides: Partial<KpiGridUiBlock> = {}): KpiGridUiBlock {
  return {
    schema_version: 1,
    block_id: BLOCK_ID,
    kind: 'kpi_grid',
    status: 'active',
    title: 'Q3 Financial Summary',
    subtitle: 'Consolidated production ledger metrics',
    provenance: 'verbatim',
    citation_refs: [{ handle: 'Q1', kind: 'query_execution', ref_id: REF_Q1 }],
    cards: [
      {
        id: 'arr',
        label: 'Annual Recurring Revenue',
        formatted_value: '$14.2M',
        raw_value: 14200000,
        unit: 'USD',
        delta: {
          value: '+18.4%',
          direction: 'up',
          sentiment: 'positive',
          comparison_label: 'vs Q2',
        },
        provenance: 'verbatim',
        citation_refs: [{ handle: 'Q1', kind: 'query_execution', ref_id: REF_Q1 }],
      },
      {
        id: 'latency',
        label: 'P95 Query Latency',
        formatted_value: '84',
        raw_value: 84,
        unit: 'ms',
        delta: {
          value: '-22%',
          direction: 'down',
          sentiment: 'positive',
          comparison_label: 'vs last month',
        },
        provenance: 'derived',
        citation_refs: [{ handle: 'A1', kind: 'code_run', ref_id: REF_A1 }],
      },
      {
        id: 'churn',
        label: 'Gross Logo Churn',
        formatted_value: '2.1%',
        raw_value: 0.021,
        unit: '%',
        delta: {
          value: '+0.4pp',
          direction: 'up',
          sentiment: 'negative',
        },
        citation_refs: [
          { handle: 'S1', kind: 'document_passage', ref_id: REF_S1, document_id: DOC_S1 },
        ],
      },
    ],
    ...overrides,
  };
}

describe('KpiGridBlock (#1070)', () => {
  it('renders crisp hairline KPI cards with formatted values, units, semantic delta pills, and provenance badges', () => {
    render(<KpiGridBlock block={makeKpiBlock()} />);

    expect(screen.getByTestId('uiblock-kpi-grid')).toBeInTheDocument();
    expect(screen.getByText('Q3 Financial Summary')).toBeInTheDocument();
    expect(screen.getByText('Consolidated production ledger metrics')).toBeInTheDocument();

    const arrCard = screen.getByTestId('kpi-card-arr');
    expect(within(arrCard).getByText('Annual Recurring Revenue')).toBeInTheDocument();
    expect(within(arrCard).getByText('$14.2M')).toHaveClass('lc-kpigrid__value');
    expect(within(arrCard).getByText('USD')).toHaveClass('lc-kpigrid__unit');
    const arrDelta = within(arrCard).getByText('+18.4%');
    expect(arrDelta).toHaveAttribute('data-sentiment', 'positive');
    expect(within(arrCard).getByText('vs Q2')).toBeInTheDocument();

    // Downward trend with positive sentiment (lower latency is good!)
    const latencyCard = screen.getByTestId('kpi-card-latency');
    expect(within(latencyCard).getByText('84')).toBeInTheDocument();
    expect(within(latencyCard).getByText('ms')).toBeInTheDocument();
    expect(within(latencyCard).getByText('Derived')).toBeInTheDocument();
    const latencyDelta = within(latencyCard).getByText('-22%');
    expect(latencyDelta).toHaveAttribute('data-sentiment', 'positive');
    expect(latencyDelta).toHaveAttribute('aria-label', 'Change -22%, trend down');

    // Unit "%" is already embedded in "2.1%" — should not duplicate as a separate suffix
    const churnCard = screen.getByTestId('kpi-card-churn');
    expect(within(churnCard).getByText('2.1%')).toBeInTheDocument();
    expect(churnCard.querySelector('.lc-kpigrid__unit')).toBeNull();
    expect(within(churnCard).getByText('+0.4pp')).toHaveAttribute('data-sentiment', 'negative');
  });

  it('opens evidence lineage drawer and invokes onOpenCitation for matched document refs', async () => {
    const user = userEvent.setup();
    const onOpenCitation = vi.fn();
    const docCitation: UiCitation = {
      kind: 'document',
      id: 'doc-c1',
      handle: 'S1',
      documentId: DOC_S1,
      documentName: 'Q3 Board Deck.pdf',
      chunkId: 'ch-1',
      snippet: 'Gross logo churn was 2.1% in Q3.',
      charStart: 0,
      charEnd: 32,
    };

    render(
      <KpiGridBlock
        block={makeKpiBlock()}
        citations={[docCitation]}
        onOpenCitation={onOpenCitation}
      />,
    );

    await user.click(screen.getByRole('button', { name: /inspect citation S1/i }));
    expect(onOpenCitation).toHaveBeenCalledWith(docCitation, undefined);

    const drawer = screen.getByRole('region', { name: /evidence lineage/i });
    expect(within(drawer).getByText('SQL query execution')).toBeInTheDocument();
    expect(within(drawer).getByText('Sandbox computation')).toBeInTheDocument();
    expect(within(drawer).getByText('Document passage')).toBeInTheDocument();

    await user.click(within(drawer).getByRole('button', { name: /close evidence lineage/i }));
    expect(screen.queryByRole('region', { name: /evidence lineage/i })).not.toBeInTheDocument();
  });

  it('renders a leak-free redacted shell when status is redacted (AC-4 / AC-N)', () => {
    const redacted = {
      schema_version: 1,
      block_id: BLOCK_ID,
      kind: 'kpi_grid',
      status: 'redacted',
      redacted_reason: 'source_expired',
      // Smuggled properties must never leak
      title: 'SECRET EXEC PAYROLL',
      cards: [{ id: 'c1', label: 'CEO Bonus', formatted_value: '$9,999,999' }],
    } as unknown as RedactedUiBlock;

    render(<KpiGridBlock block={redacted} />);

    expect(screen.getByTestId('uiblock-redacted-kpi_grid')).toBeInTheDocument();
    expect(screen.getByText(/underlying source has expired/i)).toBeInTheDocument();
    expect(screen.getByText(/no access/i)).toBeInTheDocument();
    expect(screen.queryByText(/SECRET/)).not.toBeInTheDocument();
    expect(screen.queryByText(/9,999,999/)).not.toBeInTheDocument();
  });

  it('fails closed on invalid, unverified, or XSS-injected KPI payloads (AC-N)', () => {
    const invalidPayloads: unknown[] = [
      // Missing citation_refs
      { ...makeKpiBlock(), citation_refs: [] },
      // Empty cards array
      { ...makeKpiBlock(), cards: [] },
      // XSS markup in card label
      {
        ...makeKpiBlock(),
        cards: [{ id: 'x', label: '<img src=x onerror=alert(1)>', formatted_value: '10' }],
      },
      // javascript: scheme in formatted_value
      {
        ...makeKpiBlock(),
        cards: [{ id: 'x', label: 'Safe', formatted_value: 'javascript:alert(1)' }],
      },
      // External URL in subtitle
      { ...makeKpiBlock(), subtitle: 'https://attacker.example/exfil' },
      // Unknown extra property
      { ...makeKpiBlock(), unexpected_prop: true },
    ];

    for (const payload of invalidPayloads) {
      const { unmount } = render(<KpiGridBlock block={payload as KpiGridUiBlock} />);
      expect(screen.getByTestId('uiblock-invalid')).toBeInTheDocument();
      expect(screen.queryByTestId('uiblock-kpi-grid')).not.toBeInTheDocument();
      unmount();
    }
  });
});

describe('UiBlockList & WS streamReducer integration (#1069 + #1070)', () => {
  it('renders table, chart, kpi_grid, and redacted blocks seamlessly and deduplicates by block_id', async () => {
    const activeKpi = makeKpiBlock();
    const duplicate = makeKpiBlock({ title: 'Duplicate should be ignored' });
    const tableBlock: TableUiBlock = {
      schema_version: 1,
      block_id: '77777777-7777-4777-8777-777777777777',
      kind: 'table',
      status: 'active',
      title: 'Ledger Breakdown Table',
      provenance: 'verbatim',
      citation_refs: [{ handle: 'Q1', kind: 'query_execution', ref_id: REF_Q1 }],
      dataset_ref: {
        dataset_id: '88888888-8888-4888-8888-888888888888',
        revision_id: '99999999-9999-4999-8999-999999999999',
      },
      columns: [
        { key: 'region', label: 'Region', data_type: 'string' },
        { key: 'rev', label: 'Revenue', data_type: 'currency', unit: 'USD' },
      ],
      rows: [{ row_index: 0, cells: { region: 'NA', rev: 1200 } }],
      pagination: { page: 1, page_size: 10, total_rows: 1, has_more: false },
    };
    const chartBlock: ChartUiBlock = {
      schema_version: 1,
      block_id: '66666666-6666-4666-8666-666666666666',
      kind: 'chart',
      status: 'active',
      title: 'Revenue Trend',
      provenance: 'derived',
      citation_refs: [{ handle: 'A1', kind: 'code_run', ref_id: REF_A1 }],
      chart_type: 'line',
      x_axis: { field: 'q', label: 'Quarter', type: 'ordinal' },
      y_axis: { field: 'v', label: 'Revenue', type: 'quantitative' },
      series: [{ id: 's1', label: 'Rev', field: 'v' }],
      data: [
        { q: 'Q1', v: 100 },
        { q: 'Q2', v: 150 },
      ],
      accessible_table: {
        caption: 'Revenue Trend',
        summary: 'Revenue rose from 100 to 150.',
        columns: [
          { key: 'q', label: 'Quarter', data_type: 'string' },
          { key: 'v', label: 'Revenue', data_type: 'number' },
        ],
        rows: [
          { row_index: 0, cells: { q: 'Q1', v: 100 } },
          { row_index: 1, cells: { q: 'Q2', v: 150 } },
        ],
      },
    };
    const redacted: RedactedUiBlock = {
      schema_version: 1,
      block_id: BLOCK_ID_2,
      kind: 'chart',
      status: 'redacted',
      redacted_reason: 'permission_revoked',
    };

    render(<UiBlockList blocks={[tableBlock, activeKpi, duplicate, chartBlock, redacted]} />);

    // Table and redacted shell render synchronously
    expect(screen.getByRole('heading', { name: 'Ledger Breakdown Table' })).toBeInTheDocument();
    expect(screen.getByTestId('redacted-ui-block')).toBeInTheDocument();

    // Active KPI and chart blocks resolve via lazy chunk
    expect(await screen.findByTestId('uiblock-kpi-grid')).toBeInTheDocument();
    expect(await screen.findByTestId('uiblock-chart')).toBeInTheDocument();
    expect(screen.getByText('Q3 Financial Summary')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Revenue Trend' })).toBeInTheDocument();
    expect(screen.queryByText('Duplicate should be ignored')).not.toBeInTheDocument();
  });

  it('folds valid camelCase WS event:ui_block envelopes into StreamState and rejects invalid ones fail-closed', () => {
    const validEnvelope: WsEnvelope = {
      streamId: 'stream-1',
      seq: 1,
      type: 'event',
      name: 'ui_block',
      data: {
        schemaVersion: 1,
        messageId: '12345678-1234-4123-8123-1234567890ab',
        blockId: BLOCK_ID,
        kind: 'kpi_grid',
        status: 'active',
        title: 'Live KPI Snapshot',
        provenance: 'derived',
        citationRefs: [{ handle: 'Q1', kind: 'query_execution', refId: REF_Q1 }],
        cards: [{ id: 'rev', label: 'Revenue', formattedValue: '$2.4M' }],
      },
    };

    const s1 = reduceStream(initialStreamState, validEnvelope);
    expect(s1.uiBlocks).toHaveLength(1);
    const first = s1.uiBlocks[0] as UiBlock;
    expect(first.kind).toBe('kpi_grid');
    expect(first.status).toBe('active');
    if (first.status === 'active' && first.kind === 'kpi_grid') {
      expect(first.cards[0]?.formatted_value).toBe('$2.4M');
    }

    // Replayed duplicate block_id with higher seq is deduplicated
    const dupEnvelope: WsEnvelope = { ...validEnvelope, seq: 2 };
    const s2 = reduceStream(s1, dupEnvelope);
    expect(s2.uiBlocks).toHaveLength(1);

    // Invalid payload (missing citationRefs) fails closed without mutating existing blocks
    const badEnvelope: WsEnvelope = {
      streamId: 'stream-1',
      seq: 3,
      type: 'event',
      name: 'ui_block',
      data: {
        schemaVersion: 1,
        messageId: '12345678-1234-4123-8123-1234567890ab',
        blockId: BLOCK_ID_2,
        kind: 'kpi_grid',
        status: 'active',
        title: '<script>xss</script>',
        provenance: 'derived',
        citationRefs: [],
        cards: [{ id: 'bad', label: 'Bad', formattedValue: '0' }],
      },
    };
    const s3 = reduceStream(s2, badEnvelope);
    expect(s3.uiBlocks).toHaveLength(1);
    expect(s3.lastSeq).toBe(3);

    // Committed blocks survive answer_retract (ADR-0041 §3)
    const retractEnvelope: WsEnvelope = {
      streamId: 'stream-1',
      seq: 4,
      type: 'event',
      name: 'answer_retract',
      data: {},
    };
    const s4 = reduceStream(s3, retractEnvelope);
    expect(s4.uiBlocks).toHaveLength(1);

    // Cancelled turn clears uncommitted live UI blocks
    const cancelEnvelope: WsEnvelope = {
      streamId: 'stream-1',
      seq: 5,
      type: 'cancelled',
      data: { messageId: '12345678-1234-4123-8123-1234567890ab' },
    };
    const s5 = reduceStream(s4, cancelEnvelope);
    expect(s5.uiBlocks).toHaveLength(0);
  });
});

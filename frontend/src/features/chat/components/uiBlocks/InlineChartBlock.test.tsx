/**
 * Unit, accessibility, and negative/security tests for `InlineChartBlock`
 * (ADR-0041, #1070).
 */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ChartUiBlock, RedactedUiBlock } from '@/api';
import type { UiCitation } from '../../model/citation';
import { InlineChartBlock } from './InlineChartBlock';
import { buildAccessibleTableCsv, neutralizeCsvField } from './uiBlockFormat';

const BLOCK_ID = '11111111-1111-4111-8111-111111111111';
const REF_ID_Q1 = '22222222-2222-4222-8222-222222222222';
const REF_ID_S1 = '33333333-3333-4333-8333-333333333333';
const DOC_ID_S1 = '44444444-4444-4444-8444-444444444444';

function makeChartBlock(overrides: Partial<ChartUiBlock> = {}): ChartUiBlock {
  return {
    schema_version: 1,
    block_id: BLOCK_ID,
    kind: 'chart',
    status: 'active',
    title: 'Quarterly Revenue by Region',
    subtitle: 'Verified Q1–Q3 ledger totals',
    provenance: 'verbatim',
    citation_refs: [
      { handle: 'Q1', kind: 'query_execution', ref_id: REF_ID_Q1 },
      { handle: 'S1', kind: 'document_passage', ref_id: REF_ID_S1, document_id: DOC_ID_S1 },
    ],
    chart_type: 'bar',
    x_axis: { field: 'quarter', label: 'Quarter', type: 'ordinal' },
    y_axis: {
      field: 'revenue',
      label: 'Revenue',
      type: 'quantitative',
      unit: 'USD',
      zero_baseline: true,
    },
    series: [
      { id: 'na', label: 'North America', field: 'na', unit: 'USD', color_token: 'series_1' },
      { id: 'emea', label: 'EMEA', field: 'emea', unit: 'USD', color_token: 'series_2' },
    ],
    data: [
      { quarter: 'Q1', na: 1200, emea: 850 },
      { quarter: 'Q2', na: 1450, emea: null },
      { quarter: 'Q3', na: 1680, emea: 1120 },
    ],
    accessible_table: {
      caption: 'Quarterly revenue in USD across North America and EMEA',
      summary:
        'North America grew from 1,200 to 1,680 USD; EMEA had no Q2 data and reached 1,120 USD in Q3.',
      columns: [
        { key: 'quarter', label: 'Quarter', data_type: 'string' },
        { key: 'na', label: 'North America', data_type: 'currency', unit: 'USD' },
        { key: 'emea', label: 'EMEA', data_type: 'currency', unit: 'USD', nullable: true },
      ],
      rows: [
        { row_index: 0, cells: { quarter: 'Q1', na: 1200, emea: 850 } },
        { row_index: 1, cells: { quarter: 'Q2', na: 1450, emea: null } },
        { row_index: 2, cells: { quarter: 'Q3', na: 1680, emea: 1120 } },
      ],
    },
    ...overrides,
  };
}

describe('InlineChartBlock (#1070)', () => {
  it('renders a grouped bar chart with theme tokens, non-color patterns, and explicit null gaps', () => {
    render(<InlineChartBlock block={makeChartBlock()} />);

    const section = screen.getByTestId('uiblock-chart');
    expect(section).toHaveAttribute('data-chart-type', 'bar');
    expect(
      screen.getByRole('heading', { name: 'Quarterly Revenue by Region' }),
    ).toBeInTheDocument();
    expect(screen.getByText('Verified Q1–Q3 ledger totals')).toBeInTheDocument();

    const svg = screen.getByRole('img', { name: /quarterly revenue by region bar chart/i });
    expect(svg.querySelector('title')?.textContent).toBe('Quarterly Revenue by Region');
    expect(svg.querySelector('desc')?.textContent).toContain('North America grew from 1,200');

    // Theme-token fills only (no hardcoded hex fills)
    const firstBarRect = screen.getByTestId('bar-na-0').querySelector('rect');
    expect(firstBarRect?.getAttribute('fill')).toBe('var(--lc-chart-series-1)');

    // Second series carries a non-color SVG pattern overlay
    const secondBarRects = screen.getByTestId('bar-emea-0').querySelectorAll('rect');
    expect(secondBarRects).toHaveLength(2);
    expect(secondBarRects[1]?.getAttribute('fill')).toMatch(/^url\(#lc-pat-/);

    // Explicit null gap: Q2 EMEA is null so no bar is rendered (never coerced to 0)
    expect(screen.queryByTestId('bar-emea-1')).not.toBeInTheDocument();
    expect(screen.getByTestId('bar-emea-2')).toBeInTheDocument();

    // Zero unsafe SVG primitives
    expect(svg.querySelector('foreignObject')).toBeNull();
    expect(svg.querySelector('script')).toBeNull();
    expect(svg.innerHTML).not.toMatch(/\son[a-z]+\s*=/i);
  });

  it('renders a line chart with null-gap path segmentation and distinct markers', () => {
    render(
      <InlineChartBlock
        block={makeChartBlock({
          chart_type: 'line',
          provenance: 'derived',
          data: [
            { quarter: 'Q1', na: 100, emea: 80 },
            { quarter: 'Q2', na: 120, emea: null },
            { quarter: 'Q3', na: 140, emea: 110 },
            { quarter: 'Q4', na: 160, emea: 130 },
          ],
          accessible_table: {
            caption: 'Line chart data',
            summary: 'Line progression with a Q2 gap for EMEA.',
            columns: [
              { key: 'quarter', label: 'Quarter', data_type: 'string' },
              { key: 'na', label: 'North America', data_type: 'number' },
              { key: 'emea', label: 'EMEA', data_type: 'number', nullable: true },
            ],
            rows: [
              { row_index: 0, cells: { quarter: 'Q1', na: 100, emea: 80 } },
              { row_index: 1, cells: { quarter: 'Q2', na: 120, emea: null } },
              { row_index: 2, cells: { quarter: 'Q3', na: 140, emea: 110 } },
              { row_index: 3, cells: { quarter: 'Q4', na: 160, emea: 130 } },
            ],
          },
        })}
      />,
    );

    expect(screen.getByTestId('uiblock-chart')).toHaveAttribute('data-chart-type', 'line');
    // NA has one unbroken segment across all 4 points
    expect(screen.getByTestId('line-na-0')).toBeInTheDocument();
    // EMEA splits across Q2 null: Q1 is a single-point marker, Q3–Q4 is one line segment with dasharray
    expect(screen.getByTestId('point-emea-0')).toBeInTheDocument();
    expect(screen.queryByTestId('point-emea-1')).not.toBeInTheDocument();
    const emeaSegment = screen.getByTestId('line-emea-1');
    expect(emeaSegment).toHaveAttribute('stroke-dasharray', '6 3');
    // Distinct marker shapes: series 0 uses circle, series 1 uses rect
    expect(screen.getByTestId('point-na-0').querySelector('circle')).not.toBeNull();
    expect(screen.getByTestId('point-emea-0').querySelector('rect')).not.toBeNull();
  });

  it('renders an area chart with shaded region and crisp top line', () => {
    render(<InlineChartBlock block={makeChartBlock({ chart_type: 'area' })} />);

    expect(screen.getByTestId('uiblock-chart')).toHaveAttribute('data-chart-type', 'area');
    const areaPath = screen.getByTestId('area-na-0');
    expect(areaPath.getAttribute('fill')).toBe('var(--lc-chart-series-1)');
    expect(areaPath.getAttribute('d')).toContain('Z');
    expect(screen.getByTestId('line-na-0')).toBeInTheDocument();
  });

  it('renders a pie chart with theme-bound slices and tabular percentage legend', () => {
    render(
      <InlineChartBlock
        block={makeChartBlock({
          chart_type: 'pie',
          series: [{ id: 'share', label: 'Revenue', field: 'share', unit: 'USD' }],
          data: [
            { quarter: 'Enterprise', share: 600 },
            { quarter: 'Mid-Market', share: 300 },
            { quarter: 'SMB', share: 100 },
          ],
          accessible_table: {
            caption: 'Revenue share by segment',
            summary: 'Enterprise represents 60% of revenue.',
            columns: [
              { key: 'quarter', label: 'Segment', data_type: 'string' },
              { key: 'share', label: 'Revenue', data_type: 'currency', unit: 'USD' },
            ],
            rows: [
              { row_index: 0, cells: { quarter: 'Enterprise', share: 600 } },
              { row_index: 1, cells: { quarter: 'Mid-Market', share: 300 } },
              { row_index: 2, cells: { quarter: 'SMB', share: 100 } },
            ],
          },
        })}
      />,
    );

    expect(screen.getByTestId('uiblock-chart')).toHaveAttribute('data-chart-type', 'pie');
    expect(screen.getByTestId('pie-slice-0')).toBeInTheDocument();
    expect(screen.getByTestId('pie-slice-1')).toBeInTheDocument();
    expect(screen.getByTestId('pie-slice-2')).toBeInTheDocument();
    expect(screen.getByText(/600 USD \(60\.0%\)/)).toBeInTheDocument();
    expect(screen.getByText(/300 USD \(30\.0%\)/)).toBeInTheDocument();
  });

  it('renders a scatter chart with quantitative x-axis and shaped series points', () => {
    render(
      <InlineChartBlock
        block={makeChartBlock({
          chart_type: 'scatter',
          x_axis: { field: 'latency', label: 'Latency', type: 'quantitative', unit: 'ms' },
          y_axis: { field: 'throughput', label: 'Throughput', type: 'quantitative', unit: 'rps' },
          series: [
            { id: 'v1', label: 'v1 Cluster', field: 'v1', color_token: 'series_1' },
            { id: 'v2', label: 'v2 Cluster', field: 'v2', color_token: 'series_3' },
          ],
          data: [
            { latency: 12, v1: 210, v2: 340 },
            { latency: 25, v1: 185, v2: 310 },
            { latency: 40, v1: 140, v2: null },
          ],
          accessible_table: {
            caption: 'Latency vs Throughput',
            summary: 'v2 Cluster sustains higher throughput across measured latencies.',
            columns: [
              { key: 'latency', label: 'Latency', data_type: 'number', unit: 'ms' },
              { key: 'v1', label: 'v1 Cluster', data_type: 'number', unit: 'rps' },
              { key: 'v2', label: 'v2 Cluster', data_type: 'number', unit: 'rps', nullable: true },
            ],
            rows: [
              { row_index: 0, cells: { latency: 12, v1: 210, v2: 340 } },
              { row_index: 1, cells: { latency: 25, v1: 185, v2: 310 } },
              { row_index: 2, cells: { latency: 40, v1: 140, v2: null } },
            ],
          },
        })}
      />,
    );

    expect(screen.getByTestId('uiblock-chart')).toHaveAttribute('data-chart-type', 'scatter');
    expect(screen.getByTestId('scatter-v1-0')).toBeInTheDocument();
    expect(screen.getByTestId('scatter-v2-1')).toBeInTheDocument();
    expect(screen.queryByTestId('scatter-v2-2')).not.toBeInTheDocument();
  });

  it('toggles cleanly between chart view and accessible HTML table with exact data parity', async () => {
    const user = userEvent.setup();
    render(<InlineChartBlock block={makeChartBlock()} />);

    const toggleBtn = screen.getByRole('button', { name: /view data table/i });
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'false');

    await user.click(toggleBtn);
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'true');
    expect(toggleBtn).toHaveTextContent('View chart');

    const tableContainer = screen.getByTestId('uiblock-chart-accessible-table');
    const table = within(tableContainer).getByRole('table');
    expect(
      within(table).getByText('Quarterly revenue in USD across North America and EMEA'),
    ).toBeInTheDocument();
    expect(within(table).getByRole('columnheader', { name: /North America/i })).toHaveClass(
      'lc-uiblock-table__num',
    );
    expect(within(table).getByText('1,200')).toBeInTheDocument();
    expect(within(table).getByText('1,680')).toBeInTheDocument();
    // Explicit null cell renders em-dash with accessible label
    expect(within(table).getByLabelText('No value')).toHaveTextContent('—');

    // Toggle back to chart
    await user.click(toggleBtn);
    expect(screen.queryByTestId('uiblock-chart-accessible-table')).not.toBeInTheDocument();
    expect(
      screen.getByRole('img', { name: /quarterly revenue by region bar chart/i }),
    ).toBeInTheDocument();
  });

  it('supports keyboard point inspection with ArrowRight, ArrowLeft, Home, End, and Escape', () => {
    render(<InlineChartBlock block={makeChartBlock()} />);

    const canvas = screen.getByRole('group', { name: /use left and right arrow keys/i });
    const readout = screen.getByTestId('uiblock-chart-readout');
    expect(readout).toHaveTextContent(/use ← \/ → arrow keys/i);

    fireEvent.keyDown(canvas, { key: 'ArrowRight' });
    expect(readout).toHaveTextContent('Quarter: Q1');
    expect(readout).toHaveTextContent('1,200 USD');
    expect(readout).toHaveTextContent('850 USD');

    fireEvent.keyDown(canvas, { key: 'ArrowRight' });
    expect(readout).toHaveTextContent('Quarter: Q2');
    expect(readout).toHaveTextContent('1,450 USD');
    expect(readout).toHaveTextContent('No value');

    fireEvent.keyDown(canvas, { key: 'End' });
    expect(readout).toHaveTextContent('Quarter: Q3');

    fireEvent.keyDown(canvas, { key: 'Home' });
    expect(readout).toHaveTextContent('Quarter: Q1');

    fireEvent.keyDown(canvas, { key: 'Escape' });
    expect(readout).toHaveTextContent(/use ← \/ → arrow keys/i);
  });

  it('renders Verbatim and Derived provenance badges and opens clickable citation evidence drawer', async () => {
    const user = userEvent.setup();
    const onOpenCitation = vi.fn();
    const docCitation: UiCitation = {
      kind: 'document',
      id: 'cit-1',
      handle: 'S1',
      documentId: DOC_ID_S1,
      documentName: 'Q3 Ledger.pdf',
      chunkId: 'chunk-1',
      snippet: 'North America reached 1,680 USD in Q3.',
      charStart: 0,
      charEnd: 38,
    };

    const { rerender } = render(
      <InlineChartBlock
        block={makeChartBlock({ provenance: 'verbatim' })}
        citations={[docCitation]}
        onOpenCitation={onOpenCitation}
      />,
    );

    expect(screen.getByText('Verbatim')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /inspect citation S1/i }));
    expect(onOpenCitation).toHaveBeenCalledWith(docCitation, undefined);
    expect(screen.getByRole('region', { name: /evidence lineage/i })).toBeInTheDocument();
    expect(screen.getByText('SQL query execution')).toBeInTheDocument();
    expect(screen.getByText('Document passage')).toBeInTheDocument();

    rerender(<InlineChartBlock block={makeChartBlock({ provenance: 'derived' })} />);
    expect(screen.getByText('Derived')).toBeInTheDocument();
  });

  it('exports OWASP-hardened CSV and invokes PNG export handler on active charts', async () => {
    const user = userEvent.setup();
    const onExportCsv = vi.fn();
    const onExportPng = vi.fn();

    render(
      <InlineChartBlock
        block={makeChartBlock()}
        onExportCsv={onExportCsv}
        onExportPng={onExportPng}
      />,
    );

    await user.click(
      screen.getByRole('button', { name: /export quarterly revenue by region as csv/i }),
    );
    expect(onExportCsv).toHaveBeenCalledTimes(1);
    const [csv, csvName] = onExportCsv.mock.calls[0] as [string, string];
    expect(csvName).toBe('quarterly-revenue-by-region.csv');
    expect(csv).toContain('"Quarter","North America (USD)","EMEA (USD)"');
    expect(csv).toContain('"Q2",1450,""');

    await user.click(
      screen.getByRole('button', { name: /export quarterly revenue by region as png/i }),
    );
    expect(onExportPng).toHaveBeenCalledTimes(1);
    expect(onExportPng.mock.calls[0]?.[1]).toBe('quarterly-revenue-by-region.png');
  });

  it('neutralizes spreadsheet formula injection in CSV export (OWASP)', () => {
    expect(neutralizeCsvField('=SUM(A1:A5)')).toBe('"\'=SUM(A1:A5)"');
    expect(neutralizeCsvField("  +cmd|' /C calc'!A0")).toBe("\"'  +cmd|' /C calc'!A0\"");
    expect(neutralizeCsvField('\t-1+1')).toBe('"\'\t-1+1"');
    expect(neutralizeCsvField('@HYPERLINK("x")')).toBe('"\'@HYPERLINK(""x"")"');
    expect(neutralizeCsvField('Safe Label')).toBe('"Safe Label"');

    const csv = buildAccessibleTableCsv({
      caption: 'Test',
      summary: 'Test',
      columns: [
        { key: 'name', label: '=Header', data_type: 'string' },
        { key: 'val', label: 'Amount', data_type: 'number' },
      ],
      rows: [{ row_index: 0, cells: { name: '=1+1', val: 42 } }],
    });
    expect(csv).toBe('"\'=Header","Amount"\r\n"\'=1+1",42');
  });

  it('renders a leak-free redacted shell on revocation and hides all values and exports (AC-4 / AC-N)', () => {
    const redactedWithSmuggledData = {
      schema_version: 1,
      block_id: BLOCK_ID,
      kind: 'chart',
      status: 'redacted',
      redacted_reason: 'permission_revoked',
      // Smuggled fields that must never leak to the DOM
      title: 'CONFIDENTIAL M&A VALUATION',
      data: [{ quarter: 'SECRET', na: 999999 }],
    } as unknown as RedactedUiBlock;

    render(<InlineChartBlock block={redactedWithSmuggledData} />);

    expect(screen.getByTestId('uiblock-redacted-chart')).toBeInTheDocument();
    expect(
      screen.getByText(/access to the underlying source is no longer available/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/no access/i)).toBeInTheDocument();
    expect(screen.queryByText(/CONFIDENTIAL/)).not.toBeInTheDocument();
    expect(screen.queryByText(/999999/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /csv/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /png/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('img')).not.toBeInTheDocument();
  });

  it('fails closed on fabricated, unverified, or XSS-injected chart payloads (AC-N)', () => {
    const badPayloads: unknown[] = [
      // Missing citation_refs (INV-3)
      { ...makeChartBlock(), citation_refs: [] },
      // Undeclared data field
      { ...makeChartBlock(), data: [{ quarter: 'Q1', na: 100, secret_col: 999 }] },
      // Script tag injection in title
      { ...makeChartBlock(), title: '<script>alert(1)</script>' },
      // External URL loader in subtitle
      { ...makeChartBlock(), subtitle: 'https://evil.example/data.json' },
      // javascript: href in label
      {
        ...makeChartBlock(),
        x_axis: { field: 'quarter', label: 'javascript:alert(1)', type: 'ordinal' },
      },
      // Non-finite numeric point
      { ...makeChartBlock(), data: [{ quarter: 'Q1', na: Number.NaN, emea: 10 }] },
      // Mixed y-axis units across series
      {
        ...makeChartBlock(),
        series: [
          { id: 'na', label: 'NA', field: 'na', unit: 'USD' },
          { id: 'emea', label: 'EMEA', field: 'emea', unit: 'EUR' },
        ],
      },
    ];

    for (const payload of badPayloads) {
      const { unmount } = render(<InlineChartBlock block={payload as ChartUiBlock} />);
      expect(screen.getByTestId('uiblock-invalid')).toBeInTheDocument();
      expect(screen.queryByTestId('uiblock-chart')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /csv/i })).not.toBeInTheDocument();
      unmount();
    }
  });

  it('safely escapes punctuation and comparison characters in rendered chart text', () => {
    render(
      <InlineChartBlock
        block={makeChartBlock({
          title: 'Revenue > $1M & Margin "Q3"',
          data: [{ quarter: 'A & B', na: 100, emea: 50 }],
          accessible_table: {
            caption: 'A & B comparison',
            summary: 'Values > 0 & < 1000',
            columns: [
              { key: 'quarter', label: 'Group', data_type: 'string' },
              { key: 'na', label: 'NA', data_type: 'number' },
              { key: 'emea', label: 'EMEA', data_type: 'number' },
            ],
            rows: [{ row_index: 0, cells: { quarter: 'A & B', na: 100, emea: 50 } }],
          },
        })}
      />,
    );

    expect(
      screen.getByRole('heading', { name: 'Revenue > $1M & Margin "Q3"' }),
    ).toBeInTheDocument();
    expect(screen.getByText('A & B')).toBeInTheDocument();
  });
});

/**
 * Evidence-bound inline chart renderer (`UiBlock(kind="chart")`, ADR-0041, #1070).
 *
 * Pure, zero-external-eval declarative React SVG engine supporting:
 *   - `bar` (grouped multi-series, zero-baseline default, explicit null gaps)
 *   - `line` (multi-series with null-gap segmentation, dash styles, shaped markers)
 *   - `area` (null-safe shaded regions + crisp top strokes + markers)
 *   - `pie` (theme-bound slices + exact-value tabular legend)
 *   - `scatter` (quantitative/ordinal X × quantitative Y with distinct series shapes)
 *
 * Security & accessibility guarantees:
 * - Fail-closed `parseUiBlock` runtime check before rendering active payloads.
 * - Leak-free redacted shell on `status === 'redacted'` (zero titles/values/exports).
 * - Zero `dangerouslySetInnerHTML`, zero `foreignObject`, zero inline event handlers,
 *   zero external URLs, zero hardcoded colors (all colors resolve from theme tokens).
 * - Mandatory accessible HTML table toggle (`accessible_table`) with `tabular-nums`,
 *   keyboard point inspection (`←`/`→`/`Home`/`End`/`Esc`), `<title>`/`<desc>`/`aria-label`,
 *   and OWASP-hardened CSV + theme-resolved PNG export.
 */
import { memo, useCallback, useId, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import {
  parseUiBlock,
  type ChartUiBlock,
  type RedactedUiBlock,
  type UiBlockCellValue,
  type UiBlockChartSeries,
  type UiBlockCitationRef,
  type UiBlockRedactedReason,
} from '@/api';
import { Icon } from '@/ui';
import {
  buildAccessibleTableCsv,
  formatCellValue,
  isNumericColumnType,
  resolveChartColorToken,
  safeFilenameSlug,
  triggerBlobDownload,
} from './uiBlockFormat';
import {
  CitationRefPills,
  EvidenceDrawer,
  InvalidUiBlockNotice,
  ProvenanceBadge,
  RedactedUiBlockShell,
  type UiBlockEvidenceCallbacks,
} from './uiBlockShared';
import './chartKpiBlocks.css';

export interface InlineChartBlockProps extends UiBlockEvidenceCallbacks {
  block: ChartUiBlock | RedactedUiBlock;
  /** Whether CSV/PNG exports are authorized for the current actor (default true). */
  exportAllowed?: boolean;
  /** Optional hook overriding default client CSV download (e.g. server-audited export). */
  onExportCsv?: (csv: string, filename: string, block: ChartUiBlock) => void;
  /** Optional hook overriding default SVG-to-PNG download. */
  onExportPng?: (svgElement: SVGSVGElement | null, filename: string, block: ChartUiBlock) => void;
}

const VALID_REDACTED_REASONS = new Set<UiBlockRedactedReason>([
  'permission_revoked',
  'source_expired',
  'source_unavailable',
]);

// Coordinate space constants for crisp responsive scaling via viewBox
const VB_WIDTH = 640;
const VB_HEIGHT = 276;
const PAD_LEFT = 58;
const PAD_RIGHT = 20;
const PAD_TOP = 18;
const PAD_BOTTOM = 54;
const PLOT_W = VB_WIDTH - PAD_LEFT - PAD_RIGHT;
const PLOT_H = VB_HEIGHT - PAD_TOP - PAD_BOTTOM;

const DASH_PATTERNS: readonly (string | undefined)[] = [undefined, '6 3', '2 3', '8 3 2 3'];

function toFiniteNumber(val: UiBlockCellValue | undefined): number | null {
  return typeof val === 'number' && Number.isFinite(val) ? val : null;
}

function formatAxisTick(value: number): string {
  if (!Number.isFinite(value)) return '';
  const abs = Math.abs(value);
  if (abs === 0) return '0';
  if (abs >= 1_000_000_000) return `${+(value / 1_000_000_000).toFixed(1)}B`;
  if (abs >= 1_000_000) return `${+(value / 1_000_000).toFixed(1)}M`;
  if (abs >= 10_000) return `${+(value / 1_000).toFixed(1)}k`;
  if (abs >= 1_000) return value.toLocaleString('en-US', { maximumFractionDigits: 1 });
  return String(+value.toFixed(2));
}

function truncateLabel(text: string, maxLen = 14): string {
  return text.length > maxLen ? `${text.slice(0, maxLen - 1)}…` : text;
}

interface NumericScale {
  min: number;
  max: number;
  ticks: number[];
}

function computeNumericScale(
  values: number[],
  forceZeroBaseline: boolean,
  targetTicks = 4,
): NumericScale {
  if (values.length === 0) {
    return { min: 0, max: 1, ticks: [0, 0.5, 1] };
  }
  let rawMin = Math.min(...values);
  let rawMax = Math.max(...values);
  if (forceZeroBaseline) {
    rawMin = Math.min(0, rawMin);
    rawMax = Math.max(0, rawMax);
  }
  if (rawMin === rawMax) {
    const pad = rawMin === 0 ? 1 : Math.abs(rawMin) * 0.2;
    rawMin = forceZeroBaseline && rawMin >= 0 ? 0 : rawMin - pad;
    rawMax = forceZeroBaseline && rawMax <= 0 ? 0 : rawMax + pad;
  }
  const span = rawMax - rawMin;
  const roughStep = span / Math.max(1, targetTicks);
  const mag = 10 ** Math.floor(Math.log10(roughStep));
  const norm = roughStep / mag;
  const niceNorm = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10;
  const step = niceNorm * mag;
  const niceMin = Math.floor(rawMin / step) * step;
  const niceMax = Math.ceil(rawMax / step) * step;
  const ticks: number[] = [];
  for (let v = niceMin; v <= niceMax + step * 0.001; v += step) {
    const rounded = Math.abs(v) < step * 1e-9 ? 0 : Number(v.toPrecision(10));
    ticks.push(rounded);
    if (ticks.length > 10) break;
  }
  return { min: niceMin, max: niceMax, ticks };
}

function renderMarker(
  seriesIdx: number,
  cx: number,
  cy: number,
  color: string,
  active: boolean,
  key: string,
) {
  const r = active ? 5.5 : 3.75;
  const shape = seriesIdx % 4;
  if (shape === 1) {
    return (
      <rect
        key={key}
        x={cx - r}
        y={cy - r}
        width={r * 2}
        height={r * 2}
        fill={color}
        stroke="var(--surface)"
        strokeWidth={1.5}
      />
    );
  }
  if (shape === 2) {
    const pts = `${cx},${cy - r * 1.2} ${cx + r * 1.2},${cy} ${cx},${cy + r * 1.2} ${cx - r * 1.2},${cy}`;
    return (
      <polygon key={key} points={pts} fill={color} stroke="var(--surface)" strokeWidth={1.5} />
    );
  }
  if (shape === 3) {
    const pts = `${cx},${cy - r * 1.2} ${cx + r * 1.15},${cy + r} ${cx - r * 1.15},${cy + r}`;
    return (
      <polygon key={key} points={pts} fill={color} stroke="var(--surface)" strokeWidth={1.5} />
    );
  }
  return (
    <circle
      key={key}
      cx={cx}
      cy={cy}
      r={r}
      fill={color}
      stroke="var(--surface)"
      strokeWidth={1.5}
    />
  );
}

/** Resolve CSS custom properties on a cloned SVG so PNG export matches the active theme. */
function exportSvgToPng(svgEl: SVGSVGElement, containerEl: HTMLElement | null, filename: string) {
  if (
    typeof window === 'undefined' ||
    typeof XMLSerializer === 'undefined' ||
    typeof document === 'undefined'
  ) {
    return;
  }
  const styleSource = containerEl ? window.getComputedStyle(containerEl) : null;
  const resolveVar = (cssVar: string, fallback: string): string => {
    const val = styleSource?.getPropertyValue(cssVar).trim();
    return val && val.length > 0 ? val : fallback;
  };
  const bg = resolveVar('--surface', '#ffffff');
  const textColor = resolveVar('--text', '#14161f');
  const mutedColor = resolveVar('--text-muted', '#5a6378');
  const borderColor = resolveVar('--border', '#e5e8f0');
  const strongBorder = resolveVar('--border-strong', '#d3d8e6');
  const seriesMap: Record<string, string> = {
    'var(--lc-chart-series-1)': resolveVar(
      '--lc-chart-series-1',
      resolveVar('--accent', '#4f46e5'),
    ),
    'var(--lc-chart-series-2)': resolveVar('--lc-chart-series-2', resolveVar('--ok', '#0e622e')),
    'var(--lc-chart-series-3)': resolveVar('--lc-chart-series-3', resolveVar('--warn', '#92400e')),
    'var(--lc-chart-series-4)': resolveVar(
      '--lc-chart-series-4',
      resolveVar('--danger', '#a51818'),
    ),
    'var(--accent)': resolveVar('--accent', '#4f46e5'),
    'var(--ok)': resolveVar('--ok', '#0e622e'),
    'var(--warn)': resolveVar('--warn', '#92400e'),
    'var(--danger)': resolveVar('--danger', '#a51818'),
    'var(--text)': textColor,
    'var(--text-muted)': mutedColor,
    'var(--lc-chart-tick)': mutedColor,
    'var(--lc-chart-grid)': borderColor,
    'var(--lc-chart-axis)': strongBorder,
    'var(--border)': borderColor,
    'var(--border-strong)': strongBorder,
    'var(--surface)': bg,
  };

  let markup = new XMLSerializer().serializeToString(svgEl);
  for (const [token, resolved] of Object.entries(seriesMap)) {
    markup = markup.split(token).join(resolved);
  }
  const svgBlob = new Blob([markup], { type: 'image/svg+xml;charset=utf-8' });
  const url = URL.createObjectURL(svgBlob);
  const img = new Image();
  img.onload = () => {
    try {
      const scale = 2;
      const w = svgEl.viewBox.baseVal.width || VB_WIDTH;
      const h = svgEl.viewBox.baseVal.height || VB_HEIGHT;
      const canvas = document.createElement('canvas');
      canvas.width = w * scale;
      canvas.height = h * scale;
      const ctx = canvas.getContext('2d');
      if (!ctx) return;
      ctx.scale(scale, scale);
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, w, h);
      ctx.drawImage(img, 0, 0, w, h);
      canvas.toBlob((blob) => {
        if (blob) triggerBlobDownload(blob, filename);
      }, 'image/png');
    } finally {
      URL.revokeObjectURL(url);
    }
  };
  img.onerror = () => {
    URL.revokeObjectURL(url);
  };
  img.src = url;
}

function SeriesLegendSwatch({
  chartType,
  seriesIdx,
  color,
  patternId,
}: {
  chartType: ChartUiBlock['chart_type'];
  seriesIdx: number;
  color: string;
  patternId: string;
}) {
  if (chartType === 'bar') {
    return (
      <svg className="lc-chart__legend-swatch" viewBox="0 0 18 12" aria-hidden="true">
        <rect x={1} y={1} width={16} height={10} rx={2} fill={color} />
        {seriesIdx > 0 ? (
          <rect x={1} y={1} width={16} height={10} rx={2} fill={`url(#${patternId})`} />
        ) : null}
      </svg>
    );
  }
  const dash = DASH_PATTERNS[seriesIdx % DASH_PATTERNS.length];
  return (
    <svg className="lc-chart__legend-swatch" viewBox="0 0 18 12" aria-hidden="true">
      {chartType === 'line' || chartType === 'area' ? (
        <line x1={1} y1={6} x2={17} y2={6} stroke={color} strokeWidth={2} strokeDasharray={dash} />
      ) : null}
      {renderMarker(seriesIdx, 9, 6, color, false, 'swatch')}
    </svg>
  );
}

interface VerifiedChartProps extends UiBlockEvidenceCallbacks {
  block: ChartUiBlock;
  exportAllowed?: boolean;
  onExportCsv?: InlineChartBlockProps['onExportCsv'];
  onExportPng?: InlineChartBlockProps['onExportPng'];
}

function VerifiedInlineChart({
  block,
  citations,
  sourceMeta,
  onOpenCitation,
  onSelectCitationRef,
  exportAllowed = true,
  onExportCsv,
  onExportPng,
}: VerifiedChartProps) {
  const [showTable, setShowTable] = useState(false);
  const [activeIndex, setActiveIndex] = useState<number | null>(null);
  const [activeCiteHandle, setActiveCiteHandle] = useState<string | null>(null);
  const svgRef = useRef<SVGSVGElement | null>(null);
  const sectionRef = useRef<HTMLElement | null>(null);
  const rawUid = useId();
  const uid = rawUid.replace(/[^a-zA-Z0-9_-]/g, '');

  const seriesMeta = useMemo(
    () =>
      block.series.map((s, idx) => ({
        series: s,
        color: resolveChartColorToken(s.color_token, idx),
        patternId: `lc-pat-${uid}-${idx}`,
      })),
    [block.series, uid],
  );

  const numericYValues = useMemo(() => {
    const vals: number[] = [];
    for (const pt of block.data) {
      for (const s of block.series) {
        const n = toFiniteNumber(pt[s.field]);
        if (n !== null) vals.push(n);
      }
    }
    return vals;
  }, [block.data, block.series]);

  const forceZeroBaseline =
    block.chart_type === 'bar'
      ? block.y_axis.zero_baseline !== false
      : block.y_axis.zero_baseline === true;

  const yScale = useMemo(
    () => computeNumericScale(numericYValues, forceZeroBaseline, 4),
    [numericYValues, forceZeroBaseline],
  );

  const scatterQuantitativeX = useMemo(() => {
    if (block.chart_type !== 'scatter' || block.x_axis.type !== 'quantitative') return null;
    const xs = block.data
      .map((pt) => toFiniteNumber(pt[block.x_axis.field]))
      .filter((v): v is number => v !== null);
    if (xs.length === 0) return null;
    return computeNumericScale(xs, block.x_axis.zero_baseline === true, 4);
  }, [block.chart_type, block.data, block.x_axis]);

  const yToPx = useCallback(
    (v: number): number => {
      const span = yScale.max - yScale.min || 1;
      const ratio = (v - yScale.min) / span;
      return PAD_TOP + PLOT_H * (1 - ratio);
    },
    [yScale],
  );

  const xToPx = useCallback(
    (index: number, rawX?: UiBlockCellValue): number => {
      if (scatterQuantitativeX) {
        const num = toFiniteNumber(rawX);
        if (num !== null) {
          const span = scatterQuantitativeX.max - scatterQuantitativeX.min || 1;
          return PAD_LEFT + ((num - scatterQuantitativeX.min) / span) * PLOT_W;
        }
      }
      const n = block.data.length;
      if (n <= 1) return PAD_LEFT + PLOT_W / 2;
      if (block.chart_type === 'bar') {
        const slot = PLOT_W / n;
        return PAD_LEFT + slot * index + slot / 2;
      }
      return PAD_LEFT + (PLOT_W * index) / (n - 1);
    },
    [block.chart_type, block.data.length, scatterQuantitativeX],
  );

  const handleToggleCitation = useCallback((ref: UiBlockCitationRef) => {
    setActiveCiteHandle((prev) => (prev === ref.handle ? null : ref.handle));
  }, []);

  const handleKeyDown = useCallback(
    (event: KeyboardEvent<HTMLDivElement>) => {
      const count = block.data.length;
      if (count === 0) return;
      if (event.key === 'ArrowRight') {
        event.preventDefault();
        setActiveIndex((prev) => (prev === null ? 0 : (prev + 1) % count));
      } else if (event.key === 'ArrowLeft') {
        event.preventDefault();
        setActiveIndex((prev) => (prev === null ? count - 1 : (prev - 1 + count) % count));
      } else if (event.key === 'Home') {
        event.preventDefault();
        setActiveIndex(0);
      } else if (event.key === 'End') {
        event.preventDefault();
        setActiveIndex(count - 1);
      } else if (event.key === 'Escape') {
        setActiveIndex(null);
      }
    },
    [block.data.length],
  );

  const handleCsvExport = useCallback(() => {
    const csv = buildAccessibleTableCsv(block.accessible_table);
    const filename = `${safeFilenameSlug(block.title, 'chart-data')}.csv`;
    if (onExportCsv) {
      onExportCsv(csv, filename, block);
      return;
    }
    triggerBlobDownload(new Blob([csv], { type: 'text/csv;charset=utf-8' }), filename);
  }, [block, onExportCsv]);

  const handlePngExport = useCallback(() => {
    const filename = `${safeFilenameSlug(block.title, 'chart')}.png`;
    if (onExportPng) {
      onExportPng(svgRef.current, filename, block);
      return;
    }
    if (svgRef.current) {
      exportSvgToPng(svgRef.current, sectionRef.current, filename);
    }
  }, [block, onExportPng]);

  const pieSlices = useMemo(() => {
    if (block.chart_type !== 'pie') return [];
    const primary: UiBlockChartSeries | undefined = block.series[0];
    if (!primary) return [];
    const items = block.data
      .map((pt, idx) => {
        const val = toFiniteNumber(pt[primary.field]);
        return {
          index: idx,
          label: formatCellValue(pt[block.x_axis.field]),
          value: val !== null && val > 0 ? val : 0,
        };
      })
      .filter((item) => item.value > 0);
    const total = items.reduce((acc, item) => acc + item.value, 0);
    if (total <= 0) return [];
    let angle = -Math.PI / 2;
    return items.map((item, sliceIdx) => {
      const fraction = item.value / total;
      const sweep = fraction * Math.PI * 2;
      const startAngle = angle;
      const endAngle = angle + sweep;
      angle = endAngle;
      return {
        ...item,
        fraction,
        startAngle,
        endAngle,
        color: resolveChartColorToken(undefined, sliceIdx),
      };
    });
  }, [block.chart_type, block.data, block.series, block.x_axis.field]);

  const activePoint =
    activeIndex !== null && activeIndex >= 0 && activeIndex < block.data.length
      ? block.data[activeIndex]
      : null;

  // X tick thinning so up to 100 points remain clean and readable
  const xTickStep = Math.max(1, Math.ceil(block.data.length / 7));
  const yZeroPx = Math.min(PAD_TOP + PLOT_H, Math.max(PAD_TOP, yToPx(0)));
  const unitSuffix = block.y_axis.unit ? ` ${block.y_axis.unit}` : '';
  const xAxisTitle = block.x_axis.unit
    ? `${block.x_axis.label} (${block.x_axis.unit})`
    : block.x_axis.label;
  const yAxisTitle = block.y_axis.unit
    ? `${block.y_axis.label} (${block.y_axis.unit})`
    : block.y_axis.label;

  return (
    <section
      ref={sectionRef}
      className="lc-uiblock"
      aria-label={`Chart: ${block.title}`}
      data-testid="uiblock-chart"
      data-chart-type={block.chart_type}
    >
      <header className="lc-uiblock__header">
        <div className="lc-uiblock__heading">
          <div className="lc-uiblock__title-row">
            <h3 className="lc-uiblock__title">{block.title}</h3>
            <ProvenanceBadge provenance={block.provenance} />
          </div>
          {block.subtitle ? <p className="lc-uiblock__subtitle">{block.subtitle}</p> : null}
        </div>

        <div className="lc-uiblock__controls" role="toolbar" aria-label="Chart controls">
          <button
            type="button"
            className="lc-uiblock__btn"
            aria-pressed={showTable}
            onClick={() => setShowTable((prev) => !prev)}
          >
            <Icon name="list" />
            {showTable ? 'View chart' : 'View data table'}
          </button>
          {exportAllowed ? (
            <button
              type="button"
              className="lc-uiblock__btn"
              aria-label={`Export ${block.title} as CSV`}
              onClick={handleCsvExport}
            >
              <Icon name="file-text" />
              CSV
            </button>
          ) : null}
          {exportAllowed && !showTable ? (
            <button
              type="button"
              className="lc-uiblock__btn"
              aria-label={`Export ${block.title} as PNG`}
              onClick={handlePngExport}
            >
              <Icon name="arrow-up-right" />
              PNG
            </button>
          ) : null}
        </div>
      </header>

      <div className="lc-chart__body">
        {showTable ? (
          <div data-testid="uiblock-chart-accessible-table">
            <p className="lc-uiblock-table__summary">{block.accessible_table.summary}</p>
            <div className="lc-uiblock-table__scroll">
              <table className="lc-uiblock-table">
                <caption>{block.accessible_table.caption}</caption>
                <thead>
                  <tr>
                    {block.accessible_table.columns.map((col) => {
                      const numeric = isNumericColumnType(col.data_type);
                      return (
                        <th
                          key={col.key}
                          scope="col"
                          className={numeric ? 'lc-uiblock-table__num' : undefined}
                        >
                          {col.label}
                          {col.unit ? (
                            <span className="lc-uiblock-table__unit">({col.unit})</span>
                          ) : null}
                        </th>
                      );
                    })}
                  </tr>
                </thead>
                <tbody>
                  {block.accessible_table.rows.map((row, rowIdx) => (
                    <tr key={row.row_index ?? rowIdx}>
                      {block.accessible_table.columns.map((col) => {
                        const rawVal = row.cells[col.key];
                        const isNull = rawVal === null || rawVal === undefined;
                        const numeric = isNumericColumnType(col.data_type);
                        return (
                          <td
                            key={col.key}
                            className={
                              [
                                numeric ? 'lc-uiblock-table__num' : '',
                                isNull ? 'lc-uiblock-table__null' : '',
                              ]
                                .filter(Boolean)
                                .join(' ') || undefined
                            }
                            aria-label={isNull ? 'No value' : undefined}
                          >
                            {formatCellValue(rawVal)}
                          </td>
                        );
                      })}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : block.data.length === 0 ? (
          <p className="lc-chart__empty" role="status">
            No data points in this verified projection.
          </p>
        ) : block.chart_type === 'pie' ? (
          pieSlices.length === 0 ? (
            <p className="lc-chart__empty" role="status">
              No positive values available to plot as a pie chart. Switch to the data table for
              exact values.
            </p>
          ) : (
            <div
              className="lc-chart__pie-wrap lc-chart__canvas"
              tabIndex={0}
              role="group"
              aria-label={`${block.title}. Use left and right arrow keys to inspect slices.`}
              onKeyDown={handleKeyDown}
            >
              <svg
                ref={svgRef}
                className="lc-chart__svg"
                viewBox="0 0 220 220"
                role="img"
                aria-label={`${block.title} pie chart`}
              >
                <title>{block.title}</title>
                <desc>{block.accessible_table.summary}</desc>
                {pieSlices.map((slice) => {
                  const cx = 110;
                  const cy = 110;
                  const r = activeIndex === slice.index ? 92 : 86;
                  if (pieSlices.length === 1) {
                    return (
                      <circle
                        key={slice.index}
                        cx={cx}
                        cy={cy}
                        r={r}
                        fill={slice.color}
                        stroke="var(--surface)"
                        strokeWidth={2}
                        data-testid={`pie-slice-${slice.index}`}
                        onClick={() => setActiveIndex(slice.index)}
                        onMouseEnter={() => setActiveIndex(slice.index)}
                      />
                    );
                  }
                  const x1 = cx + r * Math.cos(slice.startAngle);
                  const y1 = cy + r * Math.sin(slice.startAngle);
                  const x2 = cx + r * Math.cos(slice.endAngle);
                  const y2 = cy + r * Math.sin(slice.endAngle);
                  const largeArc = slice.endAngle - slice.startAngle > Math.PI ? 1 : 0;
                  const d = `M ${cx} ${cy} L ${x1.toFixed(2)} ${y1.toFixed(2)} A ${r} ${r} 0 ${largeArc} 1 ${x2.toFixed(2)} ${y2.toFixed(2)} Z`;
                  return (
                    <path
                      key={slice.index}
                      d={d}
                      fill={slice.color}
                      stroke="var(--surface)"
                      strokeWidth={2}
                      data-testid={`pie-slice-${slice.index}`}
                      onClick={() => setActiveIndex(slice.index)}
                      onMouseEnter={() => setActiveIndex(slice.index)}
                    />
                  );
                })}
                {/* Inner cutout for crisp ring legibility */}
                <circle cx={110} cy={110} r={42} fill="var(--surface)" />
              </svg>

              <ul className="lc-chart__pie-legend" aria-label="Pie slices">
                {pieSlices.map((slice) => {
                  const pct = (slice.fraction * 100).toFixed(1);
                  const isActive = activeIndex === slice.index;
                  const unit = block.series[0]?.unit ?? block.y_axis.unit;
                  return (
                    <li
                      key={slice.index}
                      className={`lc-chart__pie-row${isActive ? ' lc-chart__pie-row--active' : ''}`}
                      onClick={() => setActiveIndex(slice.index)}
                    >
                      <span className="lc-chart__pie-label">
                        <span
                          className="lc-chart__readout-dot"
                          style={{ backgroundColor: slice.color }}
                          aria-hidden="true"
                        />
                        {slice.label}
                      </span>
                      <span className="lc-chart__pie-val">
                        {formatCellValue(slice.value)}
                        {unit ? ` ${unit}` : ''} ({pct}%)
                      </span>
                    </li>
                  );
                })}
              </ul>
            </div>
          )
        ) : (
          <>
            {seriesMeta.length > 0 ? (
              <ul className="lc-chart__legend" aria-label="Chart series legend">
                {seriesMeta.map(({ series, color, patternId }, idx) => (
                  <li key={series.id} className="lc-chart__legend-item">
                    <SeriesLegendSwatch
                      chartType={block.chart_type}
                      seriesIdx={idx}
                      color={color}
                      patternId={patternId}
                    />
                    <span>
                      {series.label}
                      {series.unit ? ` (${series.unit})` : ''}
                    </span>
                  </li>
                ))}
              </ul>
            ) : null}

            <div
              className="lc-chart__canvas"
              tabIndex={0}
              role="group"
              aria-label={`${block.title}. Use left and right arrow keys to inspect data points.`}
              onKeyDown={handleKeyDown}
            >
              <svg
                ref={svgRef}
                className="lc-chart__svg"
                viewBox={`0 0 ${VB_WIDTH} ${VB_HEIGHT}`}
                role="img"
                aria-label={`${block.title} ${block.chart_type} chart`}
              >
                <title>{block.title}</title>
                <desc>{block.accessible_table.summary}</desc>

                {/* Non-color SVG pattern overlays for bar series differentiation (ADR-0041 §2) */}
                <defs>
                  {seriesMeta.map(({ patternId }, idx) => {
                    if (idx === 1) {
                      return (
                        <pattern
                          key={patternId}
                          id={patternId}
                          width={6}
                          height={6}
                          patternUnits="userSpaceOnUse"
                          patternTransform="rotate(45)"
                        >
                          <line
                            x1={0}
                            y1={0}
                            x2={0}
                            y2={6}
                            stroke="var(--surface)"
                            strokeOpacity={0.35}
                            strokeWidth={2}
                          />
                        </pattern>
                      );
                    }
                    if (idx === 2) {
                      return (
                        <pattern
                          key={patternId}
                          id={patternId}
                          width={6}
                          height={6}
                          patternUnits="userSpaceOnUse"
                        >
                          <circle cx={3} cy={3} r={1.1} fill="var(--surface)" fillOpacity={0.45} />
                        </pattern>
                      );
                    }
                    if (idx >= 3) {
                      return (
                        <pattern
                          key={patternId}
                          id={patternId}
                          width={6}
                          height={6}
                          patternUnits="userSpaceOnUse"
                          patternTransform="rotate(-45)"
                        >
                          <line
                            x1={0}
                            y1={0}
                            x2={0}
                            y2={6}
                            stroke="var(--surface)"
                            strokeOpacity={0.35}
                            strokeWidth={2}
                          />
                        </pattern>
                      );
                    }
                    return null;
                  })}
                </defs>

                {/* Horizontal Y gridlines & tick labels */}
                {yScale.ticks.map((tick) => {
                  const y = yToPx(tick);
                  const isZero = tick === 0;
                  return (
                    <g key={`yt-${tick}`}>
                      <line
                        x1={PAD_LEFT}
                        x2={PAD_LEFT + PLOT_W}
                        y1={y}
                        y2={y}
                        stroke={isZero ? 'var(--lc-chart-axis)' : 'var(--lc-chart-grid)'}
                        strokeWidth={isZero ? 1.25 : 1}
                      />
                      <text x={PAD_LEFT - 8} y={y + 4} textAnchor="end" className="lc-chart__tick">
                        {formatAxisTick(tick)}
                      </text>
                    </g>
                  );
                })}

                {/* Quantitative X gridlines for scatter */}
                {scatterQuantitativeX
                  ? scatterQuantitativeX.ticks.map((tick) => {
                      const span = scatterQuantitativeX.max - scatterQuantitativeX.min || 1;
                      const x = PAD_LEFT + ((tick - scatterQuantitativeX.min) / span) * PLOT_W;
                      return (
                        <g key={`xt-${tick}`}>
                          <line
                            x1={x}
                            x2={x}
                            y1={PAD_TOP}
                            y2={PAD_TOP + PLOT_H}
                            stroke="var(--lc-chart-grid)"
                            strokeWidth={1}
                          />
                          <text
                            x={x}
                            y={PAD_TOP + PLOT_H + 16}
                            textAnchor="middle"
                            className="lc-chart__tick"
                          >
                            {formatAxisTick(tick)}
                          </text>
                        </g>
                      );
                    })
                  : block.data.map((pt, idx) => {
                      if (idx % xTickStep !== 0 && idx !== block.data.length - 1) return null;
                      const x = xToPx(idx, pt[block.x_axis.field]);
                      const rawLabel = formatCellValue(pt[block.x_axis.field]);
                      return (
                        <text
                          key={`xl-${idx}`}
                          x={x}
                          y={PAD_TOP + PLOT_H + 16}
                          textAnchor="middle"
                          className="lc-chart__tick"
                        >
                          {truncateLabel(rawLabel)}
                        </text>
                      );
                    })}

                {/* Active selection vertical guideline */}
                {activeIndex !== null && activePoint ? (
                  <line
                    x1={xToPx(activeIndex, activePoint[block.x_axis.field])}
                    x2={xToPx(activeIndex, activePoint[block.x_axis.field])}
                    y1={PAD_TOP}
                    y2={PAD_TOP + PLOT_H}
                    stroke="var(--accent)"
                    strokeWidth={1}
                    strokeDasharray="3 3"
                    opacity={0.7}
                  />
                ) : null}

                {/* BAR SERIES */}
                {block.chart_type === 'bar'
                  ? block.data.map((pt, ptIdx) => {
                      const slotW = PLOT_W / Math.max(1, block.data.length);
                      const groupW = Math.min(slotW * 0.76, 68);
                      const barGap = seriesMeta.length > 1 ? 2 : 0;
                      const barW = Math.max(
                        3,
                        (groupW - barGap * (seriesMeta.length - 1)) / seriesMeta.length,
                      );
                      const groupStartX = PAD_LEFT + slotW * ptIdx + (slotW - groupW) / 2;

                      return (
                        <g key={`bg-${ptIdx}`}>
                          {seriesMeta.map(({ series, color, patternId }, sIdx) => {
                            const val = toFiniteNumber(pt[series.field]);
                            if (val === null) return null; // explicit null gap
                            const yVal = yToPx(val);
                            const yTop = Math.min(yVal, yZeroPx);
                            const barH = Math.max(1.5, Math.abs(yVal - yZeroPx));
                            const bx = groupStartX + sIdx * (barW + barGap);
                            const isActive = activeIndex === ptIdx;
                            return (
                              <g
                                key={`bar-${ptIdx}-${series.id}`}
                                data-testid={`bar-${series.id}-${ptIdx}`}
                                onClick={() => setActiveIndex(ptIdx)}
                                onMouseEnter={() => setActiveIndex(ptIdx)}
                              >
                                <rect
                                  x={bx}
                                  y={yTop}
                                  width={barW}
                                  height={barH}
                                  rx={2}
                                  fill={color}
                                  opacity={activeIndex === null || isActive ? 1 : 0.65}
                                />
                                {sIdx > 0 ? (
                                  <rect
                                    x={bx}
                                    y={yTop}
                                    width={barW}
                                    height={barH}
                                    rx={2}
                                    fill={`url(#${patternId})`}
                                    pointerEvents="none"
                                  />
                                ) : null}
                              </g>
                            );
                          })}
                        </g>
                      );
                    })
                  : null}

                {/* LINE & AREA SERIES (with explicit null-gap segmentation) */}
                {block.chart_type === 'line' || block.chart_type === 'area'
                  ? seriesMeta.map(({ series, color }, sIdx) => {
                      const segments: { idx: number; x: number; y: number }[][] = [];
                      let current: { idx: number; x: number; y: number }[] = [];
                      for (let i = 0; i < block.data.length; i++) {
                        const pt = block.data[i];
                        const val = pt ? toFiniteNumber(pt[series.field]) : null;
                        if (val === null) {
                          if (current.length > 0) {
                            segments.push(current);
                            current = [];
                          }
                        } else {
                          current.push({
                            idx: i,
                            x: xToPx(i, pt?.[block.x_axis.field]),
                            y: yToPx(val),
                          });
                        }
                      }
                      if (current.length > 0) segments.push(current);
                      const dash = DASH_PATTERNS[sIdx % DASH_PATTERNS.length];

                      return (
                        <g key={`ls-${series.id}`} data-testid={`series-${series.id}`}>
                          {segments.map((seg, segIdx) => {
                            if (seg.length < 2) return null;
                            const linePath = seg
                              .map(
                                (p, i) =>
                                  `${i === 0 ? 'M' : 'L'} ${p.x.toFixed(2)} ${p.y.toFixed(2)}`,
                              )
                              .join(' ');
                            const first = seg[0];
                            const last = seg[seg.length - 1];
                            const areaPath =
                              block.chart_type === 'area' && first && last
                                ? `${linePath} L ${last.x.toFixed(2)} ${yZeroPx.toFixed(2)} L ${first.x.toFixed(2)} ${yZeroPx.toFixed(2)} Z`
                                : null;

                            return (
                              <g key={`seg-${series.id}-${segIdx}`}>
                                {areaPath ? (
                                  <path
                                    d={areaPath}
                                    fill={color}
                                    fillOpacity={0.14}
                                    data-testid={`area-${series.id}-${segIdx}`}
                                  />
                                ) : null}
                                <path
                                  d={linePath}
                                  fill="none"
                                  stroke={color}
                                  strokeWidth={2}
                                  strokeDasharray={dash}
                                  strokeLinejoin="round"
                                  strokeLinecap="round"
                                  data-testid={`line-${series.id}-${segIdx}`}
                                />
                              </g>
                            );
                          })}
                          {segments.flat().map((p) => (
                            <g
                              key={`pt-${series.id}-${p.idx}`}
                              data-testid={`point-${series.id}-${p.idx}`}
                              onClick={() => setActiveIndex(p.idx)}
                              onMouseEnter={() => setActiveIndex(p.idx)}
                            >
                              {renderMarker(
                                sIdx,
                                p.x,
                                p.y,
                                color,
                                activeIndex === p.idx,
                                `m-${series.id}-${p.idx}`,
                              )}
                            </g>
                          ))}
                        </g>
                      );
                    })
                  : null}

                {/* SCATTER SERIES */}
                {block.chart_type === 'scatter'
                  ? seriesMeta.map(({ series, color }, sIdx) => (
                      <g key={`sc-${series.id}`} data-testid={`series-${series.id}`}>
                        {block.data.map((pt, ptIdx) => {
                          const val = toFiniteNumber(pt[series.field]);
                          if (val === null) return null;
                          const cx = xToPx(ptIdx, pt[block.x_axis.field]);
                          const cy = yToPx(val);
                          return (
                            <g
                              key={`sp-${series.id}-${ptIdx}`}
                              data-testid={`scatter-${series.id}-${ptIdx}`}
                              onClick={() => setActiveIndex(ptIdx)}
                              onMouseEnter={() => setActiveIndex(ptIdx)}
                            >
                              {renderMarker(
                                sIdx,
                                cx,
                                cy,
                                color,
                                activeIndex === ptIdx,
                                `sm-${series.id}-${ptIdx}`,
                              )}
                            </g>
                          );
                        })}
                      </g>
                    ))
                  : null}

                {/* Axis labels */}
                <text
                  x={PAD_LEFT + PLOT_W / 2}
                  y={VB_HEIGHT - 10}
                  textAnchor="middle"
                  className="lc-chart__axis-label"
                >
                  {xAxisTitle}
                </text>
                <text
                  x={14}
                  y={PAD_TOP + PLOT_H / 2}
                  textAnchor="middle"
                  transform={`rotate(-90 14 ${PAD_TOP + PLOT_H / 2})`}
                  className="lc-chart__axis-label"
                >
                  {yAxisTitle}
                </text>
              </svg>
            </div>
          </>
        )}

        {/* Keyboard/pointer accessible exact-value readout bar (never clipped) */}
        {!showTable && block.data.length > 0 ? (
          <div className="lc-chart__readout" aria-live="polite" data-testid="uiblock-chart-readout">
            {activePoint ? (
              <>
                <span className="lc-chart__readout-x">
                  {block.x_axis.label}: {formatCellValue(activePoint[block.x_axis.field])}
                </span>
                <div className="lc-chart__readout-values">
                  {seriesMeta.map(({ series, color }) => {
                    const rawVal = activePoint[series.field];
                    const hasVal = rawVal !== null && rawVal !== undefined;
                    const sUnit = series.unit ? ` ${series.unit}` : unitSuffix;
                    return (
                      <span key={series.id} className="lc-chart__readout-series">
                        <span
                          className="lc-chart__readout-dot"
                          style={{ backgroundColor: color }}
                          aria-hidden="true"
                        />
                        {series.label}:{' '}
                        <strong>
                          {hasVal ? `${formatCellValue(rawVal)}${sUnit}` : 'No value'}
                        </strong>
                      </span>
                    );
                  })}
                </div>
              </>
            ) : (
              <span className="lc-chart__readout-hint">
                Select a point or use ← / → arrow keys to inspect exact verified values.
              </span>
            )}
          </div>
        ) : null}
      </div>

      <footer className="lc-uiblock__footer">
        <CitationRefPills
          refs={block.citation_refs}
          activeHandle={activeCiteHandle}
          onToggleHandle={handleToggleCitation}
          citations={citations}
          sourceMeta={sourceMeta}
          onOpenCitation={onOpenCitation}
          onSelectCitationRef={onSelectCitationRef}
        />
      </footer>

      <EvidenceDrawer
        refs={block.citation_refs}
        activeHandle={activeCiteHandle}
        onClose={() => setActiveCiteHandle(null)}
        citations={citations}
        sourceMeta={sourceMeta}
        onOpenCitation={onOpenCitation}
      />
    </section>
  );
}

function InlineChartBlockComponent({ block, ...callbacks }: InlineChartBlockProps) {
  // Strictly leak-free handling for redacted shells before anything else (INV-2/INV-3)
  if (block && typeof block === 'object' && block.status === 'redacted') {
    const safeReason: UiBlockRedactedReason = VALID_REDACTED_REASONS.has(block.redacted_reason)
      ? block.redacted_reason
      : 'permission_revoked';
    return (
      <RedactedUiBlockShell
        block={{
          schema_version: 1,
          block_id: block.block_id,
          kind: 'chart',
          status: 'redacted',
          redacted_reason: safeReason,
        }}
      />
    );
  }

  // Fail-closed runtime validation against the frozen UiBlock contract (INV-3/INV-8)
  let verified: ChartUiBlock;
  try {
    const parsed = parseUiBlock(block);
    if (parsed.status !== 'active' || parsed.kind !== 'chart') {
      return <InvalidUiBlockNotice kind="chart" />;
    }
    verified = parsed;
  } catch {
    return <InvalidUiBlockNotice kind="chart" />;
  }

  return <VerifiedInlineChart block={verified} {...callbacks} />;
}

export const InlineChartBlock = memo(InlineChartBlockComponent);

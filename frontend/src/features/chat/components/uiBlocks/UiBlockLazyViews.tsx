/**
 * Lazy-loaded presentation views chunk (ADR-0041 §2, #1070).
 *
 * Reached exclusively through `React.lazy` in `UiBlockRenderer` so chart SVG
 * layout and KPI grid rendering add zero bytes to the eager app entry bundle
 * and stay strictly within the 30 KiB gzip lazy presentation budget.
 */
import type { ChartUiBlock, KpiGridUiBlock } from '@/api';
import { InlineChartBlock } from './InlineChartBlock';
import { KpiGridBlock } from './KpiGridBlock';
import type { UiBlockEvidenceCallbacks } from './uiBlockShared';

export interface LazyPresentationBlockProps extends UiBlockEvidenceCallbacks {
  block: ChartUiBlock | KpiGridUiBlock;
  exportAllowed?: boolean;
}

export default function LazyPresentationBlock({
  block,
  exportAllowed = true,
  ...callbacks
}: LazyPresentationBlockProps) {
  if (block.kind === 'chart') {
    return <InlineChartBlock block={block} exportAllowed={exportAllowed} {...callbacks} />;
  }
  return <KpiGridBlock block={block} {...callbacks} />;
}

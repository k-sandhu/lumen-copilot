/**
 * Dispatcher for evidence-bound presentation blocks (`UiBlock`) in chat turns
 * (ADR-0041, Issues #1069 and #1070).
 *
 * - `redacted` shells render immediately with zero leaked labels or values.
 * - `table` blocks render via `AnalyticalTableBlock` (#1069).
 * - `chart` and `kpi_grid` blocks load lazily through `UiBlockLazyViews` (#1070)
 *   so SVG charting and KPI grid code add zero bytes to the eager entry bundle.
 */
import { lazy, Suspense } from 'react';
import { dedupeUiBlocks, type UiBlock, type UiBlockCitationRef, type UiBlockKind } from '@/api';
import { AnalyticalTableBlock } from './AnalyticalTableBlock';
import { RedactedBlockShell } from './RedactedBlockShell';
import './uiBlocks.css';

const LazyPresentationBlock = lazy(() => import('./UiBlockLazyViews'));

export interface UiBlockRendererProps {
  block: UiBlock;
  onSelectCitation?: (ref: UiBlockCitationRef) => boolean | void;
  exportAllowed?: boolean;
}

function UiBlockSkeleton({ kind }: { kind: UiBlockKind }) {
  return (
    <div
      className="lc-uiblock lc-uiblock--skeleton"
      role="status"
      aria-label={`Loading ${kind === 'kpi_grid' ? 'KPI summary' : kind}`}
    >
      <div className="lc-skeleton" style={{ width: '42%', height: '0.95rem' }} aria-hidden="true" />
      <div
        className="lc-skeleton"
        style={{ width: '100%', height: kind === 'chart' ? '9rem' : '4.5rem' }}
        aria-hidden="true"
      />
    </div>
  );
}

export function UiBlockRenderer({
  block,
  onSelectCitation,
  exportAllowed = true,
}: UiBlockRendererProps) {
  if (block.status === 'redacted') {
    return <RedactedBlockShell block={block} />;
  }

  switch (block.kind) {
    case 'table':
      return (
        <AnalyticalTableBlock
          block={block}
          onSelectCitation={onSelectCitation}
          exportAllowed={exportAllowed}
        />
      );
    case 'chart':
    case 'kpi_grid':
      return (
        <Suspense fallback={<UiBlockSkeleton kind={block.kind} />}>
          <LazyPresentationBlock
            block={block}
            onSelectCitationRef={onSelectCitation}
            exportAllowed={exportAllowed}
          />
        </Suspense>
      );
  }
}

export interface UiBlockListProps {
  blocks: readonly UiBlock[];
  onSelectCitation?: (ref: UiBlockCitationRef) => boolean | void;
  exportAllowed?: boolean;
}

export function UiBlockList({ blocks, onSelectCitation, exportAllowed = true }: UiBlockListProps) {
  if (blocks.length === 0) return null;
  const deduped = dedupeUiBlocks(blocks);
  if (deduped.length === 0) return null;

  return (
    <div className="lc-ui-blocks" aria-label="Verified data views">
      {deduped.map((block) => (
        <UiBlockRenderer
          key={block.block_id}
          block={block}
          onSelectCitation={onSelectCitation}
          exportAllowed={exportAllowed}
        />
      ))}
    </div>
  );
}

/**
 * Dispatcher for evidence-bound presentation blocks (`UiBlock`) in chat turns
 * (ADR-0041, Issue #1069).
 *
 * Designed as a clean extension seam so #1070 (charts & KPI grids) can plug in
 * its renderers alongside `AnalyticalTableBlock` without restructuring chat
 * message rendering.
 */
import { dedupeUiBlocks, type UiBlock, type UiBlockCitationRef } from '@/api';
import { AnalyticalTableBlock } from './AnalyticalTableBlock';
import { RedactedBlockShell } from './RedactedBlockShell';
import './uiBlocks.css';

export interface UiBlockRendererProps {
  block: UiBlock;
  onSelectCitation?: (ref: UiBlockCitationRef) => boolean | void;
  exportAllowed?: boolean;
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
      // Extension seam for #1070 (verified charts & KPI grids).
      return null;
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

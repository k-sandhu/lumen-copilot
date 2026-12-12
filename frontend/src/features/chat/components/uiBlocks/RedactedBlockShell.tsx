/**
 * Leak-free redacted placeholder for revoked, expired, or unavailable UI blocks
 * (ADR-0041 §1 & §3, INV-2 / INV-3, Issue #1069 AC-4 / AC-N).
 *
 * Strictly renders NO titles, column labels, row values, dataset IDs, or block
 * identifiers from the denied block — only a calm restrained notice explaining
 * why the block is withheld.
 */
import type { RedactedUiBlock, UiBlockKind, UiBlockRedactedReason } from '@/api';
import { Icon } from '@/ui';
import './uiBlocks.css';

function kindNoun(kind: UiBlockKind): string {
  switch (kind) {
    case 'table':
      return 'table';
    case 'chart':
      return 'chart';
    case 'kpi_grid':
      return 'summary';
  }
}

function redactedMessage(kind: UiBlockKind, reason: UiBlockRedactedReason): string {
  const noun = kindNoun(kind);
  switch (reason) {
    case 'permission_revoked':
      return `This ${noun} is no longer available because access to an underlying source was revoked.`;
    case 'source_expired':
      return `This ${noun} is no longer available because an underlying source has expired.`;
    case 'source_unavailable':
      return `This ${noun} is currently unavailable because an underlying source could not be verified.`;
  }
}

export interface RedactedBlockShellProps {
  block: RedactedUiBlock;
}

export function RedactedBlockShell({ block }: RedactedBlockShellProps) {
  return (
    <div
      className="lc-redacted-block"
      role="status"
      aria-label={`Unavailable ${kindNoun(block.kind)}`}
      data-testid="redacted-ui-block"
      data-redacted-reason={block.redacted_reason}
    >
      <Icon name="lock" className="lc-redacted-block__icon" />
      <p className="lc-redacted-block__text">
        {redactedMessage(block.kind, block.redacted_reason)}
      </p>
    </div>
  );
}

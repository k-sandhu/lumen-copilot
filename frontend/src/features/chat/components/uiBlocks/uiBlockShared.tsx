/**
 * Shared presentational chrome, provenance badges, citation pills, evidence
 * drawer, and redacted shells for evidence-bound UI blocks (ADR-0041, #1070).
 */
import type { RedactedUiBlock, UiBlockCitationRef, UiBlockKind, UiBlockProvenance } from '@/api';
import { Icon, PermissionPill } from '@/ui';
import type { UiCitation } from '../../model/citation';
import type { SourceMeta } from '../MessageBubble';
import {
  CITATION_KIND_LABELS,
  dedupeCitationRefs,
  matchUiCitation,
  REDACTED_KIND_NOUN,
  REDACTED_REASON_COPY,
} from './uiBlockFormat';

export interface UiBlockEvidenceCallbacks {
  /** Citations attached to the parent message, used to open the SourceInspector when matched. */
  citations?: readonly UiCitation[];
  /** Per-document freshness metadata from the parent turn. */
  sourceMeta?: Record<string, SourceMeta>;
  /** Open a matched corpus/web citation in the inspector pane. */
  onOpenCitation?: (citation: UiCitation, meta?: SourceMeta) => void;
  /** Optional hook when a user inspects any block citation reference. */
  onSelectCitationRef?: (ref: UiBlockCitationRef) => void;
}

/** Explicit Verbatim (direct source/SQL) vs Derived (computed) integrity badge. */
export function ProvenanceBadge({ provenance }: { provenance: UiBlockProvenance }) {
  const isVerbatim = provenance === 'verbatim';
  const label = isVerbatim ? 'Verbatim' : 'Derived';
  const description = isVerbatim
    ? 'Verbatim — values bound directly from verified source data'
    : 'Derived — values computed from verified sources';
  return (
    <span
      className={`lc-uiblock__provenance lc-uiblock__provenance--${provenance}`}
      title={description}
      aria-label={description}
    >
      <Icon name={isVerbatim ? 'shield-check' : 'sliders'} />
      {label}
    </span>
  );
}

export interface CitationRefPillsProps extends UiBlockEvidenceCallbacks {
  refs: readonly UiBlockCitationRef[];
  activeHandle: string | null;
  onToggleHandle: (ref: UiBlockCitationRef) => void;
  label?: string;
}

export function CitationRefPills({
  refs,
  activeHandle,
  onToggleHandle,
  citations,
  sourceMeta,
  onOpenCitation,
  onSelectCitationRef,
  label = 'Evidence',
}: CitationRefPillsProps) {
  const uniqueRefs = dedupeCitationRefs(refs);
  if (uniqueRefs.length === 0) return null;

  return (
    <div className="lc-uiblock__citations" role="group" aria-label={label}>
      <span className="lc-uiblock__citations-label">{label}</span>
      {uniqueRefs.map((ref) => {
        const isActive = activeHandle === ref.handle;
        const kindLabel = CITATION_KIND_LABELS[ref.kind];
        return (
          <button
            key={`${ref.handle}-${ref.ref_id}`}
            type="button"
            className="lc-uiblock__cite-pill"
            aria-expanded={isActive}
            aria-label={`Inspect citation ${ref.handle} (${kindLabel})`}
            onClick={() => {
              onToggleHandle(ref);
              onSelectCitationRef?.(ref);
              const matched = matchUiCitation(ref, citations);
              if (matched && onOpenCitation) {
                onOpenCitation(
                  matched,
                  matched.kind === 'document' ? sourceMeta?.[matched.documentId] : undefined,
                );
              }
            }}
          >
            [{ref.handle}]
          </button>
        );
      })}
    </div>
  );
}

export interface EvidenceDrawerProps extends UiBlockEvidenceCallbacks {
  refs: readonly UiBlockCitationRef[];
  activeHandle: string | null;
  onClose: () => void;
}

export function EvidenceDrawer({
  refs,
  activeHandle,
  onClose,
  citations,
  sourceMeta,
  onOpenCitation,
}: EvidenceDrawerProps) {
  const uniqueRefs = dedupeCitationRefs(refs);
  if (!activeHandle || uniqueRefs.length === 0) return null;

  return (
    <div className="lc-uiblock__evidence-drawer" role="region" aria-label="Evidence lineage">
      <div className="lc-uiblock__evidence-head">
        <span>Verified evidence lineage</span>
        <button
          type="button"
          className="lc-uiblock__btn"
          aria-label="Close evidence lineage"
          onClick={onClose}
        >
          <Icon name="x" />
          Close
        </button>
      </div>
      <ul className="lc-uiblock__evidence-list">
        {uniqueRefs.map((ref) => {
          const matched = matchUiCitation(ref, citations);
          const isHighlighted = ref.handle === activeHandle;
          return (
            <li
              key={`${ref.handle}-${ref.ref_id}`}
              className={`lc-uiblock__evidence-item${isHighlighted ? ' lc-uiblock__evidence-item--active' : ''}`}
            >
              <span className="lc-uiblock__evidence-handle">[{ref.handle}]</span>
              <span className="lc-uiblock__evidence-kind">{CITATION_KIND_LABELS[ref.kind]}</span>
              {ref.row_index !== undefined ? (
                <span className="lc-uiblock__evidence-meta">Row {ref.row_index + 1}</span>
              ) : null}
              {matched && onOpenCitation ? (
                <button
                  type="button"
                  className="lc-uiblock__btn"
                  onClick={() =>
                    onOpenCitation(
                      matched,
                      matched.kind === 'document' ? sourceMeta?.[matched.documentId] : undefined,
                    )
                  }
                >
                  <Icon name="eye" />
                  Open source
                </button>
              ) : null}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/**
 * Strictly leak-free placeholder for a revoked/expired/unavailable block (INV-2/INV-3).
 * Never surfaces titles, labels, series names, numeric values, IDs, or export controls.
 */
export function RedactedUiBlockShell({ block }: { block: RedactedUiBlock }) {
  const noun = REDACTED_KIND_NOUN[block.kind];
  const reason = REDACTED_REASON_COPY[block.redacted_reason];
  return (
    <section
      className="lc-uiblock lc-uiblock--redacted"
      aria-label={`Unavailable ${noun}`}
      data-testid={`uiblock-redacted-${block.kind}`}
    >
      <div className="lc-uiblock__redacted-main">
        <Icon name="lock" className="lc-uiblock__redacted-icon" />
        <p className="lc-uiblock__redacted-text">
          This {noun} cannot be displayed. {reason}
        </p>
      </div>
      <PermissionPill level="denied" />
    </section>
  );
}

/** Fail-closed notice when a malformed or unverified block is rejected at runtime. */
export function InvalidUiBlockNotice({ kind }: { kind?: UiBlockKind }) {
  const noun = kind ? REDACTED_KIND_NOUN[kind] : 'visual block';
  return (
    <section
      className="lc-uiblock lc-uiblock--redacted"
      role="status"
      aria-label={`Withheld ${noun}`}
      data-testid="uiblock-invalid"
    >
      <div className="lc-uiblock__redacted-main">
        <Icon name="alert-triangle" className="lc-uiblock__redacted-icon" />
        <p className="lc-uiblock__redacted-text">
          This {noun} was withheld because its evidence contract could not be verified.
        </p>
      </div>
    </section>
  );
}

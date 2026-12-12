/**
 * Evidence-bound inline KPI grid renderer (`UiBlock(kind="kpi_grid")`, ADR-0041, #1070).
 *
 * Craft-First Operate-mode design:
 * - Crisp 1px hairline-bordered compact KPI cards (zero eyebrows, zero glows/shadows).
 * - `tabular-nums` primary metric + formatted value + unit.
 * - Semantic delta pill (explicit direction icon + sentiment tint + comparison label).
 * - Block-level and card-level `Verbatim` / `Derived` provenance badges.
 * - Clickable `[Q#]` / `[A#]` / `[S#]` citation reference pills + inline evidence drawer.
 * - Fail-closed runtime validation and leak-free `redacted` shell handling.
 */
import { memo, useCallback, useMemo, useState } from 'react';
import {
  parseUiBlock,
  type KpiDeltaDirection,
  type KpiDeltaSentiment,
  type KpiGridUiBlock,
  type RedactedUiBlock,
  type UiBlockCitationRef,
  type UiBlockKpiDelta,
  type UiBlockRedactedReason,
} from '@/api';
import { Icon, type IconName } from '@/ui';
import { dedupeCitationRefs } from './uiBlockFormat';
import {
  CitationRefPills,
  EvidenceDrawer,
  InvalidUiBlockNotice,
  ProvenanceBadge,
  RedactedUiBlockShell,
  type UiBlockEvidenceCallbacks,
} from './uiBlockShared';
import './chartKpiBlocks.css';

export interface KpiGridBlockProps extends UiBlockEvidenceCallbacks {
  block: KpiGridUiBlock | RedactedUiBlock;
}

const VALID_REDACTED_REASONS = new Set<UiBlockRedactedReason>([
  'permission_revoked',
  'source_expired',
  'source_unavailable',
]);

const DIRECTION_ICON: Record<KpiDeltaDirection, IconName> = {
  up: 'trending-up',
  down: 'trending-down',
  flat: 'minus',
};

const DIRECTION_LABEL: Record<KpiDeltaDirection, string> = {
  up: 'up',
  down: 'down',
  flat: 'flat',
};

function resolveDeltaSentiment(delta: UiBlockKpiDelta): KpiDeltaSentiment {
  if (delta.sentiment) return delta.sentiment;
  if (delta.direction === 'up') return 'positive';
  if (delta.direction === 'down') return 'negative';
  return 'neutral';
}

function shouldShowUnitSuffix(formattedValue: string, unit: string | undefined): boolean {
  if (!unit) return false;
  const trimmedVal = formattedValue.trim();
  const trimmedUnit = unit.trim();
  if (!trimmedUnit) return false;
  // Avoid duplicating symbols already embedded in the formatted value (e.g. "$1.2M" with unit "$", or "94%" with unit "%")
  if (trimmedVal.includes(trimmedUnit)) return false;
  return true;
}

interface VerifiedKpiGridProps extends UiBlockEvidenceCallbacks {
  block: KpiGridUiBlock;
}

function VerifiedKpiGrid({
  block,
  citations,
  sourceMeta,
  onOpenCitation,
  onSelectCitationRef,
}: VerifiedKpiGridProps) {
  const [activeCiteHandle, setActiveCiteHandle] = useState<string | null>(null);

  const handleToggleCitation = useCallback((ref: UiBlockCitationRef) => {
    setActiveCiteHandle((prev) => (prev === ref.handle ? null : ref.handle));
  }, []);

  // Collect block-level and card-level citations for the shared evidence drawer
  const allCitationRefs = useMemo(() => {
    const combined: UiBlockCitationRef[] = [...block.citation_refs];
    for (const card of block.cards) {
      if (card.citation_refs) {
        combined.push(...card.citation_refs);
      }
    }
    return dedupeCitationRefs(combined);
  }, [block.cards, block.citation_refs]);

  return (
    <section
      className="lc-uiblock"
      aria-label={`KPI summary: ${block.title}`}
      data-testid="uiblock-kpi-grid"
    >
      <header className="lc-uiblock__header">
        <div className="lc-uiblock__heading">
          <div className="lc-uiblock__title-row">
            <h3 className="lc-uiblock__title">{block.title}</h3>
            <ProvenanceBadge provenance={block.provenance} />
          </div>
          {block.subtitle ? <p className="lc-uiblock__subtitle">{block.subtitle}</p> : null}
        </div>
      </header>

      <div className="lc-kpigrid__grid" role="list" aria-label={`${block.title} metrics`}>
        {block.cards.map((card) => {
          const sentiment = card.delta ? resolveDeltaSentiment(card.delta) : null;
          const showUnit = shouldShowUnitSuffix(card.formatted_value, card.unit);
          return (
            <article
              key={card.id}
              role="listitem"
              className="lc-kpigrid__card"
              aria-label={card.label}
              data-testid={`kpi-card-${card.id}`}
            >
              <div className="lc-kpigrid__card-head">
                <span className="lc-kpigrid__label">{card.label}</span>
                {card.provenance ? <ProvenanceBadge provenance={card.provenance} /> : null}
              </div>

              <div className="lc-kpigrid__value-row">
                <span className="lc-kpigrid__value">{card.formatted_value}</span>
                {showUnit && card.unit ? (
                  <span className="lc-kpigrid__unit">{card.unit}</span>
                ) : null}
              </div>

              {card.delta && sentiment ? (
                <div className="lc-kpigrid__delta-row">
                  <span
                    className={`lc-kpigrid__delta lc-kpigrid__delta--${sentiment}`}
                    aria-label={`Change ${card.delta.value}, trend ${DIRECTION_LABEL[card.delta.direction]}`}
                    data-sentiment={sentiment}
                  >
                    <Icon name={DIRECTION_ICON[card.delta.direction]} />
                    {card.delta.value}
                  </span>
                  {card.delta.comparison_label ? (
                    <span className="lc-kpigrid__comparison">{card.delta.comparison_label}</span>
                  ) : null}
                </div>
              ) : null}

              {card.citation_refs && card.citation_refs.length > 0 ? (
                <div className="lc-kpigrid__card-meta">
                  <CitationRefPills
                    refs={card.citation_refs}
                    activeHandle={activeCiteHandle}
                    onToggleHandle={handleToggleCitation}
                    citations={citations}
                    sourceMeta={sourceMeta}
                    onOpenCitation={onOpenCitation}
                    onSelectCitationRef={onSelectCitationRef}
                    label="Ref"
                  />
                </div>
              ) : null}
            </article>
          );
        })}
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
        refs={allCitationRefs}
        activeHandle={activeCiteHandle}
        onClose={() => setActiveCiteHandle(null)}
        citations={citations}
        sourceMeta={sourceMeta}
        onOpenCitation={onOpenCitation}
      />
    </section>
  );
}

function KpiGridBlockComponent({ block, ...callbacks }: KpiGridBlockProps) {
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
          kind: 'kpi_grid',
          status: 'redacted',
          redacted_reason: safeReason,
        }}
      />
    );
  }

  // Fail-closed runtime validation against the frozen UiBlock contract (INV-3/INV-8)
  let verified: KpiGridUiBlock;
  try {
    const parsed = parseUiBlock(block);
    if (parsed.status !== 'active' || parsed.kind !== 'kpi_grid') {
      return <InvalidUiBlockNotice kind="kpi_grid" />;
    }
    verified = parsed;
  } catch {
    return <InvalidUiBlockNotice kind="kpi_grid" />;
  }

  return <VerifiedKpiGrid block={verified} {...callbacks} />;
}

export const KpiGridBlock = memo(KpiGridBlockComponent);

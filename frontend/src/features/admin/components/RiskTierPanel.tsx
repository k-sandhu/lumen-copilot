/**
 * RiskTierPanel — the read-only Approvals & risk-tier reference (#88, #594):
 * the read-before-write action tiers T0–T3 (spec 0004 §2.5, ADR-0044), each
 * with what it covers and the approval it requires. Uses the design-system
 * RiskTierBadge from @/ui so the colour escalates with the tier (T0 → T3),
 * keeping the cost of an action legible before it is taken.
 *
 * This is a read-only REFERENCE map, not a control surface — there are no
 * approve/deny actions here (per-tool overrides live in Tool governance, and
 * assistant ceilings live in Autonomy). The contract's RiskTierId (T0–T3) maps
 * 1:1 onto the kit's RiskTier prop.
 */
import { RiskTierBadge, type RiskTier as KitRiskTier } from '@/ui';
import type { RiskTier, RiskTierId } from '@/api';
import { ADMIN_PANEL_CAPABILITIES } from '../model/panelCapabilities';
import { useRiskTiers } from '../model/queries';
import { PanelBody, PanelCapabilityBadge } from './PanelState';

/** The contract's RiskTierId is a structural subset of the kit's RiskTier; this
 *  narrows the wire id onto the badge prop without an unsafe cast. */
function toBadgeTier(id: RiskTierId): KitRiskTier {
  return id;
}

function TierRow({ tier }: { tier: RiskTier }) {
  return (
    <tr className="border-b border-border/60 align-top last:border-0">
      <td className="px-5 py-3">
        <RiskTierBadge tier={toBadgeTier(tier.tier)} />
      </td>
      <td className="px-5 py-3 text-sm text-foreground">{tier.description}</td>
      <td className="px-5 py-3 text-sm text-foreground-muted">{tier.approval}</td>
    </tr>
  );
}

function RiskTierTable({ tiers }: { tiers: RiskTier[] }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-left text-sm">
        <caption className="sr-only">Read-before-write risk tiers T0 to T3</caption>
        <thead>
          <tr className="border-b border-border bg-surface-muted/30 text-xs text-foreground-muted">
            <th scope="col" className="px-5 py-2.5 font-medium">
              Tier
            </th>
            <th scope="col" className="px-5 py-2.5 font-medium">
              What it covers
            </th>
            <th scope="col" className="px-5 py-2.5 font-medium">
              Approval required
            </th>
          </tr>
        </thead>
        <tbody>
          {tiers.map((tier) => (
            <TierRow key={tier.tier} tier={tier} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function RiskTierPanel() {
  const query = useRiskTiers();
  const tiers = query.data?.items ?? [];

  return (
    <section aria-labelledby="admin-risk-heading" className="lc-surface-card overflow-hidden">
      <header className="border-b border-border px-5 py-4">
        <div className="flex flex-wrap items-center gap-2">
          <h2 id="admin-risk-heading" className="text-sm font-semibold text-foreground">
            Approvals &amp; risk tiers
          </h2>
          <PanelCapabilityBadge capability={ADMIN_PANEL_CAPABILITIES.approvals} />
        </div>
        <p className="mt-0.5 text-xs text-foreground-muted">
          Read-only reference for the read-before-write risk tiers (T0–T3, spec 0004 §2.5). T0–T2
          tools are governed by Tool governance, Autonomy caps, and the configurable approval
          posture (auto-approve, confirm writes, or confirm all — ADR-0044); T3 actions are not
          shipped and are never auto-approved.
        </p>
      </header>
      <PanelBody
        label="risk tiers"
        isLoading={query.isLoading}
        error={query.error}
        isEmpty={tiers.length === 0}
        emptyMessage="No risk tiers are configured."
        onRetry={() => void query.refetch()}
        deadEndStatuses={[401, 403]}
        loadingRows={4}
      >
        <RiskTierTable tiers={tiers} />
      </PanelBody>
    </section>
  );
}

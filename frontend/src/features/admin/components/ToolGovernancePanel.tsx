/**
 * ToolGovernancePanel — the per-tenant tool-governance surface (#223, area:ui).
 *
 * The one WRITE panel on the admin console: it lists every registered tool with its
 * static risk tier, an enable/disable toggle, and — for write-tier tools — a
 * "requires approval" control. Flipping a control PATCHes /admin/tool-policy (the
 * mutation), which is the switch the backend's policy-driven approval gate consults:
 * turning a gated tool ON and clearing "requires approval" pre-approves it for the
 * tenant (the run_python unlock, AC-2). All admin-only + tenant-scoped: a non-admin
 * caller (403, INV-5) or expired session (401, INV-4) surfaces as the shared panel
 * error, never a blank pane.
 *
 * Every async state is handled (frontend/AGENTS.md: "every state, not just success"):
 * loading shimmer, an actionable read error with Retry, an empty state, and — for the
 * write — a per-row saving indicator plus a dismissible success/error toast so an
 * audited action's outcome is always visible. A read-only (T0) tool cannot require
 * approval, so its approval control is not offered (it would be a no-op the backyard
 * gate never consults).
 */
import { useState } from 'react';
import { RiskTierBadge, type RiskTier as KitRiskTier } from '@/ui';
import { ApiError } from '@/api';
import type { RiskTierId, ToolPolicyEntry } from '@/api';
import { ADMIN_PANEL_CAPABILITIES } from '../model/panelCapabilities';
import { useToolPolicy, useUpdateToolPolicy } from '../model/queries';
import { PanelBody, PanelCapabilityBadge } from './PanelState';

/** The contract's RiskTierId is a structural subset of the kit's RiskTier. */
function toBadgeTier(id: RiskTierId): KitRiskTier {
  return id;
}

/** Best human-readable message for a write error (prefers the RFC-9457 Problem). */
function describeWriteError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return 'You need the admin role to change tool policy.';
    if (error.status === 401) return 'Your session has expired. Sign in again.';
    if (error.status === 422) return 'That tool is not recognised.';
    return error.displayMessage;
  }
  if (error instanceof Error) return error.message;
  return 'Could not save the tool policy.';
}

/** A small accessible on/off switch mirroring the MCP-servers enable toggle. */
function ToggleSwitch({
  checked,
  disabled,
  label,
  onToggle,
}: {
  checked: boolean;
  disabled: boolean;
  label: string;
  onToggle: () => void;
}) {
  return (
    <label className="inline-flex cursor-pointer items-center gap-2">
      <input
        type="checkbox"
        role="switch"
        checked={checked}
        disabled={disabled}
        aria-label={label}
        onChange={onToggle}
        className="lc-switch"
      />
      <span className="text-xs font-medium text-foreground-muted">{checked ? 'On' : 'Off'}</span>
    </label>
  );
}

function ToolRow({
  tool,
  savingTool,
  onSet,
}: {
  tool: ToolPolicyEntry;
  savingTool: string | null;
  onSet: (next: { tool_name: string; enabled: boolean; requires_approval: boolean }) => void;
}) {
  const saving = savingTool === tool.tool_name;
  // A read-only tool can never require approval — the approval control is only
  // meaningful for a write-tier (non-read-only) tool, so we hide it otherwise.
  const canRequireApproval = !tool.read_only;
  return (
    <tr className="border-b border-border/60 align-top last:border-0">
      <td className="px-4 py-3">
        <div className="font-medium text-foreground">{tool.tool_name}</div>
        {tool.is_default ? (
          <div className="mt-0.5 text-xs text-foreground-muted">default</div>
        ) : null}
      </td>
      <td className="px-4 py-3">
        <RiskTierBadge tier={toBadgeTier(tool.risk_tier)} />
      </td>
      <td className="px-4 py-3">
        <ToggleSwitch
          checked={tool.enabled}
          disabled={saving}
          label={`${tool.enabled ? 'Disable' : 'Enable'} ${tool.tool_name}`}
          onToggle={() =>
            onSet({
              tool_name: tool.tool_name,
              enabled: !tool.enabled,
              requires_approval: tool.requires_approval,
            })
          }
        />
      </td>
      <td className="px-4 py-3">
        {canRequireApproval ? (
          <>
            <ToggleSwitch
              checked={tool.requires_approval}
              disabled={saving}
              label={`${
                tool.requires_approval ? 'Pre-approve' : 'Require approval for'
              } ${tool.tool_name}`}
              onToggle={() =>
                onSet({
                  tool_name: tool.tool_name,
                  enabled: tool.enabled,
                  requires_approval: !tool.requires_approval,
                })
              }
            />
            {/*
              Issue #500: there is no in-session approver anywhere in the product yet
              (the gate refuses rather than prompting — `services/tools/gate.py`), so
              leaving this ON does NOT mean "ask me": it refuses every call, for every
              user in the tenant, until an admin clears it. Saying so AT THE CONTROL is
              the point — the admin deciding now is the actor who gets misled, not the
              operator who reads the refusal hours later. Remove this warning when the
              interactive approval flow (#501) ships.
            */}
            {!tool.enabled ? (
              <p className="mt-1 max-w-[22rem] text-xs text-foreground-muted" role="note">
                Disabled for this tenant. Clearing approval does not enable the tool.
              </p>
            ) : tool.requires_approval ? (
              <p className="mt-1 max-w-[22rem] text-xs text-warn" role="note">
                No approver exists yet, so this <strong>refuses every call</strong> for the whole
                tenant. Clear it to pre-approve the tool.
              </p>
            ) : tool.risk_tier === 'T1' ? (
              <p className="mt-1 max-w-[22rem] text-xs text-foreground-muted" role="note">
                T1 tools need no extra approval. Owner permissions, assistant autonomy, and runtime
                availability still apply.
              </p>
            ) : tool.risk_tier !== 'T2' || tool.is_default ? (
              <p className="mt-1 max-w-[22rem] text-xs text-foreground-muted" role="note">
                No recorded tenant pre-approval applies. Approval off alone does not grant
                execution.
              </p>
            ) : (
              /*
                Issue #518: the other half of the same honesty. Spec 0004 §2.5 was
                amended so that clearing this counts as INV-7's "recorded approval" —
                which means it identifies the authorising admin, and it authorises the
                tool rather than any particular call. Nothing asks per invocation, so a
                call a retrieved document induces the model into making also runs. The
                admin deciding now is the person who should read that, not the operator
                who finds it in the audit later.
              */
              <p className="mt-1 max-w-[22rem] text-xs text-foreground-muted" role="note">
                Pre-approved for the whole tenant and recorded against the{' '}
                <strong>authorising admin</strong>. Calls are not reviewed one by one, including
                ones the assistant is talked into by document content. Other tool permissions and
                execution controls still apply.
              </p>
            )}
          </>
        ) : (
          <span className="text-xs text-foreground-muted">n/a</span>
        )}
      </td>
      <td className="px-4 py-3 text-right text-xs text-foreground-muted">
        {saving ? 'Saving…' : null}
      </td>
    </tr>
  );
}

function ToolPolicyTable({
  tools,
  savingTool,
  onSet,
}: {
  tools: ToolPolicyEntry[];
  savingTool: string | null;
  onSet: (next: { tool_name: string; enabled: boolean; requires_approval: boolean }) => void;
}) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-left text-sm">
        <caption className="sr-only">Per-tenant tool governance policy</caption>
        <thead>
          <tr className="border-b border-border bg-surface-muted/30 text-xs text-foreground-muted">
            <th scope="col" className="px-4 py-2.5 font-medium">
              Tool
            </th>
            <th scope="col" className="px-4 py-2.5 font-medium">
              Risk tier
            </th>
            <th scope="col" className="px-4 py-2.5 font-medium">
              Enabled
            </th>
            <th scope="col" className="px-4 py-2.5 font-medium">
              Requires approval
            </th>
            <th scope="col" className="px-4 py-2.5 font-medium text-right">
              <span className="sr-only">Status</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {tools.map((tool) => (
            <ToolRow key={tool.tool_name} tool={tool} savingTool={savingTool} onSet={onSet} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function ToolGovernancePanel() {
  const query = useToolPolicy();
  const mutation = useUpdateToolPolicy();
  const [toast, setToast] = useState<{ kind: 'ok' | 'error'; message: string } | null>(null);
  const tools = query.data?.items ?? [];

  const handleSet = (next: { tool_name: string; enabled: boolean; requires_approval: boolean }) => {
    setToast(null);
    mutation.mutate(next, {
      onSuccess: () => setToast({ kind: 'ok', message: `Updated ${next.tool_name}.` }),
      onError: (error) => setToast({ kind: 'error', message: describeWriteError(error) }),
    });
  };

  const savingTool = mutation.isPending ? (mutation.variables?.tool_name ?? null) : null;

  return (
    <section aria-labelledby="admin-tools-heading" className="lc-surface-card overflow-hidden">
      <header className="border-b border-border px-5 py-4">
        <div className="flex flex-wrap items-center gap-2">
          <h2 id="admin-tools-heading" className="text-sm font-semibold text-foreground">
            Tool governance
          </h2>
          <PanelCapabilityBadge capability={ADMIN_PANEL_CAPABILITIES.tools} />
        </div>
        <p className="mt-0.5 text-xs text-foreground-muted">
          Enable or disable each tool for this tenant and configure per-tool approval overrides
          (audited T1 changes). Execution is also governed by the tenant&rsquo;s configurable
          approval posture (ADR-0044), assistant autonomy caps, and runtime controls.
        </p>
      </header>
      {toast ? (
        <div
          role={toast.kind === 'error' ? 'alert' : 'status'}
          className={
            toast.kind === 'error'
              ? 'border-b border-danger/30 bg-danger/5 px-5 py-3 text-sm'
              : 'border-b border-border bg-surface-muted/50 px-5 py-3 text-sm'
          }
        >
          <div className="flex items-center justify-between gap-3">
            <span className="text-foreground">{toast.message}</span>
            <button
              type="button"
              onClick={() => setToast(null)}
              className="lc-btn-secondary !min-h-[26px] !px-2.5 !text-xs"
            >
              Dismiss
            </button>
          </div>
        </div>
      ) : null}
      <PanelBody
        label="tool policy"
        isLoading={query.isLoading}
        error={query.error}
        isEmpty={tools.length === 0}
        emptyMessage="No tools are registered."
        onRetry={() => void query.refetch()}
        deadEndStatuses={[401, 403]}
        loadingRows={5}
      >
        <ToolPolicyTable tools={tools} savingTool={savingTool} onSet={handleSet} />
      </PanelBody>
    </section>
  );
}

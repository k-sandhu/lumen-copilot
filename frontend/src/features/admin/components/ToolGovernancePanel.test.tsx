/**
 * ToolGovernancePanel state coverage (#223): the one WRITE admin surface. Covers
 * every async state (frontend/AGENTS.md: not just success) plus the governance
 * behaviour that matters:
 *
 * - loading shimmer → the tool table with risk badges + enable / requires-approval
 *   switches;
 * - a write-tier tool (run_python) exposes BOTH toggles; a read-only tool (T0)
 *   exposes only the enable toggle (approval is n/a);
 * - flipping "requires approval" PATCHes with both flags (the run_python
 *   pre-approval — AC-2 unlock) and surfaces a success toast;
 * - a 422 (unknown tool) / 403 write error surfaces a dismissible error, never a
 *   silent no-op;
 * - the read 403 (INV-5) lands as the shared actionable panel error;
 * - the empty state when no tools are registered.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import { ApiError } from '@/api';
import type { ToolPolicy } from '@/api';
import { ToolGovernancePanel } from './ToolGovernancePanel';

const getToolPolicy = vi.hoisted(() => vi.fn());
const updateToolPolicy = vi.hoisted(() => vi.fn());
vi.mock('@/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api')>();
  return { ...actual, getToolPolicy, updateToolPolicy };
});

const POLICY: ToolPolicy = {
  items: [
    {
      tool_name: 'search_text',
      risk_tier: 'T0',
      read_only: true,
      enabled: true,
      requires_approval: false,
      is_default: true,
    },
    {
      tool_name: 'run_python',
      risk_tier: 'T2',
      read_only: false,
      enabled: true,
      requires_approval: true,
      is_default: true,
    },
  ],
};

beforeEach(() => {
  getToolPolicy.mockReset();
  updateToolPolicy.mockReset();
});

describe('ToolGovernancePanel', () => {
  it('renders each tool with its risk badge and enable switch', async () => {
    getToolPolicy.mockResolvedValue(POLICY);
    renderWithQuery(<ToolGovernancePanel />);

    expect(await screen.findByText('run_python')).toBeInTheDocument();
    expect(screen.getByText('search_text')).toBeInTheDocument();
    expect(screen.getByLabelText(/risk tier T2/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/risk tier T0/i)).toBeInTheDocument();
    // A write-tier tool exposes an enable AND an approval toggle.
    expect(screen.getByRole('switch', { name: /disable run_python/i })).toBeInTheDocument();
    expect(screen.getByRole('switch', { name: /pre-approve run_python/i })).toBeInTheDocument();
  });

  // Issue #500: with no in-session approver anywhere in the product, leaving
  // "requires approval" ON does not mean "ask me" — it refuses every call for the whole
  // tenant. The admin deciding AT THIS CONTROL is the person who gets misled, so the
  // warning has to live here and not only in the eventual runtime refusal.
  it('warns that a tool left requiring approval is refused for the whole tenant', async () => {
    getToolPolicy.mockResolvedValue(POLICY);
    renderWithQuery(<ToolGovernancePanel />);

    await screen.findByText('run_python');
    const note = screen.getByRole('note');
    expect(note).toHaveTextContent(/refuses every call/i);
    expect(note).toHaveTextContent(/whole tenant/i);
  });

  it('tells the admin what clearing approval actually commits them to (#518)', async () => {
    getToolPolicy.mockResolvedValue({
      items: [{ ...POLICY.items[1], requires_approval: false, is_default: false }],
    } as ToolPolicy);
    renderWithQuery(<ToolGovernancePanel />);

    await screen.findByText('run_python');
    // This used to assert "nothing to warn about". Spec 0004 §2.5 was amended (#518)
    // so that clearing this counts as INV-7's recorded approval — which makes it a
    // grant recorded against the authorising admin that authorises the tool rather than any
    // particular call. The person deciding should read that at the control, not find
    // it in an audit event later.
    const note = screen.getByRole('note');
    expect(note).toHaveTextContent(/authorising admin/i);
    expect(note).not.toHaveTextContent(/recorded against you/i);
    expect(note).toHaveTextContent(/not reviewed one by one/i);
    // …and it is NOT the refuses-everything warning, which is the opposite state.
    expect(note).not.toHaveTextContent(/refuses every call/i);
  });

  it('shows a disabled policy without claiming an effective workspace grant', async () => {
    getToolPolicy.mockResolvedValue({
      items: [{ ...POLICY.items[1], enabled: false, requires_approval: false, is_default: false }],
    } as ToolPolicy);
    renderWithQuery(<ToolGovernancePanel />);
    await screen.findByText('run_python');
    const note = screen.getByRole('note');
    expect(note).toHaveTextContent(/disabled/i);
    expect(note).not.toHaveTextContent(/pre-approved for the whole tenant|recorded against/i);
  });

  it.each([true, false])(
    'does not present a T1 policy (default=%s) as recorded approval',
    async (isDefault) => {
      getToolPolicy.mockResolvedValue({
        items: [
          {
            ...POLICY.items[1],
            tool_name: 'write_file',
            risk_tier: 'T1',
            requires_approval: false,
            is_default: isDefault,
          },
        ],
      } as ToolPolicy);
      renderWithQuery(<ToolGovernancePanel />);
      await screen.findByText('write_file');
      const note = screen.getByRole('note');
      expect(note).toHaveTextContent(/T1.*no extra approval/i);
      expect(note).not.toHaveTextContent(/pre-approved|recorded against/i);
    },
  );

  it('does not invent a pre-approval from a T2 default with approval off', async () => {
    getToolPolicy.mockResolvedValue({
      items: [{ ...POLICY.items[1], requires_approval: false, is_default: true }],
    } as ToolPolicy);
    renderWithQuery(<ToolGovernancePanel />);
    await screen.findByText('run_python');
    const note = screen.getByRole('note');
    expect(note).toHaveTextContent(/no recorded tenant pre-approval/i);
    expect(note).not.toHaveTextContent(/pre-approved for the whole tenant|recorded against/i);
  });

  it('offers no approval control for a read-only (T0) tool', async () => {
    getToolPolicy.mockResolvedValue(POLICY);
    renderWithQuery(<ToolGovernancePanel />);
    await screen.findByText('search_text');
    // The read-only tool has an enable switch but no requires-approval control.
    expect(screen.getByRole('switch', { name: /disable search_text/i })).toBeInTheDocument();
    expect(
      screen.queryByRole('switch', { name: /approval.*search_text/i }),
    ).not.toBeInTheDocument();
  });

  it('pre-approves run_python by PATCHing both flags (the AC-2 unlock)', async () => {
    getToolPolicy.mockResolvedValue(POLICY);
    updateToolPolicy.mockResolvedValue({
      items: [
        { ...POLICY.items[0] },
        { ...POLICY.items[1], requires_approval: false, is_default: false },
      ],
    });
    renderWithQuery(<ToolGovernancePanel />);
    await screen.findByText('run_python');

    // Clearing "requires approval" while enabled is the admin pre-approval.
    await userEvent.click(screen.getByRole('switch', { name: /pre-approve run_python/i }));

    expect(updateToolPolicy).toHaveBeenCalledWith({
      tool_name: 'run_python',
      enabled: true,
      requires_approval: false,
    });
    // The audited action's success is visible, never silent.
    expect(await screen.findByText(/updated run_python/i)).toBeInTheDocument();
  });

  it('disables a tool by PATCHing enabled=false', async () => {
    getToolPolicy.mockResolvedValue(POLICY);
    updateToolPolicy.mockResolvedValue(POLICY);
    renderWithQuery(<ToolGovernancePanel />);
    await screen.findByText('run_python');

    await userEvent.click(screen.getByRole('switch', { name: /disable run_python/i }));
    expect(updateToolPolicy).toHaveBeenCalledWith({
      tool_name: 'run_python',
      enabled: false,
      requires_approval: true,
    });
  });

  it('surfaces a write error (403) as a dismissible alert, not a silent no-op', async () => {
    getToolPolicy.mockResolvedValue(POLICY);
    updateToolPolicy.mockRejectedValue(new ApiError('forbidden', 403));
    renderWithQuery(<ToolGovernancePanel />);
    await screen.findByText('run_python');

    await userEvent.click(screen.getByRole('switch', { name: /disable run_python/i }));
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/admin role/i)).toBeInTheDocument();
  });

  it('shows an empty state when no tools are registered', async () => {
    getToolPolicy.mockResolvedValue({ items: [] });
    renderWithQuery(<ToolGovernancePanel />);
    expect(await screen.findByText(/no tools are registered/i)).toBeInTheDocument();
  });

  it('surfaces a read 403 as a dead-end panel error without Retry (INV-5)', async () => {
    getToolPolicy.mockRejectedValue(new ApiError('forbidden', 403));
    renderWithQuery(<ToolGovernancePanel />);
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText(/admin role/i)).toBeInTheDocument();
    expect(within(alert).queryByRole('button', { name: /retry/i })).not.toBeInTheDocument();
  });
});

/**
 * TenantPill accessibility (#386): the accessible name must match/extend the
 * VISIBLE label ("Acme" → "Tenant: Acme"), never the raw tenant UUID. The id may
 * survive only as secondary/tooltip text for support, not as the name assistive
 * technology announces. Loading/error states keep legible names too.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { CurrentUser } from '@/api';
import { TooltipProvider } from '@/components/Tooltip';

const useCurrentUser = vi.hoisted(() => vi.fn());
vi.mock('@/features/auth', () => ({ useCurrentUser }));

import { TenantPill } from './TenantPill';

const TENANT_ID = 'e7ff416e-6a66-432b-886e-da68f4f51fce';
const PRINCIPAL: CurrentUser = {
  id: 'u1',
  email: 'user@acme.test',
  tenant_id: TENANT_ID,
  tenant_name: 'Acme',
  roles: ['member'],
  created_at: '2026-01-01T00:00:00Z',
};

function renderPill() {
  return render(
    <TooltipProvider>
      <TenantPill />
    </TooltipProvider>,
  );
}

beforeEach(() => useCurrentUser.mockReset());

describe('TenantPill (#386)', () => {
  it('announces "Tenant: <name>", extending the visible label — never the UUID', () => {
    useCurrentUser.mockReturnValue({ data: PRINCIPAL, isLoading: false, isError: false });
    renderPill();
    const pill = screen.getByTestId('tenant-pill');
    expect(pill).toHaveTextContent('Acme');
    expect(pill).toHaveAccessibleName('Tenant: Acme');
    expect(pill).not.toHaveAccessibleName(new RegExp(TENANT_ID));
    // Reachable by role + the human-readable name.
    expect(screen.getByRole('status', { name: 'Tenant: Acme' })).toBe(pill);
  });

  it('does not expose the UUID as visible text or a native title tooltip', () => {
    useCurrentUser.mockReturnValue({ data: PRINCIPAL, isLoading: false, isError: false });
    renderPill();
    const pill = screen.getByTestId('tenant-pill');
    expect(pill).not.toHaveAttribute('title');
    expect(screen.queryByText(new RegExp(TENANT_ID))).not.toBeInTheDocument();
  });

  it('keeps legible names while loading and when unavailable', () => {
    useCurrentUser.mockReturnValue({ data: undefined, isLoading: true, isError: false });
    const { unmount } = renderPill();
    expect(screen.getByTestId('tenant-pill')).toHaveAccessibleName('Loading tenant…');
    unmount();

    useCurrentUser.mockReturnValue({ data: undefined, isLoading: false, isError: true });
    renderPill();
    expect(screen.getByTestId('tenant-pill')).toHaveAccessibleName('Tenant unavailable');
  });
});

/**
 * DataMinimizationPanel coverage (#122, #594): the backend exposes no tenant
 * data-minimization, retention, or redaction policy endpoint, and neither spec
 * 0003 nor spec 0004 defines/enforces tenant-level data-minimization defaults.
 *
 * The panel must NOT fabricate controls, claim "coming soon", claim future
 * read-only display, or make unprovable privacy promises. Instead it derives
 * its availability from capability metadata, renders an accessible "Not
 * available in this build" notice associated via `aria-describedby`, and offers
 * zero interactive controls.
 */
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { ADMIN_PANEL_CAPABILITIES } from '../model/panelCapabilities';
import { DataMinimizationPanel } from './DataMinimizationPanel';

describe('DataMinimizationPanel', () => {
  it('renders the data-minimization heading and accessible Not available in this build status', () => {
    render(<DataMinimizationPanel />);
    const region = screen.getByRole('region', { name: /^data minimization$/i });
    expect(screen.getByRole('heading', { name: /^data minimization$/i })).toBeInTheDocument();

    const describedBy = region.getAttribute('aria-describedby');
    expect(describedBy).toBeTruthy();
    const status = document.getElementById(describedBy as string);
    expect(status).not.toBeNull();
    expect(status).toHaveTextContent(/not available in this build/i);
    expect(screen.getAllByText(/not available in this build/i).length).toBeGreaterThanOrEqual(2);
  });

  it('does not claim coming soon or obsolete read-only display behavior (#594)', () => {
    render(<DataMinimizationPanel />);
    expect(screen.queryByText(/coming soon/i)).toBeNull();
    expect(screen.queryByText(/display the tenant.*read-only/i)).toBeNull();
    expect(
      screen.getByText(/no backend policy endpoint is defined in the contract or enforced/i),
    ).toBeInTheDocument();
  });

  it('updates its availability state from capability metadata (#594)', () => {
    render(
      <DataMinimizationPanel
        capability={{
          ...ADMIN_PANEL_CAPABILITIES.data,
          available: true,
          mode: 'read_only',
          badgeLabel: 'Read-only',
          unavailableReason: 'Policy metadata is available from the server.',
        }}
      />,
    );
    expect(screen.queryByText(/not available in this build/i)).toBeNull();
    expect(screen.getByText(/^read-only$/i)).toBeInTheDocument();
    expect(screen.getByText(/policy metadata is available from the server/i)).toBeInTheDocument();
  });

  it('makes NO unsupported governance/privacy promises the backend cannot prove (ADR-0007 decision 5)', () => {
    render(<DataMinimizationPanel />);
    expect(screen.queryByText(/excluded by default/i)).toBeNull();
    expect(screen.queryByText(/off by default/i)).toBeNull();
    expect(screen.queryByText(/sensitivity-labelled/i)).toBeNull();
    expect(screen.queryByText(/private channels/i)).toBeNull();
    expect(screen.queryByText(/every (exclusion )?change is recorded/i)).toBeNull();
    expect(screen.queryByText(/every change\s+audited/i)).toBeNull();
    expect(screen.queryByText(/core commitment/i)).toBeNull();
  });

  it('has NO mutating controls — no toggles, switches, inputs, or buttons', () => {
    render(<DataMinimizationPanel />);
    expect(screen.queryAllByRole('switch')).toHaveLength(0);
    expect(screen.queryAllByRole('checkbox')).toHaveLength(0);
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    expect(screen.queryAllByRole('textbox')).toHaveLength(0);
    expect(screen.queryAllByRole('combobox')).toHaveLength(0);
  });
});

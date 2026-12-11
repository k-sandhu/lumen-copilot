/**
 * Tests for the client-side CSV export (#121, #588). It's disabled with nothing
 * to export; on click it shows a pending state, serializes the visible events
 * to a CSV blob, triggers exactly one download with a deterministic filename,
 * announces success in a live region (filename + row count), and surfaces a
 * retryable error when the browser refuses the download. The object URL is
 * revoked exactly once, AFTER the download has been handed to the browser —
 * revoking synchronously after `click()` can cancel the download (#588).
 * Entirely in the browser, no backend call.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import type { AuditEvent } from '@/api';
import { ExportButton, EXPORT_REVOKE_DELAY_MS } from './ExportButton';

const EVENT: AuditEvent = {
  id: 'evt_1',
  ts: '2026-06-19T10:00:00Z',
  actor: 'dana@acme',
  tenant_id: 't1',
  event_type: 'answer.generated',
  resource_id: 'doc-9',
  decision: 'allowed',
  provenance: { candidates: [{ resource_id: 'p1', disposition: 'allow', reason: 'rank 1' }] },
};

const OTHER: AuditEvent = { ...EVENT, id: 'evt_2' };

describe('ExportButton', () => {
  let createObjectURL: ReturnType<typeof vi.fn>;
  let revokeObjectURL: ReturnType<typeof vi.fn>;
  let clickSpy: ReturnType<typeof vi.spyOn>;
  let downloads: string[];

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-10T08:09:10Z'));
    downloads = [];
    createObjectURL = vi.fn(() => 'blob:mock');
    revokeObjectURL = vi.fn();
    // jsdom doesn't implement object URLs.
    Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, configurable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectURL, configurable: true });
    clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      downloads.push(this.download);
    });
  });

  afterEach(() => {
    clickSpy.mockRestore();
    vi.useRealTimers();
  });

  const button = () => screen.getByRole('button', { name: /export/i });

  it('is disabled when there is nothing to export', () => {
    render(<ExportButton events={[]} />);
    expect(button()).toBeDisabled();
  });

  it('describes its scope (the rows on this page) to assistive tech', () => {
    render(<ExportButton events={[EVENT, OTHER]} />);
    expect(button()).toHaveAccessibleDescription(/2 events shown on this page/i);
  });

  it('shows a pending state while the export is being prepared', () => {
    render(<ExportButton events={[EVENT]} />);
    fireEvent.click(button());
    expect(button()).toBeDisabled();
    expect(button()).toHaveAttribute('aria-busy', 'true');
    expect(button()).toHaveTextContent(/exporting/i);
    expect(clickSpy).not.toHaveBeenCalled();
    act(() => {
      vi.advanceTimersByTime(0);
    });
    expect(button()).not.toBeDisabled();
    expect(button()).toHaveAttribute('aria-busy', 'false');
  });

  it('triggers exactly one CSV download and announces success with the filename', () => {
    render(<ExportButton events={[EVENT, OTHER]} />);
    fireEvent.click(button());
    act(() => {
      vi.advanceTimersByTime(0);
    });
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    const blob = createObjectURL.mock.calls[0]?.[0] as Blob;
    expect(blob.type).toContain('text/csv');
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(downloads).toEqual(['lumen-audit-2026-12-10-08-09-10.csv']);
    // The temporary anchor is not left behind in the document.
    expect(document.querySelectorAll('a[download]')).toHaveLength(0);
    const status = screen.getByRole('status');
    expect(status).toHaveTextContent('Exported 2 events to lumen-audit-2026-12-10-08-09-10.csv');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('revokes the object URL exactly once, after the download was handed off', () => {
    render(<ExportButton events={[EVENT]} />);
    fireEvent.click(button());
    act(() => {
      vi.advanceTimersByTime(0);
    });
    expect(clickSpy).toHaveBeenCalledTimes(1);
    // Not synchronously after click() — that can cancel the download.
    expect(revokeObjectURL).not.toHaveBeenCalled();
    act(() => {
      vi.advanceTimersByTime(EXPORT_REVOKE_DELAY_MS);
    });
    expect(revokeObjectURL).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:mock');
  });

  it('revokes a pending object URL on unmount', () => {
    const { unmount } = render(<ExportButton events={[EVENT]} />);
    fireEvent.click(button());
    act(() => {
      vi.advanceTimersByTime(0);
    });
    unmount();
    expect(revokeObjectURL).toHaveBeenCalledTimes(1);
    act(() => {
      vi.advanceTimersByTime(EXPORT_REVOKE_DELAY_MS);
    });
    expect(revokeObjectURL).toHaveBeenCalledTimes(1);
  });

  it('shows a retryable error when the download cannot be started, then recovers', () => {
    createObjectURL.mockImplementationOnce(() => {
      throw new Error('blocked');
    });
    render(<ExportButton events={[EVENT]} />);
    fireEvent.click(button());
    act(() => {
      vi.advanceTimersByTime(0);
    });
    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent(/couldn.t export/i);
    expect(clickSpy).not.toHaveBeenCalled();
    expect(screen.queryByText(/exported \d+ event/i)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    act(() => {
      vi.advanceTimersByTime(0);
    });
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('status')).toHaveTextContent(/exported 1 event to/i);
  });

  it('ignores a second click while an export is pending (one click, one download)', () => {
    render(<ExportButton events={[EVENT]} />);
    fireEvent.click(button());
    fireEvent.click(button());
    act(() => {
      vi.advanceTimersByTime(0);
    });
    expect(clickSpy).toHaveBeenCalledTimes(1);
  });
});

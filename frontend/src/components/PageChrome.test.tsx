/**
 * PageChrome (issue #110) — the shared screen chrome is shell-aware: inside the
 * app shell it suppresses its own header/back-link/theme-toggle (the shell already
 * provides them) and renders only the body, so screens nest with no duplicate
 * chrome. Standalone (a dev page reached directly, outside the shell) it keeps the
 * full pinned top bar, as before.
 */
import { afterEach, describe, it, expect, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { PageChrome } from './PageChrome';
import { InAppShellProvider } from '@/routes/shell/ShellContext';
import { applyStoredAppearance } from '@/ui/theme/appearance';

function stubOs(prefersDark: boolean): void {
  window.matchMedia = vi.fn().mockReturnValue({
    matches: prefersDark,
    media: '(prefers-color-scheme: dark)',
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  } as unknown as MediaQueryList);
}

describe('PageChrome', () => {
  it('renders its own back-to-app chrome when standalone (outside the shell)', () => {
    render(
      <MemoryRouter>
        <PageChrome title="Documentation">body</PageChrome>
      </MemoryRouter>,
    );
    expect(screen.getByRole('link', { name: /app/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /toggle color theme/i })).toBeInTheDocument();
    expect(screen.getByText('body')).toBeInTheDocument();
  });

  it('suppresses its own chrome when inside the app shell (no duplicate header)', () => {
    render(
      <MemoryRouter>
        <InAppShellProvider value={true}>
          <PageChrome title="Audit log">body</PageChrome>
        </InAppShellProvider>
      </MemoryRouter>,
    );
    // no back-link, no theme toggle — the shell owns those
    expect(screen.queryByRole('link', { name: /app/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /toggle color theme/i })).not.toBeInTheDocument();
    // body still renders
    expect(screen.getByText('body')).toBeInTheDocument();
  });

  describe('theme toggle shares the appearance engine (#382)', () => {
    afterEach(() => {
      localStorage.clear();
      vi.restoreAllMocks();
    });

    function renderStandalone() {
      return render(
        <MemoryRouter>
          <PageChrome title="Features built">body</PageChrome>
        </MemoryRouter>,
      );
    }

    it('labels the RENDERED mode, not a second stored key', () => {
      // The exact #382 storage: lumen.mode=system dueling with legacy lumen.theme=dark.
      stubOs(false);
      localStorage.setItem('lumen.mode', 'system');
      localStorage.setItem('lumen.theme', 'dark');
      localStorage.setItem('lumen.themeName', 'graphite');
      applyStoredAppearance();
      renderStandalone();
      expect(document.documentElement.getAttribute('data-mode')).toBe('light');
      expect(screen.getByRole('button', { name: /toggle color theme/i })).toHaveTextContent(
        /light/i,
      );
    });

    it('persists the toggle to lumen.mode only, re-applies <html>, and keeps the theme', () => {
      stubOs(false);
      localStorage.setItem('lumen.themeName', 'graphite');
      applyStoredAppearance();
      renderStandalone();
      fireEvent.click(screen.getByRole('button', { name: /toggle color theme/i }));

      const root = document.documentElement;
      expect(localStorage.getItem('lumen.mode')).toBe('dark');
      expect(localStorage.getItem('lumen.theme')).toBeNull();
      expect(root.getAttribute('data-mode')).toBe('dark');
      expect(root.classList.contains('dark')).toBe(true);
      expect(root.getAttribute('data-theme')).toBe('graphite');
      expect(screen.getByRole('button', { name: /toggle color theme/i })).toHaveTextContent(
        /dark/i,
      );
    });
  });
});

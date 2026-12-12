/**
 * AppShell (issue #110) — the cohesive chrome that wraps every authenticated
 * screen. Covers the demo-critical invariants: the shell renders (brand + rail
 * groups), the rail highlights the active route, developer pages are excluded
 * from the rail, the omni bar opens the existing command palette, the appearance
 * + account controls are present, and an unbacked rail path (Sources) renders
 * disabled rather than as a dead link.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TooltipProvider } from '@/components/Tooltip';
import { setAccessToken, clearAccessToken } from '@/api';
import { AppShell } from './AppShell';
import { PrincipalLifecycle } from '@/features/auth';
import { AssistantWorkspaceLayout } from '../AssistantWorkspaceLayout';

const ME = {
  id: '11111111-1111-1111-1111-111111111111',
  email: 'avery.madison@northwind.test',
  tenant_id: 'northwind-uuid-0001',
  tenant_name: 'Northwind',
  roles: ['member'],
  created_at: '2026-06-18T00:00:00Z',
};

let meRoles: string[] = ['member'];

function meResponse(): Response {
  return new Response(JSON.stringify({ ...ME, roles: meRoles }), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}

function FixtureTasks() {
  return <textarea aria-label="Notes" />;
}

function mockNarrow(initial: boolean) {
  const query = '(max-width: 880px)';
  const real = window.matchMedia.bind(window);
  const media = Object.assign(new EventTarget(), {
    matches: initial,
    media: query,
    onchange: null,
  });
  vi.spyOn(window, 'matchMedia').mockImplementation((input) =>
    input === query ? (media as unknown as MediaQueryList) : real(input),
  );
  return (matches: boolean) => {
    act(() => {
      media.matches = matches;
      media.dispatchEvent(new Event('change'));
    });
  };
}

function renderShell(initialPath = '/') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: 0 } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <PrincipalLifecycle>
        <TooltipProvider delayDuration={0}>
          <MemoryRouter initialEntries={[initialPath]}>
            <Routes>
              <Route element={<AppShell />}>
                <Route path="/" element={<div>chat screen</div>} />
                <Route
                  path="/chat"
                  element={
                    <AssistantWorkspaceLayout Tasks={FixtureTasks}>
                      <textarea aria-label="Message" />
                    </AssistantWorkspaceLayout>
                  }
                />
                <Route path="/search" element={<div>search screen</div>} />
                <Route path="/documents" element={<div>documents screen</div>} />
                <Route path="/audit" element={<div>audit screen</div>} />
                <Route path="/admin" element={<div>admin screen</div>} />
                {/* Deep links into the #374 surfaces still render the shell. */}
                <Route path="*" element={<div>feature screen</div>} />
              </Route>
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </PrincipalLifecycle>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  setAccessToken('jwt');
  meRoles = ['member'];
  vi.spyOn(globalThis, 'fetch').mockImplementation(() => Promise.resolve(meResponse()));
});
afterEach(() => {
  vi.restoreAllMocks();
  clearAccessToken();
});

describe('AppShell', () => {
  it('keeps mobile navigation out of the tab order and traps focus while open', async () => {
    const real = window.matchMedia.bind(window);
    vi.spyOn(window, 'matchMedia').mockImplementation((query) =>
      query === '(max-width: 880px)' ? { ...real(query), matches: true } : real(query),
    );
    const user = userEvent.setup();
    renderShell();
    const main = screen.getByRole('main');
    const toggle = screen.getByRole('button', { name: /toggle navigation rail/i });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('navigation', { name: 'Primary' })).toBeNull();

    await user.click(toggle);
    const menu = screen.getByRole('dialog', { name: 'Navigation' });
    const dismiss = within(menu).getByRole('button', { name: 'Close navigation' });
    await waitFor(() => expect(dismiss).toHaveFocus());
    await user.tab({ shift: true });
    expect(menu).toContainElement(document.activeElement as HTMLElement);
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog', { name: 'Navigation' })).toBeNull();
    expect(toggle).toHaveFocus();

    await user.click(toggle);
    await user.click(
      within(screen.getByRole('navigation', { name: 'Primary' })).getByRole('link', {
        name: 'Search',
      }),
    );
    expect(screen.queryByRole('dialog', { name: 'Navigation' })).toBeNull();
    await waitFor(() => expect(main).toHaveFocus());
    expect(screen.getByText('search screen')).toBeVisible();
  });

  it('contains the keyboard in the palette and forgets its contents on an account switch', async () => {
    const user = userEvent.setup();
    renderShell();
    await user.keyboard('{Control>}k{/Control}');
    const search = await screen.findByRole('combobox', { name: 'Search commands' });
    expect(search).toHaveFocus();
    await user.tab();
    expect(search).toHaveFocus();
    await user.type(search, 'private draft query');
    act(() => setAccessToken('another-person', 'login'));
    expect(screen.queryByRole('dialog', { name: /command palette/i })).toBeNull();
    await user.keyboard('{Control>}k{/Control}');
    expect(await screen.findByRole('combobox', { name: 'Search commands' })).toHaveValue('');
  });

  it('keeps the narrow Tasks sheet as the only modal while its keyboard trap is active', async () => {
    mockNarrow(true);
    const user = userEvent.setup();
    renderShell('/chat');
    const opener = screen.getByRole('button', { name: 'Open Tasks beside Assistant' });
    await user.click(opener);
    const sheet = await screen.findByRole('dialog', { name: 'Tasks beside Assistant' });
    const close = within(sheet).getByRole('button', { name: 'Close Tasks beside Assistant' });
    await waitFor(() => expect(close).toHaveFocus());
    await user.keyboard('{Control>}k{/Control}');
    expect(screen.getAllByRole('dialog')).toEqual([sheet]);
    await user.keyboard('{Meta>}k{/Meta}');
    expect(screen.getAllByRole('dialog')).toEqual([sheet]);
    expect(close).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(opener).toHaveFocus();
    await user.keyboard('{Control>}k{/Control}');
    expect(await screen.findByRole('combobox', { name: 'Search commands' })).toHaveFocus();
  });

  it('suspends a pending Tasks sheet until the open palette closes after a narrow resize', async () => {
    const resize = mockNarrow(false);
    const user = userEvent.setup();
    renderShell('/chat');
    await user.click(screen.getByRole('button', { name: 'Open Tasks beside Assistant' }));
    const pane = screen.getByRole('complementary', { name: 'Tasks beside Assistant' });
    await user.type(within(pane).getByRole('textbox', { name: 'Notes' }), 'Unsaved');
    await user.keyboard('{Control>}k{/Control}');
    const palette = await screen.findByRole('dialog', { name: 'Command palette' });
    resize(true);
    expect(screen.getAllByRole('dialog')).toEqual([palette]);
    expect(screen.getByRole('combobox', { name: 'Search commands' })).toHaveFocus();
    await user.keyboard('{Escape}');
    const sheet = screen.getByRole('dialog', { name: 'Tasks beside Assistant' });
    expect(within(sheet).getByRole('textbox', { name: 'Notes' })).toHaveValue('Unsaved');
    await waitFor(() => expect(sheet).toContainElement(document.activeElement as HTMLElement));
  });

  it('focuses main for a route command on the current page and restores the opener on Escape', async () => {
    const user = userEvent.setup();
    renderShell('/chat');
    const opener = screen.getByRole('button', { name: /search or ask across your workspace/i });
    await user.click(opener);
    await screen.findByRole('combobox', { name: 'Search commands' });
    await user.keyboard('{Escape}');
    expect(opener).toHaveFocus();

    await user.click(opener);
    await user.type(
      await screen.findByRole('combobox', { name: 'Search commands' }),
      'Go to Assistant',
    );
    await user.keyboard('{Enter}');
    expect(screen.queryByRole('dialog', { name: 'Command palette' })).toBeNull();
    await waitFor(() => expect(screen.getByRole('main')).toHaveFocus());
  });

  it('returns to Home on a principal transition from a prior chat link', async () => {
    renderShell('/c/previous-principal-session');
    expect(screen.getByText('feature screen')).toBeVisible();
    act(() => setAccessToken('replacement-principal', 'login'));
    expect(await screen.findByText('chat screen')).toBeVisible();
    expect(screen.queryByText('feature screen')).toBeNull();
  });
  it('renders the brand cell and both rail groups', () => {
    renderShell();
    expect(screen.getByText('Lumen')).toBeInTheDocument();
    expect(screen.getByText('Copilot')).toBeInTheDocument();
    const rail = screen.getByRole('navigation', { name: /primary/i });
    expect(within(rail).getByText('Workspace')).toBeInTheDocument();
    expect(within(rail).getByText('Administration')).toBeInTheDocument();
  });

  it('renders the routed screen in the shell main', () => {
    renderShell('/search');
    expect(screen.getByText('search screen')).toBeInTheDocument();
  });

  it('groups the workspace + administration nav items', async () => {
    meRoles = ['admin'];
    renderShell();
    const rail = screen.getByRole('navigation', { name: /primary/i });
    expect(await within(rail).findByText('Audit log')).toBeInTheDocument();
    for (const label of ['Assistant', 'Search', 'Spaces', 'Audit log', 'Admin']) {
      expect(within(rail).getByText(label)).toBeInTheDocument();
    }
    expect(within(rail).getByRole('link', { name: 'Spaces' })).toHaveAttribute(
      'href',
      '/documents',
    );
  });

  it('hides Audit log from a member in the rail and the palette (#363)', async () => {
    const user = userEvent.setup();
    renderShell();
    // Wait for /auth/me to land so the absence is the resolved-role answer.
    await screen.findByText('Northwind');
    const rail = screen.getByRole('navigation', { name: /primary/i });
    expect(within(rail).queryByText('Audit log')).toBeNull();
    expect(within(rail).getByText('Search')).toBeInTheDocument();
    await user.keyboard('{Control>}k{/Control}');
    const dialog = await screen.findByRole('dialog', { name: /command palette/i });
    expect(within(dialog).getByText('Go to Search')).toBeInTheDocument();
    expect(within(dialog).queryByText('Go to Audit log')).toBeNull();
  });

  it('never flashes Audit log before the principal has resolved (#363)', () => {
    meRoles = ['admin'];
    renderShell();
    // First paint: /auth/me is still in flight → least privilege.
    const rail = screen.getByRole('navigation', { name: /primary/i });
    expect(within(rail).queryByText('Audit log')).toBeNull();
  });

  it('offers Audit log in the palette for a security reviewer (#363)', async () => {
    meRoles = ['security'];
    const user = userEvent.setup();
    renderShell();
    const rail = screen.getByRole('navigation', { name: /primary/i });
    await within(rail).findByText('Audit log');
    await user.keyboard('{Control>}k{/Control}');
    const dialog = await screen.findByRole('dialog', { name: /command palette/i });
    expect(within(dialog).getByText('Go to Audit log')).toBeInTheDocument();
  });

  it.each([['member'], ['security']])(
    'hides Admin from %s in the desktop rail and command palette (#356)',
    async (role) => {
      meRoles = [role];
      const user = userEvent.setup();
      renderShell();
      await screen.findByText('Northwind');
      const rail = screen.getByRole('navigation', { name: /primary/i });
      expect(within(rail).queryByRole('link', { name: /^admin$/i })).toBeNull();
      expect(within(rail).getByText('Search')).toBeInTheDocument();
      await user.keyboard('{Control>}k{/Control}');
      const dialog = await screen.findByRole('dialog', { name: /command palette/i });
      expect(within(dialog).getByText('Go to Search')).toBeInTheDocument();
      expect(within(dialog).queryByText('Go to Admin')).toBeNull();
    },
  );

  it('hides Admin from a non-admin in the mobile navigation drawer (#356)', async () => {
    mockNarrow(true);
    meRoles = ['member'];
    const user = userEvent.setup();
    renderShell();
    await screen.findByText('Northwind');
    await user.click(screen.getByRole('button', { name: /toggle navigation rail/i }));
    const drawer = screen.getByRole('dialog', { name: 'Navigation' });
    expect(within(drawer).getByRole('link', { name: /^search$/i })).toBeInTheDocument();
    expect(within(drawer).queryByRole('link', { name: /^admin$/i })).toBeNull();
  });

  it('never flashes Admin before the principal has resolved (#356)', () => {
    meRoles = ['admin'];
    renderShell();
    const rail = screen.getByRole('navigation', { name: /primary/i });
    expect(within(rail).queryByRole('link', { name: /^admin$/i })).toBeNull();
  });

  it('clears Admin navigation immediately on principal switch from admin to member (#356)', async () => {
    meRoles = ['admin'];
    const user = userEvent.setup();
    renderShell();
    const initialRail = screen.getByRole('navigation', { name: /primary/i });
    expect(await within(initialRail).findByRole('link', { name: /^admin$/i })).toBeInTheDocument();

    meRoles = ['member'];
    act(() => setAccessToken('member-token', 'login'));

    // Synchronously cleared before the next /auth/me resolves, and stays gone after.
    const nextRail = screen.getByRole('navigation', { name: /primary/i });
    expect(within(nextRail).queryByRole('link', { name: /^admin$/i })).toBeNull();
    await screen.findByText('Northwind');
    expect(within(nextRail).queryByRole('link', { name: /^admin$/i })).toBeNull();

    await user.keyboard('{Control>}k{/Control}');
    const dialog = await screen.findByRole('dialog', { name: /command palette/i });
    expect(within(dialog).queryByText('Go to Admin')).toBeNull();
  });

  it('offers Admin in the rail and command palette for an admin (#356)', async () => {
    meRoles = ['admin'];
    const user = userEvent.setup();
    renderShell();
    const rail = screen.getByRole('navigation', { name: /primary/i });
    expect(await within(rail).findByRole('link', { name: /^admin$/i })).toHaveAttribute(
      'href',
      '/admin',
    );
    await user.keyboard('{Control>}k{/Control}');
    const dialog = await screen.findByRole('dialog', { name: /command palette/i });
    expect(within(dialog).getByText('Go to Admin')).toBeInTheDocument();
  });

  it('highlights the active route (aria-current)', async () => {
    meRoles = ['admin'];
    renderShell('/audit');
    const active = await screen.findByRole('link', { name: /audit log/i });
    expect(active).toHaveAttribute('aria-current', 'page');
    // a different link is not current
    expect(screen.getByRole('link', { name: /^search$/i })).not.toHaveAttribute('aria-current');
  });

  it('excludes the developer pages from the rail', () => {
    renderShell();
    const rail = screen.getByRole('navigation', { name: /primary/i });
    expect(within(rail).queryByText('Documentation')).not.toBeInTheDocument();
    expect(within(rail).queryByText('Features built')).not.toBeInTheDocument();
  });

  it('renders Sources as an active rail link now that the /sources route exists (#27)', () => {
    renderShell();
    const rail = screen.getByRole('navigation', { name: /primary/i });
    // The Sources screen (#27) is now backed by a discovered route, so the rail
    // resolves it to a real link rather than a disabled "coming soon" entry.
    const link = within(rail).getByRole('link', { name: /sources/i });
    expect(link).toHaveAttribute('href', '/sources');
    expect(link).not.toHaveAttribute('aria-disabled');
  });

  it('lists every #374 surface as an enabled rail link (real discovery manifests)', () => {
    renderShell();
    const rail = screen.getByRole('navigation', { name: /primary/i });
    for (const [label, href] of [
      ['Assistants', '/assistants'],
      ['Schedules', '/schedules'],
      ['Run history', '/runs'],
      ['Tasks', '/tasks'],
      ['Artifacts', '/artifacts'],
      ['MCP servers', '/mcp-servers'],
    ] as const) {
      const link = within(rail).getByRole('link', { name: new RegExp(`^${label}$`, 'i') });
      expect(link).toHaveAttribute('href', href);
      expect(link).not.toHaveAttribute('aria-disabled');
    }
  });

  it('highlights the rail item for a DEEP link into a #374 surface', () => {
    renderShell('/assistants/a1');
    expect(screen.getByRole('link', { name: /^assistants$/i })).toHaveAttribute(
      'aria-current',
      'page',
    );
    // The chat home link ('/') must not claim the deep path.
    expect(screen.getByRole('link', { name: /^assistant$/i })).not.toHaveAttribute('aria-current');
  });

  it('offers a palette command for every #374 surface', async () => {
    const user = userEvent.setup();
    renderShell();
    await user.keyboard('{Control>}k{/Control}');
    const dialog = await screen.findByRole('dialog', { name: /command palette/i });
    for (const label of [
      'Go to Assistants',
      'Go to Schedules',
      'Go to Run history',
      'Go to Artifacts',
      'Go to MCP servers',
    ]) {
      expect(within(dialog).getByText(label)).toBeInTheDocument();
    }
  });

  it('opens the command palette from the omni bar', async () => {
    const user = userEvent.setup();
    renderShell();
    expect(screen.queryByRole('dialog', { name: /command palette/i })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /search or ask across your workspace/i }));
    expect(await screen.findByRole('dialog', { name: /command palette/i })).toBeInTheDocument();
  });

  it('opens the command palette with the ⌘/Ctrl-K shortcut', async () => {
    const user = userEvent.setup();
    renderShell();
    await user.keyboard('{Control>}k{/Control}');
    expect(await screen.findByRole('dialog', { name: /command palette/i })).toBeInTheDocument();
  });

  it('opens, toggles, and reopens the lazy command palette via Cmd+K with focus intact (#914)', async () => {
    const user = userEvent.setup();
    renderShell();
    const opener = screen.getByRole('button', { name: /search or ask across your workspace/i });
    opener.focus();

    await user.keyboard('{Meta>}k{/Meta}');
    const input = await screen.findByRole('combobox', { name: 'Search commands' });
    expect(input).toHaveFocus();

    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog', { name: /command palette/i })).toBeNull();
    expect(opener).toHaveFocus();

    // Reopening after the lazy chunk is resolved mounts immediately without losing focus behavior.
    await user.keyboard('{Meta>}k{/Meta}');
    expect(screen.getByRole('combobox', { name: 'Search commands' })).toHaveFocus();
  });

  it('exposes the appearance control and an account avatar', () => {
    renderShell();
    expect(screen.getByRole('button', { name: /appearance/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /account menu/i })).toBeInTheDocument();
  });

  it('shows the tenant NAME (not the raw id) from /auth/me with a hard-isolation tooltip', async () => {
    renderShell();
    expect(await screen.findByText('Northwind')).toBeInTheDocument();
    // The raw id is kept out of the visible pill (tooltip only, #247).
    expect(screen.queryByText('northwind-uuid-0001')).not.toBeInTheDocument();
  });

  it('exposes a focus-revealed "Skip to content" link targeting #main-content (#163)', () => {
    renderShell();
    const skip = screen.getByRole('link', { name: /skip to content/i });
    expect(skip).toHaveAttribute('href', '#main-content');
    // It targets the real <main> landmark the shell renders.
    expect(document.getElementById('main-content')?.tagName).toBe('MAIN');
  });

  it('moves focus to <main> when the route changes (#163)', async () => {
    const user = userEvent.setup();
    renderShell('/');
    const main = document.getElementById('main-content');
    expect(main).not.toBeNull();

    // Navigate to a different screen via the rail; focus lands on the routed
    // <main> (tabIndex=-1) rather than staying on the clicked nav link.
    await user.click(screen.getByRole('link', { name: /^search$/i }));
    expect(await screen.findByText('search screen')).toBeInTheDocument();
    await waitFor(() => expect(main).toHaveFocus());
  });

  it('opens the account menu showing the signed-in principal', async () => {
    const user = userEvent.setup();
    renderShell();
    await user.click(screen.getByRole('button', { name: /account menu/i }));
    const menu = await screen.findByRole('menu', { name: /account/i });
    // the embedded CurrentUserMenu (sign-out) is rendered inside the menu
    expect(within(menu).getByRole('button', { name: /sign out/i })).toBeInTheDocument();
    expect(within(menu).getAllByText('avery.madison@northwind.test').length).toBeGreaterThan(0);
  });
});

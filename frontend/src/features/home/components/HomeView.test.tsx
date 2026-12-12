import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearAccessToken, setAccessToken } from '@/api';
import { PrincipalLifecycle } from '@/features/auth';
import { resetPrincipalScopedState } from '@/lib/principalScopedState';
import { HomeView } from './HomeView';

const STAMP = '2026-12-10T08:00:00Z';
const prefs = { default_model_id: null, custom_instructions: null, updated_at: null };
const chats = { items: [{ id: 'chat-1', title: 'Project recap', updated_at: STAMP }] };
const uploads = {
  items: [{ id: 'doc-1', filename: 'Notes.docx', created_at: STAMP }],
  next_cursor: null,
};
const additions = {
  items: [{ id: 'doc-2', filename: 'Shared plan.pdf', created_at: STAMP }],
  next_cursor: null,
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

type Override = (url: URL, init?: RequestInit) => Response | Promise<Response> | undefined;
function fixture(override?: Override) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = new URL(String(input), 'https://example.test');
    const custom = override?.(url, init);
    if (custom) return custom;
    if (url.pathname.endsWith('/preferences')) return json(prefs);
    if (url.pathname.endsWith('/chat/sessions')) return json(chats);
    if (url.pathname.endsWith('/home/documents')) {
      return json(url.searchParams.get('feed') === 'uploads' ? uploads : additions);
    }
    throw new Error(`Unexpected request: ${url.pathname}`);
  });
}

function Location() {
  return <div data-testid="url">{useLocation().pathname}</div>;
}

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const user = userEvent.setup();
  const screenView = render(
    <QueryClientProvider client={client}>
      <PrincipalLifecycle>
        <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
          <HomeView />
          <Location />
        </MemoryRouter>
      </PrincipalLifecycle>
    </QueryClientProvider>,
  );
  return { ...screenView, user, client };
}

function panel(name: string) {
  return within(screen.getByRole('region', { name }));
}

beforeEach(() => setAccessToken('account-one'));
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  resetPrincipalScopedState();
  clearAccessToken();
});

describe('Home', () => {
  it('starts in Ask and resume and offers one exact link per authorized row', async () => {
    const fetch = fixture();
    mount();

    expect(
      await screen.findByRole('heading', { name: 'What would you like to work on?' }),
    ).toBeVisible();
    expect(await screen.findByRole('link', { name: 'Project recap' })).toHaveAttribute(
      'href',
      '/c/chat-1',
    );
    expect(await screen.findByRole('link', { name: 'Notes.docx' })).toHaveAttribute(
      'href',
      '/documents/doc-1',
    );
    expect(await screen.findByRole('link', { name: 'Shared plan.pdf' })).toHaveAttribute(
      'href',
      '/documents/doc-2',
    );
    expect(screen.getByRole('link', { name: 'Open Tasks' })).toHaveAttribute('href', '/tasks');
    expect(panel('My uploads').queryByText('Shared plan.pdf')).not.toBeInTheDocument();
    const documentReads = fetch.mock.calls
      .map(([input]) => String(input))
      .filter((url) => url.includes('/home/documents'));
    expect(documentReads).toHaveLength(2);
    expect(documentReads.every((url) => url.includes('limit=8'))).toBe(true);
  });

  it('reads an existing layout and sends only the selected or cleared account field', async () => {
    const patches: unknown[] = [];
    fixture((url, init) => {
      if (!url.pathname.endsWith('/preferences')) return;
      if (init?.method === 'PATCH') {
        const patch = JSON.parse(String(init.body)) as { home_layout: string | null };
        patches.push(patch);
        return json({ ...prefs, home_layout: patch.home_layout ?? 'ask_resume' });
      }
      return json({ ...prefs, home_layout: 'team_workspace' });
    });
    const { user } = mount();
    expect(await screen.findByRole('heading', { name: 'Team workspace' })).toBeVisible();

    const choice = screen.getByRole('combobox', { name: 'Home layout' });
    await user.selectOptions(choice, 'start_task');
    expect(await screen.findByRole('heading', { name: 'Start a task' })).toBeVisible();
    await user.click(await screen.findByRole('button', { name: 'Reset layout' }));
    expect(
      await screen.findByRole('heading', { name: 'What would you like to work on?' }),
    ).toBeVisible();
    expect(patches).toEqual([{ home_layout: 'start_task' }, { home_layout: null }]);
    expect(screen.getByRole('link', { name: 'Shared plan.pdf' })).toBeVisible();
  });

  it('restores the confirmed layout after a failed save and offers a retry', async () => {
    let count = 0;
    fixture((url, init) => {
      if (!url.pathname.endsWith('/preferences') || init?.method !== 'PATCH') return;
      count++;
      return count === 1
        ? json({ detail: 'hidden diagnostic' }, 500)
        : json({ ...prefs, home_layout: 'start_task' });
    });
    const { user } = mount();
    const choice = screen.getByRole('combobox', { name: 'Home layout' });
    await waitFor(() => expect(choice).toBeEnabled());
    await user.selectOptions(choice, 'start_task');

    expect(await screen.findByText('Couldn’t save your layout.')).toBeVisible();
    expect(choice).toHaveValue('ask_resume');
    expect(screen.queryByText('hidden diagnostic')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Retry layout save' }));
    expect(await screen.findByRole('heading', { name: 'Start a task' })).toBeVisible();
  });

  it('loads the next page independently and removes old rows while a fresh page is pending', async () => {
    let resolvePage: (response: Response) => void = () => {
      throw new Error('Page did not start');
    };
    const next = new Promise<Response>((resolve) => {
      resolvePage = resolve;
    });
    fixture((url) => {
      if (url.searchParams.get('feed') !== 'uploads') return;
      if (url.searchParams.get('cursor') === 'upload cursor+1') return next;
      return json({ ...uploads, next_cursor: 'upload cursor+1' });
    });
    const { user } = mount();
    expect(await panel('My uploads').findByText('Notes.docx')).toBeVisible();
    await user.click(panel('My uploads').getByRole('button', { name: 'Next page' }));
    expect(screen.getByRole('link', { name: 'Open Tasks' })).toHaveAttribute('href', '/tasks');
    expect(panel('My uploads').queryByText('Notes.docx')).not.toBeInTheDocument();
    expect(panel('New files').getByText('Shared plan.pdf')).toBeVisible();
    resolvePage(json({ items: [], next_cursor: null }));
    expect(await panel('My uploads').findByText('No uploads on this page.')).toBeVisible();
    await user.click(panel('My uploads').getByRole('button', { name: 'Previous page' }));
    expect(await panel('My uploads').findByText('Notes.docx')).toBeVisible();
  });

  it('isolates a failed feed and drops a revoked title after manual revalidation', async () => {
    let generation = 0;
    fixture((url) => {
      if (url.searchParams.get('feed') === 'uploads') {
        return generation === 0 ? json({ detail: 'internal filename' }, 500) : json(uploads);
      }
      if (url.searchParams.get('feed') === 'additions') {
        return json(generation === 0 ? additions : { items: [], next_cursor: null });
      }
    });
    const { user } = mount();
    expect(await panel('My uploads').findByText('Couldn’t load uploads.')).toBeVisible();
    expect(await panel('New files').findByText('Shared plan.pdf')).toBeVisible();
    expect(screen.queryByText('internal filename')).not.toBeInTheDocument();
    generation++;
    await user.click(screen.getByRole('button', { name: 'Refresh activity' }));
    expect(await panel('My uploads').findByText('Notes.docx')).toBeVisible();
    expect(await panel('New files').findByText('No new files yet.')).toBeVisible();
    expect(screen.queryByText('Shared plan.pdf')).not.toBeInTheDocument();
  });

  it('starts a new conversation from the question form', async () => {
    const fetch = fixture((url, init) => {
      if (url.pathname.endsWith('/chat/sessions') && init?.method === 'POST') {
        return json({ id: 'new-chat' }, 201);
      }
    });
    const { user } = mount();
    const question = screen.getByRole('textbox', { name: 'Ask Lumen' });
    await user.type(question, 'Which assumptions need review?{Enter}');
    await waitFor(() => expect(screen.getByTestId('url')).toHaveTextContent('/c/new-chat'));
    const posts = fetch.mock.calls.filter(([, init]) => init?.method === 'POST');
    expect(posts).toHaveLength(1);
    expect(JSON.parse(String(posts[0]?.[1]?.body))).toEqual({});
  });

  it('drops account state and ignores a delayed write after a direct switch', async () => {
    let returnPatch: (response: Response) => void = () => {
      throw new Error('Write did not start');
    };
    const pending = new Promise<Response>((resolve) => {
      returnPatch = resolve;
    });
    let other = false;
    const fetch = fixture((url, init) => {
      if (url.pathname.endsWith('/preferences') && init?.method === 'PATCH') return pending;
      if (url.pathname.endsWith('/preferences'))
        return json({ ...prefs, home_layout: other ? 'ask_resume' : 'team_workspace' });
      if (other && url.pathname.endsWith('/home/documents'))
        return json({ items: [], next_cursor: null });
    });
    const { user } = mount();
    expect(await screen.findByRole('heading', { name: 'Team workspace' })).toBeVisible();
    expect(await screen.findByText('Notes.docx')).toBeVisible();
    await user.selectOptions(screen.getByRole('combobox', { name: 'Home layout' }), 'start_task');
    await waitFor(() =>
      expect(fetch.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(true),
    );

    act(() => {
      other = true;
      setAccessToken('account-two');
    });
    expect(screen.queryByText('Notes.docx')).not.toBeInTheDocument();
    await act(async () => returnPatch(json({ ...prefs, home_layout: 'start_task' })));
    expect(
      await screen.findByRole('heading', { name: 'What would you like to work on?' }),
    ).toBeVisible();
    expect(screen.queryByRole('heading', { name: 'Start a task' })).not.toBeInTheDocument();
  });

  it('prefills the Ask Lumen input when clicking a starter prompt chip without making an API call', async () => {
    const fetch = fixture();
    const { user } = mount();
    await screen.findByRole('heading', { name: 'What would you like to work on?' });
    const callsBefore = fetch.mock.calls.length;

    await user.click(
      screen.getByRole('button', { name: 'Summarize my latest uploaded documents' }),
    );
    const input = screen.getByRole('textbox', { name: 'Ask Lumen' });
    expect(input).toHaveValue('Summarize my latest uploaded documents');
    expect(input).toHaveFocus();
    expect(fetch.mock.calls).toHaveLength(callsBefore);
  });

  it('renders contextual empty-state links when activity feeds have no rows', async () => {
    fixture((url) => {
      if (url.pathname.endsWith('/chat/sessions')) return json({ items: [] });
      if (url.pathname.endsWith('/home/documents')) return json({ items: [], next_cursor: null });
    });
    mount();

    expect(
      await panel('Recent chats').findByText('Your conversations will appear here.'),
    ).toBeVisible();
    expect(panel('Recent chats').getByRole('link', { name: 'Open Assistant' })).toHaveAttribute(
      'href',
      '/chat',
    );
    expect(panel('My uploads').getByRole('link', { name: 'Go to uploads' })).toHaveAttribute(
      'href',
      '/documents#upload',
    );
    expect(panel('New files').getByRole('link', { name: 'Explore Spaces' })).toHaveAttribute(
      'href',
      '/documents',
    );
    // Keep hero quick-action links uniquely resolvable by strict role+name locators.
    expect(screen.getAllByRole('link', { name: 'Upload a file' })).toHaveLength(1);
  });

  it('renders the Spaces card in Team workspace with an aligned heading and Browse Spaces link', async () => {
    fixture((url) => {
      if (url.pathname.endsWith('/preferences')) {
        return json({ ...prefs, home_layout: 'team_workspace' });
      }
    });
    mount();

    expect(await screen.findByRole('heading', { name: 'Team workspace' })).toBeVisible();
    const spacesRegion = screen.getByRole('region', { name: 'Spaces' });
    expect(spacesRegion).toHaveAttribute('aria-labelledby', 'home-spaces-heading');
    const heading = within(spacesRegion).getByRole('heading', { name: 'Spaces', level: 2 });
    expect(heading).toHaveAttribute('id', 'home-spaces-heading');
    expect(within(spacesRegion).getByRole('link', { name: 'Browse Spaces' })).toHaveAttribute(
      'href',
      '/documents',
    );
  });

  it('keeps the Operate command canvas free of eyebrow pills and decorative trust clutter (#1142)', async () => {
    fixture();
    mount();

    expect(
      await screen.findByRole('heading', { name: 'What would you like to work on?' }),
    ).toBeVisible();
    expect(screen.queryByText(/lumen workspace/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/permissioned · cited · auditable/i)).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText('Ask Lumen about your work…')).toBeVisible();
    // Spec 0034/0037: feed rows display only the label and date — no totals or parent names.
    const uploadsPanel = panel('My uploads');
    const docLink = await uploadsPanel.findByRole('link', { name: 'Notes.docx' });
    expect(docLink.querySelector('time')).toBeInTheDocument();
  });
});

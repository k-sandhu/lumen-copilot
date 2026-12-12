import { describe, it, expect, afterEach, vi } from 'vitest';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import type { Message } from '@/api';
import { ChatThread, type ChatThreadProps, type LiveAnswer } from './ChatThread';

const originalScrollIntoView = Element.prototype.scrollIntoView;

afterEach(() => {
  if (originalScrollIntoView) {
    Object.defineProperty(Element.prototype, 'scrollIntoView', {
      configurable: true,
      value: originalScrollIntoView,
    });
  } else {
    Reflect.deleteProperty(Element.prototype, 'scrollIntoView');
  }
});

function mockScrollIntoView() {
  const scrollIntoView = vi.fn();
  Object.defineProperty(Element.prototype, 'scrollIntoView', {
    configurable: true,
    value: scrollIntoView,
  });
  return scrollIntoView;
}

function message(id: string, content: string): Message {
  return {
    id,
    session_id: 'sess-1',
    role: 'user',
    content,
    citations: [],
    created_at: '2026-06-18T00:01:00Z',
  };
}

function live(text: string): LiveAnswer {
  return {
    phase: 'streaming',
    text,
    citations: [],
    tools: [],
    codeRuns: [],
    steps: [],
    narration: null,
    askUser: null,
    problem: null,
    model: 'frontier/opus',
  };
}

function thread(overrides: Partial<ChatThreadProps> = {}) {
  const props: ChatThreadProps = {
    messages: [],
    isLoading: false,
    isError: false,
    error: null,
    onRetryLoad: () => {},
    live: null,
    onRetryStream: () => {},
    onOpenCitation: () => {},
    ...overrides,
  };
  return <ChatThread {...props} />;
}

function getViewport(container: HTMLElement): HTMLDivElement {
  const viewport = container.querySelector('[data-radix-scroll-area-viewport]');
  expect(viewport).toBeInstanceOf(HTMLDivElement);
  return viewport as HTMLDivElement;
}

function setScrollMetrics(
  viewport: HTMLDivElement,
  metrics: { scrollHeight: number; clientHeight: number; scrollTop: number },
) {
  Object.defineProperty(viewport, 'scrollHeight', {
    configurable: true,
    value: metrics.scrollHeight,
  });
  Object.defineProperty(viewport, 'clientHeight', {
    configurable: true,
    value: metrics.clientHeight,
  });
  Object.defineProperty(viewport, 'scrollTop', {
    configurable: true,
    writable: true,
    value: metrics.scrollTop,
  });
}

describe('ChatThread', () => {
  it('releases sticky autoscroll when the user scrolls the Radix viewport up', () => {
    const scrollIntoView = mockScrollIntoView();
    const messages = [
      message('m1', 'Question one'),
      message('m2', 'Question two'),
      message('m3', 'Question three'),
    ];
    const { container, rerender } = render(thread({ messages, live: live('Streaming answer') }));
    const viewport = getViewport(container);
    scrollIntoView.mockClear();

    setScrollMetrics(viewport, { scrollHeight: 1000, clientHeight: 300, scrollTop: 100 });
    act(() => {
      viewport.dispatchEvent(new Event('scroll'));
    });

    rerender(
      thread({
        messages: [...messages, message('m4', 'A newer question')],
        live: live('Streaming answer with another token'),
      }),
    );

    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it('resumes sticky autoscroll when the viewport returns near the bottom', () => {
    const scrollIntoView = mockScrollIntoView();
    const messages = [message('m1', 'Question one'), message('m2', 'Question two')];
    const { container, rerender } = render(thread({ messages, live: live('Streaming answer') }));
    const viewport = getViewport(container);
    scrollIntoView.mockClear();

    setScrollMetrics(viewport, { scrollHeight: 1000, clientHeight: 300, scrollTop: 100 });
    act(() => {
      viewport.dispatchEvent(new Event('scroll'));
    });
    rerender(thread({ messages, live: live('Streaming answer with a paused token') }));
    expect(scrollIntoView).not.toHaveBeenCalled();

    setScrollMetrics(viewport, { scrollHeight: 1000, clientHeight: 300, scrollTop: 700 });
    act(() => {
      viewport.dispatchEvent(new Event('scroll'));
    });
    rerender(thread({ messages, live: live('Streaming answer with a followed token') }));

    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it('renders loading, error, and empty states', () => {
    const { rerender } = render(thread({ isLoading: true }));
    expect(screen.getByRole('status')).toHaveTextContent(/loading conversation/i);

    rerender(thread({ isError: true, error: new Error('Nope') }));
    expect(screen.getByRole('alert')).toHaveTextContent(/could not load this chat/i);
    expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument();

    rerender(thread());
    expect(screen.getByText(/ask a question to start/i)).toBeInTheDocument();
  });

  it('restores only the exact linked code execution after reloading a message', async () => {
    mockScrollIntoView();
    const codeRun = '00000000-0000-4000-8000-000000000577';
    const unrelated = '00000000-0000-4000-8000-000000000578';
    const fetcher = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          id: codeRun,
          session_id: 'sess-1',
          message_id: 'm1',
          status: 'succeeded',
          code: 'print(42)',
          stdout: '42 from persisted execution',
          stderr: '',
          requested_packages: [],
          artifact_ids: [],
          created_at: '2026-06-18T00:01:00Z',
          output_capture_status: 'complete',
        }),
        { status: 200 },
      ),
    );
    try {
      const trace = { duration_ms: 4, created_at: '2026-06-18T00:01:00Z', ok: true };
      renderWithQuery(
        thread({
          messages: [
            {
              ...message('m1', `Completed. An unrelated reference is ${unrelated}.`),
              role: 'assistant',
              tool_invocations: [
                { ...trace, id: 'i1', tool_name: 'run_python', code_run_id: codeRun },
                { ...trace, id: 'i2', tool_name: 'run_python' },
                { ...trace, id: 'i3', tool_name: 'web_search', code_run_id: unrelated },
              ],
            },
          ],
        }),
      );
      const runs = screen.getByLabelText('Code runs');
      expect(within(runs).getAllByRole('button', { name: /code run/i })).toHaveLength(1);
      expect(fetcher).not.toHaveBeenCalled();
      await userEvent.click(within(runs).getByRole('button', { name: /code run/i }));
      expect(await screen.findByText('42 from persisted execution')).toBeInTheDocument();
      expect(screen.getByText('No output files were produced.')).toBeInTheDocument();
      await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
      expect(String(fetcher.mock.calls[0]?.[0])).toMatch(new RegExp(`/code-runs/${codeRun}$`));
    } finally {
      fetcher.mockRestore();
    }
  });

  it('renders persisted tool invocations on a reloaded assistant message (#377)', () => {
    mockScrollIntoView();
    const assistant: Message = {
      ...message('a1', 'You have 13 documents.'),
      role: 'assistant',
      tool_invocations: [
        {
          id: 'i1',
          tool_name: 'list_documents',
          ok: true,
          duration_ms: 12,
          created_at: '2026-07-15T00:00:00Z',
        },
        {
          id: 'i2',
          tool_name: 'run_python',
          ok: false,
          error: 'tool_denied',
          duration_ms: 0,
          created_at: '2026-07-15T00:00:01Z',
        },
      ],
    };
    render(thread({ messages: [assistant] }));
    // The settled turn shows WHICH tools ran and their outcome — not only live.
    expect(screen.getByText('Listing documents — 12 ms')).toBeInTheDocument();
    expect(screen.getByText('run_python — failed (tool_denied)')).toBeInTheDocument();
  });

  it('never shows the answer age on a "Sources used" card (#387)', () => {
    mockScrollIntoView();
    // Answered 3 minutes ago. Under the old wiring every source card showed
    // "3m ago" beneath the filename, reading as document provenance.
    const answeredAt = new Date(Date.now() - 3 * 60 * 1000).toISOString();
    const assistant: Message = {
      ...message('a1', 'Revenue grew 12% [S1].'),
      role: 'assistant',
      created_at: answeredAt,
      citations: [
        {
          id: 'c1',
          handle: 'S1',
          document_id: 'doc-9',
          document_name: 'Q4 strategy.pdf',
          chunk_id: 'k1',
          snippet: 'Revenue grew 12% in Q4.',
          char_start: 0,
          char_end: 23,
        },
      ],
    };
    render(thread({ messages: [assistant] }));

    const card = screen.getByText('Q4 strategy.pdf', { selector: '.lc-source-row__title' });
    const row = card.closest('li') as HTMLElement;
    // The wire carries no per-document date, so the card shows none — no
    // relative time and no freshness pill standing in for source provenance.
    expect(row).not.toHaveTextContent(/ago|just now/i);
    expect(row.querySelector('.lc-source-row__sub')).toBeNull();
    // The answer's own age stays where it is labelled as such: the footer.
    expect(screen.getByText(/answered 3m ago/i)).toBeInTheDocument();
  });

  it('keeps a persisted user message free of tool badges (#377)', () => {
    mockScrollIntoView();
    const user: Message = {
      ...message('u1', 'list my docs'),
      tool_invocations: [],
    };
    render(thread({ messages: [user] }));
    expect(screen.queryByRole('list', { name: /tool activity/i })).not.toBeInTheDocument();
  });
});

describe('live narration (#414)', () => {
  it('renders transient narration while streaming with no answer text', () => {
    render(thread({ live: { ...live(''), narration: 'Searching the docs…' } }));
    const status = screen.getByTestId('live-narration');
    expect(status).toHaveTextContent('Searching the docs…');
    expect(status).toHaveAttribute('aria-live', 'polite');
  });

  it('hides narration once answer text streams (never in the bubble)', () => {
    render(thread({ live: { ...live('The answer begins'), narration: 'Searching…' } }));
    expect(screen.queryByTestId('live-narration')).toBeNull();
    expect(screen.getByText(/The answer begins/)).toBeInTheDocument();
    expect(screen.queryByText(/Searching…/)).toBeNull();
  });
});

it('#574 reload renders the persisted partial as stopped', () => {
  render(
    thread({
      messages: [
        { ...message('m1', 'Kept partial'), role: 'assistant', finish_reason: 'cancelled' },
      ],
    }),
  );
  expect(screen.getByText('Kept partial')).toBeInTheDocument();
  expect(screen.getByTestId('message-cancelled')).toHaveTextContent(/stopped by you/i);
});

const limit = {
  kind: 'tool_calls' as const,
  message: 'Research stopped at its lookup limit; this answer uses the sources found so far.',
};

it('#833 reload renders the server limitation beneath the assistant answer', () => {
  render(
    thread({
      messages: [{ ...message('m1', 'Answer from available sources.'), role: 'assistant', limit }],
    }),
  );
  const answer = screen.getByRole('article', { name: 'assistant message' });
  const note = screen.getByRole('note');
  expect(answer).toContainElement(note);
  expect(note).toHaveTextContent(limit.message);
  expect(note).toHaveClass('text-foreground-muted');
});

it.each([undefined, null])('#833 an ordinary answer renders no limit note (%s)', (limit) => {
  render(
    thread({ messages: [{ ...message('m1', 'Ordinary answer.'), role: 'assistant', limit }] }),
  );
  expect(screen.queryByRole('note')).not.toBeInTheDocument();
});

it.each(['user', 'system'] as const)('#833 does not attach a limit note to a %s turn', (role) => {
  render(thread({ messages: [{ ...message('m1', 'Other turn.'), role, limit }] }));
  expect(screen.queryByRole('note')).not.toBeInTheDocument();
});

it('#833 renders the limitation as plain text', () => {
  render(
    thread({
      messages: [
        {
          ...message('m1', 'Available answer.'),
          role: 'assistant',
          limit: { ...limit, message: '<em>Research stopped.</em>' },
        },
      ],
    }),
  );
  const note = screen.getByRole('note');
  expect(note).toHaveTextContent('<em>Research stopped.</em>');
  expect(note.querySelector('em')).toBeNull();
});

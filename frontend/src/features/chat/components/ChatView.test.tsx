/**
 * ChatView integration (the critical flow, frontend/AGENTS.md + ADR-0006 Phase 1):
 * pick a session → send a message (POST .../messages) → subscribe to the returned
 * stream_id over an INJECTED fake WS → render delta tokens + tool activity + a
 * clickable citation live → on `done`, reload messages from GET .../messages.
 * Also: a stream error is terminal with Retry (AC-5); a zero-citation answer is
 * shown honestly.
 *
 * Server calls go through the real api/ client against a mocked fetch; the WS is
 * a controllable fake so the test is deterministic and network-free.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import { TooltipProvider } from '@/components/Tooltip';
import { setAccessToken, clearAccessToken } from '@/api';
import type { ArtifactList, WsClientOptions, WsEnvelope } from '@/api';
import { ChatView } from './ChatView';
import { useChatStore } from '../model/chatStore';
import { setDefaultStreamClientFactory, type StreamSocket } from '../model/useChatStream';

// --- a controllable fake WS socket (captures the latest instance) ---
let liveSocket: FakeSocket | null = null;
class FakeSocket implements StreamSocket {
  opts: WsClientOptions;
  closed = false;
  constructor(opts: WsClientOptions) {
    this.opts = opts;
  }
  connect() {
    this.opts.onStateChange?.('open');
  }
  close() {
    if (this.closed) return;
    this.closed = true;
    this.opts.onStateChange?.('closed');
  }
  getState() {
    return this.closed ? ('closed' as const) : ('open' as const);
  }
  emit(e: WsEnvelope) {
    this.opts.onEnvelope?.(e);
  }
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

// Text deltas are batched to an animation frame at the hook ingress (#493). When
// an act() block ends on a delta (with no trailing non-text envelope to flush the
// buffer synchronously), let the coalesced flush fire inside act before asserting
// the rendered text. Uses the real jsdom rAF — one frame, no arbitrary waiting.
async function flushDeltaFrame(): Promise<void> {
  await act(async () => {
    await new Promise<void>((resolve) => {
      requestAnimationFrame(() => resolve());
    });
  });
}

const MODELS = {
  items: [
    {
      id: 'frontier/opus',
      label: 'Opus',
      provider: 'anthropic',
      tier: 'frontier',
      is_default: true,
    },
    { id: 'fast/haiku', label: 'Haiku', provider: 'anthropic', tier: 'fast', is_default: false },
  ],
};
const SESSIONS = {
  items: [
    {
      id: 'sess-1',
      title: 'My chat',
      model: 'frontier/opus',
      owner_id: 'u1',
      message_count: 0,
      created_at: '2026-06-18T00:00:00Z',
      updated_at: '2026-06-18T00:00:00Z',
      effective_scope: null,
    },
  ],
  next_cursor: null,
};
const EMPTY_MESSAGES = { items: [], next_cursor: null };
// The sidebar list the mocked GET /chat/sessions serves; a test may swap it to
// model a server-side change (e.g. the #379 auto-title after the first send).
let sessionsState: unknown = SESSIONS;

const userMsg = {
  id: 'um-1',
  session_id: 'sess-1',
  role: 'user',
  content: 'What was Q4 revenue?',
  citations: [],
  created_at: '2026-06-18T00:01:00Z',
};
const sendResponse = { message: userMsg, stream_id: 'stream-1' };

// Messages after the stream completes (the authoritative reload — AC-2).
const RELOADED_MESSAGES = {
  items: [
    userMsg,
    {
      id: 'am-1',
      session_id: 'sess-1',
      role: 'assistant',
      content: 'Revenue was up 12%.',
      model: 'frontier/opus',
      citations: [
        {
          id: 'cite-1',
          document_id: 'doc-1',
          document_name: 'Q4 report.pdf',
          chunk_id: 'k1',
          snippet: 'Revenue grew 12% year over year.',
          char_start: 50,
          char_end: 90,
        },
      ],
      created_at: '2026-06-18T00:01:05Z',
    },
  ],
  next_cursor: null,
};

/**
 * Route a mocked fetch by URL + method. `messages` flips after the stream done;
 * `usage` flips as the backend records token spend (the context meter reads it).
 */
function installFetch(
  getMessages: () => unknown,
  getUsage: () => unknown = () => ({}),
  getSession: () => unknown = () => SESSIONS.items[0],
  getArtifacts: () => ArtifactList = () => ({ items: [], next_cursor: null }),
) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
    const url = typeof input === 'string' ? input : ((input as Request).url ?? String(input));
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.includes('/models')) return Promise.resolve(json(MODELS));
    if (url.endsWith('/chat/sessions') && method === 'GET')
      return Promise.resolve(json(sessionsState));
    if (url.includes('/messages') && method === 'POST')
      return Promise.resolve(json(sendResponse, 202));
    if (url.includes('/messages') && method === 'GET') return Promise.resolve(json(getMessages()));
    if (url.includes('/usage') && method === 'GET') return Promise.resolve(json(getUsage()));
    if (url.includes('/artifacts?') && method === 'GET')
      return Promise.resolve(json(getArtifacts()));
    if (url.includes('/chat/sessions/') && method === 'PATCH')
      return Promise.resolve(json({ ...SESSIONS.items[0], ...JSON.parse(String(init?.body)) }));
    if (/\/chat\/sessions\/[^/?]+$/.test(url) && method === 'GET') {
      return Promise.resolve(getSession()).then((session) =>
        session instanceof Response ? session : json(session),
      );
    }
    return Promise.resolve(json({ items: [], next_cursor: null }));
  });
}

let restoreFactory: () => void;

beforeEach(() => {
  setAccessToken('jwt');
  useChatStore.setState({
    activeSessionId: null,
    activeStreamId: null,
    pendingModel: null,
    viewer: null,
    panel: null,
    drafts: {},
  });
  liveSocket = null;
  sessionsState = SESSIONS;
  restoreFactory = setDefaultStreamClientFactory((opts) => {
    liveSocket = new FakeSocket(opts);
    return liveSocket;
  });
});
afterEach(() => {
  restoreFactory();
  clearAccessToken();
  vi.restoreAllMocks();
});

function renderView() {
  return renderWithQuery(
    <TooltipProvider>
      <ChatView />
    </TooltipProvider>,
  );
}

describe('ChatView (critical flow)', () => {
  it.each([
    ['all', 'done'],
    ['tool', 'done'],
    ['all', 'error'],
    ['tool', 'error'],
  ] as const)(
    'refreshes an already-open artifact pane after write_file (%s origin, %s terminal)',
    async (origin, terminal) => {
      let artifacts: ArtifactList = { items: [], next_cursor: null };
      const getArtifacts = vi.fn(() => artifacts);
      installFetch(() => EMPTY_MESSAGES, undefined, undefined, getArtifacts);
      const user = userEvent.setup();
      const { queryClient } = renderView();
      await user.click(await screen.findByRole('button', { name: 'My chat' }));
      await user.click(screen.getByRole('button', { name: 'Open conversation artifacts' }));
      if (origin === 'tool') {
        await user.click(screen.getByRole('button', { name: 'Tool' }));
      }
      expect(await screen.findByText(/no artifacts yet/i)).toBeInTheDocument();
      // Retain another session's cache as a scope guard. The pane stays mounted
      // throughout; the test advances by socket events, without a stale timer.
      queryClient.setQueryDefaults(['artifacts', 'list', 'sess-2'], { gcTime: Infinity });
      queryClient.setQueryData(['artifacts', 'list', 'sess-2', null], artifacts);
      queryClient.setQueryDefaults(['artifacts', 'list', null, 'tool'], { gcTime: Infinity });
      queryClient.setQueryData(['artifacts', 'list', null, 'tool'], artifacts);
      const initialReads = getArtifacts.mock.calls.length;

      await user.type(screen.getByLabelText('Message'), 'Create result.txt');
      await user.click(screen.getByRole('button', { name: /send/i }));
      await waitFor(() => expect(liveSocket).not.toBeNull());
      act(() => {
        liveSocket!.emit({
          type: 'start',
          streamId: 'stream-1',
          seq: 0,
          data: { sessionId: 'sess-1', messageId: 'am-1', model: 'frontier/opus' },
        });
        liveSocket!.emit({
          type: 'event',
          streamId: 'stream-1',
          seq: 1,
          name: 'tool_result',
          data: { callId: 'file-1', tool: 'write_file', ok: true, summary: 'Wrote result.txt' },
        });
      });
      expect(getArtifacts).toHaveBeenCalledTimes(initialReads);
      artifacts = {
        items: [
          {
            id: 'art-1',
            filename: 'result.txt',
            mime_type: 'text/plain',
            size_bytes: 12,
            owner_id: 'u1',
            produced_by: 'tool',
            session_id: 'sess-1',
            run_id: null,
            tool_invocation_id: 'inv-1',
            created_at: '2026-10-29T00:00:00Z',
          },
        ],
        next_cursor: null,
      };
      act(() => {
        liveSocket!.emit(
          terminal === 'done'
            ? {
                type: 'done',
                streamId: 'stream-1',
                seq: 2,
                data: { messageId: 'am-1', finishReason: 'stop', citationCount: 0 },
              }
            : {
                type: 'error',
                streamId: 'stream-1',
                seq: 2,
                problem: { title: 'Answer delivery failed', status: 500, detail: 'Try again.' },
              },
        );
      });
      const list = await screen.findByRole('list', { name: 'Artifacts' });
      expect(within(list).getByRole('button', { name: /result\.txt/i })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /^download$/i })).toBeInTheDocument();
      expect(screen.queryByText(/no artifacts yet/i)).not.toBeInTheDocument();
      expect(useChatStore.getState().panel).toBe('artifacts');
      expect(getArtifacts).toHaveBeenCalledTimes(initialReads + 1);
      expect(queryClient.getQueryState(['artifacts', 'list', null, 'tool'])?.isInvalidated).toBe(
        true,
      );
      expect(queryClient.getQueryState(['artifacts', 'list', 'sess-2', null])?.isInvalidated).toBe(
        false,
      );
    },
  );

  it('refreshes session and global artifacts when a partial code result names a committed file', async () => {
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    const { queryClient } = renderView();
    const artifactList = { items: [], next_cursor: null };
    const global = ['artifacts', 'list', null, null];
    const session = ['artifacts', 'list', 'sess-1', 'tool'];
    const otherSession = ['artifacts', 'list', 'sess-2', null];
    const detail = ['code-runs', 'detail', 'code-1'];
    for (const key of [global, session, otherSession, detail]) {
      queryClient.setQueryDefaults(key, { gcTime: Infinity });
      queryClient.setQueryData(key, artifactList);
    }
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    await user.type(screen.getByLabelText('Message'), 'Create two charts');
    await user.click(screen.getByRole('button', { name: /send/i }));
    await waitFor(() => expect(liveSocket).not.toBeNull());

    const result: WsEnvelope = {
      type: 'event',
      streamId: 'stream-1',
      seq: 1,
      name: 'code_result',
      data: {
        runId: 'code-1',
        status: 'failed',
        artifactIds: ['65f26a77-9544-4af3-801f-00e579da0a90'],
        outputCaptureStatus: 'partial',
      },
    };
    act(() => liveSocket!.emit({ ...result, streamId: 'stale-stream' }));
    expect(queryClient.getQueryState(global)?.isInvalidated).toBe(false);

    act(() => liveSocket!.emit(result));
    for (const key of [global, session, detail]) {
      expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
      queryClient.setQueryData(key, artifactList);
    }
    expect(queryClient.getQueryState(otherSession)?.isInvalidated).toBe(false);

    act(() => liveSocket!.emit(result));
    expect(queryClient.getQueryState(global)?.isInvalidated).toBe(false);
  });

  it('sends → streams delta/tool/citation → done reloads with a clickable citation (AC-1/2)', async () => {
    let messagesState: unknown = EMPTY_MESSAGES;
    installFetch(() => messagesState);
    const user = userEvent.setup();
    renderView();

    // Open the session from the sidebar.
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    // The empty conversation prompt shows before any message.
    expect(await screen.findByText(/ask a question to start/i)).toBeInTheDocument();

    // Send a message.
    await user.type(screen.getByLabelText('Message'), 'What was Q4 revenue?');
    await user.click(screen.getByRole('button', { name: /send/i }));

    // The user turn appears (optimistic), and the WS opens at /chat/<stream_id>.
    await screen.findByText('What was Q4 revenue?');
    await waitFor(() => expect(liveSocket).not.toBeNull());
    expect(liveSocket?.opts.path).toBe('/chat/stream-1');

    // Stream: start → tool activity → delta tokens → citation.
    act(() => {
      liveSocket!.emit({
        type: 'start',
        streamId: 'stream-1',
        seq: 0,
        data: { sessionId: 'sess-1', messageId: 'am-1', model: 'frontier/opus' },
      });
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 1,
        name: 'tool_call',
        data: { callId: 't1', tool: 'search_text', args: {} },
      });
    });
    expect(screen.getByText(/searching documents/i)).toBeInTheDocument();

    act(() => {
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 2,
        name: 'tool_result',
        data: { callId: 't1', tool: 'search_text', hitCount: 2 },
      });
      liveSocket!.emit({ type: 'delta', streamId: 'stream-1', seq: 3, data: { text: 'Revenue ' } });
      liveSocket!.emit({
        type: 'delta',
        streamId: 'stream-1',
        seq: 4,
        data: { text: 'was up 12%.' },
      });
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 5,
        name: 'citation',
        data: {
          id: 'cite-1',
          documentId: 'doc-1',
          documentName: 'Q4 report.pdf',
          chunkId: 'k1',
          snippet: 'Revenue grew 12% year over year.',
          charStart: 50,
          charEnd: 90,
        },
      });
    });
    expect(screen.getByText(/Revenue was up 12%\./)).toBeInTheDocument();

    // Done → reload from the server (now returns the persisted assistant turn).
    messagesState = RELOADED_MESSAGES;
    act(() => {
      liveSocket!.emit({
        type: 'done',
        streamId: 'stream-1',
        seq: 6,
        data: { messageId: 'am-1', finishReason: 'stop', citationCount: 1 },
      });
    });

    // Let the server reload settle (the live streaming turn is retired once the
    // persisted assistant message arrives) before interacting with the citation.
    await waitFor(() => expect(useChatStore.getState().activeStreamId).toBeNull());

    // The reloaded assistant message renders a clickable citation chip; clicking
    // opens the viewer pane at the cited document (AC-2 click-through).
    const citeButton = await screen.findByRole('button', {
      name: /citation 1: Q4 report\.pdf/i,
    });
    await user.click(citeButton);
    const viewer = await screen.findByRole('region', { name: /cited document: Q4 report\.pdf/i });
    expect(within(viewer).getByText(/characters 50–90/i)).toBeInTheDocument();
  });

  it('shows the server auto-title in the sidebar after the first send, without a reload (#379)', async () => {
    const untitled = { ...SESSIONS.items[0], title: '' };
    sessionsState = { items: [untitled], next_cursor: null };
    installFetch(
      () => EMPTY_MESSAGES,
      undefined,
      () => untitled,
    );
    const user = userEvent.setup();
    renderView();

    await user.click(await screen.findByRole('button', { name: 'Untitled chat' }));
    // The send titles the session server-side; the next list read returns it.
    sessionsState = {
      items: [{ ...untitled, title: 'What was Q4 revenue?', message_count: 1 }],
      next_cursor: null,
    };
    await user.type(screen.getByLabelText('Message'), 'What was Q4 revenue?');
    await user.click(screen.getByRole('button', { name: /send/i }));

    // The sidebar refetches on send success — no stream terminal, no reload needed.
    expect(await screen.findByRole('button', { name: 'What was Q4 revenue?' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Untitled chat' })).not.toBeInTheDocument();
  });

  it('keeps an unsent draft per session across switching chats and leaving the page (#381)', async () => {
    const two = {
      items: [...SESSIONS.items, { ...SESSIONS.items[0], id: 'sess-2', title: 'Other chat' }],
      next_cursor: null,
    };
    sessionsState = two;
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    const first = renderView();

    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    await user.type(screen.getByLabelText('Message'), 'half-written question');

    // Switch to another chat: its composer is empty, not the other draft…
    await user.click(screen.getByRole('button', { name: 'Other chat' }));
    await waitFor(() => expect(screen.getByLabelText('Message')).toHaveValue(''));
    // …and back: the draft is still there.
    await user.click(screen.getByRole('button', { name: 'My chat' }));
    await waitFor(() =>
      expect(screen.getByLabelText('Message')).toHaveValue('half-written question'),
    );

    // Leave the chat page entirely (unmount) and come back: still there.
    first.unmount();
    renderView();
    await waitFor(() =>
      expect(screen.getByLabelText('Message')).toHaveValue('half-written question'),
    );
  });

  it('clears the session draft once it is sent (#381)', async () => {
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    const first = renderView();

    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    await user.type(screen.getByLabelText('Message'), 'What was Q4 revenue?');
    await user.click(screen.getByRole('button', { name: /send/i }));
    await waitFor(() => expect(screen.getByLabelText('Message')).toHaveValue(''));
    expect(useChatStore.getState().drafts).toEqual({});

    first.unmount();
    renderView();
    await waitFor(() => expect(screen.getByLabelText('Message')).toHaveValue(''));
  });

  it('treats a WS error as terminal with a Retry (AC-5)', async () => {
    const fetcher = installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    renderView();
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    await user.type(screen.getByLabelText('Message'), 'hi');
    await user.click(screen.getByRole('button', { name: /send/i }));
    await waitFor(() => expect(liveSocket).not.toBeNull());

    act(() => {
      liveSocket!.emit({ type: 'start', streamId: 'stream-1', seq: 0, data: {} });
      liveSocket!.emit({
        type: 'error',
        streamId: 'stream-1',
        seq: 1,
        problem: { title: 'Upstream failed', status: 502, detail: 'model unavailable' },
      });
    });

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/model unavailable/i);
    const retry = within(alert).getByRole('button', { name: /retry/i });
    await user.selectOptions(screen.getByRole('combobox', { name: 'Model' }), 'fast/haiku');
    await user.click(retry);
    await waitFor(() => {
      const posts = fetcher.mock.calls.filter(
        ([url, init]) => String(url).includes('/messages') && init?.method === 'POST',
      );
      expect(posts).toHaveLength(2);
      expect(JSON.parse(String(posts[1]?.[1]?.body))).toMatchObject({
        model: 'fast/haiku',
        content: 'hi',
      });
    });
  });

  it('retracts speculatively-streamed text and re-surfaces it as narration (#488, AC-4)', async () => {
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    renderView();
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    await user.type(screen.getByLabelText('Message'), 'q');
    await user.click(screen.getByRole('button', { name: /send/i }));
    await waitFor(() => expect(liveSocket).not.toBeNull());

    // The turn streams answer text speculatively (before it is proven tool-free).
    act(() => {
      liveSocket!.emit({
        type: 'start',
        streamId: 'stream-1',
        seq: 0,
        data: { sessionId: 'sess-1', messageId: 'am-1', model: 'frontier/opus' },
      });
      liveSocket!.emit({
        type: 'delta',
        streamId: 'stream-1',
        seq: 1,
        data: { text: 'Let me look that up.' },
      });
    });
    await flushDeltaFrame();
    expect(screen.getByText(/Let me look that up\./)).toBeInTheDocument();

    // A tool call reveals the turn → the retraction REMOVES the speculative text
    // (not left dangling), and it re-surfaces through the narration affordance.
    act(() => {
      liveSocket!.emit({ type: 'event', streamId: 'stream-1', seq: 2, name: 'answer_retract' });
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 3,
        name: 'narration',
        data: { text: 'Let me look that up.', turn: 1 },
      });
    });
    // Gone from the answer body...
    const bubble = screen.queryByRole('log');
    if (bubble) expect(bubble).not.toHaveTextContent('Let me look that up.');
    // ...and shown as transient status instead.
    expect(screen.getByTestId('live-narration')).toHaveTextContent('Let me look that up.');

    // The real answer then streams; narration yields to it and it settles.
    act(() => {
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 4,
        name: 'tool_call',
        data: { callId: 't1', tool: 'search_text', args: {} },
      });
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 5,
        name: 'tool_result',
        data: { callId: 't1', tool: 'search_text', hitCount: 1 },
      });
      liveSocket!.emit({
        type: 'delta',
        streamId: 'stream-1',
        seq: 6,
        data: { text: 'The answer is 42.' },
      });
    });
    await flushDeltaFrame();
    expect(screen.getByText(/The answer is 42\./)).toBeInTheDocument();
    expect(screen.queryByTestId('live-narration')).toBeNull();
    act(() => {
      liveSocket!.emit({
        type: 'done',
        streamId: 'stream-1',
        seq: 7,
        data: { messageId: 'am-1', finishReason: 'stop', citationCount: 0 },
      });
    });
  });

  it('keeps chat history reachable at narrow widths via the drawer (AC-4, #136)', async () => {
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    renderView();
    // The history subrail is an off-canvas drawer at narrow widths; it starts
    // closed and is opened from the in-pane "Chats" trigger (so a phone user can
    // still list / create / switch sessions — not stranded on the empty state).
    const subrail = document.querySelector('.lc-chat__subrail');
    expect(subrail).toHaveAttribute('data-open', 'false');
    await user.click(screen.getByRole('button', { name: /open chat history/i }));
    expect(subrail).toHaveAttribute('data-open', 'true');
    // The tap-away backdrop closes it again.
    await user.click(screen.getByRole('button', { name: /close chat history/i }));
    expect(subrail).toHaveAttribute('data-open', 'false');
    // Opening a session from the drawer also closes it.
    await user.click(screen.getByRole('button', { name: /open chat history/i }));
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    expect(subrail).toHaveAttribute('data-open', 'false');
  });

  it('shows a zero-citation answer honestly (AC-5)', async () => {
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    renderView();
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    await user.type(screen.getByLabelText('Message'), 'unknowable?');
    await user.click(screen.getByRole('button', { name: /send/i }));
    await waitFor(() => expect(liveSocket).not.toBeNull());

    act(() => {
      liveSocket!.emit({ type: 'start', streamId: 'stream-1', seq: 0, data: {} });
      liveSocket!.emit({
        type: 'delta',
        streamId: 'stream-1',
        seq: 1,
        data: { text: 'I could not find that in your documents.' },
      });
      liveSocket!.emit({
        type: 'done',
        streamId: 'stream-1',
        seq: 2,
        data: { messageId: 'am-x', finishReason: 'stop', citationCount: 0 },
      });
    });

    expect(await screen.findByText(/no sources were cited/i)).toBeInTheDocument();
  });

  it('shows Web mode DISABLED with a reason for an ad-hoc chat (#221 AC-3)', async () => {
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    renderView();
    // Opening from the sidebar: the server says ad-hoc (effective_scope null)
    // → web fails closed.
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    // Wait for models so the control is enabled — then Web is disabled by
    // AVAILABILITY (not by the loading state), with its reason.
    await waitFor(() => expect(screen.getByLabelText('Message')).not.toBeDisabled());
    const web = await screen.findByRole('button', { name: 'Web' });
    expect(web).toBeDisabled();
    expect(web.getAttribute('title')).toMatch(/not enabled|off/i);
    // Model is never a working toggle (#581): disabled, not pressed, grounded reason.
    const modelMode = screen.getByRole('button', { name: 'Model' });
    expect(modelMode).toBeDisabled();
    expect(modelMode).toHaveAttribute('aria-pressed', 'false');
    expect(modelMode.getAttribute('title')).toMatch(/not used|grounded/i);
  });

  it('surfaces a knowledge-scope load error with Retry instead of guessing modes (#581)', async () => {
    let failed = true;
    installFetch(
      () => EMPTY_MESSAGES,
      () => ({}),
      () => (failed ? json({ title: 'Server error', status: 500 }, 500) : SESSIONS.items[0]),
    );
    const user = userEvent.setup();
    renderView();
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/could not load this chat's knowledge scope/i);
    expect(within(alert).getByRole('button', { name: /retry/i })).toBeInTheDocument();
    // No mode is claimed while the scope is unknown.
    expect(screen.getByRole('button', { name: 'Company' })).toHaveAttribute(
      'aria-pressed',
      'false',
    );
    failed = false;
    await user.click(within(alert).getByRole('button', { name: /retry/i }));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Company' })).toHaveAttribute(
        'aria-pressed',
        'true',
      ),
    );
    expect(
      screen.queryByText(/could not load this chat's knowledge scope/i),
    ).not.toBeInTheDocument();
  });

  it('loads scope without claiming defaults, then rehydrates Web after remount (#581)', async () => {
    let resolveScope!: (session: unknown) => void;
    const scopeRead = new Promise<unknown>((resolve) => {
      resolveScope = resolve;
    });
    const scopedSession = {
      ...SESSIONS.items[0],
      effective_scope: {
        assistant_id: 'a1',
        assistant_version_id: 'v1',
        modes: ['web'],
        collection_ids: [],
        source_ids: [],
        adjustable: { modes: false, collection_ids: false, source_ids: false },
      },
    };
    let reads = 0;
    installFetch(
      () => EMPTY_MESSAGES,
      () => ({}),
      () => {
        reads += 1;
        return scopeRead;
      },
    );
    const user = userEvent.setup();
    const view = renderView();
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    expect(await screen.findByText(/Loading knowledge scope/)).toHaveAttribute('role', 'status');
    for (const name of ['Company', 'Uploaded', 'Web', 'Model']) {
      expect(screen.getByRole('button', { name })).toHaveAttribute('aria-pressed', 'false');
      expect(screen.getByRole('button', { name })).toBeDisabled();
    }
    resolveScope(scopedSession);
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Web' })).toHaveAttribute('aria-pressed', 'true'),
    );
    expect(screen.getByRole('button', { name: 'Company' })).toHaveAttribute(
      'aria-pressed',
      'false',
    );
    view.unmount();
    renderView();
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Web' })).toHaveAttribute('aria-pressed', 'true'),
    );
    expect(screen.getByRole('button', { name: 'Web' })).toBeDisabled();
  });

  it('reopening from history keeps Web from the pinned scope and renders a web citation + disclosure (#581, #221 AC-1/AC-2)', async () => {
    // The session's server-authoritative effective scope includes web; the
    // client holds NO launch-time scope (fresh page load, open from history).
    installFetch(
      () => EMPTY_MESSAGES,
      () => ({}),
      () => ({
        ...SESSIONS.items[0],
        effective_scope: {
          assistant_id: 'a1',
          assistant_version_id: 'v1',
          modes: ['company', 'web'],
          collection_ids: [],
          source_ids: [],
          adjustable: { modes: false, collection_ids: false, source_ids: false },
        },
      }),
    );
    const user = userEvent.setup();
    renderView();

    await user.click(await screen.findByRole('button', { name: 'My chat' }));

    // Wait for models to load so the composer is enabled, then for the session
    // query to hydrate the scope: Web is in use (read-only — not adjustable).
    await waitFor(() => expect(screen.getByLabelText('Message')).not.toBeDisabled());
    const web = await screen.findByRole('button', { name: 'Web' });
    await waitFor(() => expect(web).toHaveAttribute('aria-pressed', 'true'));
    expect(web).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Model' })).toHaveAttribute('aria-pressed', 'false');

    // Send a message and stream a web-search tool + a separate web citation.
    await user.type(screen.getByLabelText('Message'), 'latest AI regulations?');
    await user.click(screen.getByRole('button', { name: /send/i }));
    await waitFor(() => expect(liveSocket).not.toBeNull());

    act(() => {
      liveSocket!.emit({ type: 'start', streamId: 'stream-1', seq: 0, data: {} });
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 1,
        name: 'tool_call',
        data: { callId: 'w1', tool: 'web_search', args: { query: 'AI regulations' } },
      });
    });
    // The web tool activity reads distinctly from document search.
    expect(screen.getByText(/searching the web/i)).toBeInTheDocument();

    act(() => {
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 2,
        name: 'tool_result',
        data: { callId: 'w1', tool: 'web_search', hitCount: 1 },
      });
      liveSocket!.emit({
        type: 'delta',
        streamId: 'stream-1',
        seq: 3,
        data: { text: 'The EU AI Act phases in through 2026. [W1]' },
      });
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 4,
        name: 'web_citation',
        data: {
          id: 'web-cite-1',
          handle: 'W1',
          title: 'EU AI Act overview',
          snippet: 'The Act enters into force in stages through 2026.',
          url: 'https://www.example.org/eu-ai-act',
        },
      });
      liveSocket!.emit({
        type: 'done',
        streamId: 'stream-1',
        seq: 5,
        data: { messageId: 'am-web', finishReason: 'stop', citationCount: 1 },
      });
    });

    // The web citation renders DISTINCTLY (a "Web sources" block + host), the
    // outbound link is safe, and the "web sources were used" disclosure shows.
    expect(await screen.findByText('Web sources')).toBeInTheDocument();
    expect(screen.getByText('example.org')).toBeInTheDocument();
    const link = screen.getByRole('link', { name: /open .* in a new tab/i });
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(link).toHaveAttribute('target', '_blank');
    expect(screen.getByText(/web sources were used/i)).toBeInTheDocument();

    // The inline W handle resolves to the web inspector. It never fabricates a
    // corpus document id or routes through the document viewer.
    await user.click(screen.getByRole('button', { name: 'Citation W1: EU AI Act overview' }));
    expect(
      await screen.findByRole('region', { name: 'Cited web page: EU AI Act overview' }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: /Cited document:/i })).not.toBeInTheDocument();
  });
});

// --- BE2-7: the stream must outlive the persisted-history reload -------------
// On `done` ChatView reloads history, and the reload retiring the live bubble
// used to call `endStream()` — which unmounted `useChatStream` and closed the
// socket. When the terminal declared `pendingSuggestions`, that reload almost
// always beat the suggestion, so the chips were lost and the usage query cached
// the PRE-suggestion total. Persisted-bubble retirement and socket lifetime are
// now separate concerns: the live turn is retired the moment the server copy
// lands, but the subscription is held until the suggestions window settles.
describe('BE2-7: post-terminal suggestions survive the history reload', () => {
  const usageAt = (totalTokens: number) => ({
    model: 'frontier/opus',
    totals: {
      answers: 1,
      prompt_tokens: 800,
      completion_tokens: totalTokens - 800,
      total_tokens: totalTokens,
      cached_prompt_tokens: 0,
      cache_write_tokens: 0,
    },
    last: {
      prompt_tokens: 800,
      completion_tokens: totalTokens - 800,
      total_tokens: totalTokens,
      cached_prompt_tokens: 0,
      cache_write_tokens: 0,
      context_prompt_tokens: 800,
    },
    input_budget_tokens: 8_000,
    window_known: true,
  });
  const meterTitle = () =>
    screen.getByRole('status', { name: /^Context usage:/ }).getAttribute('title') ?? '';

  it('renders the trailing suggestion chips after the reload and refreshes usage to the post-suggestion total', async () => {
    let messagesState: unknown = EMPTY_MESSAGES;
    // The answer itself cost 1.0k tokens; generating the suggestion costs more.
    let usageState: unknown = usageAt(1_000);
    installFetch(
      () => messagesState,
      () => usageState,
    );
    const user = userEvent.setup();
    renderView();

    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    await user.type(screen.getByLabelText('Message'), 'What was Q4 revenue?');
    await user.click(screen.getByRole('button', { name: /send/i }));
    await waitFor(() => expect(liveSocket).not.toBeNull());

    act(() => {
      liveSocket!.emit({
        type: 'start',
        streamId: 'stream-1',
        seq: 0,
        data: { sessionId: 'sess-1', messageId: 'am-1', model: 'frontier/opus' },
      });
      liveSocket!.emit({
        type: 'delta',
        streamId: 'stream-1',
        seq: 1,
        data: { text: 'Revenue was up 12%.' },
      });
    });

    // The answer is persisted server-side, and the terminal declares that a
    // follow-up suggestion is still being generated (#489).
    messagesState = RELOADED_MESSAGES;
    act(() => {
      liveSocket!.emit({
        type: 'done',
        streamId: 'stream-1',
        seq: 2,
        data: {
          messageId: 'am-1',
          finishReason: 'stop',
          citationCount: 1,
          pendingSuggestions: true,
        },
      });
    });

    // The reload lands and the persisted turn takes over the live bubble — only
    // the server copy carries the citation chip, so this proves the swap.
    await screen.findByRole('button', { name: /citation 1: Q4 report\.pdf/i });
    await waitFor(() => expect(meterTitle()).toContain('1.0k tokens total'));
    // …and the SOCKET is still open. This is the fix: retiring the live bubble
    // must not tear down the subscription while a suggestion is outstanding.
    expect(liveSocket!.closed).toBe(false);
    expect(useChatStore.getState().activeStreamId).toBe('stream-1');

    // The suggestion (and its token spend) finally arrives, post-terminal and
    // post-reload.
    usageState = usageAt(1_300);
    act(() => {
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 3,
        name: 'suggestions',
        data: { messageId: 'am-1', suggestions: ['How did Q3 compare?'] },
      });
    });

    const chips = await screen.findByRole('group', { name: 'Suggested follow-up questions' });
    expect(
      within(chips).getByRole('button', { name: 'Suggested follow-up: How did Q3 compare?' }),
    ).toBeInTheDocument();
    // Suggestion accounting settled → the meter refreshes to the POST total.
    await waitFor(() => expect(meterTitle()).toContain('1.3k tokens total'));
    // Only now is the subscription retired — the socket closed, stream cleared.
    await waitFor(() => expect(useChatStore.getState().activeStreamId).toBeNull());
    expect(liveSocket!.closed).toBe(true);
  });
});

describe('#434 round-1: suggestions must not survive a terminal error', () => {
  it('suggestions event followed by error leaves no chips and no ghost', async () => {
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    renderView();
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    await user.type(screen.getByLabelText('Message'), 'flaky question');
    await user.click(screen.getByRole('button', { name: /send/i }));
    await waitFor(() => expect(liveSocket).not.toBeNull());

    act(() => {
      liveSocket!.emit({
        type: 'start',
        streamId: 'stream-1',
        seq: 0,
        data: { sessionId: 'sess-1', messageId: 'am-1', model: 'frontier/opus' },
      });
      liveSocket!.emit({ type: 'delta', streamId: 'stream-1', seq: 1, data: { text: 'Part.' } });
      // The nicety arrives… then persistence fails and the stream errors.
      liveSocket!.emit({
        type: 'event',
        streamId: 'stream-1',
        seq: 2,
        name: 'suggestions',
        data: { messageId: 'am-1', suggestions: ['Should not appear?'] },
      });
      liveSocket!.emit({
        type: 'error',
        streamId: 'stream-1',
        seq: 3,
        problem: { title: 'Internal Server Error', status: 500 },
      });
    });

    // Terminal error banner shows; no chips, no ghost accept affordance.
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(
      screen.queryByRole('group', { name: 'Suggested follow-up questions' }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /use suggested question/i }),
    ).not.toBeInTheDocument();
  });
});

it('clears uncommitted text when Stop is acknowledged by HTTP before WebSocket retraction', async () => {
  let messagesState: unknown = EMPTY_MESSAGES;
  const fetchMock = installFetch(() => messagesState);
  const route = fetchMock.getMockImplementation()!;
  let resolveCancel!: (response: Response) => void;
  fetchMock.mockImplementation((input, init) => {
    if (String(input).includes('/chat/streams/stream-1/cancel')) {
      return new Promise((resolve) => {
        resolveCancel = resolve;
      });
    }
    return route(input, init);
  });
  const user = userEvent.setup();
  renderView();
  await user.click(await screen.findByRole('button', { name: 'My chat' }));
  await user.type(screen.getByLabelText('Message'), 'Consider this draft');
  await user.click(screen.getByRole('button', { name: /send/i }));
  await waitFor(() => expect(liveSocket).not.toBeNull());
  act(() => {
    liveSocket!.emit({
      type: 'start',
      streamId: 'stream-1',
      seq: 0,
      data: { sessionId: 'sess-1', messageId: 'am-1', model: 'test/model' },
    });
    liveSocket!.emit({
      type: 'delta',
      streamId: 'stream-1',
      seq: 1,
      data: { text: 'Uncommitted answer' },
    });
  });
  await user.click(screen.getByRole('button', { name: /stop generating/i }));
  expect(screen.getByText('Uncommitted answer')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /stopping answer/i })).toBeDisabled();
  expect(screen.queryByTestId('stream-cancelled')).not.toBeInTheDocument();
  messagesState = {
    items: [
      {
        id: 'am-1',
        session_id: 'sess-1',
        role: 'assistant',
        content: '',
        model: 'test/model',
        citations: [],
        finish_reason: 'cancelled',
        created_at: '2026-06-18T00:01:05Z',
      },
    ],
    next_cursor: null,
  };
  await act(async () => {
    resolveCancel(
      json({
        stream_id: 'stream-1',
        status: 'cancelled',
        terminal: {
          type: 'cancelled',
          streamId: 'stream-1',
          seq: 3,
          data: { messageId: 'am-1', finishReason: 'cancelled', citationCount: 0 },
        },
      }),
    );
  });
  await screen.findByTestId('message-cancelled');
  expect(screen.queryByText('Uncommitted answer')).not.toBeInTheDocument();
  expect(screen.queryByTestId('stream-cancelled')).not.toBeInTheDocument();
  expect(useChatStore.getState().activeStreamId).toBeNull();
  expect(fetchMock.mock.calls.filter(([input]) => String(input).includes('/cancel'))).toHaveLength(
    1,
  );
});

it('#833 keeps the done limitation visible through a parked authoritative history reload', async () => {
  const limit = {
    kind: 'input_tokens' as const,
    message: 'Research stopped at its reading limit; this answer uses the sources found so far.',
  };
  const fetchMock = installFetch(() => EMPTY_MESSAGES);
  const route = fetchMock.getMockImplementation()!;
  let parkReload = false;
  let releaseReload!: (response: Response) => void;
  let reloadStarted!: () => void;
  const requestedReload = new Promise<void>((resolve) => {
    reloadStarted = resolve;
  });
  const pendingReload = new Promise<Response>((resolve) => {
    releaseReload = resolve;
  });
  fetchMock.mockImplementation((input, init) => {
    if (
      parkReload &&
      String(input).includes('/messages') &&
      (init?.method ?? 'GET').toUpperCase() === 'GET'
    ) {
      reloadStarted();
      return pendingReload;
    }
    return route(input, init);
  });
  const user = userEvent.setup();
  renderView();
  await user.click(await screen.findByRole('button', { name: 'My chat' }));
  await user.type(screen.getByLabelText('Message'), 'Answer with available evidence');
  await user.click(screen.getByRole('button', { name: /send/i }));
  await waitFor(() => expect(liveSocket).not.toBeNull());
  act(() => {
    liveSocket!.emit({
      type: 'start',
      streamId: 'stream-1',
      seq: 0,
      data: { sessionId: 'sess-1', messageId: 'am-1', model: 'frontier/opus' },
    });
    liveSocket!.emit({
      type: 'delta',
      streamId: 'stream-1',
      seq: 1,
      data: { text: 'Available answer.' },
    });
  });
  await flushDeltaFrame();
  expect(screen.queryByRole('note')).not.toBeInTheDocument();
  parkReload = true;
  try {
    await act(async () => {
      liveSocket!.emit({
        type: 'done',
        streamId: 'stream-1',
        seq: 2,
        data: { messageId: 'am-1', finishReason: 'stop', citationCount: 0, limit },
      });
      await requestedReload;
    });
    expect(screen.getByRole('note')).toHaveTextContent(limit.message);
    expect(screen.getAllByText('Available answer.')).toHaveLength(1);
  } finally {
    await act(async () => {
      releaseReload(
        json({
          items: [
            userMsg,
            {
              id: 'am-1',
              session_id: 'sess-1',
              role: 'assistant',
              content: 'Available answer.',
              citations: [],
              limit,
              created_at: '2026-06-18T00:01:05Z',
            },
          ],
          next_cursor: null,
        }),
      );
    });
  }
  await waitFor(() => expect(useChatStore.getState().activeStreamId).toBeNull());
  expect(screen.getAllByRole('note')).toHaveLength(1);
  expect(screen.getByRole('note')).toHaveTextContent(limit.message);
  expect(screen.getAllByText('Available answer.')).toHaveLength(1);
});

describe('Session model routing (#1094)', () => {
  it('waits without guessing, allows typing and submits to the saved route', async () => {
    let release!: (s: unknown) => void;
    const saved = new Promise<unknown>((resolve) => {
      release = resolve;
    });
    const fetcher = installFetch(
      () => EMPTY_MESSAGES,
      undefined,
      () => saved,
    );
    const user = userEvent.setup();
    renderView();
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    const picker = await screen.findByRole('combobox', { name: 'Model' });
    expect(picker).toHaveValue('');
    expect(picker).toBeDisabled();
    const draft = screen.getByLabelText('Message');
    await user.type(draft, 'Keep me{Enter}');
    expect(draft).toHaveValue('Keep me');
    expect(screen.getByRole('button', { name: /send/i })).toBeDisabled();
    release({ ...SESSIONS.items[0], model: 'fast/haiku' });
    await waitFor(() => expect(picker).toHaveValue('fast/haiku'));
    await user.click(screen.getByRole('button', { name: /send/i }));
    const body = fetcher.mock.calls.find(
      ([url, init]) => String(url).includes('/messages') && init?.method === 'POST',
    )?.[1]?.body;
    expect(JSON.parse(String(body))).toMatchObject({ content: 'Keep me', model: 'fast/haiku' });
  });

  it('requires a deliberate replacement for an unavailable saved model', async () => {
    installFetch(
      () => EMPTY_MESSAGES,
      undefined,
      () => ({ ...SESSIONS.items[0], model: 'retired/route' }),
    );
    const user = userEvent.setup();
    renderView();
    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    expect(await screen.findByText(/saved model is unavailable/i)).toBeInTheDocument();
    const picker = screen.getByRole('combobox', { name: 'Model' });
    expect(picker).toHaveValue('');
    await user.type(screen.getByLabelText('Message'), 'My draft');
    expect(screen.getByRole('button', { name: /send/i })).toBeDisabled();
    await user.selectOptions(picker, 'fast/haiku');
    expect(picker).toHaveValue('fast/haiku');
    expect(screen.getByRole('button', { name: /send/i })).toBeEnabled();
  });
});

it('blocks a cached route during refresh and honors the latest confirmed session (#1094)', async () => {
  let release!: (s: unknown) => void;
  const refresh = new Promise<unknown>((resolve) => {
    release = resolve;
  });
  installFetch(
    () => EMPTY_MESSAGES,
    undefined,
    () => refresh,
  );
  const user = userEvent.setup();
  const { queryClient } = renderView();
  const key = ['chat', 'session', 'sess-1'];
  queryClient.setQueryData(key, SESSIONS.items[0]);
  await user.click(await screen.findByRole('button', { name: 'My chat' }));
  const picker = await screen.findByRole('combobox', { name: 'Model' });
  expect(picker).toHaveValue('');
  release({ ...SESSIONS.items[0], model: 'fast/haiku' });
  await waitFor(() => expect(picker).toHaveValue('fast/haiku'));
  await user.selectOptions(picker, 'frontier/opus');
  await waitFor(() =>
    expect(queryClient.getQueryData(key)).toMatchObject({ model: 'frontier/opus' }),
  );
  act(() => {
    queryClient.setQueryData(key, { ...SESSIONS.items[0], model: 'fast/haiku' });
  });
  await waitFor(() => expect(picker).toHaveValue('fast/haiku'));
});

it('refreshes rejected models and lets the user retry a refused send explicitly (#1094)', async () => {
  const fetcher = installFetch(() => EMPTY_MESSAGES);
  const normal = fetcher.getMockImplementation()!;
  let rejected = false;
  fetcher.mockImplementation((url, init) => {
    if (String(url).includes('/messages') && init?.method === 'POST' && !rejected) {
      rejected = true;
      return Promise.resolve(
        new Response(
          JSON.stringify({ title: 'Select another model', code: 'unknown_model', status: 422 }),
          { status: 422, headers: { 'content-type': 'application/problem+json' } },
        ),
      );
    }
    if (String(url).includes('/models') && rejected)
      return Promise.resolve(json({ items: MODELS.items.slice(1) }));
    return normal(url, init);
  });
  const user = userEvent.setup();
  renderView();
  await user.click(await screen.findByRole('button', { name: 'My chat' }));
  await user.type(screen.getByLabelText('Message'), 'Try once');
  await user.click(screen.getByRole('button', { name: /send/i }));
  const picker = screen.getByRole('combobox', { name: 'Model' });
  await waitFor(() => expect(picker).toHaveValue(''));
  await waitFor(() =>
    expect(screen.queryByRole('option', { name: /Opus/ })).not.toBeInTheDocument(),
  );
  const retry = screen.getByRole('button', { name: 'Retry message' });
  expect(retry).toBeDisabled();
  await user.selectOptions(picker, 'fast/haiku');
  await user.click(retry);
  await waitFor(() => expect(liveSocket).not.toBeNull());
  const posts = fetcher.mock.calls.filter(
    ([url, init]) => String(url).includes('/messages') && init?.method === 'POST',
  );
  expect(posts).toHaveLength(2);
  expect(JSON.parse(String(posts[1]?.[1]?.body))).toMatchObject({
    content: 'Try once',
    model: 'fast/haiku',
  });
});

it('discards a pre-save session read that finishes after the model update (#1094)', async () => {
  let releaseRead!: (s: unknown) => void;
  let releaseSave!: () => void;
  const oldRead = new Promise<unknown>((resolve) => {
    releaseRead = resolve;
  });
  const patch = new Promise<void>((resolve) => {
    releaseSave = resolve;
  });
  let stale = false;
  const fetcher = installFetch(
    () => EMPTY_MESSAGES,
    undefined,
    () => (stale ? oldRead : SESSIONS.items[0]),
  );
  const normal = fetcher.getMockImplementation()!;
  fetcher.mockImplementation(async (url, init) => {
    if (init?.method === 'PATCH') await patch;
    return normal(url, init);
  });
  const user = userEvent.setup();
  const { queryClient } = renderView();
  const key = ['chat', 'session', 'sess-1'];
  await user.click(await screen.findByRole('button', { name: 'My chat' }));
  const picker = screen.getByRole('combobox', { name: 'Model' });
  await waitFor(() => expect(picker).toHaveValue('frontier/opus'));
  await user.selectOptions(picker, 'fast/haiku');
  stale = true;
  const read = queryClient.refetchQueries({ queryKey: key });
  await waitFor(() => expect(picker).toBeDisabled());
  releaseSave();
  await waitFor(() => expect(queryClient.getQueryData(key)).toMatchObject({ model: 'fast/haiku' }));
  await act(async () => {
    releaseRead(SESSIONS.items[0]);
    await read;
  });
  expect(queryClient.getQueryData(key)).toMatchObject({ model: 'fast/haiku' });
  expect(picker).toHaveValue('fast/haiku');
});

describe('Assistant Welcome Hero & empty-thread starter prompts', () => {
  it('starts a new chat from the welcome hero CTA while keeping sidebar "New chat" unique', async () => {
    const fetcher = installFetch(() => EMPTY_MESSAGES);
    const normal = fetcher.getMockImplementation()!;
    const created = { ...SESSIONS.items[0], id: 'sess-new', title: '' };
    fetcher.mockImplementation((input, init) => {
      const url = typeof input === 'string' ? input : ((input as Request).url ?? String(input));
      if (url.endsWith('/chat/sessions') && init?.method === 'POST') {
        return Promise.resolve(json(created, 201));
      }
      if (url.endsWith('/chat/sessions/sess-new')) {
        return Promise.resolve(json(created));
      }
      return normal(input, init);
    });
    const user = userEvent.setup();
    renderView();

    expect(screen.getAllByRole('button', { name: /new chat/i })).toHaveLength(1);
    expect(screen.getByRole('button', { name: 'New chat' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Start conversation' }));

    expect(await screen.findByText(/ask a question to start/i)).toBeInTheDocument();
    expect(useChatStore.getState().activeSessionId).toBe('sess-new');
    expect(screen.getByRole('heading', { level: 1, name: 'Conversation' })).toBeInTheDocument();
  });

  it('exposes the active session title as an accessible h1 landmark', async () => {
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    renderView();

    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'My chat' })).toHaveClass(
      'sr-only',
    );
  });

  it('prefills the composer draft when clicking an empty-thread starter prompt card', async () => {
    installFetch(() => EMPTY_MESSAGES);
    const user = userEvent.setup();
    renderView();

    await user.click(await screen.findByRole('button', { name: 'My chat' }));
    await waitFor(() => expect(screen.getByLabelText('Message')).not.toBeDisabled());

    const starters = screen.getByRole('group', { name: 'Starter prompts' });
    await user.click(within(starters).getByRole('button', { name: /summarize recent files/i }));

    const input = screen.getByLabelText('Message');
    expect(input).toHaveValue('Summarize the key points from my most recent documents.');
    expect(input).toHaveFocus();
  });

  it('renders a calm direct-start empty canvas without brochure tile grids and launches from a starter prompt (#1142)', async () => {
    const fetcher = installFetch(() => EMPTY_MESSAGES);
    const normal = fetcher.getMockImplementation()!;
    const created = { ...SESSIONS.items[0], id: 'sess-starter', title: '' };
    fetcher.mockImplementation((input, init) => {
      const url = typeof input === 'string' ? input : ((input as Request).url ?? String(input));
      if (url.endsWith('/chat/sessions') && init?.method === 'POST') {
        return Promise.resolve(json(created, 201));
      }
      if (url.endsWith('/chat/sessions/sess-starter')) {
        return Promise.resolve(json(created));
      }
      return normal(input, init);
    });
    const user = userEvent.setup();
    const { container } = renderView();

    expect(container.querySelector('.lc-empty-hero__grid')).toBeNull();
    expect(container.querySelector('.lc-empty-hero__tile')).toBeNull();
    expect(screen.queryByLabelText('Workspace guarantees')).not.toBeInTheDocument();

    const starters = screen.getByRole('group', { name: 'Suggested prompts' });
    await user.click(
      within(starters).getByRole('button', { name: /summarize my latest spaces documents/i }),
    );

    await waitFor(() => expect(useChatStore.getState().activeSessionId).toBe('sess-starter'));
    expect(await screen.findByLabelText('Message')).toHaveValue(
      'Summarize the key takeaways from my latest Spaces documents',
    );
  });
});

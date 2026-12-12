import type { Page, Route, WebSocketRoute } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import { performance } from 'node:perf_hooks';

export const TITLE = 'Retention handbook.txt';
export const PRIVATE_TITLE = 'Restricted handbook.txt';
export const SNIPPET = 'Archived reports are retained for six months.';
export const QUESTION = 'How long are archived reports kept?';
export const PARTIAL = 'Archived reports';
export const ANSWER = 'Archived reports are retained for six months';
export const RECOVERED = 'The composer recovered and sent another request.';

const MODEL = 'test/synthetic';
const USER = '00000000-0000-4000-8000-000000000001';
const TENANT = '00000000-0000-4000-8000-000000000002';
const DOC = '00000000-0000-4000-8000-000000000003';
const CHUNK = '00000000-0000-4000-8000-000000000004';
const CITATION = '00000000-0000-4000-8000-000000000005';
const CREATED = '2026-12-01T00:00:00Z';
const TOKEN = 'synthetic-browser-token';
const token = { access_token: TOKEN, token_type: 'bearer', expires_in: 900 };
const citation = {
  id: CITATION,
  handle: 'S1',
  document_id: DOC,
  document_name: TITLE,
  chunk_id: CHUNK,
  snippet: SNIPPET,
  char_start: 0,
  char_end: SNIPPET.length,
};
const citationEvent = {
  id: CITATION,
  handle: 'S1',
  documentId: DOC,
  documentName: TITLE,
  chunkId: CHUNK,
  snippet: SNIPPET,
  charStart: 0,
  charEnd: SNIPPET.length,
};

interface Turn {
  id: string;
  sessionId: string;
  messageId: string;
  question: string;
  startedAt: number;
  socket?: WebSocketRoute;
  seq: number;
}

export async function installJourneyScenario(page: Page, baseURL: string) {
  const origin = new URL(baseURL).origin;
  const unexpected: string[] = [];
  const sessions = new Map<string, ReturnType<typeof session>>();
  const messages = new Map<string, Record<string, unknown>[]>();
  const turns = new Map<string, Turn>();
  let current: Turn | undefined;
  let firstDispatch: number | undefined;
  let toolStartedAt: number | undefined;

  function session(id: string) {
    return {
      id,
      title: 'Synthetic journey',
      owner_id: USER,
      model: MODEL,
      message_count: messages.get(id)?.length ?? 0,
      created_at: CREATED,
      updated_at: CREATED,
    };
  }

  function envelope(turn: Turn, type: string, data: object, name?: string) {
    return { type, streamId: turn.id, seq: turn.seq++, data, ...(name ? { name } : {}) };
  }

  function emit(turn: Turn, type: string, data: object, name?: string) {
    if (!turn.socket) throw new Error('Synthetic stream is missing');
    turn.socket.send(JSON.stringify(envelope(turn, type, data, name)));
  }

  function finish(turn: Turn, text: string, reason: 'stop' | 'cancelled', cited = false) {
    messages.get(turn.sessionId)?.push({
      id: turn.messageId,
      session_id: turn.sessionId,
      role: 'assistant',
      content: text,
      created_at: CREATED,
      model: MODEL,
      finish_reason: reason,
      citations: cited ? [citation] : [],
    });
    const terminal = envelope(turn, reason === 'cancelled' ? 'cancelled' : 'done', {
      messageId: turn.messageId,
      finishReason: reason,
      citationCount: cited ? 1 : 0,
    });
    turn.socket?.send(JSON.stringify(terminal));
    return terminal;
  }

  await page.route('**/*', async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const method = request.method();
    const list = { items: [], next_cursor: null };
    const json = (body: unknown, status = 200) =>
      route.fulfill({
        status,
        contentType: 'application/json',
        body: JSON.stringify(body),
      });
    if (url.origin !== origin) {
      unexpected.push('external-request');
      return route.abort();
    }
    if (path === '/bench-citation-object') {
      return route.fulfill({ status: 200, contentType: 'text/plain', body: SNIPPET });
    }
    if (!path.startsWith('/api/')) return route.continue();
    if (path.endsWith('/auth/refresh') || path.endsWith('/auth/login')) return json(token);
    if (path.endsWith('/auth/me'))
      return json({
        id: USER,
        tenant_id: TENANT,
        tenant_name: 'Synthetic tenant',
        email: 'benchmark@example.test',
        roles: ['member'],
        created_at: CREATED,
      });
    if (path.endsWith('/models'))
      return json({
        items: [
          { id: MODEL, label: 'Synthetic model', provider: 'test', tier: 'fast', is_default: true },
        ],
      });
    if (path.endsWith('/preferences'))
      return json({
        default_model_id: MODEL,
        custom_instructions: null,
        home_layout: 'ask_resume',
        updated_at: null,
      });
    if (path.endsWith('/search/suggest')) return json({ suggestions: [] });
    if (path.endsWith('/search'))
      return json({
        query: url.searchParams.get('q'),
        hidden_count: 1,
        results: [
          {
            id: CHUNK,
            title: TITLE,
            snippet: SNIPPET,
            match_spans: [],
            why_matched: 'fixture',
            type: 'document',
            source: 'upload',
            last_indexed: CREATED,
            permission: 'allowed',
            document_id: DOC,
          },
        ],
      });
    if (path.endsWith('/chat/sessions')) {
      if (method === 'GET') return json({ items: [...sessions.values()], next_cursor: null });
      const id = randomUUID();
      const created = session(id);
      sessions.set(id, created);
      messages.set(id, []);
      return json(created, 201);
    }
    const sessionPath = /\/chat\/sessions\/([^/]+)$/.exec(path);
    if (sessionPath?.[1] && method === 'GET') {
      const existing = sessions.get(sessionPath[1]);
      return existing ? json(existing) : json({ title: 'Not found', status: 404 }, 404);
    }
    const messagePath = /\/chat\/sessions\/([^/]+)\/messages$/.exec(path);
    if (messagePath?.[1]) {
      const id = messagePath[1];
      if (method === 'GET') return json({ items: messages.get(id) ?? [], next_cursor: null });
      const question = (request.postDataJSON() as { content: string }).content;
      const turn = {
        id: randomUUID(),
        sessionId: id,
        messageId: randomUUID(),
        question,
        startedAt: performance.now(),
        seq: 0,
      };
      turns.set(turn.id, turn);
      const message = {
        id: randomUUID(),
        session_id: id,
        role: 'user',
        content: question,
        created_at: CREATED,
      };
      messages.get(id)?.push(message);
      sessions.set(id, session(id));
      return json({ message, stream_id: turn.id }, 202);
    }
    const cancel = /\/chat\/streams\/([^/]+)\/cancel$/.exec(path);
    if (cancel?.[1]) {
      const turn = turns.get(cancel[1]);
      if (turn?.question !== 'Exercise cancellation') return json({ status: 404 }, 404);
      const terminal = finish(turn, PARTIAL, 'cancelled');
      return json({ status: 'cancelled', terminal });
    }
    if (path.endsWith('/usage'))
      return json({
        model: MODEL,
        totals: { answers: 0, prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
        input_budget_tokens: 1000,
        window_known: true,
      });
    if (path.endsWith('/sandbox')) return json({ status: 'not_created', enabled: false });
    if (path.endsWith(`/documents/${DOC}/text`)) {
      return json({ text: SNIPPET, chunk_count: 1, truncated: false });
    }
    if (path.endsWith(`/documents/${DOC}/access-url`))
      return json({
        url: `${origin}/bench-citation-object`,
        filename: TITLE,
        mime_type: 'text/plain',
        size_bytes: SNIPPET.length,
        expires_at: '2099-12-01T00:00:00Z',
        purpose: 'preview',
        supports_byte_ranges: false,
      });
    if (path.endsWith(`/documents/${DOC}`))
      return json({
        id: DOC,
        filename: TITLE,
        mime_type: 'text/plain',
        size_bytes: SNIPPET.length,
        owner_id: USER,
        status: 'ready',
        created_at: CREATED,
        updated_at: CREATED,
      });
    if (
      method === 'GET' &&
      /\/(search\/recent|saved-searches|collections|assistants|artifacts|sources|branding|run-deliveries)$/.test(
        path,
      )
    ) {
      return json(list);
    }
    unexpected.push(`${method} ${path.replace(/[a-f0-9-]{36}/gi, ':id')}`);
    return json({ title: 'Unmapped synthetic request', status: 404 }, 404);
  });

  let streamConnections = 0;
  await page.routeWebSocket('**/ws/**', (socket) => {
    const id = new URL(socket.url()).pathname.split('/').at(-1);
    const turn = id ? turns.get(id) : undefined;
    if (!turn) {
      unexpected.push('unknown-stream');
      return socket.close();
    }
    streamConnections += 1;
    current = turn;
    turn.socket = socket;
    emit(turn, 'start', { sessionId: turn.sessionId, messageId: turn.messageId, model: MODEL });
    if (turn.question === QUESTION) {
      toolStartedAt = performance.now();
      emit(turn, 'event', { callId: 'fixture-search', tool: 'search_text' }, 'tool_call');
      emit(turn, 'delta', { text: PARTIAL });
      firstDispatch = performance.now() - turn.startedAt;
    } else if (turn.question === 'Exercise cancellation') {
      emit(turn, 'delta', { text: PARTIAL });
    } else {
      emit(turn, 'delta', { text: RECOVERED });
      finish(turn, RECOVERED, 'stop');
    }
  });

  return {
    streamConnections: () => streamConnections,
    dispatchMs: () => firstDispatch,
    toolStartedAt: () => toolStartedAt,
    unexpected: () => [...unexpected],
    finishTool: () => {
      if (!current) throw new Error('No synthetic tool call');
      emit(current, 'event', { callId: 'fixture-search', hitCount: 1 }, 'tool_result');
    },
    finishAnswer: () => {
      if (!current) throw new Error('No synthetic answer');
      emit(current, 'event', citationEvent, 'citation');
      emit(current, 'delta', { text: `${ANSWER.slice(PARTIAL.length)} [S1].` });
      finish(current, `${ANSWER} [S1].`, 'stop', true);
    },
  };
}

import { describe, expect, it, vi } from 'vitest';
import { LumenApiClient, type WebSocketLike } from './apiClient';
import { LumenApiError, NativeAuthClient } from './authClient';
import { deriveServerConfig } from './origin';
import { ExtensionStorage, MemoryStorageBackend } from './storage';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

async function seedStorage(origin: string, accessToken = 'jwt-valid') {
  const storage = new ExtensionStorage(new MemoryStorageBackend(), new MemoryStorageBackend());
  await storage.setAuthSession({
    accessToken,
    refreshToken: 'rt-1',
    expiresAtMs: Date.now() + 600_000,
    deviceId: 'ext-dev-1',
    serverOrigin: origin,
    user: null,
  });
  return storage;
}

describe('LumenApiClient', () => {
  const config = deriveServerConfig('https://lumen.acme.com');

  it('executes permission-trimmed search with Bearer header and retries once after 401 refresh', async () => {
    const storage = await seedStorage(config.serverOrigin, 'jwt-stale');
    let searchCalls = 0;

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      expect(init?.credentials).toBe('omit');
      if (url.includes('/api/v1/search')) {
        searchCalls += 1;
        const headers = init?.headers as Record<string, string>;
        if (searchCalls === 1) {
          expect(headers.Authorization).toBe('Bearer jwt-stale');
          return jsonResponse({ title: 'Unauthorized', status: 401 }, 401);
        }
        expect(headers.Authorization).toBe('Bearer jwt-fresh');
        return jsonResponse({
          query: 'oncall',
          results: [],
          hidden_count: 2,
        });
      }
      if (url.endsWith('/api/v1/auth/native/refresh')) {
        return jsonResponse({
          access_token: 'jwt-fresh',
          refresh_token: 'rt-2',
          token_type: 'bearer',
          expires_in: 900,
          device_id: 'ext-dev-1',
        });
      }
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse({
          id: 'u-1',
          email: 'alice@acme.com',
          tenant_id: 't-1',
          tenant_name: 'Acme',
          roles: ['member'],
          created_at: '2026-01-01T00:00:00Z',
        });
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    const authClient = new NativeAuthClient({ storage, fetchFn: fetchMock });
    const api = new LumenApiClient({ config, authClient, fetchFn: fetchMock });

    const res = await api.search({ query: 'oncall', source: 'confluence' });
    expect(searchCalls).toBe(2);
    expect(res.hidden_count).toBe(2);
  });

  it('surfaces typed 403 and 404 errors without retrying refresh', async () => {
    const storage = await seedStorage(config.serverOrigin);
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/chat/sessions/missing-id')) {
        return jsonResponse(
          { title: 'Not Found', status: 404, detail: 'Chat session not found.' },
          404,
        );
      }
      return jsonResponse(
        { title: 'Forbidden', status: 403, detail: 'Tenant policy blocks action.' },
        403,
      );
    });

    const authClient = new NativeAuthClient({ storage, fetchFn: fetchMock });
    const api = new LumenApiClient({ config, authClient, fetchFn: fetchMock });

    await expect(api.sendMessage('missing-id', 'hello')).rejects.toMatchObject({
      status: 404,
      message: 'Chat session not found.',
    });
    await expect(api.search({ query: 'secret' })).rejects.toMatchObject({
      status: 403,
      message: 'Tenant policy blocks action.',
    });
  });

  it('handles streaming chat WS envelopes (delta, citation, web_citation, retract, done)', async () => {
    const storage = await seedStorage(config.serverOrigin, 'jwt-ws');
    const authClient = new NativeAuthClient({ storage, fetchFn: vi.fn() });

    let capturedUrl = '';
    const fakeSocket: WebSocketLike = {
      onopen: null,
      onmessage: null,
      onerror: null,
      onclose: null,
      close: vi.fn(),
    };

    const api = new LumenApiClient({
      config,
      authClient,
      wsFactory: (url) => {
        capturedUrl = url;
        return fakeSocket;
      },
    });

    const deltas: string[] = [];
    const citations: string[] = [];
    const webCitations: string[] = [];
    let retracted = false;
    let done = false;

    const handle = await api.subscribeToChatStream('stream-abc', {
      onDelta: (t) => deltas.push(t),
      onCitation: (c) => citations.push(c.documentName),
      onWebCitation: (w) => webCitations.push(w.title),
      onRetract: () => {
        retracted = true;
      },
      onDone: () => {
        done = true;
      },
    });

    expect(capturedUrl).toBe('wss://lumen.acme.com/ws/chat/stream-abc?access_token=jwt-ws');

    const emit = (env: unknown) => {
      fakeSocket.onmessage?.({ data: JSON.stringify(env) } as MessageEvent);
    };

    emit({ type: 'start', streamId: 'stream-abc', seq: 0, data: { model: 'claude' } });
    emit({ type: 'delta', streamId: 'stream-abc', seq: 1, data: { text: 'Draft ' } });
    emit({ type: 'event', streamId: 'stream-abc', seq: 2, name: 'answer_retract' });
    emit({ type: 'delta', streamId: 'stream-abc', seq: 3, data: { text: 'Grounded answer.' } });
    emit({
      type: 'event',
      streamId: 'stream-abc',
      seq: 4,
      name: 'citation',
      data: {
        id: 'cit-1',
        handle: 'S1',
        documentId: 'doc-1',
        documentName: 'Security Policy.pdf',
        chunkId: 'ch-1',
        snippet: 'All tokens must rotate.',
        charStart: 0,
        charEnd: 23,
      },
    });
    emit({
      type: 'event',
      streamId: 'stream-abc',
      seq: 5,
      name: 'web_citation',
      data: {
        id: 'wcit-1',
        handle: 'W1',
        url: 'https://example.com/rfc7636',
        title: 'RFC 7636',
        snippet: 'PKCE specification',
      },
    });
    emit({ type: 'event', streamId: 'stream-abc', seq: 6, name: 'future_unknown_event' });
    emit({ type: 'done', streamId: 'stream-abc', seq: 7, data: {} });

    expect(retracted).toBe(true);
    expect(deltas).toEqual(['Draft ', 'Grounded answer.']);
    expect(citations).toEqual(['Security Policy.pdf']);
    expect(webCitations).toEqual(['RFC 7636']);
    expect(done).toBe(true);

    handle.close();
    expect(fakeSocket.close).toHaveBeenCalledOnce();
  });

  it('maps WS error envelopes to LumenApiError', async () => {
    const storage = await seedStorage(config.serverOrigin, 'jwt-ws');
    const authClient = new NativeAuthClient({ storage, fetchFn: vi.fn() });
    const fakeSocket: WebSocketLike = {
      onopen: null,
      onmessage: null,
      onerror: null,
      onclose: null,
      close: vi.fn(),
    };
    const api = new LumenApiClient({
      config,
      authClient,
      wsFactory: () => fakeSocket,
    });

    const receivedErrors: LumenApiError[] = [];
    await api.subscribeToChatStream('stream-err', {
      onError: (err) => {
        receivedErrors.push(err);
      },
    });

    fakeSocket.onmessage?.({
      data: JSON.stringify({
        type: 'error',
        streamId: 'stream-err',
        seq: 1,
        problem: { title: 'Forbidden', status: 403, detail: 'Model disallowed' },
      }),
    } as MessageEvent);

    expect(receivedErrors).toHaveLength(1);
    expect(receivedErrors[0]).toBeInstanceOf(LumenApiError);
    expect(receivedErrors[0]?.status).toBe(403);
    expect(receivedErrors[0]?.message).toBe('Model disallowed');
  });
});

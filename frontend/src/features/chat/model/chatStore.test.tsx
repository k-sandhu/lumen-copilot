/**
 * Per-session composer drafts (#381): text typed but not sent is kept in the
 * chat store keyed by session id, persisted to sessionStorage (principal-scoped)
 * so it also survives a reload, cleared on send, and wiped on any principal
 * transition so the next user in the tab never sees it.
 */
import { act } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearAccessToken, logout, setAccessToken } from '@/api';
import { PRINCIPAL_SCOPED_PREFIX } from '@/lib/principalScopedState';
import { renderWithQuery } from '@/test/renderWithQuery';
import { CHAT_DRAFTS_STORAGE_KEY, useChatStore } from './chatStore';

const STORAGE_KEY = `${PRINCIPAL_SCOPED_PREFIX}${CHAT_DRAFTS_STORAGE_KEY}`;

beforeEach(() => {
  useChatStore.setState({ drafts: {} });
  sessionStorage.clear();
});
afterEach(() => {
  clearAccessToken();
  sessionStorage.clear();
  vi.restoreAllMocks();
});

describe('chat composer drafts', () => {
  it('forgets all previous conversation state when the authenticated principal changes', () => {
    act(() => setAccessToken('jwt-a', 'login'));
    renderWithQuery(<div>lifecycle harness</div>);
    act(() => {
      const chat = useChatStore.getState();
      chat.openSession('private-session');
      chat.startStream('private-stream');
      chat.setPendingModel('private-model');
      chat.openPanel('artifacts');
      chat.setDraft('private-session', 'private draft');
    });

    act(() => setAccessToken('jwt-b', 'login'));

    expect(useChatStore.getState()).toMatchObject({
      activeSessionId: null,
      activeStreamId: null,
      pendingModel: null,
      viewer: null,
      panel: null,
      drafts: {},
    });
    expect(sessionStorage.getItem(STORAGE_KEY)).toBeNull();
  });
  it('keeps one draft per session', () => {
    const { setDraft } = useChatStore.getState();
    setDraft('s1', 'half a question');
    setDraft('s2', 'another');
    expect(useChatStore.getState().drafts).toEqual({ s1: 'half a question', s2: 'another' });
  });

  it('an empty draft removes the entry (cleared on send)', () => {
    const { setDraft } = useChatStore.getState();
    setDraft('s1', 'text');
    setDraft('s1', '');
    expect(useChatStore.getState().drafts).toEqual({});
  });

  it('clearDraft drops one session (e.g. when it is deleted)', () => {
    const { setDraft, clearDraft } = useChatStore.getState();
    setDraft('s1', 'a');
    setDraft('s2', 'b');
    clearDraft('s1');
    expect(useChatStore.getState().drafts).toEqual({ s2: 'b' });
  });

  it('persists ONLY the drafts to principal-scoped sessionStorage', () => {
    useChatStore.getState().openSession('s1');
    useChatStore.getState().setDraft('s1', 'survive a reload');
    const stored = JSON.parse(sessionStorage.getItem(STORAGE_KEY) ?? 'null') as {
      state: Record<string, unknown>;
    };
    expect(stored.state).toEqual({ drafts: { s1: 'survive a reload' } });
  });

  it('rehydrates drafts from sessionStorage (reload)', async () => {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ state: { drafts: { s9: 'from before the reload' } }, version: 0 }),
    );
    await useChatStore.persist.rehydrate();
    expect(useChatStore.getState().drafts).toEqual({ s9: 'from before the reload' });
  });

  it('a logout wipes drafts from memory and storage', () => {
    act(() => setAccessToken('jwt-a', 'login'));
    renderWithQuery(<div>lifecycle harness</div>);
    useChatStore.getState().setDraft('s1', 'private thought');

    act(() => clearAccessToken());

    expect(useChatStore.getState().drafts).toEqual({});
    expect(sessionStorage.getItem(STORAGE_KEY)).toBeNull();
  });

  it('signing in as another principal wipes the previous drafts', () => {
    act(() => setAccessToken('jwt-a', 'login'));
    renderWithQuery(<div>lifecycle harness</div>);
    useChatStore.getState().setDraft('s1', 'persona A draft');

    act(() => setAccessToken('jwt-b', 'login'));

    expect(useChatStore.getState().drafts).toEqual({});
  });

  it('logout clears activeSessionId and all per-user chat state before the next user signs in (#903)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(null, { status: 204 }));
    act(() => setAccessToken('jwt-a', 'login'));
    renderWithQuery(<div>lifecycle harness</div>);
    act(() => {
      const chat = useChatStore.getState();
      chat.openSession('user-a-session');
      chat.startStream('user-a-stream');
      chat.setPendingModel('frontier/opus');
      chat.openViewer({
        kind: 'web',
        id: 'cit-1',
        handle: 'W1',
        url: 'https://example.test/a',
        webTitle: 'User A source',
        snippet: 'confidential',
      });
      chat.setDraft('user-a-session', 'user A unsent text');
    });

    await act(async () => {
      await logout();
    });

    expect(useChatStore.getState()).toMatchObject({
      activeSessionId: null,
      activeStreamId: null,
      pendingModel: null,
      viewer: null,
      panel: null,
      drafts: {},
    });
    expect(sessionStorage.getItem(STORAGE_KEY)).toBeNull();

    act(() => setAccessToken('jwt-b', 'login'));

    expect(useChatStore.getState().activeSessionId).toBeNull();
    expect(useChatStore.getState().drafts).toEqual({});
    expect(sessionStorage.getItem(STORAGE_KEY)).toBeNull();
  });

  it('ignores any injected activeSessionId in persisted sessionStorage on rehydrate (#903)', async () => {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        state: { activeSessionId: 'user-a-session', drafts: { s9: 'kept draft' } },
        version: 0,
      }),
    );

    await useChatStore.persist.rehydrate();

    expect(useChatStore.getState().activeSessionId).toBeNull();
    expect(useChatStore.getState().drafts).toEqual({ s9: 'kept draft' });
  });
});

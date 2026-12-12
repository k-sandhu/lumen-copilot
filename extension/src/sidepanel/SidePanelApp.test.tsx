import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { ChatStreamCallbacks } from '../shared/apiClient';
import { deriveServerConfig } from '../shared/origin';
import type { ExtensionStateSnapshot, PendingSidePanelAction } from '../shared/types';
import type { SidePanelBridge } from './bridge';
import { SidePanelApp } from './SidePanelApp';

function makeAuthState(overrides?: Partial<ExtensionStateSnapshot>): ExtensionStateSnapshot {
  return {
    serverConfig: deriveServerConfig('https://lumen.acme.com'),
    policy: {
      pageContextCaptureAllowed: true,
      pageContextDisabledReason: null,
      lockedServerOrigin: null,
      allowLocalDevAllowed: true,
    },
    authenticated: true,
    user: {
      id: 'u-1',
      email: 'alice@acme.com',
      tenant_id: 't-1',
      tenant_name: 'Acme Corp',
      roles: ['member'],
      created_at: '2026-01-01T00:00:00Z',
    },
    deviceId: 'ext-dev-123',
    accessToken: 'jwt-abc',
    expiresAtMs: Date.now() + 600_000,
    ...overrides,
  };
}

function makeMockBridge(
  initialState: ExtensionStateSnapshot,
  pendingAction: PendingSidePanelAction | null = null,
) {
  let state = initialState;
  const openExternalUrl = vi.fn();
  const cancelStream = vi.fn(async () => ({
    stream_id: 'stream-1',
    status: 'cancelled' as const,
    terminal: {},
  }));
  const sendMessage = vi.fn(async (_cfg, sessionId: string, content: string) => ({
    message: {
      id: 'm-user-1',
      session_id: sessionId,
      role: 'user' as const,
      content,
      created_at: '2026-12-12T00:00:00Z',
    },
    stream_id: 'stream-1',
  }));
  const subscribeToChatStream = vi.fn(
    async (_cfg, _streamId: string, callbacks: ChatStreamCallbacks) => {
      callbacks.onStart?.({ model: 'claude' });
      callbacks.onDelta?.('Per the Q4 runbook, escalate within 15 minutes [S1].');
      callbacks.onCitation?.({
        id: 'cit-1',
        handle: 'S1',
        documentId: '11111111-1111-1111-1111-111111111111',
        documentName: 'Sev-1 Runbook.md',
        chunkId: 'ch-1',
        snippet: 'Escalate within 15 minutes.',
        charStart: 0,
        charEnd: 27,
      });
      callbacks.onWebCitation?.({
        id: 'wcit-1',
        handle: 'W1',
        url: 'https://status.acme.com/incidents',
        title: 'Acme Status Page',
        snippet: 'Live incident dashboard',
      });
      callbacks.onDone?.({});
      return { close: vi.fn() };
    },
  );

  const bridge: SidePanelBridge = {
    getState: vi.fn(async () => state),
    setServer: vi.fn(async (origin, allowLocalDev) => {
      state = {
        ...state,
        serverConfig: deriveServerConfig(origin, { allowLocalDev }),
      };
      return state;
    }),
    probeHealth: vi.fn(async () => ({ ok: true, status: 200 })),
    startPkceLogin: vi.fn(async () => {
      state = makeAuthState();
      return state;
    }),
    loginWithPassword: vi.fn(async () => {
      state = makeAuthState();
      return state;
    }),
    signOut: vi.fn(async () => {
      state = { ...state, authenticated: false, user: null, accessToken: null };
      return state;
    }),
    clearLocalState: vi.fn(async () => {
      state = {
        ...state,
        serverConfig: null,
        authenticated: false,
        user: null,
        accessToken: null,
      };
      return state;
    }),
    extractActivePage: vi.fn(async () => ({
      title: 'Incident Ticket #42',
      url: 'https://jira.acme.com/browse/INC-42',
      host: 'jira.acme.com',
      selectedText: 'Database latency spiked',
      text: 'P1 alert triggered at 14:00 UTC on primary cluster.',
      charCount: 74,
      truncated: false,
      redactedCount: 0,
      capturedAt: '2026-12-12T00:00:00Z',
    })),
    consumePendingAction: vi.fn(async () => pendingAction),
    search: vi.fn(async () => ({
      query: 'runbook',
      hidden_count: 3,
      direct_answer: {
        text: 'Sev-1 incidents require paging on-call within 15 minutes.',
        citations: [{ result_id: '22222222-2222-2222-2222-222222222222' }],
      },
      results: [
        {
          id: '22222222-2222-2222-2222-222222222222',
          document_id: '22222222-2222-2222-2222-222222222222',
          title: 'On-Call Runbook',
          snippet: 'Follow the runbook to escalate P1 incidents.',
          match_spans: [{ start: 11, end: 18 }],
          why_matched: 'lexical + semantic',
          source: 'confluence',
          type: 'wiki',
          permission: 'workspace',
          last_indexed: '2026-12-12T00:00:00Z',
          score: 0.94,
        },
        {
          id: '33333333-3333-3333-3333-333333333333',
          document_id: '33333333-3333-3333-3333-333333333333',
          title: 'Incident Postmortem Template',
          snippet: 'Standard postmortem checklist for engineering.',
          match_spans: [],
          why_matched: 'semantic',
          source: 'drive',
          type: 'doc',
          permission: 'team',
          last_indexed: '2026-12-12T00:00:00Z',
          score: 0.81,
        },
      ],
    })),
    createChatSession: vi.fn(async () => ({
      id: 'sess-1',
      title: 'Incident help',
      model: 'claude',
      owner_id: 'u-1',
      message_count: 0,
      created_at: '2026-12-12T00:00:00Z',
      updated_at: '2026-12-12T00:00:00Z',
    })),
    sendMessage,
    cancelStream,
    subscribeToChatStream,
    openExternalUrl,
  };

  return { bridge, sendMessage, openExternalUrl };
}

describe('SidePanelApp', () => {
  it('supports opt-in active-page context, streams cited answers, and opens clickable citations', async () => {
    const user = userEvent.setup();
    const { bridge, sendMessage, openExternalUrl } = makeMockBridge(makeAuthState());

    render(<SidePanelApp bridge={bridge} />);

    const checkbox = await screen.findByLabelText(/include current page context/i);
    expect(checkbox).not.toBeChecked();

    await user.click(checkbox);
    await waitFor(() => {
      expect(screen.getByText(/jira\.acme\.com/i)).toBeInTheDocument();
    });

    const input = screen.getByLabelText(/question/i);
    await user.type(input, 'What is our escalation SLA?');
    await user.click(screen.getByRole('button', { name: /ask lumen/i }));

    await waitFor(() => {
      expect(
        screen.getByText(/Per the Q4 runbook, escalate within 15 minutes/i),
      ).toBeInTheDocument();
    });

    // Verify wire prompt clearly labels ephemeral page context
    const sentContent = sendMessage.mock.calls[0]?.[2];
    expect(sentContent).toContain('[Ephemeral Active Page Context');
    expect(sentContent).toContain('Incident Ticket #42');
    expect(sentContent).toContain('User question: What is our escalation SLA?');

    // Click corpus citation S1 and web citation W1
    await user.click(screen.getByRole('button', { name: /Sev-1 Runbook\.md/i }));
    expect(openExternalUrl).toHaveBeenCalledWith(
      'https://lumen.acme.com/documents/11111111-1111-1111-1111-111111111111',
    );

    await user.click(screen.getByRole('button', { name: /Acme Status Page/i }));
    expect(openExternalUrl).toHaveBeenCalledWith('https://status.acme.com/incidents');
  });

  it('locks active-page capture off when disabled by tenant/enterprise policy', async () => {
    const { bridge } = makeMockBridge(
      makeAuthState({
        policy: {
          pageContextCaptureAllowed: false,
          pageContextDisabledReason: 'Disabled by tenant administrator policy.',
          lockedServerOrigin: null,
          allowLocalDevAllowed: false,
        },
      }),
    );

    render(<SidePanelApp bridge={bridge} />);

    const checkbox = await screen.findByLabelText(/include current page context/i);
    expect(checkbox).toBeDisabled();
    expect(checkbox).not.toBeChecked();
    expect(screen.getByText(/Disabled by tenant administrator policy/i)).toBeInTheDocument();
  });

  it('runs Quick Search with direct answer, hidden_count disclosure, and keyboard navigation', async () => {
    const user = userEvent.setup();
    const { bridge, openExternalUrl } = makeMockBridge(makeAuthState());

    render(<SidePanelApp bridge={bridge} />);

    const searchTab = await screen.findByRole('tab', { name: /quick search/i });
    await user.click(searchTab);

    const searchBox = screen.getByLabelText(/search enterprise corpus/i);
    await user.type(searchBox, 'runbook{Enter}');

    await waitFor(() => {
      expect(screen.getByText(/Cited direct answer/i)).toBeInTheDocument();
    });

    expect(screen.getByText(/3 restricted withheld/i)).toBeInTheDocument();
    expect(screen.getByText('confluence')).toBeInTheDocument();

    const options = screen.getAllByRole('option');
    expect(options[0]).toHaveAttribute('aria-selected', 'true');

    await user.keyboard('{ArrowDown}');
    expect(options[1]).toHaveAttribute('aria-selected', 'true');

    await user.click(options[1]!);
    expect(openExternalUrl).toHaveBeenCalledWith(
      'https://lumen.acme.com/documents/33333333-3333-3333-3333-333333333333',
    );
  });

  it('opens Settings when unauthenticated and supports server config + PKCE sign-in + sign-out', async () => {
    const user = userEvent.setup();
    const { bridge } = makeMockBridge(
      makeAuthState({
        serverConfig: null,
        authenticated: false,
        user: null,
        accessToken: null,
      }),
    );

    render(<SidePanelApp bridge={bridge} />);

    const serverInput = await screen.findByLabelText(/server origin/i);
    await user.type(serverInput, 'https://lumen.acme.com');
    await user.click(screen.getByRole('button', { name: /save server/i }));

    await waitFor(() => {
      expect(screen.getByText(/Connected server set to https:\/\/lumen\.acme\.com/i)).toBeInTheDocument();
    });

    await user.click(screen.getByRole('button', { name: /sign in with browser \(pkce\)/i }));
    await waitFor(() => {
      expect(screen.getByText('alice@acme.com')).toBeInTheDocument();
    });

    await user.click(screen.getByRole('button', { name: /^sign out$/i }));
    await waitFor(() => {
      expect(screen.getByText(/Signed out and revoked extension tokens/i)).toBeInTheDocument();
    });
  });

  it('consumes pending context-menu action on boot into Ask tab', async () => {
    const { bridge } = makeMockBridge(makeAuthState(), {
      kind: 'ask-selection',
      prompt: 'Explain SOC2 retention clause',
      includePageContext: true,
      createdAt: '2026-12-12T00:00:00Z',
    });

    render(<SidePanelApp bridge={bridge} />);

    const textarea = await screen.findByLabelText(/question/i);
    await waitFor(() => {
      expect(textarea).toHaveValue('Explain SOC2 retention clause');
    });
  });
});

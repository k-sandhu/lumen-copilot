/**
 * AssistantEditor (#212, AC-1/AC-3/AC-5) — the builder form across its states:
 *   • edit-mode LOADING skeleton while the head resolves;
 *   • a 404 on load → an error state (no crash), 401 → re-auth message (AC-5);
 *   • an actionable ERROR + retry for a transient load failure;
 *   • SUCCESS: the form hydrated from the head, Publish DISABLED until owner +
 *     distinct backup owner are set, then enabled;
 *   • a 422 on publish surfaced INLINE (INV-8), not swallowed.
 *
 * Rendered against a mocked fetch routed by URL so a contract match is an
 * integration match (ADR-0006 Phase 1).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, within, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { renderWithQuery } from '@/test/renderWithQuery';
import { setAccessToken, clearAccessToken } from '@/api';
import type {
  Assistant,
  AssistantVersion,
  AssistantVersionConfig,
  Member,
  ToolCatalogEntry,
} from '@/api';
import { AssistantEditor } from './AssistantEditor';

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}
function problem(
  status: number,
  title: string,
  errors?: { field: string; message: string }[],
): Response {
  return new Response(JSON.stringify({ type: 'about:blank', title, status, errors }), {
    status,
    headers: { 'Content-Type': 'application/problem+json' },
  });
}

function makeAssistant(overrides: Partial<Assistant> = {}): Assistant {
  return {
    id: 'a1',
    name: 'Benefits helper',
    description: 'Answers HR questions',
    instructions: 'Be concise.',
    model: null,
    knowledgeScope: { collectionIds: [], sourceIds: [], modes: ['company'] },
    toolAllowlist: ['search_text'],
    autonomyLevel: 'suggest',
    effectiveAutonomy: 'suggest',
    owner: '',
    backupOwner: null,
    status: 'draft',
    certificationState: 'none',
    featured: false,
    version: null,
    created_at: '2026-07-01T00:00:00Z',
    updated_at: '2026-07-01T00:00:00Z',
    ...overrides,
  };
}

const members: Member[] = [
  { id: 'u1', email: 'ada@acme.com', role: ['member'], email_attested_at: null },
  { id: 'u2', email: 'grace@acme.com', role: ['admin'], email_attested_at: null },
];
const currentAdmin = {
  id: 'u2',
  tenant_id: 'tenant-fixture',
  tenant_name: 'Fixture',
  email: 'grace@acme.com',
  roles: ['admin'],
  created_at: '2026-07-01T00:00:00Z',
};

/**
 * The tool catalogue GET /tools serves the allow-list picker (#505). `run_python` is
 * the T2, side-effecting entry that used to be unreachable from the builder.
 */
const toolCatalog: ToolCatalogEntry[] = [
  {
    tool_name: 'search_text',
    description: 'Keyword search across permitted sources.',
    risk_tier: 'T0',
    read_only: true,
    enabled: true,
    requires_approval: false,
  },
  {
    tool_name: 'run_python',
    description: 'Write and run Python in an isolated sandbox.',
    risk_tier: 'T2',
    read_only: false,
    enabled: true,
    requires_approval: true,
  },
];

/**
 * Route the mocked fetch by URL. `assistant` seeds GET /assistants/{id}; the
 * collections/sources/members reads return their (possibly empty) lists.
 */
function mockRoutes(opts: {
  assistant?: Assistant | 'error-404' | 'error-500' | 'error-401';
  onPublish?: () => Response;
  onPatch?: () => Response;
  /** Version-history items served by GET /versions; re-read each call so a publish
   *  can grow the list (a function is invoked per request). */
  versions?: () => unknown[];
}) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
    const url = String(input);
    const method = init?.method ?? 'GET';

    if (url.includes('/assistants/a1/publish') && method === 'POST') {
      return Promise.resolve(opts.onPublish ? opts.onPublish() : json(makeAssistant(), 200));
    }
    if (url.includes('/assistants/a1/versions') && method === 'GET') {
      return Promise.resolve(
        json({ items: opts.versions ? opts.versions() : [], next_cursor: null }),
      );
    }
    if (url.match(/\/assistants\/a1$/) && method === 'PATCH') {
      return Promise.resolve(opts.onPatch ? opts.onPatch() : json(makeAssistant(), 200));
    }
    if (url.match(/\/assistants\/a1$/) && method === 'GET') {
      const a = opts.assistant;
      if (a === 'error-404') return Promise.resolve(problem(404, 'Not Found'));
      if (a === 'error-401') return Promise.resolve(problem(401, 'Unauthorized'));
      if (a === 'error-500') return Promise.resolve(problem(500, 'Server Error'));
      return Promise.resolve(json(a ?? makeAssistant()));
    }
    if (url.includes('/tools')) return Promise.resolve(json({ items: toolCatalog }));
    if (url.includes('/auth/me')) return Promise.resolve(json(currentAdmin));
    if (url.includes('/admin/members'))
      return Promise.resolve(json({ items: members, next_cursor: null }));
    if (url.includes('/models')) return Promise.resolve(json({ items: [] }));
    if (url.includes('/collections'))
      return Promise.resolve(json({ items: [], next_cursor: null }));
    if (url.includes('/sources')) return Promise.resolve(json({ items: [], next_cursor: null }));
    return Promise.resolve(json({ items: [], next_cursor: null }));
  });
}

function makeVersion(version: number) {
  return {
    id: `v-${version}`,
    assistant_id: 'a1',
    version,
    config: {
      name: 'Benefits helper',
      description: null,
      instructions: null,
      model: null,
      knowledgeScope: { collectionIds: [], sourceIds: [], modes: ['company'] },
      toolAllowlist: ['search_text'],
      autonomyLevel: 'suggest',
    },
    author: 'u1',
    notes: `Release ${version}`,
    diff_summary: null,
    created_at: '2026-07-01T00:00:00Z',
  };
}

function renderEditor(assistantId: string | null) {
  return renderWithQuery(
    <MemoryRouter initialEntries={[assistantId ? `/assistants/${assistantId}` : '/assistants/new']}>
      <AssistantEditor assistantId={assistantId} />
    </MemoryRouter>,
  );
}

beforeEach(() => setAccessToken('jwt'));
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('AssistantEditor — load states (AC-3/AC-5)', () => {
  it('shows a LOADING skeleton while the head resolves', async () => {
    let resolve!: (r: Response) => void;
    vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
      if (String(input).match(/\/assistants\/a1$/)) {
        return new Promise<Response>((r) => {
          resolve = r;
        });
      }
      return Promise.resolve(json({ items: [], next_cursor: null }));
    });
    renderEditor('a1');
    expect(await screen.findByText(/loading assistant/i)).toBeInTheDocument();
    resolve(json(makeAssistant()));
    expect(await screen.findByRole('heading', { name: /edit assistant/i })).toBeInTheDocument();
  });

  it('renders an error state (not a crash) for a 404 on load (AC-5)', async () => {
    mockRoutes({ assistant: 'error-404' });
    renderEditor('a1');
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/doesn’t exist, or you don’t have access/i);
    // A 404 is not retryable.
    expect(within(alert).queryByRole('button', { name: /retry/i })).not.toBeInTheDocument();
  });

  it('offers a retry on a transient load failure', async () => {
    mockRoutes({ assistant: 'error-500' });
    renderEditor('a1');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByRole('button', { name: /retry/i })).toBeInTheDocument();
  });
});

describe('AssistantEditor — new mode', () => {
  it('renders the New form and hides Publish (owner set only after save)', async () => {
    mockRoutes({});
    renderEditor(null);
    expect(await screen.findByRole('heading', { name: /new assistant/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /save draft/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /publish/i })).not.toBeInTheDocument();
    const spaces = screen.getByRole('group', { name: 'Spaces' });
    expect(await within(spaces).findByText(/no spaces yet/i)).toBeInTheDocument();
    expect(screen.getByRole('group', { name: 'Sources' })).toBeInTheDocument();
  });

  it('shows an inline name error when saving without a name (INV-8 client guard)', async () => {
    mockRoutes({});
    const user = userEvent.setup();
    renderEditor(null);
    await screen.findByRole('heading', { name: /new assistant/i });
    await user.click(screen.getByRole('button', { name: /save draft/i }));
    expect(await screen.findByText(/give your assistant a name/i)).toBeInTheDocument();
  });
});

describe('AssistantEditor — granting run_python (#505)', () => {
  it('ticks run_python in the picker and PATCHes it into the allow-list', async () => {
    let patchBody: unknown = null;
    vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url.match(/\/assistants\/a1$/) && method === 'PATCH') {
        patchBody = JSON.parse(String(init?.body));
        return Promise.resolve(
          json(makeAssistant({ toolAllowlist: ['search_text', 'run_python'] })),
        );
      }
      if (url.match(/\/assistants\/a1$/) && method === 'GET') {
        return Promise.resolve(json(makeAssistant()));
      }
      if (url.includes('/tools')) return Promise.resolve(json({ items: toolCatalog }));
      if (url.includes('/auth/me')) return Promise.resolve(json(currentAdmin));
      if (url.includes('/admin/members'))
        return Promise.resolve(json({ items: members, next_cursor: null }));
      return Promise.resolve(json({ items: [], next_cursor: null }));
    });

    const user = userEvent.setup();
    renderEditor('a1');

    // The T2 tool is offered by the picker at all — the #505 regression.
    const box = await screen.findByRole('checkbox', { name: /run python/i });
    expect(box).toBeEnabled();
    await user.click(box);
    await user.click(screen.getByRole('button', { name: /^save$/i }));

    await waitFor(() => expect(patchBody).not.toBeNull());
    expect((patchBody as { toolAllowlist: string[] }).toolAllowlist).toEqual([
      'search_text',
      'run_python',
    ]);
  });

  it('shows a tenant-disabled tool as unavailable instead of a silent no-op', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
      const url = String(input);
      if (url.match(/\/assistants\/a1$/)) return Promise.resolve(json(makeAssistant()));
      if (url.includes('/tools')) {
        return Promise.resolve(
          json({
            items: [toolCatalog[0], { ...toolCatalog[1], enabled: false }],
          }),
        );
      }
      return Promise.resolve(json({ items: [], next_cursor: null }));
    });

    renderEditor('a1');
    const box = await screen.findByRole('checkbox', { name: /run python/i });
    expect(box).toBeDisabled();
    expect(screen.getByText(/an admin has turned this tool off/i)).toBeInTheDocument();
  });
});

describe('AssistantEditor — publish gating (AC-1, ADR-0011 §4)', () => {
  it('DISABLES Publish until an owner and a distinct backup owner are set', async () => {
    mockRoutes({ assistant: makeAssistant({ owner: '', backupOwner: null }) });
    const user = userEvent.setup();
    renderEditor('a1');

    const publishBtn = await screen.findByRole('button', { name: /publish/i });
    expect(publishBtn).toBeDisabled();

    // Set owner then a distinct backup → Publish enables. (The pickers resolve
    // once the member roster loads.)
    const ownerSelect = await screen.findByLabelText('Owner');
    await user.selectOptions(ownerSelect, 'u1');
    expect(publishBtn).toBeDisabled(); // backup still missing

    const backupSelect = screen.getByLabelText('Backup owner');
    await user.selectOptions(backupSelect, 'u2');
    await waitFor(() => expect(publishBtn).toBeEnabled());
  });

  it('surfaces a 422 from publish INLINE (missing backup owner, INV-8)', async () => {
    mockRoutes({
      assistant: makeAssistant({ owner: 'u1', backupOwner: 'u2' }),
      onPublish: () => problem(422, 'A backup owner is required before publishing.'),
    });
    const user = userEvent.setup();
    renderEditor('a1');

    const publishBtn = await screen.findByRole('button', { name: /publish/i });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    await user.click(publishBtn);

    expect(await screen.findByText(/backup owner is required/i)).toBeInTheDocument();
  });
});

describe('AssistantEditor — publish surfaces the new version (#214, E6-7)', () => {
  it('shows the version history and adds the newly-frozen version after publish', async () => {
    // The history starts with v1; a successful publish appends v2, and the
    // panel invalidation refetches so v2 appears.
    const versions = [makeVersion(1)];
    mockRoutes({
      assistant: makeAssistant({ owner: 'u1', backupOwner: 'u2', version: 1 }),
      versions: () => versions,
      onPublish: () => {
        versions.unshift(makeVersion(2));
        return json(makeVersion(2), 200);
      },
    });
    const user = userEvent.setup();
    renderEditor('a1');

    // The version-history panel renders the existing version.
    expect(await screen.findByText('Version 1')).toBeInTheDocument();

    const publishBtn = await screen.findByRole('button', { name: /publish/i });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    await user.click(publishBtn);

    // After publish the panel refetches and the new version appears.
    expect(await screen.findByText('Version 2')).toBeInTheDocument();
  });
});

describe('AssistantEditor — cross-tab save conflicts (#920)', () => {
  it.each([
    { action: /^save$/i, recovery: /keep my edits/i, instructions: 'My edit' },
    { action: /^publish$/i, recovery: /load the latest version/i, instructions: 'Be concise.' },
  ])('recovers from a stale PATCH before $action', async ({ action, recovery, instructions }) => {
    const initial = makeAssistant({ owner: 'u1', backupOwner: 'u2' });
    const latest = {
      ...initial,
      name: 'Updated in another tab',
      updated_at: '2026-07-01T00:00:00.000001Z',
    };
    const patches: unknown[] = [];
    const publish = vi.fn();
    const routes = mockRoutes({ assistant: initial }).getMockImplementation()!;
    vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith('/assistants/a1') && init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body)) as Partial<Assistant>;
        patches.push(body);
        return Promise.resolve(
          patches.length === 1
            ? new Response(
                JSON.stringify({
                  type: 'about:blank',
                  title: 'Conflict',
                  status: 409,
                  code: 'assistant_head_conflict',
                }),
                { status: 409, headers: { 'Content-Type': 'application/problem+json' } },
              )
            : json({ ...latest, ...body }),
        );
      }
      if (url.endsWith('/assistants/a1') && patches.length > 0) {
        return Promise.resolve(json(latest));
      }
      if (url.endsWith('/assistants/a1/publish')) publish();
      return routes(input, init);
    });

    const user = userEvent.setup();
    renderEditor('a1');
    const field = await screen.findByLabelText('Instructions');
    await user.clear(field);
    await user.type(field, 'My edit');
    await user.click(screen.getByRole('button', { name: action }));
    const conflict = await screen.findByRole('alert', { name: /changed on the server/i });
    expect(conflict).toHaveTextContent(/updated in another tab.*reload/i);
    expect(patches[0]).toMatchObject({ expectedUpdatedAt: initial.updated_at });
    expect(field).toHaveValue('My edit');
    expect(screen.getByRole('button', { name: /^save$/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /^publish$/i })).toBeDisabled();
    expect(publish).not.toHaveBeenCalled();

    await user.click(within(conflict).getByRole('button', { name: recovery }));
    await waitFor(() => expect(screen.getByLabelText(/^name/i)).toHaveValue(latest.name));
    expect(field).toHaveValue(instructions);
    const save = screen.getByRole('button', { name: /^save$/i });
    expect(save).toBeEnabled();
    expect(patches).toHaveLength(1);
    await user.click(save);
    await waitFor(() => expect(patches).toHaveLength(2));
    expect(patches[1]).toMatchObject({
      expectedUpdatedAt: latest.updated_at,
      name: latest.name,
      instructions,
    });
  });
});

/**
 * #587 — a rollback re-applies an older version's config to the head (v1 → v2 →
 * rollback = v3 copying v1). The editor must reflect the new head in its form.
 */
describe('AssistantEditor — rollback re-syncs the form (#587)', () => {
  const v1Config: AssistantVersionConfig = {
    name: 'Benefits helper',
    description: 'Answers HR questions',
    instructions: 'Instructions A (v1).',
    model: null,
    knowledgeScope: { collectionIds: [], sourceIds: [], modes: ['company'] },
    toolAllowlist: ['search_text'],
    autonomyLevel: 'suggest',
  };

  /**
   * A tiny stateful server: GET serves the current head; POST /rollback swaps the
   * head to v1's config (as the service's `_apply_config_to_head` does) and
   * appends v3; PATCH records the body and echoes it back as the head.
   */
  function rollbackServer(opts: { holdDetailAfterRollback?: boolean } = {}) {
    let head = makeAssistant({
      owner: 'u1',
      backupOwner: 'u2',
      status: 'published',
      version: 2,
      instructions: 'Instructions B (v2).',
      autonomyLevel: 'draft',
      updated_at: '2026-07-02T00:00:00Z',
    });
    const versions: AssistantVersion[] = [
      {
        ...makeVersion(2),
        config: { ...v1Config, instructions: 'Instructions B (v2).', autonomyLevel: 'draft' },
      },
      { ...makeVersion(1), config: v1Config },
    ];
    const patches: Record<string, unknown>[] = [];
    let rolledBack = false;
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url.includes('/assistants/a1/rollback') && method === 'POST') {
        rolledBack = true;
        head = {
          ...head,
          instructions: v1Config.instructions,
          autonomyLevel: 'suggest',
          version: 3,
          updated_at: '2026-07-03T00:00:00Z',
        };
        const v3: AssistantVersion = {
          ...makeVersion(3),
          config: v1Config,
          diff_summary: 'rollback to v1',
        };
        versions.unshift(v3);
        return Promise.resolve(json(v3));
      }
      if (url.includes('/assistants/a1/versions') && method === 'GET') {
        return Promise.resolve(json({ items: versions, next_cursor: null }));
      }
      if (url.match(/\/assistants\/a1$/) && method === 'PATCH') {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        patches.push(body);
        head = { ...head, ...(body as Partial<Assistant>) };
        return Promise.resolve(json(head));
      }
      if (url.match(/\/assistants\/a1$/) && method === 'GET') {
        return Promise.resolve(json(head));
      }
      if (url.includes('/tools')) return Promise.resolve(json({ items: toolCatalog }));
      if (url.includes('/auth/me')) return Promise.resolve(json(currentAdmin));
      if (url.includes('/admin/members'))
        return Promise.resolve(json({ items: members, next_cursor: null }));
      return Promise.resolve(json({ items: [], next_cursor: null }));
    });
    return { spy, patches, isRolledBack: () => rolledBack, opts };
  }

  async function rollBackToV1(user: ReturnType<typeof userEvent.setup>) {
    await user.click(await screen.findByRole('button', { name: /roll back to v1/i }));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: /roll back to v1/i }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
  }

  it('shows the rolled-back instructions + autonomy in the editor after rollback', async () => {
    rollbackServer();
    const user = userEvent.setup();
    renderEditor('a1');

    const instructions = await screen.findByLabelText('Instructions');
    expect(instructions).toHaveValue('Instructions B (v2).');
    expect(screen.getByLabelText('Autonomy')).toHaveValue('draft');

    await rollBackToV1(user);

    await waitFor(() =>
      expect(screen.getByLabelText('Instructions')).toHaveValue('Instructions A (v1).'),
    );
    expect(screen.getByLabelText('Autonomy')).toHaveValue('suggest');
    // The change is announced (polite live region), not silent.
    expect(screen.getByText(/now shows the latest saved configuration \(v3\)/i)).toHaveAttribute(
      'role',
      'status',
    );
  });

  it('a Save after rollback submits the rolled-back head, never the stale v2 values', async () => {
    const server = rollbackServer();
    const user = userEvent.setup();
    renderEditor('a1');
    await screen.findByLabelText('Instructions');

    await rollBackToV1(user);
    await waitFor(() =>
      expect(screen.getByLabelText('Instructions')).toHaveValue('Instructions A (v1).'),
    );

    await user.click(screen.getByRole('button', { name: /^save$/i }));
    await waitFor(() => expect(server.patches).toHaveLength(1));
    expect(server.patches[0]).toMatchObject({
      instructions: 'Instructions A (v1).',
      autonomyLevel: 'suggest',
    });
  });

  it('with unsaved local edits, asks explicitly instead of silently resetting or saving', async () => {
    const server = rollbackServer();
    const user = userEvent.setup();
    renderEditor('a1');
    const instructions = await screen.findByLabelText('Instructions');

    await user.clear(instructions);
    await user.type(instructions, 'My unsaved edit.');

    await rollBackToV1(user);

    // The conflict is explicit; the local edit is NOT silently discarded…
    const conflict = await screen.findByRole('alert', { name: /changed on the server/i });
    expect(screen.getByLabelText('Instructions')).toHaveValue('My unsaved edit.');
    // …and Save/Publish are blocked until the user chooses.
    expect(screen.getByRole('button', { name: /^save$/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /publish/i })).toBeDisabled();

    await user.click(within(conflict).getByRole('button', { name: /load the latest version/i }));
    expect(screen.getByLabelText('Instructions')).toHaveValue('Instructions A (v1).');
    expect(screen.getByLabelText('Autonomy')).toHaveValue('suggest');
    expect(screen.queryByRole('alert', { name: /changed on the server/i })).not.toBeInTheDocument();
    expect(server.patches).toHaveLength(0);
  });

  it('"Keep my edits" keeps the local draft and re-enables an explicit Save', async () => {
    const server = rollbackServer();
    const user = userEvent.setup();
    renderEditor('a1');
    const instructions = await screen.findByLabelText('Instructions');
    await user.clear(instructions);
    await user.type(instructions, 'My unsaved edit.');

    await rollBackToV1(user);
    const conflict = await screen.findByRole('alert', { name: /changed on the server/i });
    await user.click(within(conflict).getByRole('button', { name: /keep my edits/i }));

    expect(screen.getByLabelText('Instructions')).toHaveValue('My unsaved edit.');
    // The untouched autonomy field follows the NEW head, so only the user's own
    // edit is re-applied on top of the rollback — never the stale v2 autonomy.
    expect(screen.getByLabelText('Autonomy')).toHaveValue('suggest');
    const save = screen.getByRole('button', { name: /^save$/i });
    expect(save).toBeEnabled();
    await user.click(save);
    await waitFor(() => expect(server.patches).toHaveLength(1));
    expect(server.patches[0]).toMatchObject({
      instructions: 'My unsaved edit.',
      autonomyLevel: 'suggest',
    });
  });

  it('own Save does not raise a false conflict', async () => {
    const server = rollbackServer();
    const user = userEvent.setup();
    renderEditor('a1');
    const instructions = await screen.findByLabelText('Instructions');
    await user.clear(instructions);
    await user.type(instructions, 'Edited and saved.  ');
    await user.click(screen.getByRole('button', { name: /^save$/i }));
    await waitFor(() => expect(server.patches).toHaveLength(1));
    expect(await screen.findByText('Saved.')).toBeInTheDocument();
    expect(screen.queryByRole('alert', { name: /changed on the server/i })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^save$/i })).toBeEnabled();
  });
});

describe('AssistantEditor — delete workflow (#601)', () => {
  it('offers the owner a Delete for a never-published draft and returns to the library', async () => {
    let deletes = 0;
    vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url.includes('/auth/me')) {
        return Promise.resolve(
          json({
            id: 'u1',
            email: 'ada@acme.com',
            tenant_id: 't1',
            tenant_name: 'Acme',
            roles: ['member'],
            created_at: '2026-07-01T00:00:00Z',
          }),
        );
      }
      if (url.match(/\/assistants\/a1$/) && method === 'DELETE') {
        deletes += 1;
        return Promise.resolve(new Response(null, { status: 204 }));
      }
      if (url.match(/\/assistants\/a1$/) && method === 'GET') {
        return Promise.resolve(json(makeAssistant({ owner: 'u1' })));
      }
      return Promise.resolve(json({ items: [], next_cursor: null }));
    });
    const user = userEvent.setup();
    renderWithQuery(
      <MemoryRouter initialEntries={['/assistants/a1']}>
        <Routes>
          <Route path="/assistants/a1" element={<AssistantEditor assistantId="a1" />} />
          <Route path="/assistants" element={<h1>Assistant library</h1>} />
        </Routes>
      </MemoryRouter>,
    );

    await user.click(await screen.findByRole('button', { name: /delete draft/i }));
    const dialog = await screen.findByRole('alertdialog', { name: /benefits helper/i });
    await user.click(within(dialog).getByRole('button', { name: /^delete draft$/i }));

    expect(await screen.findByRole('heading', { name: /assistant library/i })).toBeInTheDocument();
    expect(deletes).toBe(1);
  });
});

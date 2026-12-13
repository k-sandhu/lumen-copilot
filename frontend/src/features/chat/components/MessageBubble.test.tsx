/**
 * MessageBubble (AC-2/AC-5 + #89 trust-signal re-skin): assistant content
 * rendered through the sanitized markdown pipeline (never raw); inline citation
 * chips (kit CitationChip) that open the SourceInspector; a per-source
 * FreshnessPill; a model badge; a collapsible RetrievalTrace; and an honest
 * zero-citation notice (no fabricated refs). User input rendered as plain text.
 */
import { describe, it, expect, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MessageBubble } from './MessageBubble';
import type { UiCitation } from '../model/citation';

const CITATION: Extract<UiCitation, { kind: 'document' }> = {
  kind: 'document',
  id: 'c1',
  documentId: 'doc-9',
  documentName: 'Q4 strategy.pdf',
  chunkId: 'k1',
  snippet: 'Revenue grew 12% in Q4.',
  charStart: 100,
  charEnd: 140,
};

/** A citation whose document the reader has since lost access to (#536). */
const REDACTED_CITATION: Extract<UiCitation, { kind: 'document' }> = {
  kind: 'document',
  id: 'c2',
  documentId: 'doc-gone',
  // The server sends these EMPTY — the filename is itself disclosing.
  documentName: '',
  chunkId: 'k2',
  snippet: '',
  charStart: 0,
  charEnd: 40,
  redacted: true,
};

const WEB_CITATION: Extract<UiCitation, { kind: 'web' }> = {
  kind: 'web',
  handle: 'W1',
  id: 'w1',
  url: 'https://example.com',
  webTitle: 'Latest AI regulations',
  snippet: 'The EU AI Act enters into force in stages through 2026.',
};

describe('MessageBubble', () => {
  it('renders assistant markdown (rendered, not raw)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="**bold answer** with a `code` span"
        citations={[]}
        onOpenCitation={() => {}}
      />,
    );
    // The markdown is rendered to elements, not dumped as a raw string.
    expect(screen.getByText('bold answer').tagName).toBe('STRONG');
    expect(screen.getByText('code').tagName).toBe('CODE');
  });

  it('marks a jumped-to message with an accessible highlight (#977)', () => {
    render(
      <MessageBubble
        role="user"
        content="the quarterly budget"
        answerId="m9"
        focusedOrigin
        citations={[]}
        onOpenCitation={vi.fn()}
      />,
    );
    const turn = document.getElementById('chat-answer-m9');
    expect(turn).toHaveAttribute('data-highlighted', 'true');
    expect(turn).toHaveAttribute('aria-current', 'location');
  });

  it('renders clickable citation chips that open the inspector (AC-2)', async () => {
    const onOpen = vi.fn();
    const user = userEvent.setup();
    render(
      <MessageBubble
        role="assistant"
        content="Per the strategy doc, revenue rose."
        citations={[CITATION]}
        onOpenCitation={onOpen}
      />,
    );
    // The kit CitationChip is a real button named "Citation 1: <source>".
    const chip = screen.getByRole('button', { name: /citation 1: Q4 strategy\.pdf/i });
    await user.click(chip);
    // The chip opens the inspector with the citation (and optional source meta).
    expect(onOpen).toHaveBeenCalledWith(CITATION, undefined);
  });

  it('opens the exact corpus citation referenced by an inline [S#] handle', async () => {
    const onOpen = vi.fn();
    const user = userEvent.setup();
    const citation = { ...CITATION, handle: 'S1' };
    render(
      <MessageBubble
        role="assistant"
        content="The claim is supported here [S1]."
        citations={[citation]}
        onOpenCitation={onOpen}
      />,
    );
    await user.click(screen.getByRole('button', { name: 'Citation S1: Q4 strategy.pdf' }));
    expect(onOpen).toHaveBeenCalledWith(citation, undefined);
    expect(
      screen.getByRole('button', { name: /citation 1: Q4 strategy\.pdf/i }),
    ).toBeInTheDocument();
  });

  it('opens an inline [W#] source and keeps it out of the corpus sources strip', async () => {
    const onOpen = vi.fn();
    const user = userEvent.setup();
    const web = {
      kind: 'web' as const,
      id: 'w1',
      handle: 'W1',
      url: 'https://www.example.org/ai/regulations?ref=1',
      webTitle: 'Latest AI regulations',
      snippet: 'The EU AI Act enters into force in stages through 2026.',
    };
    render(
      <MessageBubble
        role="assistant"
        content="The public source says [W1]."
        citations={[web]}
        onOpenCitation={onOpen}
      />,
    );
    await user.click(screen.getByRole('button', { name: 'Citation W1: Latest AI regulations' }));
    expect(onOpen).toHaveBeenCalledWith(web, undefined);
    expect(screen.queryByText('Sources used')).not.toBeInTheDocument();
    expect(screen.getByText('Web sources')).toBeInTheDocument();
  });

  it('shows a FreshnessPill on a cited source when freshness is known (#89)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="Answer."
        citations={[CITATION]}
        sourceMeta={{ 'doc-9': { freshness: '2d ago', stale: false } }}
        onOpenCitation={() => {}}
      />,
    );
    expect(screen.getByText('2d ago')).toBeInTheDocument();
  });

  it('groups multiple passages of one document into a single source card (#248)', () => {
    // Ten citations, all the SAME document → one card, ten numbered passage
    // buttons, the document name shown once (not ten times).
    const many: UiCitation[] = Array.from({ length: 10 }, (_, i) => ({
      ...CITATION,
      id: `c${i + 1}`,
      chunkId: `k${i + 1}`,
      charStart: i * 10,
      charEnd: i * 10 + 5,
    }));
    render(
      <MessageBubble
        role="assistant"
        content="Answer."
        citations={many}
        onOpenCitation={() => {}}
      />,
    );
    const list = screen.getByRole('list');
    expect(within(list).getAllByRole('listitem')).toHaveLength(1); // one document card
    // The document name appears once (the group header), not per passage.
    expect(within(list).getAllByText('Q4 strategy.pdf')).toHaveLength(1);
    // Ten passage buttons, flat-numbered 1..10.
    for (let n = 1; n <= 10; n++) {
      expect(
        within(list).getByRole('button', { name: `Citation ${n}: Q4 strategy.pdf` }),
      ).toBeInTheDocument();
    }
  });

  it('renders one card per document and keeps citation numbers flat across groups (#248)', async () => {
    const onOpen = vi.fn();
    const user = userEvent.setup();
    const docA: Extract<UiCitation, { kind: 'document' }> = {
      ...CITATION,
      id: 'a1',
      documentId: 'A',
      documentName: 'A.pdf',
    };
    const docA2: Extract<UiCitation, { kind: 'document' }> = { ...docA, id: 'a2', chunkId: 'ka2' };
    const docB: Extract<UiCitation, { kind: 'document' }> = {
      ...CITATION,
      id: 'b1',
      documentId: 'B',
      documentName: 'B.pdf',
    };
    render(
      <MessageBubble
        role="assistant"
        content="Answer."
        citations={[docA, docA2, docB]}
        onOpenCitation={onOpen}
      />,
    );
    const list = screen.getByRole('list');
    expect(within(list).getAllByRole('listitem')).toHaveLength(2); // two documents
    // Document B's first (and only) passage is flat #3, not renumbered to #1.
    const third = within(list).getByRole('button', { name: 'Citation 3: B.pdf' });
    await user.click(third);
    expect(onOpen).toHaveBeenCalledWith(docB, undefined);
  });

  it('renders a model badge and a collapsible retrieval trace (#89)', async () => {
    const user = userEvent.setup();
    render(
      <MessageBubble
        role="assistant"
        content="Answer."
        model="anthropic/claude-opus-4.8"
        modelLabel="Claude Opus 4.8"
        citations={[CITATION]}
        traceSummary="Looked at 1 source · 412 passages"
        traceSteps={[{ label: 'Searched sources — 412 passages' }]}
        onOpenCitation={() => {}}
      />,
    );
    expect(screen.getByText('Claude Opus 4.8')).toBeInTheDocument();
    // The trace summary shows; the step is hidden until expanded.
    expect(screen.getByText('Looked at 1 source · 412 passages')).toBeInTheDocument();
    expect(screen.queryByText('Searched sources — 412 passages')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /retrieval/i }));
    expect(screen.getByText('Searched sources — 412 passages')).toBeInTheDocument();
  });

  it('shows an honest zero-citation notice and NO references (AC-5)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="I could not find that in your documents."
        citations={[]}
        showNoCitationsNotice
        onOpenCitation={() => {}}
      />,
    );
    expect(screen.getByText(/no sources were cited/i)).toBeInTheDocument();
    // No "Sources" footer — nothing fabricated.
    expect(screen.queryByText(/^sources$/i)).not.toBeInTheDocument();
  });

  it('renders the answer footer on a settled grounded assistant turn (#120)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="Revenue rose in Q4."
        citations={[CITATION]}
        answeredAt="2d ago"
        onOpenCitation={() => {}}
      />,
    );
    // Permission-checked status (grounded answer), the answer time, and actions.
    expect(screen.getByText(/permission-checked/i)).toBeInTheDocument();
    expect(screen.getByText(/answered 2d ago/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /copy answer/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /mark this answer helpful/i })).toBeInTheDocument();
  });

  it('labels the footer timestamp as the ANSWER time, never source freshness (#120 GUARD)', () => {
    // The message timestamp is when the ANSWER was produced, not when any cited
    // source was indexed — so the footer must say "answered", never "freshest" /
    // "last indexed" (which would fabricate source provenance).
    render(
      <MessageBubble
        role="assistant"
        content="Revenue rose in Q4."
        citations={[CITATION]}
        answeredAt="2d ago"
        onOpenCitation={() => {}}
      />,
    );
    expect(screen.getByText(/answered 2d ago/i)).toBeInTheDocument();
    expect(screen.queryByText(/freshest/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/last indexed/i)).not.toBeInTheDocument();
  });

  it('omits the answer footer while the turn is still streaming (#120)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="Partial answer so f"
        citations={[]}
        streaming
        answeredAt="Just now"
        onOpenCitation={() => {}}
      />,
    );
    expect(screen.queryByRole('button', { name: /copy answer/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/permission-checked/i)).not.toBeInTheDocument();
  });

  it('does not claim "Permission-checked" on an ungrounded answer (#120, honest)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="I could not find that in your documents."
        citations={[]}
        answeredAt="Just now"
        showNoCitationsNotice
        onOpenCitation={() => {}}
      />,
    );
    // The footer still renders (the answer time) but makes no permission claim.
    expect(screen.queryByText(/permission-checked/i)).not.toBeInTheDocument();
    expect(screen.getByText(/answered just now/i)).toBeInTheDocument();
  });

  it('wraps a streaming assistant answer in a polite live region (#163)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="Partial answer so f"
        citations={[]}
        streaming
        onOpenCitation={() => {}}
      />,
    );
    // role="log" + aria-live="polite" so a screen reader hears tokens stream in;
    // non-atomic so it announces deltas, not the whole answer on each token.
    const live = screen.getByRole('log', { name: /assistant answer/i });
    expect(live).toHaveAttribute('aria-live', 'polite');
    expect(live).toHaveAttribute('aria-atomic', 'false');
  });

  it('does NOT keep the live region on a settled turn — answers are not re-announced (#163)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="Revenue rose in Q4."
        citations={[CITATION]}
        answeredAt="2d ago"
        onOpenCitation={() => {}}
      />,
    );
    // Once settled, the live-region attributes are dropped so the finished answer
    // isn't read out a second time when the caret/footer mount.
    expect(screen.queryByRole('log')).not.toBeInTheDocument();
  });

  it('renders user messages as plain text (no markdown interpretation)', () => {
    render(
      <MessageBubble role="user" content="**not bold**" citations={[]} onOpenCitation={() => {}} />,
    );
    // The asterisks are shown literally; there is no <strong>.
    expect(screen.getByText('**not bold**')).toBeInTheDocument();
  });

  it('renders a web citation DISTINCTLY, with host + snippet + a safe link (#221 AC-2)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="Per the latest guidance, the rules phase in through 2026."
        citations={[WEB_CITATION]}
        onOpenCitation={() => {}}
      />,
    );
    // Under a distinct "Web sources" label (not the corpus "Sources used").
    expect(screen.getByText('Web sources')).toBeInTheDocument();
    expect(screen.queryByText('Sources used')).not.toBeInTheDocument();
    // Host is surfaced (www. stripped) and the snippet is shown.
    expect(screen.getByText('example.com')).toBeInTheDocument();
    expect(screen.getByText(/EU AI Act enters into force/i)).toBeInTheDocument();
    // The external link opens in a new tab with rel="noopener noreferrer".
    const link = screen.getByRole('link', { name: /open .* in a new tab/i });
    expect(link).toHaveAttribute('href', WEB_CITATION.url);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('routes a web-citation row click to the inspector (#221)', async () => {
    const onOpen = vi.fn();
    const user = userEvent.setup();
    render(
      <MessageBubble
        role="assistant"
        content="Answer."
        citations={[WEB_CITATION]}
        onOpenCitation={onOpen}
      />,
    );
    await user.click(screen.getByRole('button', { name: /web source: latest ai regulations/i }));
    // Web rows carry no per-document freshness meta, so only the citation is passed.
    expect(onOpen).toHaveBeenCalledWith(WEB_CITATION);
  });

  it('shows the "web sources were used" disclosure ONLY when web was used (#221 AC-1)', () => {
    const { rerender } = render(
      <MessageBubble
        role="assistant"
        content="Answer grounded on a document."
        citations={[CITATION]}
        webUsed={false}
        onOpenCitation={() => {}}
      />,
    );
    // A document-only answer makes no web disclosure.
    expect(screen.queryByText(/web sources were used/i)).not.toBeInTheDocument();

    // A web-using answer discloses it.
    rerender(
      <MessageBubble
        role="assistant"
        content="Answer grounded on the web."
        citations={[WEB_CITATION]}
        webUsed
        onOpenCitation={() => {}}
      />,
    );
    expect(screen.getByText(/web sources were used/i)).toBeInTheDocument();
  });

  it('never renders an outbound link for an unsafe (non-http) web citation URL (#221)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="Answer."
        citations={[{ ...WEB_CITATION, id: 'w-bad', url: 'javascript:alert(1)' }]}
        onOpenCitation={() => {}}
      />,
    );
    // A javascript: URL is not classified as web (no host) → it isn't rendered as
    // a web source at all, and certainly no outbound link is produced.
    expect(screen.getByText('Web sources')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /open .* in a new tab/i })).not.toBeInTheDocument();
  });

  it('shows a revoked source as unavailable instead of dropping it (#536)', async () => {
    const onOpenCitation = vi.fn();
    render(
      <MessageBubble
        role="assistant"
        content="The bands are set."
        citations={[REDACTED_CITATION]}
        onOpenCitation={onOpenCitation}
      />,
    );

    // The row holds its place: the answer really was grounded, and silently
    // dropping the source would make a sourced claim look unsourced.
    expect(screen.getByText('Sources used')).toBeInTheDocument();
    expect(screen.getByText('Source no longer available')).toBeInTheDocument();

    // Nothing about the withheld document leaks through the accessible name.
    const button = screen.getByRole('button', {
      name: 'Citation 1: source no longer available',
    });
    // And the passage does not open — there is nothing behind it to show.
    expect(button).toBeDisabled();
    await userEvent.click(button);
    expect(onOpenCitation).not.toHaveBeenCalled();

    // The access pill must never contradict the redaction (#566): a source the
    // reader can no longer retrieve is "No access", never "You have access".
    const row = screen.getByText('Source no longer available').closest('li');
    expect(row).not.toBeNull();
    const pill = within(row as HTMLElement).getByRole('status');
    expect(pill).toHaveAccessibleName('Permission: No access');
    expect(pill).toHaveClass('lc-perm--denied');
    expect(within(row as HTMLElement).queryByText('You have access')).not.toBeInTheDocument();
  });

  it('keeps "You have access" on a readable source beside a redacted one (#566)', () => {
    render(
      <MessageBubble
        role="assistant"
        content="Mixed sources."
        citations={[CITATION, REDACTED_CITATION]}
        onOpenCitation={() => {}}
      />,
    );
    const readable = screen.getByText('Q4 strategy.pdf').closest('li') as HTMLElement;
    const revoked = screen.getByText('Source no longer available').closest('li') as HTMLElement;
    expect(within(readable).getByRole('status')).toHaveAccessibleName(
      'Permission: You have access',
    );
    expect(within(revoked).getByRole('status')).toHaveAccessibleName('Permission: No access');
    // Exactly one granted pill on the strip — the revoked row adds none.
    expect(screen.getAllByText('You have access')).toHaveLength(1);
  });
});

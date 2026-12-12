import React, { useCallback, useState } from 'react';
import { LumenApiError } from '../../shared/authClient';
import { buildDocumentAppUrl } from '../../shared/origin';
import type {
  ExtensionStateSnapshot,
  MatchSpan,
  SearchResponse,
  SearchResult,
} from '../../shared/types';
import type { SidePanelBridge } from '../bridge';

export interface QuickSearchPanelProps {
  readonly state: ExtensionStateSnapshot;
  readonly bridge: SidePanelBridge;
  readonly onRequireAuth: () => void;
}

function renderHighlightedSnippet(snippet: string, spans: readonly MatchSpan[]): React.ReactNode {
  if (!spans || spans.length === 0) {
    return snippet;
  }
  const sorted = [...spans]
    .filter((s) => s.start >= 0 && s.end > s.start && s.start < snippet.length)
    .sort((a, b) => a.start - b.start);

  const nodes: React.ReactNode[] = [];
  let cursor = 0;

  for (let i = 0; i < sorted.length; i += 1) {
    const span = sorted[i];
    if (!span || span.start < cursor) {
      continue;
    }
    if (span.start > cursor) {
      nodes.push(snippet.slice(cursor, span.start));
    }
    const end = Math.min(span.end, snippet.length);
    nodes.push(<mark key={`${span.start}-${end}-${i}`}>{snippet.slice(span.start, end)}</mark>);
    cursor = end;
  }

  if (cursor < snippet.length) {
    nodes.push(snippet.slice(cursor));
  }
  return nodes;
}

export function QuickSearchPanel({
  state,
  bridge,
  onRequireAuth,
}: QuickSearchPanelProps) {
  const [query, setQuery] = useState('');
  const [sourceFilter, setSourceFilter] = useState('');
  const [response, setResponse] = useState<SearchResponse | null>(null);
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const runSearch = useCallback(
    async (rawQuery: string) => {
      const trimmed = rawQuery.trim();
      if (!trimmed) {
        return;
      }
      if (!state.serverConfig || !state.authenticated) {
        onRequireAuth();
        return;
      }

      setLoading(true);
      setError(null);
      try {
        const res = await bridge.search(state.serverConfig, {
          query: trimmed,
          source: sourceFilter.trim() || undefined,
          limit: 15,
        });
        setResponse(res);
        setSelectedIndex(0);
      } catch (err) {
        if (err instanceof LumenApiError && err.status === 401) {
          onRequireAuth();
        }
        setError(err instanceof Error ? err.message : 'Search failed.');
      } finally {
        setLoading(false);
      }
    },
    [bridge, onRequireAuth, sourceFilter, state.authenticated, state.serverConfig],
  );

  const openResult = useCallback(
    (result: SearchResult) => {
      if (!state.serverConfig) {
        return;
      }
      const targetId = result.document_id ?? result.id;
      const url = buildDocumentAppUrl(state.serverConfig.serverOrigin, targetId);
      if (url) {
        bridge.openExternalUrl(url);
      }
    },
    [bridge, state.serverConfig],
  );

  const handleKeyDown = (e: React.KeyboardEvent) => {
    const items = response?.results ?? [];
    if (items.length === 0) {
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setSelectedIndex((prev) => (prev + 1) % items.length);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setSelectedIndex((prev) => (prev - 1 + items.length) % items.length);
    } else if (e.key === 'Enter' && document.activeElement?.id !== 'lumen-search-input') {
      e.preventDefault();
      const chosen = items[selectedIndex];
      if (chosen) {
        openResult(chosen);
      }
    }
  };

  return (
    <div
      className="sp-panel"
      role="tabpanel"
      id="panel-search"
      aria-labelledby="tab-search"
      onKeyDown={handleKeyDown}
    >
      <div className="sp-search-bar">
        <form
          className="sp-search-form"
          onSubmit={(e) => {
            e.preventDefault();
            void runSearch(query);
          }}
        >
          <input
            id="lumen-search-input"
            type="search"
            className="sp-input"
            aria-label="Search enterprise corpus"
            placeholder="Search docs, tickets, messages…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <button
            type="submit"
            className="sp-btn sp-btn--primary"
            disabled={loading || query.trim().length === 0}
          >
            {loading ? '…' : 'Search'}
          </button>
        </form>

        <div className="sp-row">
          <input
            type="text"
            className="sp-input"
            style={{ padding: '4px 8px', fontSize: '11px' }}
            aria-label="Filter by source"
            placeholder="Optional source filter (e.g. confluence, github, drive)"
            value={sourceFilter}
            onChange={(e) => setSourceFilter(e.target.value)}
          />
        </div>
      </div>

      <div className="sp-scroll">
        {error && (
          <div className="sp-alert sp-alert--danger" role="alert">
            {error}
          </div>
        )}

        {response?.direct_answer && (
          <section className="sp-card sp-card--muted" aria-label="Direct answer">
            <div className="sp-row" style={{ marginBottom: 4 }}>
              <strong style={{ fontSize: 12 }}>Cited direct answer</strong>
              <span className="sp-pill sp-pill--ok tnum">
                {response.direct_answer.citations.length} source(s)
              </span>
            </div>
            <div className="sp-msg-body">{response.direct_answer.text}</div>
          </section>
        )}

        {response && (
          <div className="sp-row sp-muted tnum">
            <span>
              {response.results.length} result{response.results.length === 1 ? '' : 's'}
            </span>
            {response.hidden_count > 0 && (
              <span className="sp-pill sp-pill--warn tnum">
                {response.hidden_count} restricted withheld
              </span>
            )}
          </div>
        )}

        {response && response.results.length === 0 && (
          <div className="sp-empty">
            No permitted results found for &ldquo;{response.query}&rdquo;.
          </div>
        )}

        {!response && !loading && !error && (
          <div className="sp-empty">
            Press Enter to search across your permitted enterprise corpus. Use ↑ / ↓ arrows to
            navigate results.
          </div>
        )}

        <div role="listbox" aria-label="Search results" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {(response?.results ?? []).map((result, index) => {
            const active = index === selectedIndex;
            return (
              <button
                key={result.id}
                type="button"
                role="option"
                aria-selected={active}
                className={`sp-result ${active ? 'sp-result--active' : ''}`}
                onMouseEnter={() => setSelectedIndex(index)}
                onClick={() => openResult(result)}
              >
                <div className="sp-row">
                  <span className="sp-result-title">{result.title}</span>
                  <span className="sp-pill">{result.source}</span>
                </div>
                <div className="sp-result-snippet">
                  {renderHighlightedSnippet(result.snippet, result.match_spans)}
                </div>
                <div className="sp-row sp-row--start">
                  <span className="sp-pill">{result.type}</span>
                  <span className="sp-pill sp-pill--ok">{result.permission}</span>
                  {typeof result.score === 'number' && (
                    <span className="sp-muted tnum">
                      {Math.round(result.score * 100)}%
                    </span>
                  )}
                </div>
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}

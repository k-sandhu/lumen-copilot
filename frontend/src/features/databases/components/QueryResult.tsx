import { useEffect, useId, useRef } from 'react';
import type { DatabaseResult } from '../model/useDatabaseWorkspace';

const NUMERIC_KINDS = new Set([
  'integer',
  'bigint',
  'smallint',
  'decimal',
  'numeric',
  'float',
  'double',
  'real',
  'number',
]);

function printTime(value: string, timezone: string) {
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return value;
  try {
    return new Intl.DateTimeFormat(undefined, {
      dateStyle: 'medium',
      timeStyle: 'medium',
      timeZone: timezone,
    }).format(date);
  } catch {
    return date.toISOString();
  }
}

export function QueryResult({
  result,
  onNextPage,
  onOpenCell,
}: {
  result: DatabaseResult;
  onNextPage?: () => void;
  onOpenCell?: (index: number) => void;
}) {
  const { page, input, pageNumber } = result;
  const tableId = useId();
  const cells = useRef<Array<HTMLTableCellElement | null>>([]);
  const rowCount = page.rows.length;
  const answer = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!result.chat) return;
    if (result.chat.focusIndex !== undefined) focusCell(result.chat.focusIndex);
    else answer.current?.focus();
  }, [result]);

  function focusCell(index: number) {
    const cell = cells.current[index];
    cell?.focus({ preventScroll: true });
    cell?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
  }

  return (
    <div className="db-result" ref={answer} tabIndex={-1}>
      <div className="db-result__status">
        <strong className="db-result__count">
          {rowCount} {rowCount === 1 ? 'row' : 'rows'} · Page {pageNumber}
        </strong>
        <span className="lc-badge lc-mono">{page.elapsed_ms} ms</span>
        {page.truncated && (
          <span className="lc-badge lc-badge--warn db-result__partial">
            {page.next_cursor ? 'More rows available' : 'Result truncated'}
          </span>
        )}
      </div>
      <dl className="db-result__meta">
        <div>
          <dt>First read</dt>
          <dd>
            <time dateTime={page.evidence.occurred_at}>
              {printTime(page.evidence.occurred_at, page.display_timezone)}
            </time>
          </dd>
        </div>
        <div>
          <dt>Latest page</dt>
          <dd>
            <time dateTime={page.completed_at}>
              {printTime(page.completed_at, page.display_timezone)}
            </time>
          </dd>
        </div>
        <div>
          <dt>Time zone</dt>
          <dd>{page.display_timezone}</dd>
        </div>
      </dl>
      {rowCount === 0 ? (
        <p className="db-workspace__message">No rows matched this query.</p>
      ) : (
        <>
          <dl className="db-result__answer" aria-label="First row references">
            {page.columns.slice(0, 3).map((column, index) => {
              const value = page.rows[0]?.[index] ?? null;
              return (
                <div key={column.name}>
                  <dt>{column.name}</dt>
                  <dd>
                    <button
                      type="button"
                      className="db-result__reference"
                      onClick={() => (result.chat ? onOpenCell?.(index) : focusCell(index))}
                      aria-label={`Show row 1, ${column.name}`}
                      aria-controls={tableId}
                    >
                      {value === null ? 'NULL' : String(value)}
                      {result.chat && <small> [{result.chat.citations[index]?.handle}]</small>}
                    </button>
                  </dd>
                </div>
              );
            })}
          </dl>
          <div
            className="db-result__table-scroll"
            role="region"
            aria-label="Scrollable results"
            tabIndex={0}
          >
            <table id={tableId} aria-label="Query results">
              <thead>
                <tr>
                  <th scope="col" className="db-result__row-col">
                    Row
                  </th>
                  {page.columns.map((column) => (
                    <th scope="col" key={column.name}>
                      <span className="db-result__col-name">{column.name}</span>
                      <small>
                        {column.kind}
                        {column.unit ? ` · ${column.unit}` : ''}
                        {column.precision === null ? '' : ` · precision ${column.precision}`}
                      </small>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {page.rows.map((row, rowIndex) => (
                  <tr key={rowIndex}>
                    <th scope="row" className="db-result__row-num">
                      {rowIndex + 1}
                    </th>
                    {page.columns.map((column, columnIndex) => {
                      const value = row[columnIndex];
                      const isNull = value === null || value === undefined;
                      const isNumeric = NUMERIC_KINDS.has(column.kind.toLowerCase());
                      const cellClass = [
                        isNull ? 'db-result__null' : undefined,
                        isNumeric ? 'db-result__cell--num' : undefined,
                      ]
                        .filter(Boolean)
                        .join(' ');
                      return (
                        <td
                          key={column.name}
                          tabIndex={-1}
                          ref={(cell) => {
                            cells.current[rowIndex * page.columns.length + columnIndex] = cell;
                          }}
                          data-evidence={page.evidence.id}
                          aria-label={result.chat ? (isNull ? 'NULL' : String(value)) : undefined}
                          data-page={pageNumber}
                          data-row={rowIndex + 1}
                          data-column={column.name}
                          className={cellClass || undefined}
                        >
                          {result.chat ? (
                            <button
                              type="button"
                              className="db-chat__citation"
                              aria-label={`Verify row ${rowIndex + 1}, ${column.name}, ${isNull ? 'NULL' : String(value)}`}
                              onClick={() =>
                                onOpenCell?.(rowIndex * page.columns.length + columnIndex)
                              }
                            >
                              {isNull ? 'NULL' : String(value)}
                              <small>
                                {' '}
                                [
                                {
                                  result.chat.citations[
                                    rowIndex * page.columns.length + columnIndex
                                  ]?.handle
                                }
                                ]
                              </small>
                            </button>
                          ) : isNull ? (
                            'NULL'
                          ) : (
                            String(value)
                          )}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      <div className="db-result__footer">
        <details className="db-result__evidence">
          <summary>Executed query and evidence</summary>
          <dl>
            <dt>Evidence ID</dt>
            <dd>
              <code>{page.evidence.id}</code>
            </dd>
            <dt>SQL statement</dt>
            <dd>
              <pre>{input.statement}</pre>
            </dd>
            <dt>Parameters</dt>
            <dd>
              <pre>{JSON.stringify(input.parameters, null, 2)}</pre>
            </dd>
          </dl>
        </details>
        {page.next_cursor && (
          <button
            type="button"
            className="lc-btn-secondary db-workspace__button"
            onClick={onNextPage}
          >
            Next page
          </button>
        )}
      </div>
    </div>
  );
}

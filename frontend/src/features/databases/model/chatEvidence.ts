import type { ChatSqlCell, ChatSqlResult } from '@/api';

const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;

/** Reject the whole answer when any cell is missing its row-major binding. */
export function hasCompleteEvidence({ page, citations, snapshot }: ChatSqlResult) {
  const { rows, columns, evidence } = page;
  const width = columns.length;
  const dataset = citations[0]?.dataset_ref;
  const fields = citations.slice(0, width).map((ref) => ref.field_id);
  return (
    typeof snapshot === 'string' &&
    snapshot.length > 0 &&
    snapshot.length <= 1_048_576 &&
    page.next_cursor === null &&
    uuid.test(evidence.id) &&
    width > 0 &&
    width <= 16 &&
    rows.length <= 10 &&
    rows.every(
      (row) =>
        Array.isArray(row) &&
        row.length === width &&
        row.every(
          (value) => value === null || typeof value === 'string' || typeof value === 'boolean',
        ),
    ) &&
    citations.length === rows.length * width &&
    new Set(fields).size === fields.length &&
    citations.every(
      (ref, index) =>
        ref.kind === 'dataset_cell' &&
        ref.handle === `Q${index + 1}` &&
        ref.ref_id === evidence.id &&
        ref.row_index === Math.floor(index / width) &&
        uuid.test(ref.field_id ?? '') &&
        ref.field_id === fields[index % width] &&
        uuid.test(ref.dataset_ref?.dataset_id ?? '') &&
        uuid.test(ref.dataset_ref?.revision_id ?? '') &&
        ref.dataset_ref?.dataset_id === dataset?.dataset_id &&
        ref.dataset_ref?.revision_id === dataset?.revision_id,
    )
  );
}

export function matchesCell({ page, citations }: ChatSqlResult, index: number, cell: ChatSqlCell) {
  const expected = citations[index];
  const { citation } = cell;
  const col = index % page.columns.length;
  return (
    expected &&
    citation.kind === expected.kind &&
    citation.ref_id === expected.ref_id &&
    citation.handle === expected.handle &&
    citation.row_index === expected.row_index &&
    citation.field_id === expected.field_id &&
    citation.dataset_ref?.dataset_id === expected.dataset_ref?.dataset_id &&
    citation.dataset_ref?.revision_id === expected.dataset_ref?.revision_id &&
    cell.column === page.columns[col]?.name &&
    cell.value === page.rows[Math.floor(index / page.columns.length)]?.[col]
  );
}

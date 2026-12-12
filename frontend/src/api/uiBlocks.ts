/**
 * Evidence-bound presentation block (`event:ui_block` & persisted `Message.ui_blocks`)
 * contract types and strict runtime validators (ADR-0041, #1061).
 *
 * SOURCE OF TRUTH:
 * - `contracts/openapi.yaml` (`UiBlock`, snake_case)
 * - `contracts/websocket-envelopes.schema.json` (`ChatUiBlock`, camelCase + `messageId`)
 *
 * Enforces every frozen invariant at runtime:
 * - INV-3: Active blocks MUST carry `provenance` and verifiable `citation_refs`
 *   (and `dataset_ref` for tables / `dataset_cell` refs). Revoked blocks are
 *   strictly minimal `redacted` shells with zero leaked labels or values.
 * - INV-7: Action affordances with risk tier `T2` or `T3` MUST require explicit
 *   confirmation and carry a non-empty confirmation prompt.
 * - INV-8: Closed objects (zero unknown properties), bounded rows/columns/series/
 *   cards/actions/bytes, finite numbers only, and zero HTML/SVG/script/event
 *   handlers or external URLs.
 */

import type { components } from './generated/schema';
import type { WsEnvelope } from './types';

// --- Frozen contract bounds (locked to backend/app/domain/ui_blocks.py) -----

export const UI_BLOCK_SCHEMA_VERSION = 1 as const;
export const MAX_UI_BLOCKS_PER_MESSAGE = 4;
export const MAX_UI_BLOCK_PAYLOAD_BYTES = 65_536;
export const MAX_TABLE_COLUMNS = 12;
export const MAX_TABLE_ROWS = 50;
export const MAX_CHART_SERIES = 4;
export const MAX_CHART_DATA_POINTS = 100;
export const MAX_KPI_CARDS = 6;
export const MAX_ACTIONS_PER_BLOCK = 6;
export const MAX_CITATION_REFS = 64;
export const MAX_EVIDENCE_HANDLES = 64;
export const MAX_CELL_STRING_LENGTH = 1_000;

// --- Closed vocabularies ----------------------------------------------------

export type UiBlockProvenance = 'verbatim' | 'derived';
export type UiBlockKind = 'table' | 'chart' | 'kpi_grid';
export type UiBlockStatus = 'active' | 'redacted';
export type UiBlockRedactedReason = 'permission_revoked' | 'source_expired' | 'source_unavailable';
export type UiBlockRiskTier = 'T0' | 'T1' | 'T2' | 'T3';
export type UiBlockCitationKind =
  | 'document_passage'
  | 'dataset_cell'
  | 'query_execution'
  | 'code_run'
  | 'artifact';
export type UiBlockActionKind = 'drill_down' | 'refresh_query' | 'open_in_sandbox';
export type TableColumnDataType =
  | 'string'
  | 'number'
  | 'integer'
  | 'decimal'
  | 'boolean'
  | 'date'
  | 'datetime'
  | 'currency'
  | 'percent';
export type TableSortDirection = 'asc' | 'desc';
export type ChartType = 'bar' | 'line' | 'area' | 'pie' | 'scatter';
export type ChartAxisType = 'nominal' | 'ordinal' | 'quantitative' | 'temporal';
export type ChartColorToken =
  | 'series_1'
  | 'series_2'
  | 'series_3'
  | 'series_4'
  | 'accent'
  | 'muted'
  | 'positive'
  | 'negative'
  | 'warning';
export type KpiDeltaDirection = 'up' | 'down' | 'flat';
export type KpiDeltaSentiment = 'positive' | 'negative' | 'neutral';
export type UiBlockCellValue = string | number | boolean | null;

// --- REST OpenAPI shapes (snake_case, contracts/openapi.yaml) ---------------

export interface UiBlockDatasetRef {
  dataset_id: string;
  revision_id: string;
}

export interface UiBlockArtifactRef {
  artifact_id: string;
  revision_id: string;
}

export interface UiBlockCitationRef {
  handle: string;
  kind: UiBlockCitationKind;
  ref_id: string;
  dataset_ref?: UiBlockDatasetRef;
  row_index?: number;
  field_id?: string;
  document_id?: string;
  chunk_id?: string;
}

export interface UiBlockActionTargetRef {
  dataset_id?: string;
  revision_id?: string;
  artifact_id?: string;
  query_run_id?: string;
  code_run_id?: string;
  field_ids?: string[];
}

export interface UiBlockAction {
  id: string;
  kind: UiBlockActionKind;
  label: string;
  risk_tier: UiBlockRiskTier;
  requires_confirmation: boolean;
  confirmation_prompt?: string;
  target_ref?: UiBlockActionTargetRef;
}

export interface UiBlockTableColumn {
  field_id?: string;
  key: string;
  label: string;
  data_type: TableColumnDataType;
  unit?: string;
  nullable?: boolean;
  sortable?: boolean;
}

export interface UiBlockTableRow {
  row_index?: number;
  cells: Record<string, UiBlockCellValue>;
}

export interface UiBlockTablePagination {
  page: number;
  page_size: number;
  total_rows: number;
  has_more: boolean;
  next_cursor?: string | null;
}

export interface UiBlockTableSort {
  column_key: string;
  direction: TableSortDirection;
}

export interface UiBlockChartAxis {
  field: string;
  label: string;
  type: ChartAxisType;
  unit?: string;
  zero_baseline?: boolean;
}

export interface UiBlockChartSeries {
  id: string;
  label: string;
  field: string;
  unit?: string;
  color_token?: ChartColorToken;
}

export interface UiBlockChartAccessibleTable {
  caption: string;
  summary: string;
  columns: UiBlockTableColumn[];
  rows: UiBlockTableRow[];
}

export interface UiBlockKpiDelta {
  value: string;
  direction: KpiDeltaDirection;
  sentiment?: KpiDeltaSentiment;
  comparison_label?: string;
}

export interface UiBlockKpiCard {
  id: string;
  label: string;
  formatted_value: string;
  raw_value?: string | number | null;
  delta?: UiBlockKpiDelta;
  unit?: string;
  provenance?: UiBlockProvenance;
  citation_refs?: UiBlockCitationRef[];
}

interface ActiveUiBlockCommon {
  schema_version: 1;
  block_id: string;
  status: 'active';
  title: string;
  subtitle?: string;
  provenance: UiBlockProvenance;
  citation_refs: UiBlockCitationRef[];
  evidence_handles?: string[];
  artifact_ref?: UiBlockArtifactRef;
  actions?: UiBlockAction[];
}

export interface TableUiBlock extends ActiveUiBlockCommon {
  kind: 'table';
  dataset_ref: UiBlockDatasetRef;
  columns: UiBlockTableColumn[];
  rows: UiBlockTableRow[];
  pagination: UiBlockTablePagination;
  sort?: UiBlockTableSort;
}

export interface ChartUiBlock extends ActiveUiBlockCommon {
  kind: 'chart';
  dataset_ref?: UiBlockDatasetRef;
  chart_type: ChartType;
  x_axis: UiBlockChartAxis;
  y_axis: UiBlockChartAxis;
  series: UiBlockChartSeries[];
  data: Record<string, UiBlockCellValue>[];
  accessible_table: UiBlockChartAccessibleTable;
}

export interface KpiGridUiBlock extends ActiveUiBlockCommon {
  kind: 'kpi_grid';
  dataset_ref?: UiBlockDatasetRef;
  row_index?: number;
  cards: UiBlockKpiCard[];
}

export interface RedactedUiBlock {
  schema_version: 1;
  block_id: string;
  kind: UiBlockKind;
  status: 'redacted';
  redacted_reason: UiBlockRedactedReason;
}

export type UiBlock = TableUiBlock | ChartUiBlock | KpiGridUiBlock | RedactedUiBlock;

// Compile-time lock against generated OpenAPI schema (`pnpm gen:api`).
// If contracts/openapi.yaml drifts from these types, `pnpm typecheck` fails.
type GeneratedUiBlock = components['schemas']['UiBlock'];
type _AssertUiBlockAssignableToGenerated = UiBlock extends GeneratedUiBlock ? true : never;
type _AssertGeneratedAssignableToUiBlock = GeneratedUiBlock extends UiBlock ? true : never;
const _uiBlockContractParityCheck: [
  _AssertUiBlockAssignableToGenerated,
  _AssertGeneratedAssignableToUiBlock,
] = [true, true];
void _uiBlockContractParityCheck;

// --- WebSocket `event:ui_block` shapes (camelCase, websocket-envelopes) -----

export interface WsUiBlockDatasetRef {
  datasetId: string;
  revisionId: string;
}

export interface WsUiBlockArtifactRef {
  artifactId: string;
  revisionId: string;
}

export interface WsUiBlockCitationRef {
  handle: string;
  kind: UiBlockCitationKind;
  refId: string;
  datasetRef?: WsUiBlockDatasetRef;
  rowIndex?: number;
  fieldId?: string;
  documentId?: string;
  chunkId?: string;
}

export interface WsUiBlockActionTargetRef {
  datasetId?: string;
  revisionId?: string;
  artifactId?: string;
  queryRunId?: string;
  codeRunId?: string;
  fieldIds?: string[];
}

export interface WsUiBlockAction {
  id: string;
  kind: UiBlockActionKind;
  label: string;
  riskTier: UiBlockRiskTier;
  requiresConfirmation: boolean;
  confirmationPrompt?: string;
  targetRef?: WsUiBlockActionTargetRef;
}

export interface WsUiBlockTableColumn {
  fieldId?: string;
  key: string;
  label: string;
  dataType: TableColumnDataType;
  unit?: string;
  nullable?: boolean;
  sortable?: boolean;
}

export interface WsUiBlockTableRow {
  rowIndex?: number;
  cells: Record<string, UiBlockCellValue>;
}

export interface WsUiBlockTablePagination {
  page: number;
  pageSize: number;
  totalRows: number;
  hasMore: boolean;
  nextCursor?: string | null;
}

export interface WsUiBlockTableSort {
  columnKey: string;
  direction: TableSortDirection;
}

export interface WsUiBlockChartAxis {
  field: string;
  label: string;
  type: ChartAxisType;
  unit?: string;
  zeroBaseline?: boolean;
}

export interface WsUiBlockChartSeries {
  id: string;
  label: string;
  field: string;
  unit?: string;
  colorToken?: ChartColorToken;
}

export interface WsUiBlockChartAccessibleTable {
  caption: string;
  summary: string;
  columns: WsUiBlockTableColumn[];
  rows: WsUiBlockTableRow[];
}

export interface WsUiBlockKpiDelta {
  value: string;
  direction: KpiDeltaDirection;
  sentiment?: KpiDeltaSentiment;
  comparisonLabel?: string;
}

export interface WsUiBlockKpiCard {
  id: string;
  label: string;
  formattedValue: string;
  rawValue?: string | number | null;
  delta?: WsUiBlockKpiDelta;
  unit?: string;
  provenance?: UiBlockProvenance;
  citationRefs?: WsUiBlockCitationRef[];
}

interface WsActiveUiBlockCommon {
  schemaVersion: 1;
  messageId: string;
  blockId: string;
  status: 'active';
  title: string;
  subtitle?: string;
  provenance: UiBlockProvenance;
  citationRefs: WsUiBlockCitationRef[];
  evidenceHandles?: string[];
  artifactRef?: WsUiBlockArtifactRef;
  actions?: WsUiBlockAction[];
}

export interface ChatTableUiBlock extends WsActiveUiBlockCommon {
  kind: 'table';
  datasetRef: WsUiBlockDatasetRef;
  columns: WsUiBlockTableColumn[];
  rows: WsUiBlockTableRow[];
  pagination: WsUiBlockTablePagination;
  sort?: WsUiBlockTableSort;
}

export interface ChatChartUiBlock extends WsActiveUiBlockCommon {
  kind: 'chart';
  datasetRef?: WsUiBlockDatasetRef;
  chartType: ChartType;
  xAxis: WsUiBlockChartAxis;
  yAxis: WsUiBlockChartAxis;
  series: WsUiBlockChartSeries[];
  data: Record<string, UiBlockCellValue>[];
  accessibleTable: WsUiBlockChartAccessibleTable;
}

export interface ChatKpiGridUiBlock extends WsActiveUiBlockCommon {
  kind: 'kpi_grid';
  datasetRef?: WsUiBlockDatasetRef;
  rowIndex?: number;
  cards: WsUiBlockKpiCard[];
}

export interface ChatRedactedUiBlock {
  schemaVersion: 1;
  messageId: string;
  blockId: string;
  kind: UiBlockKind;
  status: 'redacted';
  redactedReason: UiBlockRedactedReason;
}

export type ChatUiBlockEventData =
  | ChatTableUiBlock
  | ChatChartUiBlock
  | ChatKpiGridUiBlock
  | ChatRedactedUiBlock;

// --- Validation error & security patterns -----------------------------------

export class UiBlockValidationError extends Error {
  readonly path: string;

  constructor(path: string, message: string) {
    super(`${path}: ${message}`);
    this.name = 'UiBlockValidationError';
    this.path = path;
  }
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const HANDLE_RE = /^[SQRAWL][1-9][0-9]*$/;
const SAFE_KEY_RE = /^[A-Za-z0-9_.-]+$/;
const SAFE_ACTION_ID_RE = /^[A-Za-z0-9_.:-]+$/;
const HTML_TAG_RE = /<\s*[/?!]?\s*[A-Za-z]/;
const DANGEROUS_SCHEME_RE =
  /(?:javascript|vbscript)\s*:|data\s*:\s*(?:text\/html|image\/svg|application\/)/i;
const INLINE_EVENT_HANDLER_RE = /\bon[a-z]{2,32}\s*=/i;
const EXTERNAL_URL_RE = /(?:https?|ftp|file)\s*:\/\/|(?:^|[^A-Za-z0-9:])\/\/[^\s/]+/i;
// eslint-disable-next-line no-control-regex
const BIDI_CONTROL_RE = /[\u0000\u202a-\u202e\u2066-\u2069]/;

const PROVENANCE_SET = new Set<string>(['verbatim', 'derived']);
const KIND_SET = new Set<string>(['table', 'chart', 'kpi_grid']);
const REDACTED_REASON_SET = new Set<string>([
  'permission_revoked',
  'source_expired',
  'source_unavailable',
]);
const RISK_TIER_SET = new Set<string>(['T0', 'T1', 'T2', 'T3']);
const CITATION_KIND_SET = new Set<string>([
  'document_passage',
  'dataset_cell',
  'query_execution',
  'code_run',
  'artifact',
]);
const ACTION_KIND_SET = new Set<string>(['drill_down', 'refresh_query', 'open_in_sandbox']);
const COLUMN_DATA_TYPE_SET = new Set<string>([
  'string',
  'number',
  'integer',
  'decimal',
  'boolean',
  'date',
  'datetime',
  'currency',
  'percent',
]);
const SORT_DIR_SET = new Set<string>(['asc', 'desc']);
const CHART_TYPE_SET = new Set<string>(['bar', 'line', 'area', 'pie', 'scatter']);
const AXIS_TYPE_SET = new Set<string>(['nominal', 'ordinal', 'quantitative', 'temporal']);
const COLOR_TOKEN_SET = new Set<string>([
  'series_1',
  'series_2',
  'series_3',
  'series_4',
  'accent',
  'muted',
  'positive',
  'negative',
  'warning',
]);
const DELTA_DIR_SET = new Set<string>(['up', 'down', 'flat']);
const DELTA_SENTIMENT_SET = new Set<string>(['positive', 'negative', 'neutral']);

// --- Primitive validation helpers -------------------------------------------

function asRecord(value: unknown, path: string): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new UiBlockValidationError(path, 'must be a JSON object');
  }
  return value as Record<string, unknown>;
}

function assertAllowedKeys(
  obj: Record<string, unknown>,
  allowed: ReadonlySet<string>,
  path: string,
): void {
  for (const key of Object.keys(obj)) {
    if (!allowed.has(key)) {
      throw new UiBlockValidationError(`${path}.${key}`, 'unknown property is forbidden');
    }
  }
}

function assertUuid(value: unknown, path: string): string {
  if (typeof value !== 'string' || !UUID_RE.test(value)) {
    throw new UiBlockValidationError(path, 'must be a valid UUID string');
  }
  return value;
}

function assertSafeText(
  value: unknown,
  path: string,
  opts: { minLen: number; maxLen: number; nonBlank?: boolean },
): string {
  if (typeof value !== 'string') {
    throw new UiBlockValidationError(path, 'must be a string');
  }
  if (value.length < opts.minLen || value.length > opts.maxLen) {
    throw new UiBlockValidationError(
      path,
      `length must be between ${opts.minLen} and ${opts.maxLen}`,
    );
  }
  if (opts.nonBlank && value.trim().length === 0) {
    throw new UiBlockValidationError(path, 'must not be blank');
  }
  if (BIDI_CONTROL_RE.test(value)) {
    throw new UiBlockValidationError(path, 'contains forbidden NUL or bidi control characters');
  }
  if (HTML_TAG_RE.test(value)) {
    throw new UiBlockValidationError(path, 'must not contain HTML or SVG markup');
  }
  if (DANGEROUS_SCHEME_RE.test(value)) {
    throw new UiBlockValidationError(path, 'contains a forbidden script or data URI scheme');
  }
  if (INLINE_EVENT_HANDLER_RE.test(value)) {
    throw new UiBlockValidationError(path, 'contains a forbidden inline event handler');
  }
  if (EXTERNAL_URL_RE.test(value)) {
    throw new UiBlockValidationError(path, 'must not contain external URLs');
  }
  return value;
}

function assertPattern(
  value: unknown,
  pattern: RegExp,
  path: string,
  minLen: number,
  maxLen: number,
): string {
  if (
    typeof value !== 'string' ||
    value.length < minLen ||
    value.length > maxLen ||
    !pattern.test(value)
  ) {
    throw new UiBlockValidationError(path, `does not match required pattern ${pattern.source}`);
  }
  return value;
}

function assertEnum<T extends string>(
  value: unknown,
  allowed: ReadonlySet<string>,
  path: string,
): T {
  if (typeof value !== 'string' || !allowed.has(value)) {
    throw new UiBlockValidationError(path, `invalid enum value: ${String(value)}`);
  }
  return value as T;
}

function assertNonNegSafeInt(
  value: unknown,
  path: string,
  min = 0,
  max = Number.MAX_SAFE_INTEGER,
): number {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < min || value > max) {
    throw new UiBlockValidationError(path, `must be an integer in [${min}, ${max}]`);
  }
  return value;
}

function assertCellValue(value: unknown, path: string): UiBlockCellValue {
  if (value === null || typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      throw new UiBlockValidationError(path, 'must be a finite number');
    }
    return value;
  }
  if (typeof value === 'string') {
    return assertSafeText(value, path, { minLen: 0, maxLen: MAX_CELL_STRING_LENGTH });
  }
  throw new UiBlockValidationError(path, 'must be string, finite number, boolean, or null');
}

function assertPayloadByteLimit(value: unknown, path: string): void {
  const bytes = new TextEncoder().encode(JSON.stringify(value)).byteLength;
  if (bytes > MAX_UI_BLOCK_PAYLOAD_BYTES) {
    throw new UiBlockValidationError(
      path,
      `serialized payload (${bytes} bytes) exceeds limit (${MAX_UI_BLOCK_PAYLOAD_BYTES} bytes)`,
    );
  }
}

// --- REST (snake_case) runtime validators -----------------------------------

const REST_DATASET_REF_KEYS = new Set(['dataset_id', 'revision_id']);
const REST_ARTIFACT_REF_KEYS = new Set(['artifact_id', 'revision_id']);
const REST_CITATION_REF_KEYS = new Set([
  'handle',
  'kind',
  'ref_id',
  'dataset_ref',
  'row_index',
  'field_id',
  'document_id',
  'chunk_id',
]);
const REST_ACTION_TARGET_KEYS = new Set([
  'dataset_id',
  'revision_id',
  'artifact_id',
  'query_run_id',
  'code_run_id',
  'field_ids',
]);
const REST_ACTION_KEYS = new Set([
  'id',
  'kind',
  'label',
  'risk_tier',
  'requires_confirmation',
  'confirmation_prompt',
  'target_ref',
]);
const REST_TABLE_COL_KEYS = new Set([
  'field_id',
  'key',
  'label',
  'data_type',
  'unit',
  'nullable',
  'sortable',
]);
const REST_TABLE_ROW_KEYS = new Set(['row_index', 'cells']);
const REST_PAGINATION_KEYS = new Set([
  'page',
  'page_size',
  'total_rows',
  'has_more',
  'next_cursor',
]);
const REST_SORT_KEYS = new Set(['column_key', 'direction']);
const REST_CHART_AXIS_KEYS = new Set(['field', 'label', 'type', 'unit', 'zero_baseline']);
const REST_CHART_SERIES_KEYS = new Set(['id', 'label', 'field', 'unit', 'color_token']);
const REST_ACCESSIBLE_TABLE_KEYS = new Set(['caption', 'summary', 'columns', 'rows']);
const REST_KPI_DELTA_KEYS = new Set(['value', 'direction', 'sentiment', 'comparison_label']);
const REST_KPI_CARD_KEYS = new Set([
  'id',
  'label',
  'formatted_value',
  'raw_value',
  'delta',
  'unit',
  'provenance',
  'citation_refs',
]);
const REST_REDACTED_KEYS = new Set([
  'schema_version',
  'block_id',
  'kind',
  'status',
  'redacted_reason',
]);
const REST_TABLE_BLOCK_KEYS = new Set([
  'schema_version',
  'block_id',
  'kind',
  'status',
  'title',
  'subtitle',
  'provenance',
  'citation_refs',
  'evidence_handles',
  'dataset_ref',
  'artifact_ref',
  'columns',
  'rows',
  'pagination',
  'sort',
  'actions',
]);
const REST_CHART_BLOCK_KEYS = new Set([
  'schema_version',
  'block_id',
  'kind',
  'status',
  'title',
  'subtitle',
  'provenance',
  'citation_refs',
  'evidence_handles',
  'dataset_ref',
  'artifact_ref',
  'chart_type',
  'x_axis',
  'y_axis',
  'series',
  'data',
  'accessible_table',
  'actions',
]);
const REST_KPI_BLOCK_KEYS = new Set([
  'schema_version',
  'block_id',
  'kind',
  'status',
  'title',
  'subtitle',
  'provenance',
  'citation_refs',
  'evidence_handles',
  'dataset_ref',
  'artifact_ref',
  'row_index',
  'cards',
  'actions',
]);

function parseDatasetRef(value: unknown, path: string): UiBlockDatasetRef {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_DATASET_REF_KEYS, path);
  return {
    dataset_id: assertUuid(obj.dataset_id, `${path}.dataset_id`),
    revision_id: assertUuid(obj.revision_id, `${path}.revision_id`),
  };
}

function parseArtifactRef(value: unknown, path: string): UiBlockArtifactRef {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_ARTIFACT_REF_KEYS, path);
  return {
    artifact_id: assertUuid(obj.artifact_id, `${path}.artifact_id`),
    revision_id: assertUuid(obj.revision_id, `${path}.revision_id`),
  };
}

function parseCitationRef(value: unknown, path: string): UiBlockCitationRef {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_CITATION_REF_KEYS, path);
  const handle = assertPattern(obj.handle, HANDLE_RE, `${path}.handle`, 2, 32);
  const kind = assertEnum<UiBlockCitationKind>(obj.kind, CITATION_KIND_SET, `${path}.kind`);
  const ref_id = assertUuid(obj.ref_id, `${path}.ref_id`);
  const out: UiBlockCitationRef = { handle, kind, ref_id };
  if (obj.dataset_ref !== undefined) {
    out.dataset_ref = parseDatasetRef(obj.dataset_ref, `${path}.dataset_ref`);
  }
  if (obj.row_index !== undefined) {
    out.row_index = assertNonNegSafeInt(obj.row_index, `${path}.row_index`);
  }
  if (obj.field_id !== undefined) {
    out.field_id = assertUuid(obj.field_id, `${path}.field_id`);
  }
  if (obj.document_id !== undefined) {
    out.document_id = assertUuid(obj.document_id, `${path}.document_id`);
  }
  if (obj.chunk_id !== undefined) {
    out.chunk_id = assertUuid(obj.chunk_id, `${path}.chunk_id`);
  }
  if (kind === 'dataset_cell') {
    if (!out.dataset_ref || out.row_index === undefined || !out.field_id) {
      throw new UiBlockValidationError(
        path,
        'dataset_cell citation_ref requires dataset_ref, row_index, and field_id',
      );
    }
  }
  return out;
}

function parseCitationRefs(value: unknown, path: string): UiBlockCitationRef[] {
  if (!Array.isArray(value) || value.length < 1 || value.length > MAX_CITATION_REFS) {
    throw new UiBlockValidationError(
      path,
      `must be a non-empty array with 1..${MAX_CITATION_REFS} citation refs (INV-3)`,
    );
  }
  return value.map((item, idx) => parseCitationRef(item, `${path}[${idx}]`));
}

function parseEvidenceHandles(value: unknown, path: string): string[] {
  if (!Array.isArray(value) || value.length > MAX_EVIDENCE_HANDLES) {
    throw new UiBlockValidationError(
      path,
      `must be an array of at most ${MAX_EVIDENCE_HANDLES} handles`,
    );
  }
  const seen = new Set<string>();
  return value.map((item, idx) => {
    const h = assertPattern(item, HANDLE_RE, `${path}[${idx}]`, 2, 32);
    if (seen.has(h)) {
      throw new UiBlockValidationError(`${path}[${idx}]`, `duplicate evidence handle '${h}'`);
    }
    seen.add(h);
    return h;
  });
}

function parseActionTargetRef(value: unknown, path: string): UiBlockActionTargetRef {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_ACTION_TARGET_KEYS, path);
  const out: UiBlockActionTargetRef = {};
  if (obj.dataset_id !== undefined)
    out.dataset_id = assertUuid(obj.dataset_id, `${path}.dataset_id`);
  if (obj.revision_id !== undefined)
    out.revision_id = assertUuid(obj.revision_id, `${path}.revision_id`);
  if (obj.artifact_id !== undefined)
    out.artifact_id = assertUuid(obj.artifact_id, `${path}.artifact_id`);
  if (obj.query_run_id !== undefined)
    out.query_run_id = assertUuid(obj.query_run_id, `${path}.query_run_id`);
  if (obj.code_run_id !== undefined)
    out.code_run_id = assertUuid(obj.code_run_id, `${path}.code_run_id`);
  if (obj.field_ids !== undefined) {
    if (
      !Array.isArray(obj.field_ids) ||
      obj.field_ids.length < 1 ||
      obj.field_ids.length > MAX_TABLE_COLUMNS
    ) {
      throw new UiBlockValidationError(
        `${path}.field_ids`,
        `must contain 1..${MAX_TABLE_COLUMNS} UUIDs`,
      );
    }
    const seen = new Set<string>();
    out.field_ids = obj.field_ids.map((id, idx) => {
      const uid = assertUuid(id, `${path}.field_ids[${idx}]`);
      if (seen.has(uid)) {
        throw new UiBlockValidationError(`${path}.field_ids[${idx}]`, 'duplicate field_id');
      }
      seen.add(uid);
      return uid;
    });
  }
  return out;
}

function parseActions(value: unknown, path: string): UiBlockAction[] {
  if (!Array.isArray(value) || value.length > MAX_ACTIONS_PER_BLOCK) {
    throw new UiBlockValidationError(
      path,
      `must be an array of at most ${MAX_ACTIONS_PER_BLOCK} actions`,
    );
  }
  const seen = new Set<string>();
  return value.map((item, idx) => {
    const p = `${path}[${idx}]`;
    const obj = asRecord(item, p);
    assertAllowedKeys(obj, REST_ACTION_KEYS, p);
    const id = assertPattern(obj.id, SAFE_ACTION_ID_RE, `${p}.id`, 1, 64);
    if (seen.has(id)) {
      throw new UiBlockValidationError(`${p}.id`, `duplicate action id '${id}'`);
    }
    seen.add(id);
    const kind = assertEnum<UiBlockActionKind>(obj.kind, ACTION_KIND_SET, `${p}.kind`);
    const label = assertSafeText(obj.label, `${p}.label`, {
      minLen: 1,
      maxLen: 80,
      nonBlank: true,
    });
    const risk_tier = assertEnum<UiBlockRiskTier>(obj.risk_tier, RISK_TIER_SET, `${p}.risk_tier`);
    if (typeof obj.requires_confirmation !== 'boolean') {
      throw new UiBlockValidationError(`${p}.requires_confirmation`, 'must be a boolean');
    }
    const requires_confirmation = obj.requires_confirmation;
    let confirmation_prompt: string | undefined;
    if (obj.confirmation_prompt !== undefined) {
      confirmation_prompt = assertSafeText(obj.confirmation_prompt, `${p}.confirmation_prompt`, {
        minLen: 1,
        maxLen: 300,
        nonBlank: true,
      });
    }
    if ((risk_tier === 'T2' || risk_tier === 'T3') && !requires_confirmation) {
      throw new UiBlockValidationError(
        p,
        `action with risk_tier=${risk_tier} MUST set requires_confirmation=true (INV-7)`,
      );
    }
    if (requires_confirmation && !confirmation_prompt) {
      throw new UiBlockValidationError(
        `${p}.confirmation_prompt`,
        'required when requires_confirmation=true',
      );
    }
    const out: UiBlockAction = { id, kind, label, risk_tier, requires_confirmation };
    if (confirmation_prompt !== undefined) out.confirmation_prompt = confirmation_prompt;
    if (obj.target_ref !== undefined) {
      out.target_ref = parseActionTargetRef(obj.target_ref, `${p}.target_ref`);
    }
    return out;
  });
}

function parseTableColumn(value: unknown, path: string): UiBlockTableColumn {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_TABLE_COL_KEYS, path);
  const key = assertPattern(obj.key, SAFE_KEY_RE, `${path}.key`, 1, 64);
  const label = assertSafeText(obj.label, `${path}.label`, {
    minLen: 1,
    maxLen: 120,
    nonBlank: true,
  });
  const data_type = assertEnum<TableColumnDataType>(
    obj.data_type,
    COLUMN_DATA_TYPE_SET,
    `${path}.data_type`,
  );
  const out: UiBlockTableColumn = { key, label, data_type };
  if (obj.field_id !== undefined) out.field_id = assertUuid(obj.field_id, `${path}.field_id`);
  if (obj.unit !== undefined) {
    out.unit = assertSafeText(obj.unit, `${path}.unit`, { minLen: 1, maxLen: 32, nonBlank: true });
  }
  if (obj.nullable !== undefined) {
    if (typeof obj.nullable !== 'boolean') {
      throw new UiBlockValidationError(`${path}.nullable`, 'must be a boolean');
    }
    out.nullable = obj.nullable;
  }
  if (obj.sortable !== undefined) {
    if (typeof obj.sortable !== 'boolean') {
      throw new UiBlockValidationError(`${path}.sortable`, 'must be a boolean');
    }
    out.sortable = obj.sortable;
  }
  return out;
}

function parseTableColumns(
  value: unknown,
  path: string,
): {
  columns: UiBlockTableColumn[];
  columnKeys: Set<string>;
} {
  if (!Array.isArray(value) || value.length < 1 || value.length > MAX_TABLE_COLUMNS) {
    throw new UiBlockValidationError(path, `must contain 1..${MAX_TABLE_COLUMNS} columns`);
  }
  const columnKeys = new Set<string>();
  const fieldIds = new Set<string>();
  const columns = value.map((item, idx) => {
    const col = parseTableColumn(item, `${path}[${idx}]`);
    if (columnKeys.has(col.key)) {
      throw new UiBlockValidationError(`${path}[${idx}].key`, `duplicate column key '${col.key}'`);
    }
    columnKeys.add(col.key);
    if (col.field_id) {
      if (fieldIds.has(col.field_id)) {
        throw new UiBlockValidationError(`${path}[${idx}].field_id`, 'duplicate column field_id');
      }
      fieldIds.add(col.field_id);
    }
    return col;
  });
  return { columns, columnKeys };
}

function parseTableRows(
  value: unknown,
  path: string,
  validColumnKeys: ReadonlySet<string>,
  maxRows: number,
): UiBlockTableRow[] {
  if (!Array.isArray(value) || value.length > maxRows) {
    throw new UiBlockValidationError(path, `must be an array of at most ${maxRows} rows`);
  }
  return value.map((item, idx) => {
    const p = `${path}[${idx}]`;
    const obj = asRecord(item, p);
    assertAllowedKeys(obj, REST_TABLE_ROW_KEYS, p);
    const cellsObj = asRecord(obj.cells, `${p}.cells`);
    const cellEntries = Object.entries(cellsObj);
    if (cellEntries.length > MAX_TABLE_COLUMNS) {
      throw new UiBlockValidationError(`${p}.cells`, `exceeds ${MAX_TABLE_COLUMNS} columns`);
    }
    const cells: Record<string, UiBlockCellValue> = {};
    for (const [colKey, cellVal] of cellEntries) {
      if (!validColumnKeys.has(colKey)) {
        throw new UiBlockValidationError(`${p}.cells.${colKey}`, 'references unknown column key');
      }
      cells[colKey] = assertCellValue(cellVal, `${p}.cells.${colKey}`);
    }
    const out: UiBlockTableRow = { cells };
    if (obj.row_index !== undefined) {
      out.row_index = assertNonNegSafeInt(obj.row_index, `${p}.row_index`);
    }
    return out;
  });
}

function parseTablePagination(value: unknown, path: string): UiBlockTablePagination {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_PAGINATION_KEYS, path);
  const page = assertNonNegSafeInt(obj.page, `${path}.page`, 1);
  const page_size = assertNonNegSafeInt(obj.page_size, `${path}.page_size`, 1, MAX_TABLE_ROWS);
  const total_rows = assertNonNegSafeInt(obj.total_rows, `${path}.total_rows`, 0);
  if (typeof obj.has_more !== 'boolean') {
    throw new UiBlockValidationError(`${path}.has_more`, 'must be a boolean');
  }
  const out: UiBlockTablePagination = { page, page_size, total_rows, has_more: obj.has_more };
  if (obj.next_cursor !== undefined) {
    if (obj.next_cursor === null) {
      out.next_cursor = null;
    } else {
      out.next_cursor = assertSafeText(obj.next_cursor, `${path}.next_cursor`, {
        minLen: 0,
        maxLen: 512,
      });
    }
  }
  return out;
}

function parseTableSort(
  value: unknown,
  path: string,
  validColumnKeys: ReadonlySet<string>,
): UiBlockTableSort {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_SORT_KEYS, path);
  const column_key = assertPattern(obj.column_key, SAFE_KEY_RE, `${path}.column_key`, 1, 64);
  if (!validColumnKeys.has(column_key)) {
    throw new UiBlockValidationError(`${path}.column_key`, `unknown sort column '${column_key}'`);
  }
  const direction = assertEnum<TableSortDirection>(
    obj.direction,
    SORT_DIR_SET,
    `${path}.direction`,
  );
  return { column_key, direction };
}

function parseChartAxis(value: unknown, path: string): UiBlockChartAxis {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_CHART_AXIS_KEYS, path);
  const field = assertPattern(obj.field, SAFE_KEY_RE, `${path}.field`, 1, 64);
  const label = assertSafeText(obj.label, `${path}.label`, {
    minLen: 1,
    maxLen: 120,
    nonBlank: true,
  });
  const type = assertEnum<ChartAxisType>(obj.type, AXIS_TYPE_SET, `${path}.type`);
  const out: UiBlockChartAxis = { field, label, type };
  if (obj.unit !== undefined) {
    out.unit = assertSafeText(obj.unit, `${path}.unit`, { minLen: 1, maxLen: 32, nonBlank: true });
  }
  if (obj.zero_baseline !== undefined) {
    if (typeof obj.zero_baseline !== 'boolean') {
      throw new UiBlockValidationError(`${path}.zero_baseline`, 'must be a boolean');
    }
    out.zero_baseline = obj.zero_baseline;
  }
  return out;
}

function parseChartSeriesList(value: unknown, path: string): UiBlockChartSeries[] {
  if (!Array.isArray(value) || value.length < 1 || value.length > MAX_CHART_SERIES) {
    throw new UiBlockValidationError(path, `must contain 1..${MAX_CHART_SERIES} series`);
  }
  const seenIds = new Set<string>();
  const seenFields = new Set<string>();
  const units = new Set<string>();
  return value.map((item, idx) => {
    const p = `${path}[${idx}]`;
    const obj = asRecord(item, p);
    assertAllowedKeys(obj, REST_CHART_SERIES_KEYS, p);
    const id = assertPattern(obj.id, SAFE_KEY_RE, `${p}.id`, 1, 64);
    const label = assertSafeText(obj.label, `${p}.label`, {
      minLen: 1,
      maxLen: 120,
      nonBlank: true,
    });
    const field = assertPattern(obj.field, SAFE_KEY_RE, `${p}.field`, 1, 64);
    if (seenIds.has(id)) throw new UiBlockValidationError(`${p}.id`, `duplicate series id '${id}'`);
    if (seenFields.has(field)) {
      throw new UiBlockValidationError(`${p}.field`, `duplicate series field '${field}'`);
    }
    seenIds.add(id);
    seenFields.add(field);
    const out: UiBlockChartSeries = { id, label, field };
    if (obj.unit !== undefined) {
      const unit = assertSafeText(obj.unit, `${p}.unit`, { minLen: 1, maxLen: 32, nonBlank: true });
      units.add(unit);
      if (units.size > 1) {
        throw new UiBlockValidationError(
          `${p}.unit`,
          'mixed y-axis units across series are forbidden',
        );
      }
      out.unit = unit;
    }
    if (obj.color_token !== undefined) {
      out.color_token = assertEnum<ChartColorToken>(
        obj.color_token,
        COLOR_TOKEN_SET,
        `${p}.color_token`,
      );
    }
    return out;
  });
}

function parseAccessibleTable(value: unknown, path: string): UiBlockChartAccessibleTable {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_ACCESSIBLE_TABLE_KEYS, path);
  const caption = assertSafeText(obj.caption, `${path}.caption`, {
    minLen: 1,
    maxLen: 160,
    nonBlank: true,
  });
  const summary = assertSafeText(obj.summary, `${path}.summary`, {
    minLen: 1,
    maxLen: 400,
    nonBlank: true,
  });
  const { columns, columnKeys } = parseTableColumns(obj.columns, `${path}.columns`);
  const rows = parseTableRows(obj.rows, `${path}.rows`, columnKeys, MAX_CHART_DATA_POINTS);
  return { caption, summary, columns, rows };
}

function parseKpiDelta(value: unknown, path: string): UiBlockKpiDelta {
  const obj = asRecord(value, path);
  assertAllowedKeys(obj, REST_KPI_DELTA_KEYS, path);
  const deltaValue = assertSafeText(obj.value, `${path}.value`, {
    minLen: 1,
    maxLen: 40,
    nonBlank: true,
  });
  const direction = assertEnum<KpiDeltaDirection>(
    obj.direction,
    DELTA_DIR_SET,
    `${path}.direction`,
  );
  const out: UiBlockKpiDelta = { value: deltaValue, direction };
  if (obj.sentiment !== undefined) {
    out.sentiment = assertEnum<KpiDeltaSentiment>(
      obj.sentiment,
      DELTA_SENTIMENT_SET,
      `${path}.sentiment`,
    );
  }
  if (obj.comparison_label !== undefined) {
    out.comparison_label = assertSafeText(obj.comparison_label, `${path}.comparison_label`, {
      minLen: 1,
      maxLen: 80,
      nonBlank: true,
    });
  }
  return out;
}

function parseKpiCards(value: unknown, path: string): UiBlockKpiCard[] {
  if (!Array.isArray(value) || value.length < 1 || value.length > MAX_KPI_CARDS) {
    throw new UiBlockValidationError(path, `must contain 1..${MAX_KPI_CARDS} KPI cards`);
  }
  const seenIds = new Set<string>();
  return value.map((item, idx) => {
    const p = `${path}[${idx}]`;
    const obj = asRecord(item, p);
    assertAllowedKeys(obj, REST_KPI_CARD_KEYS, p);
    const id = assertPattern(obj.id, SAFE_KEY_RE, `${p}.id`, 1, 64);
    if (seenIds.has(id))
      throw new UiBlockValidationError(`${p}.id`, `duplicate KPI card id '${id}'`);
    seenIds.add(id);
    const label = assertSafeText(obj.label, `${p}.label`, {
      minLen: 1,
      maxLen: 120,
      nonBlank: true,
    });
    const formatted_value = assertSafeText(obj.formatted_value, `${p}.formatted_value`, {
      minLen: 1,
      maxLen: 80,
      nonBlank: true,
    });
    const out: UiBlockKpiCard = { id, label, formatted_value };
    if (obj.raw_value !== undefined) {
      if (obj.raw_value === null) {
        out.raw_value = null;
      } else if (typeof obj.raw_value === 'number') {
        if (!Number.isFinite(obj.raw_value)) {
          throw new UiBlockValidationError(`${p}.raw_value`, 'must be finite');
        }
        out.raw_value = obj.raw_value;
      } else if (typeof obj.raw_value === 'string') {
        out.raw_value = assertSafeText(obj.raw_value, `${p}.raw_value`, { minLen: 0, maxLen: 80 });
      } else {
        throw new UiBlockValidationError(
          `${p}.raw_value`,
          'must be string, finite number, or null',
        );
      }
    }
    if (obj.delta !== undefined) out.delta = parseKpiDelta(obj.delta, `${p}.delta`);
    if (obj.unit !== undefined) {
      out.unit = assertSafeText(obj.unit, `${p}.unit`, { minLen: 1, maxLen: 32, nonBlank: true });
    }
    if (obj.provenance !== undefined) {
      out.provenance = assertEnum<UiBlockProvenance>(
        obj.provenance,
        PROVENANCE_SET,
        `${p}.provenance`,
      );
    }
    if (obj.citation_refs !== undefined) {
      out.citation_refs = parseCitationRefs(obj.citation_refs, `${p}.citation_refs`);
    }
    return out;
  });
}

function parseActiveCommon(obj: Record<string, unknown>, path: string): ActiveUiBlockCommon {
  const block_id = assertUuid(obj.block_id, `${path}.block_id`);
  const title = assertSafeText(obj.title, `${path}.title`, {
    minLen: 1,
    maxLen: 160,
    nonBlank: true,
  });
  const provenance = assertEnum<UiBlockProvenance>(
    obj.provenance,
    PROVENANCE_SET,
    `${path}.provenance`,
  );
  const citation_refs = parseCitationRefs(obj.citation_refs, `${path}.citation_refs`);
  const out: ActiveUiBlockCommon = {
    schema_version: UI_BLOCK_SCHEMA_VERSION,
    block_id,
    status: 'active',
    title,
    provenance,
    citation_refs,
  };
  if (obj.subtitle !== undefined) {
    out.subtitle = assertSafeText(obj.subtitle, `${path}.subtitle`, {
      minLen: 1,
      maxLen: 300,
      nonBlank: true,
    });
  }
  if (obj.evidence_handles !== undefined) {
    out.evidence_handles = parseEvidenceHandles(obj.evidence_handles, `${path}.evidence_handles`);
  }
  if (obj.artifact_ref !== undefined) {
    out.artifact_ref = parseArtifactRef(obj.artifact_ref, `${path}.artifact_ref`);
  }
  if (obj.actions !== undefined) {
    out.actions = parseActions(obj.actions, `${path}.actions`);
  }
  return out;
}

/**
 * Strictly validate an unknown JSON value against the frozen REST `UiBlock`
 * contract (`contracts/openapi.yaml`). Throws `UiBlockValidationError` on any
 * violation (missing provenance/citations, XSS/HTML/URLs, extra keys, bounds).
 */
export function parseUiBlock(value: unknown, path = 'ui_block'): UiBlock {
  const obj = asRecord(value, path);
  if (obj.schema_version !== UI_BLOCK_SCHEMA_VERSION) {
    throw new UiBlockValidationError(`${path}.schema_version`, 'must equal 1');
  }
  const kind = assertEnum<UiBlockKind>(obj.kind, KIND_SET, `${path}.kind`);
  const status = obj.status;

  if (status === 'redacted') {
    assertAllowedKeys(obj, REST_REDACTED_KEYS, path);
    const result: RedactedUiBlock = {
      schema_version: UI_BLOCK_SCHEMA_VERSION,
      block_id: assertUuid(obj.block_id, `${path}.block_id`),
      kind,
      status: 'redacted',
      redacted_reason: assertEnum<UiBlockRedactedReason>(
        obj.redacted_reason,
        REDACTED_REASON_SET,
        `${path}.redacted_reason`,
      ),
    };
    assertPayloadByteLimit(result, path);
    return result;
  }

  if (status !== 'active') {
    throw new UiBlockValidationError(`${path}.status`, 'must be "active" or "redacted"');
  }

  if (kind === 'table') {
    assertAllowedKeys(obj, REST_TABLE_BLOCK_KEYS, path);
    const common = parseActiveCommon(obj, path);
    const dataset_ref = parseDatasetRef(obj.dataset_ref, `${path}.dataset_ref`);
    const { columns, columnKeys } = parseTableColumns(obj.columns, `${path}.columns`);
    const rows = parseTableRows(obj.rows, `${path}.rows`, columnKeys, MAX_TABLE_ROWS);
    const pagination = parseTablePagination(obj.pagination, `${path}.pagination`);
    if (rows.length > pagination.page_size) {
      throw new UiBlockValidationError(
        `${path}.rows`,
        `row count (${rows.length}) exceeds pagination.page_size (${pagination.page_size})`,
      );
    }
    const result: TableUiBlock = {
      ...common,
      kind: 'table',
      dataset_ref,
      columns,
      rows,
      pagination,
    };
    if (obj.sort !== undefined) {
      result.sort = parseTableSort(obj.sort, `${path}.sort`, columnKeys);
    }
    assertPayloadByteLimit(result, path);
    return result;
  }

  if (kind === 'chart') {
    assertAllowedKeys(obj, REST_CHART_BLOCK_KEYS, path);
    const common = parseActiveCommon(obj, path);
    const chart_type = assertEnum<ChartType>(obj.chart_type, CHART_TYPE_SET, `${path}.chart_type`);
    const x_axis = parseChartAxis(obj.x_axis, `${path}.x_axis`);
    const y_axis = parseChartAxis(obj.y_axis, `${path}.y_axis`);
    const series = parseChartSeriesList(obj.series, `${path}.series`);
    const seriesFields = new Set(series.map((s) => s.field));
    if (seriesFields.has(x_axis.field)) {
      throw new UiBlockValidationError(
        `${path}.x_axis.field`,
        `must be distinct from series fields ('${x_axis.field}')`,
      );
    }
    if (!Array.isArray(obj.data) || obj.data.length > MAX_CHART_DATA_POINTS) {
      throw new UiBlockValidationError(
        `${path}.data`,
        `must be an array of at most ${MAX_CHART_DATA_POINTS} data points`,
      );
    }
    const allowedDataKeys = new Set<string>([x_axis.field, ...seriesFields, 'row_index']);
    const data = obj.data.map((pt, idx) => {
      const p = `${path}.data[${idx}]`;
      const rec = asRecord(pt, p);
      const entries = Object.entries(rec);
      if (entries.length > MAX_CHART_SERIES + 2) {
        throw new UiBlockValidationError(p, 'exceeds maximum allowed fields');
      }
      const cleaned: Record<string, UiBlockCellValue> = {};
      for (const [k, v] of entries) {
        if (!allowedDataKeys.has(k)) {
          throw new UiBlockValidationError(`${p}.${k}`, 'undeclared chart data field');
        }
        cleaned[k] = assertCellValue(v, `${p}.${k}`);
      }
      return cleaned;
    });
    const accessible_table = parseAccessibleTable(obj.accessible_table, `${path}.accessible_table`);
    if (data.length > 0 && accessible_table.rows.length === 0) {
      throw new UiBlockValidationError(
        `${path}.accessible_table.rows`,
        'accessible table fallback rows must be populated when chart data is non-empty',
      );
    }
    const result: ChartUiBlock = {
      ...common,
      kind: 'chart',
      chart_type,
      x_axis,
      y_axis,
      series,
      data,
      accessible_table,
    };
    if (obj.dataset_ref !== undefined) {
      result.dataset_ref = parseDatasetRef(obj.dataset_ref, `${path}.dataset_ref`);
    }
    assertPayloadByteLimit(result, path);
    return result;
  }

  // kind === 'kpi_grid'
  assertAllowedKeys(obj, REST_KPI_BLOCK_KEYS, path);
  const common = parseActiveCommon(obj, path);
  const cards = parseKpiCards(obj.cards, `${path}.cards`);
  const result: KpiGridUiBlock = { ...common, kind: 'kpi_grid', cards };
  if (obj.dataset_ref !== undefined) {
    result.dataset_ref = parseDatasetRef(obj.dataset_ref, `${path}.dataset_ref`);
  }
  if (obj.row_index !== undefined) {
    result.row_index = assertNonNegSafeInt(obj.row_index, `${path}.row_index`);
  }
  assertPayloadByteLimit(result, path);
  return result;
}

/** Type guard for a REST persisted `UiBlock`. */
export function isUiBlock(value: unknown): value is UiBlock {
  try {
    parseUiBlock(value);
    return true;
  } catch {
    return false;
  }
}

// --- WebSocket `event:ui_block` (camelCase) conversion & validation ---------

const CAMEL_TO_SNAKE_MAP: Readonly<Record<string, string>> = {
  schemaVersion: 'schema_version',
  blockId: 'block_id',
  redactedReason: 'redacted_reason',
  citationRefs: 'citation_refs',
  evidenceHandles: 'evidence_handles',
  datasetRef: 'dataset_ref',
  artifactRef: 'artifact_ref',
  datasetId: 'dataset_id',
  revisionId: 'revision_id',
  artifactId: 'artifact_id',
  refId: 'ref_id',
  rowIndex: 'row_index',
  fieldId: 'field_id',
  documentId: 'document_id',
  chunkId: 'chunk_id',
  queryRunId: 'query_run_id',
  codeRunId: 'code_run_id',
  fieldIds: 'field_ids',
  riskTier: 'risk_tier',
  requiresConfirmation: 'requires_confirmation',
  confirmationPrompt: 'confirmation_prompt',
  targetRef: 'target_ref',
  dataType: 'data_type',
  pageSize: 'page_size',
  totalRows: 'total_rows',
  hasMore: 'has_more',
  nextCursor: 'next_cursor',
  columnKey: 'column_key',
  chartType: 'chart_type',
  xAxis: 'x_axis',
  yAxis: 'y_axis',
  zeroBaseline: 'zero_baseline',
  colorToken: 'color_token',
  accessibleTable: 'accessible_table',
  formattedValue: 'formatted_value',
  rawValue: 'raw_value',
  comparisonLabel: 'comparison_label',
};

const SNAKE_ONLY_KEYS = new Set(Object.values(CAMEL_TO_SNAKE_MAP));

function camelKeysToSnakeForValidation(
  value: unknown,
  path: string,
  preserveMapKeys = false,
): unknown {
  if (Array.isArray(value)) {
    return value.map((item, idx) => camelKeysToSnakeForValidation(item, `${path}[${idx}]`, false));
  }
  if (typeof value !== 'object' || value === null) {
    return value;
  }
  const obj = value as Record<string, unknown>;
  if (preserveMapKeys) {
    // Inside `cells` or chart `data[i]`, keys are column/field identifiers, not schema keys.
    return { ...obj };
  }
  const out: Record<string, unknown> = {};
  for (const [key, val] of Object.entries(obj)) {
    // Reject snake_case keys inside a camelCase WS payload to keep wire casing strict.
    if (SNAKE_ONLY_KEYS.has(key)) {
      throw new UiBlockValidationError(
        `${path}.${key}`,
        'WS ui_block event must use camelCase property names',
      );
    }
    const mapped = CAMEL_TO_SNAKE_MAP[key] ?? key;
    const childPreserve = mapped === 'cells';
    if (mapped === 'data' && Array.isArray(val)) {
      out[mapped] = val.map((pt, idx) =>
        camelKeysToSnakeForValidation(pt, `${path}.data[${idx}]`, true),
      );
    } else {
      out[mapped] = camelKeysToSnakeForValidation(val, `${path}.${key}`, childPreserve);
    }
  }
  return out;
}

/**
 * Strictly validate an unknown WS `event:ui_block` `data` payload against the
 * frozen `ChatUiBlock` contract (`contracts/websocket-envelopes.schema.json`).
 */
export function parseChatUiBlockEventData(
  value: unknown,
  path = 'event:ui_block.data',
): ChatUiBlockEventData {
  const obj = asRecord(value, path);
  assertUuid(obj.messageId, `${path}.messageId`);

  // Strip messageId before converting to REST snake_case shape for full invariant validation.
  const withoutMessageId: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(obj)) {
    if (k !== 'messageId') {
      withoutMessageId[k] = v;
    }
  }
  const normalized = camelKeysToSnakeForValidation(withoutMessageId, path);
  parseUiBlock(normalized, path);
  return value as ChatUiBlockEventData;
}

/** Type guard for WS `event:ui_block` `data` (`ChatUiBlock`). */
export function isChatUiBlockEventData(value: unknown): value is ChatUiBlockEventData {
  try {
    parseChatUiBlockEventData(value);
    return true;
  } catch {
    return false;
  }
}

/**
 * Extract and strictly validate a `ChatUiBlockEventData` from a `WsEnvelope`.
 * Returns `null` for non-`ui_block` envelopes; throws `UiBlockValidationError`
 * if an `event:ui_block` envelope carries an invalid payload.
 */
export function parseUiBlockEnvelope(envelope: WsEnvelope): ChatUiBlockEventData | null {
  if (envelope.type !== 'event' || envelope.name !== 'ui_block') {
    return null;
  }
  return parseChatUiBlockEventData(envelope.data);
}

/**
 * Normalize a validated camelCase WS `event:ui_block` payload into the
 * canonical snake_case `UiBlock` stored on `Message.ui_blocks`.
 */
export function uiBlockFromWsEvent(eventData: ChatUiBlockEventData): UiBlock {
  const validated = parseChatUiBlockEventData(eventData);
  const rest: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(validated)) {
    if (k !== 'messageId') {
      rest[k] = v;
    }
  }
  return parseUiBlock(camelKeysToSnakeForValidation(rest, 'ui_block'));
}

/**
 * Deduplicate UI blocks by `block_id` while preserving arrival order and
 * enforcing the `MAX_UI_BLOCKS_PER_MESSAGE` ceiling (ADR-0041 §3 replay safety).
 */
export function dedupeUiBlocks(blocks: readonly UiBlock[]): UiBlock[] {
  const seen = new Set<string>();
  const result: UiBlock[] = [];
  for (const block of blocks) {
    if (seen.has(block.block_id)) continue;
    seen.add(block.block_id);
    result.push(block);
    if (result.length >= MAX_UI_BLOCKS_PER_MESSAGE) break;
  }
  return result;
}

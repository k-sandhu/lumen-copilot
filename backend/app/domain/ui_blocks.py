"""Evidence-bound presentation block domain models and validators (ADR-0041, #1061).

Pure domain layer (no I/O, no ORM, no HTTP/WS transport imports). Mirrors the
frozen wire contracts in:

- ``contracts/openapi.yaml`` (``UiBlock``, ``TableUiBlock``, ``ChartUiBlock``,
  ``KpiGridUiBlock``, ``RedactedUiBlock`` — snake_case)
- ``contracts/websocket-envelopes.schema.json`` (``ChatUiBlock`` for
  ``event:ui_block`` — camelCase + ``messageId``)

Invariants enforced at construction time:
- **INV-3 (evidence binding):** Every ``status="active"`` block MUST carry
  ``provenance`` (``verbatim`` | ``derived``) and at least one verifiable
  ``citation_ref`` (and ``dataset_ref`` for tables and ``dataset_cell`` refs).
  Revoked/expired blocks serialize strictly as ``RedactedUiBlock`` shells with
  zero leaked labels, values, or source identifiers.
- **INV-7 (human approval for consequential actions):** Action affordances carry
  an explicit risk tier (``T0``..``T3``); any ``T2`` or ``T3`` action MUST set
  ``requires_confirmation=True`` and provide a non-empty ``confirmation_prompt``.
- **INV-8 (strict input bounds & injection rejection):** Closed schemas
  (``extra="forbid"``), bounded counts (max 4 blocks/message, 12 table cols,
  50 table rows, 4 chart series, 100 chart points, 6 KPI cards, 6 actions,
  64 KiB payload ceiling), finite numbers only, and zero HTML/SVG/script/event
  handlers or unauthorized URLs.
- **ADR-0041 §2 (CSV formula-injection defense):** Pure helpers neutralize
  spreadsheet operator prefixes (including leading whitespace, control chars,
  and Unicode operator variants) when rendering tables to CSV.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

# --- Frozen contract bounds (ADR-0041 / #1061) ------------------------------

UI_BLOCK_SCHEMA_VERSION: Literal[1] = 1
MAX_UI_BLOCKS_PER_MESSAGE = 4
MAX_UI_BLOCK_PAYLOAD_BYTES = 65_536
MAX_TABLE_COLUMNS = 12
MAX_TABLE_ROWS = 50
MAX_CHART_SERIES = 4
MAX_CHART_DATA_POINTS = 100
MAX_KPI_CARDS = 6
MAX_ACTIONS_PER_BLOCK = 6
MAX_CITATION_REFS = 64
MAX_EVIDENCE_HANDLES = 64
MAX_ROW_INDEX = 9_007_199_254_740_991
MAX_CELL_STRING_LENGTH = 1_000

# --- Closed vocabularies ----------------------------------------------------

UiBlockProvenance = Literal["verbatim", "derived"]
UiBlockKind = Literal["table", "chart", "kpi_grid"]
UiBlockStatus = Literal["active", "redacted"]
UiBlockRedactedReason = Literal["permission_revoked", "source_expired", "source_unavailable"]
UiBlockRiskTier = Literal["T0", "T1", "T2", "T3"]
UiBlockCitationKind = Literal[
    "document_passage",
    "dataset_cell",
    "query_execution",
    "code_run",
    "artifact",
]
UiBlockActionKind = Literal["drill_down", "refresh_query", "open_in_sandbox"]
TableColumnDataType = Literal[
    "string",
    "number",
    "integer",
    "decimal",
    "boolean",
    "date",
    "datetime",
    "currency",
    "percent",
]
TableSortDirection = Literal["asc", "desc"]
ChartType = Literal["bar", "line", "area", "pie", "scatter"]
ChartAxisType = Literal["nominal", "ordinal", "quantitative", "temporal"]
ChartColorToken = Literal[
    "series_1",
    "series_2",
    "series_3",
    "series_4",
    "accent",
    "muted",
    "positive",
    "negative",
    "warning",
]
KpiDeltaDirection = Literal["up", "down", "flat"]
KpiDeltaSentiment = Literal["positive", "negative", "neutral"]
UiBlockCellValue = str | int | float | bool | None

# --- Injection & identifier patterns ----------------------------------------

_EVIDENCE_HANDLE_RE = re.compile(r"^[SQRAWL][1-9][0-9]*$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SAFE_ACTION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_HTML_TAG_RE = re.compile(r"<\s*[/?!]?\s*[A-Za-z]")
_DANGEROUS_SCHEME_RE = re.compile(
    r"(?:javascript|vbscript)\s*:|data\s*:\s*(?:text/html|image/svg|application/)",
    re.IGNORECASE,
)
_INLINE_EVENT_HANDLER_RE = re.compile(r"\bon[a-z]{2,32}\s*=", re.IGNORECASE)
_EXTERNAL_URL_RE = re.compile(
    r"(?:https?|ftp|file)\s*://|(?<![A-Za-z0-9:])//[^\s/]+",
    re.IGNORECASE,
)
_BIDI_CONTROL_RE = re.compile(r"[\x00\u202a-\u202e\u2066-\u2069]")

# OWASP CSV Injection + ADR-0041 §2 Unicode operator variants
_CSV_FORMULA_PREFIXES = frozenset(
    {
        "=",
        "+",
        "-",
        "@",
        "\t",
        "\r",
        "\n",
        "\uff1d",  # FULLWIDTH EQUALS SIGN
        "\uff0b",  # FULLWIDTH PLUS SIGN
        "\uff0d",  # FULLWIDTH HYPHEN-MINUS
        "\uff20",  # FULLWIDTH COMMERCIAL AT
        "\u2212",  # MINUS SIGN
        "\u207a",  # SUPERSCRIPT PLUS SIGN
        "\u207b",  # SUPERSCRIPT MINUS
        "\ufe62",  # SMALL PLUS SIGN
        "\ufe63",  # SMALL HYPHEN-MINUS
        "\ufe66",  # SMALL EQUALS SIGN
    }
)
_CSV_IGNORABLE_LEADING = frozenset(
    {
        "\u200b",  # ZERO WIDTH SPACE
        "\u200c",  # ZERO WIDTH NON-JOINER
        "\u200d",  # ZERO WIDTH JOINER
        "\u200e",  # LEFT-TO-RIGHT MARK
        "\u200f",  # RIGHT-TO-LEFT MARK
        "\u2060",  # WORD JOINER
        "\ufeff",  # BOM / ZERO WIDTH NO-BREAK SPACE
    }
)


def _validate_safe_text(
    value: str,
    *,
    field_name: str,
    forbid_urls: bool = True,
) -> str:
    """Reject HTML/SVG tags, script/event injections, control chars, and external URLs."""
    if _BIDI_CONTROL_RE.search(value):
        raise ValueError(f"{field_name} contains forbidden NUL or bidi control characters.")
    if _HTML_TAG_RE.search(value):
        raise ValueError(f"{field_name} must not contain HTML or SVG markup.")
    if _DANGEROUS_SCHEME_RE.search(value):
        raise ValueError(f"{field_name} contains a forbidden script or data URI scheme.")
    if _INLINE_EVENT_HANDLER_RE.search(value):
        raise ValueError(f"{field_name} contains a forbidden inline event handler.")
    if forbid_urls and _EXTERNAL_URL_RE.search(value):
        raise ValueError(f"{field_name} must not contain external URLs.")
    return value


def _validate_cell_value(value: UiBlockCellValue, *, field_name: str = "cell") -> UiBlockCellValue:
    """Validate one primitive table/chart cell value (INV-8)."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value < -MAX_ROW_INDEX or value > MAX_ROW_INDEX:
            raise ValueError(f"{field_name} integer exceeds safe JSON integer bounds.")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be a finite number (NaN/Infinity rejected).")
        return value
    if len(value) > MAX_CELL_STRING_LENGTH:
        raise ValueError(f"{field_name} string exceeds {MAX_CELL_STRING_LENGTH} characters.")
    return _validate_safe_text(value, field_name=field_name, forbid_urls=True)


# --- Base model -------------------------------------------------------------


class _UiBlockModel(BaseModel):
    """Frozen, closed Pydantic v2 base with exact snake_case <-> camelCase parity."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        alias_generator=to_camel,
    )


# --- Shared provenance, reference, and action schemas -----------------------


class UiBlockDatasetRef(_UiBlockModel):
    """Exact immutable dataset revision reference (ADR-0040)."""

    dataset_id: UUID
    revision_id: UUID


class UiBlockArtifactRef(_UiBlockModel):
    """Exact immutable presentation artifact revision reference (ADR-0041)."""

    artifact_id: UUID
    revision_id: UUID


class UiBlockCitationRef(_UiBlockModel):
    """Verifiable evidence binding attached to a block or KPI card (INV-3)."""

    handle: str = Field(min_length=2, max_length=32)
    kind: UiBlockCitationKind
    ref_id: UUID
    dataset_ref: UiBlockDatasetRef | None = None
    row_index: int | None = Field(default=None, ge=0, le=MAX_ROW_INDEX)
    field_id: UUID | None = None
    document_id: UUID | None = None
    chunk_id: UUID | None = None

    @field_validator("handle")
    @classmethod
    def _check_handle(cls, value: str) -> str:
        if not _EVIDENCE_HANDLE_RE.fullmatch(value):
            raise ValueError("Citation handle must match ^[SQRAWL][1-9][0-9]*$.")
        return value

    @model_validator(mode="after")
    def _check_kind_requirements(self) -> UiBlockCitationRef:
        if self.kind == "dataset_cell":
            if self.dataset_ref is None or self.row_index is None or self.field_id is None:
                raise ValueError(
                    "dataset_cell citation_ref requires dataset_ref, row_index, and field_id."
                )
        return self


class UiBlockActionTargetRef(_UiBlockModel):
    """Opaque server-verified identifiers for an action affordance (zero SQL/URLs)."""

    dataset_id: UUID | None = None
    revision_id: UUID | None = None
    artifact_id: UUID | None = None
    query_run_id: UUID | None = None
    code_run_id: UUID | None = None
    field_ids: tuple[UUID, ...] | None = Field(default=None, min_length=1, max_length=12)

    @field_validator("field_ids")
    @classmethod
    def _unique_field_ids(cls, value: tuple[UUID, ...] | None) -> tuple[UUID, ...] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("target_ref.field_ids must contain distinct UUIDs.")
        return value


class UiBlockAction(_UiBlockModel):
    """Governed action affordance with explicit risk tier & confirmation metadata."""

    id: str = Field(min_length=1, max_length=64)
    kind: UiBlockActionKind
    label: str = Field(min_length=1, max_length=80)
    risk_tier: UiBlockRiskTier
    requires_confirmation: bool
    confirmation_prompt: str | None = Field(default=None, min_length=1, max_length=300)
    target_ref: UiBlockActionTargetRef | None = None

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        if not _SAFE_ACTION_ID_RE.fullmatch(value):
            raise ValueError("Action id must match ^[A-Za-z0-9_.:-]+$.")
        return value

    @field_validator("label")
    @classmethod
    def _check_label(cls, value: str) -> str:
        return _validate_safe_text(value.strip(), field_name="action.label")

    @field_validator("confirmation_prompt")
    @classmethod
    def _check_prompt(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("action.confirmation_prompt must be non-empty when provided.")
        return _validate_safe_text(cleaned, field_name="action.confirmation_prompt")

    @model_validator(mode="after")
    def _enforce_risk_tier_confirmation(self) -> UiBlockAction:
        # INV-7: Consequential T2+ actions must require explicit human confirmation.
        if self.risk_tier in {"T2", "T3"} and not self.requires_confirmation:
            raise ValueError(
                f"Action '{self.id}' with risk_tier={self.risk_tier} MUST set "
                "requires_confirmation=True (INV-7)."
            )
        if self.requires_confirmation and not self.confirmation_prompt:
            raise ValueError(
                f"Action '{self.id}' with requires_confirmation=True MUST provide "
                "a non-empty confirmation_prompt."
            )
        return self


# --- Table block schemas ----------------------------------------------------


class TableColumn(_UiBlockModel):
    """Typed column descriptor for a native evidence-bound table."""

    field_id: UUID | None = None
    key: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    data_type: TableColumnDataType
    unit: str | None = Field(default=None, min_length=1, max_length=32)
    nullable: bool | None = None
    sortable: bool | None = None

    @field_validator("key")
    @classmethod
    def _check_key(cls, value: str) -> str:
        if not _SAFE_KEY_RE.fullmatch(value):
            raise ValueError("Column key must match ^[A-Za-z0-9_.-]+$.")
        return value

    @field_validator("label")
    @classmethod
    def _check_label(cls, value: str) -> str:
        return _validate_safe_text(value, field_name="column.label")

    @field_validator("unit")
    @classmethod
    def _check_unit(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_safe_text(value, field_name="column.unit")


class TableRow(_UiBlockModel):
    """One bounded row carrying typed primitive cells and optional lineage row ordinal."""

    row_index: int | None = Field(default=None, ge=0, le=MAX_ROW_INDEX)
    cells: dict[str, UiBlockCellValue]

    @field_validator("cells")
    @classmethod
    def _check_cells(cls, value: dict[str, UiBlockCellValue]) -> dict[str, UiBlockCellValue]:
        if len(value) > MAX_TABLE_COLUMNS:
            raise ValueError(f"Table row exceeds maximum {MAX_TABLE_COLUMNS} columns.")
        validated: dict[str, UiBlockCellValue] = {}
        for k, v in value.items():
            if not _SAFE_KEY_RE.fullmatch(k):
                raise ValueError(f"Invalid cell column key '{k}'.")
            validated[k] = _validate_cell_value(v, field_name=f"cells[{k}]")
        return validated


class TablePagination(_UiBlockModel):
    """Bounded pagination metadata for a table block."""

    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=MAX_TABLE_ROWS)
    total_rows: int = Field(ge=0)
    has_more: bool
    next_cursor: str | None = Field(default=None, max_length=512)

    @field_validator("next_cursor")
    @classmethod
    def _check_cursor(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_safe_text(value, field_name="pagination.next_cursor")


class TableSort(_UiBlockModel):
    """Explicit sort state for a table block."""

    column_key: str = Field(min_length=1, max_length=64)
    direction: TableSortDirection

    @field_validator("column_key")
    @classmethod
    def _check_column_key(cls, value: str) -> str:
        if not _SAFE_KEY_RE.fullmatch(value):
            raise ValueError("sort.column_key must match ^[A-Za-z0-9_.-]+$.")
        return value


# --- Chart block schemas ----------------------------------------------------


class ChartAxis(_UiBlockModel):
    """Declarative Vega-Lite-like axis descriptor (data-only, zero code/formatters)."""

    field: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    type: ChartAxisType
    unit: str | None = Field(default=None, min_length=1, max_length=32)
    zero_baseline: bool | None = None

    @field_validator("field")
    @classmethod
    def _check_field(cls, value: str) -> str:
        if not _SAFE_KEY_RE.fullmatch(value):
            raise ValueError("axis.field must match ^[A-Za-z0-9_.-]+$.")
        return value

    @field_validator("label")
    @classmethod
    def _check_label(cls, value: str) -> str:
        return _validate_safe_text(value, field_name="axis.label")

    @field_validator("unit")
    @classmethod
    def _check_unit(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_safe_text(value, field_name="axis.unit")


class ChartSeries(_UiBlockModel):
    """One plotted series bound to a verified numeric data field."""

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    field: str = Field(min_length=1, max_length=64)
    unit: str | None = Field(default=None, min_length=1, max_length=32)
    color_token: ChartColorToken | None = None

    @field_validator("id", "field")
    @classmethod
    def _check_identifiers(cls, value: str) -> str:
        if not _SAFE_KEY_RE.fullmatch(value):
            raise ValueError("Series id/field must match ^[A-Za-z0-9_.-]+$.")
        return value

    @field_validator("label")
    @classmethod
    def _check_label(cls, value: str) -> str:
        return _validate_safe_text(value, field_name="series.label")

    @field_validator("unit")
    @classmethod
    def _check_unit(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_safe_text(value, field_name="series.unit")


class ChartAccessibleTable(_UiBlockModel):
    """Mandatory accessible HTML table fallback payload for every chart (ADR-0041 §2)."""

    caption: str = Field(min_length=1, max_length=160)
    summary: str = Field(min_length=1, max_length=400)
    columns: tuple[TableColumn, ...] = Field(min_length=1, max_length=MAX_TABLE_COLUMNS)
    rows: tuple[TableRow, ...] = Field(max_length=MAX_CHART_DATA_POINTS)

    @field_validator("caption")
    @classmethod
    def _check_caption(cls, value: str) -> str:
        return _validate_safe_text(value, field_name="accessible_table.caption")

    @field_validator("summary")
    @classmethod
    def _check_summary(cls, value: str) -> str:
        return _validate_safe_text(value, field_name="accessible_table.summary")

    @model_validator(mode="after")
    def _check_column_row_consistency(self) -> ChartAccessibleTable:
        col_keys = [c.key for c in self.columns]
        if len(set(col_keys)) != len(col_keys):
            raise ValueError("accessible_table.columns must have distinct keys.")
        valid_keys = set(col_keys)
        for idx, row in enumerate(self.rows):
            unknown = set(row.cells.keys()) - valid_keys
            if unknown:
                raise ValueError(
                    f"accessible_table.rows[{idx}] references unknown columns: {sorted(unknown)}."
                )
        return self


# --- KPI grid block schemas -------------------------------------------------


class KpiDelta(_UiBlockModel):
    """Typed comparative delta for a KPI metric card."""

    value: str = Field(min_length=1, max_length=40)
    direction: KpiDeltaDirection
    sentiment: KpiDeltaSentiment | None = None
    comparison_label: str | None = Field(default=None, min_length=1, max_length=80)

    @field_validator("value")
    @classmethod
    def _check_value(cls, value: str) -> str:
        return _validate_safe_text(value, field_name="delta.value")

    @field_validator("comparison_label")
    @classmethod
    def _check_comparison_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_safe_text(value, field_name="delta.comparison_label")


class KpiMetricCard(_UiBlockModel):
    """One typed metric card in a KPI grid."""

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    formatted_value: str = Field(min_length=1, max_length=80)
    raw_value: str | int | float | None = None
    delta: KpiDelta | None = None
    unit: str | None = Field(default=None, min_length=1, max_length=32)
    provenance: UiBlockProvenance | None = None
    citation_refs: tuple[UiBlockCitationRef, ...] | None = Field(
        default=None, min_length=1, max_length=MAX_CITATION_REFS
    )

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        if not _SAFE_KEY_RE.fullmatch(value):
            raise ValueError("KPI card id must match ^[A-Za-z0-9_.-]+$.")
        return value

    @field_validator("label")
    @classmethod
    def _check_label(cls, value: str) -> str:
        return _validate_safe_text(value, field_name="kpi.label")

    @field_validator("formatted_value")
    @classmethod
    def _check_formatted_value(cls, value: str) -> str:
        return _validate_safe_text(value, field_name="kpi.formatted_value")

    @field_validator("raw_value")
    @classmethod
    def _check_raw_value(cls, value: str | int | float | None) -> str | int | float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("kpi.raw_value must be string, number, or null (not boolean).")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("kpi.raw_value must be finite.")
        if isinstance(value, str):
            if len(value) > 80:
                raise ValueError("kpi.raw_value string exceeds 80 characters.")
            return _validate_safe_text(value, field_name="kpi.raw_value")
        return value

    @field_validator("unit")
    @classmethod
    def _check_unit(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_safe_text(value, field_name="kpi.unit")


# --- Concrete discriminated UiBlock variants --------------------------------


class _ActiveUiBlockBase(_UiBlockModel):
    """Shared evidence-bound envelope fields for active presentation blocks."""

    schema_version: Literal[1] = UI_BLOCK_SCHEMA_VERSION
    block_id: UUID
    status: Literal["active"] = "active"
    title: str = Field(min_length=1, max_length=160)
    subtitle: str | None = Field(default=None, min_length=1, max_length=300)
    provenance: UiBlockProvenance
    citation_refs: tuple[UiBlockCitationRef, ...] = Field(
        min_length=1, max_length=MAX_CITATION_REFS
    )
    evidence_handles: tuple[str, ...] | None = Field(default=None, max_length=MAX_EVIDENCE_HANDLES)
    artifact_ref: UiBlockArtifactRef | None = None
    actions: tuple[UiBlockAction, ...] | None = Field(
        default=None, max_length=MAX_ACTIONS_PER_BLOCK
    )

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("title must be non-empty.")
        return _validate_safe_text(cleaned, field_name="title")

    @field_validator("subtitle")
    @classmethod
    def _check_subtitle(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_safe_text(value, field_name="subtitle")

    @field_validator("evidence_handles")
    @classmethod
    def _check_handles(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        if len(set(value)) != len(value):
            raise ValueError("evidence_handles must not contain duplicates.")
        for handle in value:
            if not _EVIDENCE_HANDLE_RE.fullmatch(handle):
                raise ValueError(f"Invalid evidence handle '{handle}'.")
        return value

    @field_validator("actions")
    @classmethod
    def _check_unique_actions(
        cls, value: tuple[UiBlockAction, ...] | None
    ) -> tuple[UiBlockAction, ...] | None:
        if value is None:
            return None
        ids = [a.id for a in value]
        if len(set(ids)) != len(ids):
            raise ValueError("actions must have distinct ids.")
        return value

    def to_rest_dict(self) -> dict[str, Any]:
        """Serialize to exact OpenAPI ``UiBlock`` snake_case JSON object."""
        return self.model_dump(mode="json", by_alias=False, exclude_none=True)

    def to_ws_event_data(self, message_id: UUID) -> dict[str, Any]:
        """Serialize to exact WS ``event:ui_block`` ``ChatUiBlock`` camelCase payload."""
        payload = self.model_dump(mode="json", by_alias=True, exclude_none=True)
        payload["messageId"] = str(message_id)
        return payload

    def _enforce_payload_size(self) -> None:
        raw = json.dumps(self.to_rest_dict(), separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        if len(raw) > MAX_UI_BLOCK_PAYLOAD_BYTES:
            raise ValueError(
                f"UiBlock serialized payload ({len(raw)} bytes) exceeds "
                f"MAX_UI_BLOCK_PAYLOAD_BYTES ({MAX_UI_BLOCK_PAYLOAD_BYTES})."
            )


class TableUiBlock(_ActiveUiBlockBase):
    """Evidence-bound analytical table block (ADR-0041)."""

    kind: Literal["table"] = "table"
    dataset_ref: UiBlockDatasetRef
    columns: tuple[TableColumn, ...] = Field(min_length=1, max_length=MAX_TABLE_COLUMNS)
    rows: tuple[TableRow, ...] = Field(max_length=MAX_TABLE_ROWS)
    pagination: TablePagination
    sort: TableSort | None = None

    @model_validator(mode="after")
    def _validate_table_invariants(self) -> TableUiBlock:
        col_keys = [c.key for c in self.columns]
        if len(set(col_keys)) != len(col_keys):
            raise ValueError("Table columns must have distinct keys.")
        field_ids = [c.field_id for c in self.columns if c.field_id is not None]
        if len(set(field_ids)) != len(field_ids):
            raise ValueError("Table columns must have distinct field_ids when provided.")

        valid_keys = set(col_keys)
        for idx, row in enumerate(self.rows):
            unknown = set(row.cells.keys()) - valid_keys
            if unknown:
                raise ValueError(
                    f"Table row[{idx}] references unknown column(s): {sorted(unknown)}."
                )

        if len(self.rows) > self.pagination.page_size:
            raise ValueError(
                f"Table row count ({len(self.rows)}) exceeds pagination.page_size "
                f"({self.pagination.page_size})."
            )
        if self.sort is not None and self.sort.column_key not in valid_keys:
            raise ValueError(f"Table sort.column_key '{self.sort.column_key}' not in columns.")

        self._enforce_payload_size()
        return self


class ChartUiBlock(_ActiveUiBlockBase):
    """Evidence-bound declarative chart block with mandatory accessible table fallback."""

    kind: Literal["chart"] = "chart"
    dataset_ref: UiBlockDatasetRef | None = None
    chart_type: ChartType
    x_axis: ChartAxis
    y_axis: ChartAxis
    series: tuple[ChartSeries, ...] = Field(min_length=1, max_length=MAX_CHART_SERIES)
    data: tuple[dict[str, UiBlockCellValue], ...] = Field(max_length=MAX_CHART_DATA_POINTS)
    accessible_table: ChartAccessibleTable

    @field_validator("data")
    @classmethod
    def _validate_data_points(
        cls, value: tuple[dict[str, UiBlockCellValue], ...]
    ) -> tuple[dict[str, UiBlockCellValue], ...]:
        validated_points: list[dict[str, UiBlockCellValue]] = []
        for idx, point in enumerate(value):
            if len(point) > MAX_CHART_SERIES + 2:
                raise ValueError(f"Chart data[{idx}] exceeds max allowed fields.")
            cleaned: dict[str, UiBlockCellValue] = {}
            for k, v in point.items():
                if not _SAFE_KEY_RE.fullmatch(k):
                    raise ValueError(f"Invalid chart data key '{k}'.")
                cleaned[k] = _validate_cell_value(v, field_name=f"data[{idx}].{k}")
            validated_points.append(cleaned)
        return tuple(validated_points)

    @model_validator(mode="after")
    def _validate_chart_invariants(self) -> ChartUiBlock:
        series_ids = [s.id for s in self.series]
        if len(set(series_ids)) != len(series_ids):
            raise ValueError("Chart series must have distinct ids.")
        series_fields = [s.field for s in self.series]
        if len(set(series_fields)) != len(series_fields):
            raise ValueError("Chart series must have distinct fields.")
        if self.x_axis.field in series_fields:
            raise ValueError(
                f"Chart x_axis.field '{self.x_axis.field}' must be distinct from y series fields."
            )

        # Reject mixed y units across series (ADR-0041 §1).
        units = {s.unit for s in self.series if s.unit is not None}
        if len(units) > 1:
            raise ValueError(f"Chart series must not mix y-axis units: {sorted(units)}.")

        allowed_data_keys = {self.x_axis.field, *series_fields, "row_index"}
        for idx, point in enumerate(self.data):
            unknown = set(point.keys()) - allowed_data_keys
            if unknown:
                raise ValueError(
                    f"Chart data[{idx}] contains undeclared field(s): {sorted(unknown)}."
                )

        if len(self.data) > 0 and len(self.accessible_table.rows) == 0:
            raise ValueError(
                "Chart with non-empty data MUST populate accessible_table.rows (ADR-0041 §2)."
            )

        self._enforce_payload_size()
        return self


class KpiGridUiBlock(_ActiveUiBlockBase):
    """Evidence-bound KPI metric card grid block."""

    kind: Literal["kpi_grid"] = "kpi_grid"
    dataset_ref: UiBlockDatasetRef | None = None
    row_index: int | None = Field(default=None, ge=0, le=MAX_ROW_INDEX)
    cards: tuple[KpiMetricCard, ...] = Field(min_length=1, max_length=MAX_KPI_CARDS)

    @model_validator(mode="after")
    def _validate_kpi_invariants(self) -> KpiGridUiBlock:
        card_ids = [c.id for c in self.cards]
        if len(set(card_ids)) != len(card_ids):
            raise ValueError("KPI grid cards must have distinct ids.")
        self._enforce_payload_size()
        return self

    def to_rest_dict(self) -> dict[str, Any]:
        """Preserve explicit ``raw_value=None`` distinct from missing (ADR-0041 §1)."""
        payload = super().to_rest_dict()
        cards_out = payload.get("cards", [])
        for card_model, card_dict in zip(self.cards, cards_out, strict=True):
            if "raw_value" in card_model.model_fields_set and card_model.raw_value is None:
                card_dict["raw_value"] = None
        return payload

    def to_ws_event_data(self, message_id: UUID) -> dict[str, Any]:
        payload = super().to_ws_event_data(message_id)
        cards_out = payload.get("cards", [])
        for card_model, card_dict in zip(self.cards, cards_out, strict=True):
            if "raw_value" in card_model.model_fields_set and card_model.raw_value is None:
                card_dict["rawValue"] = None
        return payload


class RedactedUiBlock(_UiBlockModel):
    """Minimal placeholder shell when provenance is revoked, expired, or unavailable."""

    schema_version: Literal[1] = UI_BLOCK_SCHEMA_VERSION
    block_id: UUID
    kind: UiBlockKind
    status: Literal["redacted"] = "redacted"
    redacted_reason: UiBlockRedactedReason

    def to_rest_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=False, exclude_none=True)

    def to_ws_event_data(self, message_id: UUID) -> dict[str, Any]:
        payload = self.model_dump(mode="json", by_alias=True, exclude_none=True)
        payload["messageId"] = str(message_id)
        return payload


UiBlock = Annotated[
    TableUiBlock | ChartUiBlock | KpiGridUiBlock | RedactedUiBlock,
    Field(union_mode="left_to_right"),
]

_UI_BLOCK_ADAPTER: TypeAdapter[UiBlock] = TypeAdapter(UiBlock)


def validate_ui_block(payload: Mapping[str, Any] | UiBlock) -> UiBlock:
    """Parse and strictly validate any UiBlock (snake_case or camelCase)."""
    if isinstance(payload, TableUiBlock | ChartUiBlock | KpiGridUiBlock | RedactedUiBlock):
        return payload
    return _UI_BLOCK_ADAPTER.validate_python(dict(payload))


def validate_ui_blocks_for_message(blocks: Sequence[UiBlock]) -> tuple[UiBlock, ...]:
    """Validate message-level UI block bounds (max 4 blocks, distinct block_ids)."""
    if len(blocks) > MAX_UI_BLOCKS_PER_MESSAGE:
        raise ValueError(
            f"Message exceeds maximum {MAX_UI_BLOCKS_PER_MESSAGE} UI blocks (got {len(blocks)})."
        )
    seen_ids: set[UUID] = set()
    for block in blocks:
        if block.block_id in seen_ids:
            raise ValueError(f"Duplicate UI block_id '{block.block_id}' in message.")
        seen_ids.add(block.block_id)
    return tuple(blocks)


def redact_ui_block(
    block: UiBlock,
    *,
    reason: UiBlockRedactedReason = "permission_revoked",
) -> RedactedUiBlock:
    """Project any UiBlock to a leak-free redacted shell (ADR-0041 §3, INV-2)."""
    return RedactedUiBlock(
        schema_version=UI_BLOCK_SCHEMA_VERSION,
        block_id=block.block_id,
        kind=block.kind,
        status="redacted",
        redacted_reason=reason,
    )


# --- Formula-injection sanitization helpers (ADR-0041 §2 / OWASP CSV) -------


def _first_significant_char(text: str) -> str:
    """Return the first non-whitespace, non-control, non-zero-width character."""
    for ch in text:
        if ch in _CSV_IGNORABLE_LEADING:
            continue
        code = ord(ch)
        if code <= 0x20 or (0x7F <= code <= 0x9F) or ch.isspace():
            continue
        return ch
    return ""


def sanitize_csv_cell(value: UiBlockCellValue) -> str:
    """Sanitize a cell value for RFC-4180 CSV export, neutralizing formula injection.

    - Canonical numeric values (int, finite float) stay unquoted numeric strings.
    - Booleans serialize as ``true`` / ``false``; ``None`` serializes as ``""``.
    - Untrusted text values starting with spreadsheet operators (``=``, ``+``,
      ``-``, ``@``, ``\\t``, ``\\r``, ``\\n``, or Unicode equivalents), even
      when preceded by whitespace, control chars, or zero-width chars, are
      neutralized with a leading single quote ``'``.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Cannot export non-finite float to CSV.")
        return str(value)

    cleaned = value.replace("\x00", "")
    if not cleaned:
        return ""

    first_raw = cleaned[0]
    first_sig = _first_significant_char(cleaned)
    needs_neutralize = (
        first_raw in _CSV_FORMULA_PREFIXES
        or first_sig in _CSV_FORMULA_PREFIXES
        or ord(first_raw) < 0x20
        or first_raw in _CSV_IGNORABLE_LEADING
    )
    if needs_neutralize:
        return f"'{cleaned}"
    return cleaned


def sanitize_table_row_for_csv(
    columns: Sequence[TableColumn],
    row: TableRow,
) -> list[str]:
    """Extract and sanitize one table row in canonical column order for CSV export."""
    return [sanitize_csv_cell(row.cells.get(col.key)) for col in columns]


def render_table_to_safe_csv(block: TableUiBlock) -> str:
    """Render an active TableUiBlock to RFC-4180 CSV with formula-safe headers and cells."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, dialect="excel", quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    writer.writerow([sanitize_csv_cell(col.label) for col in block.columns])
    for row in block.rows:
        writer.writerow(sanitize_table_row_for_csv(block.columns, row))
    return buf.getvalue()

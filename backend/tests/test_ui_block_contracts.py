"""Contract & security tests for evidence-bound presentation blocks (#1061, ADR-0041).

Verifies:
1. Schema parity between ``contracts/openapi.yaml``,
   ``contracts/websocket-envelopes.schema.json``, ``app.domain.ui_blocks``, and
   ``app.realtime.envelopes.ui_block``.
2. Positive round-trip validation for ``table``, ``chart`` (bar/line/area/pie/scatter),
   ``kpi_grid``, ``redacted`` shells, and governed action affordances.
3. Negative tests for INV-3 (missing provenance/citations, dataset_cell lineage,
   redacted non-disclosure), INV-7 (T2/T3 confirmation enforcement), INV-8
   (XSS/HTML/SVG/script/URL/extra-key/non-finite/bounds/oversized rejection),
   and ADR-0041 §2 CSV formula-injection sanitization.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

from app.domain.ui_blocks import (
    MAX_CHART_DATA_POINTS,
    MAX_CHART_SERIES,
    MAX_KPI_CARDS,
    MAX_TABLE_COLUMNS,
    MAX_TABLE_ROWS,
    MAX_UI_BLOCKS_PER_MESSAGE,
    ChartAccessibleTable,
    ChartAxis,
    ChartSeries,
    ChartUiBlock,
    KpiDelta,
    KpiGridUiBlock,
    KpiMetricCard,
    RedactedUiBlock,
    TableColumn,
    TablePagination,
    TableRow,
    TableSort,
    TableUiBlock,
    UiBlockAction,
    UiBlockActionTargetRef,
    UiBlockArtifactRef,
    UiBlockCitationRef,
    UiBlockDatasetRef,
    redact_ui_block,
    render_table_to_safe_csv,
    sanitize_csv_cell,
    validate_ui_block,
    validate_ui_blocks_for_message,
)
from app.realtime import envelopes

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def ws_schema() -> dict[str, Any]:
    return json.loads(
        (_REPO_ROOT / "contracts" / "websocket-envelopes.schema.json").read_text(encoding="utf-8")
    )


@pytest.fixture(scope="module")
def openapi_spec() -> dict[str, Any]:
    return yaml.safe_load((_REPO_ROOT / "contracts" / "openapi.yaml").read_text(encoding="utf-8"))


def _openapi_validator(spec: dict[str, Any], schema_name: str) -> Draft202012Validator:
    return Draft202012Validator(
        {"components": spec["components"], "$ref": f"#/components/schemas/{schema_name}"},
        format_checker=FormatChecker(),
    )


def _ws_validator(schema: dict[str, Any]) -> Draft202012Validator:
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _sample_dataset_ref() -> UiBlockDatasetRef:
    return UiBlockDatasetRef(dataset_id=uuid.uuid4(), revision_id=uuid.uuid4())


def _sample_citation_ref(dataset_ref: UiBlockDatasetRef | None = None) -> UiBlockCitationRef:
    if dataset_ref is not None:
        return UiBlockCitationRef(
            handle="Q1",
            kind="dataset_cell",
            ref_id=uuid.uuid4(),
            dataset_ref=dataset_ref,
            row_index=0,
            field_id=uuid.uuid4(),
        )
    return UiBlockCitationRef(
        handle="S1",
        kind="document_passage",
        ref_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        chunk_id=uuid.uuid4(),
    )


def _sample_table_block() -> TableUiBlock:
    ds_ref = _sample_dataset_ref()
    col_region = uuid.uuid4()
    col_rev = uuid.uuid4()
    return TableUiBlock(
        block_id=uuid.uuid4(),
        title="Q4 Regional Revenue",
        subtitle="Verified ledger snapshot",
        provenance="verbatim",
        citation_refs=(_sample_citation_ref(ds_ref),),
        evidence_handles=("Q1", "A1"),
        dataset_ref=ds_ref,
        artifact_ref=UiBlockArtifactRef(artifact_id=uuid.uuid4(), revision_id=uuid.uuid4()),
        columns=(
            TableColumn(
                field_id=col_region,
                key="region",
                label="Region",
                data_type="string",
                nullable=False,
                sortable=True,
            ),
            TableColumn(
                field_id=col_rev,
                key="revenue",
                label="Revenue",
                data_type="currency",
                unit="USD",
                nullable=False,
                sortable=True,
            ),
        ),
        rows=(
            TableRow(row_index=0, cells={"region": "North America", "revenue": 1250000.5}),
            TableRow(row_index=1, cells={"region": "EMEA", "revenue": None}),
        ),
        pagination=TablePagination(
            page=1,
            page_size=25,
            total_rows=2,
            has_more=False,
            next_cursor=None,
        ),
        sort=TableSort(column_key="revenue", direction="desc"),
        actions=(
            UiBlockAction(
                id="drill-region",
                kind="drill_down",
                label="Inspect region breakdown",
                risk_tier="T0",
                requires_confirmation=False,
                target_ref=UiBlockActionTargetRef(
                    dataset_id=ds_ref.dataset_id,
                    revision_id=ds_ref.revision_id,
                    field_ids=(col_region, col_rev),
                ),
            ),
            UiBlockAction(
                id="refresh-q4",
                kind="refresh_query",
                label="Refresh source query",
                risk_tier="T2",
                requires_confirmation=True,
                confirmation_prompt="Re-run the governed SQL query against live data?",
                target_ref=UiBlockActionTargetRef(query_run_id=uuid.uuid4()),
            ),
            UiBlockAction(
                id="sandbox-analysis",
                kind="open_in_sandbox",
                label="Open in Python sandbox",
                risk_tier="T1",
                requires_confirmation=False,
                target_ref=UiBlockActionTargetRef(
                    dataset_id=ds_ref.dataset_id,
                    revision_id=ds_ref.revision_id,
                ),
            ),
        ),
    )


def _sample_chart_block(chart_type: str = "bar") -> ChartUiBlock:
    ds_ref = _sample_dataset_ref()
    return ChartUiBlock(
        block_id=uuid.uuid4(),
        title="Monthly Active Accounts",
        provenance="derived",
        citation_refs=(_sample_citation_ref(ds_ref),),
        evidence_handles=("Q1", "R1"),
        dataset_ref=ds_ref,
        chart_type=chart_type,  # type: ignore[arg-type]
        x_axis=ChartAxis(field="month", label="Month", type="temporal"),
        y_axis=ChartAxis(
            field="accounts",
            label="Active Accounts",
            type="quantitative",
            unit="accounts",
            zero_baseline=True,
        ),
        series=(
            ChartSeries(
                id="active",
                label="Active",
                field="accounts",
                unit="accounts",
                color_token="series_1",
            ),
            ChartSeries(
                id="new",
                label="New",
                field="new_accounts",
                unit="accounts",
                color_token="series_2",
            ),
        ),
        data=(
            {"month": "2026-01", "accounts": 120, "new_accounts": 15, "row_index": 0},
            {"month": "2026-02", "accounts": 145, "new_accounts": 25, "row_index": 1},
        ),
        accessible_table=ChartAccessibleTable(
            caption="Monthly Active Accounts (Jan-Feb 2026)",
            summary="Two months of active and new account counts derived from Q1.",
            columns=(
                TableColumn(key="month", label="Month", data_type="string"),
                TableColumn(key="accounts", label="Active", data_type="integer", unit="accounts"),
                TableColumn(key="new_accounts", label="New", data_type="integer", unit="accounts"),
            ),
            rows=(
                TableRow(
                    row_index=0,
                    cells={"month": "2026-01", "accounts": 120, "new_accounts": 15},
                ),
                TableRow(
                    row_index=1,
                    cells={"month": "2026-02", "accounts": 145, "new_accounts": 25},
                ),
            ),
        ),
    )


def _sample_kpi_block() -> KpiGridUiBlock:
    ds_ref = _sample_dataset_ref()
    return KpiGridUiBlock(
        block_id=uuid.uuid4(),
        title="Executive Summary KPIs",
        provenance="verbatim",
        citation_refs=(_sample_citation_ref(),),
        evidence_handles=("S1",),
        dataset_ref=ds_ref,
        row_index=0,
        cards=(
            KpiMetricCard(
                id="arr",
                label="Annual Recurring Revenue",
                formatted_value="$12.4M",
                raw_value="12400000.00",
                unit="USD",
                delta=KpiDelta(
                    value="+14.2%",
                    direction="up",
                    sentiment="positive",
                    comparison_label="vs prior quarter",
                ),
                provenance="verbatim",
                citation_refs=(_sample_citation_ref(ds_ref),),
            ),
            KpiMetricCard(
                id="churn",
                label="Net Churn",
                formatted_value="N/A",
                raw_value=None,
                unit="%",
            ),
        ),
    )


# --- Contract structural & round-trip parity tests --------------------------


def test_contracts_register_ui_block_in_ws_and_openapi(
    ws_schema: dict[str, Any],
    openapi_spec: dict[str, Any],
) -> None:
    Draft202012Validator.check_schema(ws_schema)
    mapping = ws_schema["x-chatStream"]["mapping"]
    assert mapping["event.data[name=ui_block]"] == "#/$defs/ChatUiBlock"
    assert "event:ui_block(ChatUiBlock)" in ws_schema["x-chatStream"]["lifecycle"]

    schemas = openapi_spec["components"]["schemas"]
    for name in ("UiBlock", "TableUiBlock", "ChartUiBlock", "KpiGridUiBlock", "RedactedUiBlock"):
        assert name in schemas

    msg_props = schemas["Message"]["properties"]
    assert "ui_blocks" in msg_props
    assert msg_props["ui_blocks"]["maxItems"] == MAX_UI_BLOCKS_PER_MESSAGE
    assert "code_run_ids" in msg_props
    # Additive: neither field breaks legacy required fields on Message
    assert "ui_blocks" not in schemas["Message"]["required"]
    assert "code_run_ids" not in schemas["Message"]["required"]


def test_table_chart_kpi_and_redacted_round_trip_against_contracts(
    ws_schema: dict[str, Any],
    openapi_spec: dict[str, Any],
) -> None:
    oa_validate = _openapi_validator(openapi_spec, "UiBlock")
    ws_validate = _ws_validator(ws_schema)
    message_id = uuid.uuid4()

    blocks = [
        _sample_table_block(),
        *(_sample_chart_block(ct) for ct in ("bar", "line", "area", "pie", "scatter")),
        _sample_kpi_block(),
        redact_ui_block(_sample_table_block(), reason="permission_revoked"),
    ]

    for block in blocks:
        rest_payload = block.to_rest_dict()
        oa_validate.validate(rest_payload)

        # Round-trip REST snake_case -> Pydantic
        rehydrated_rest = validate_ui_block(rest_payload)
        assert rehydrated_rest == block

        # Emit WS envelope -> validate against contracts/websocket-envelopes.schema.json
        ws_env = envelopes.ui_block("stream-1061", 7, message_id, block)
        ws_validate.validate(ws_env)
        assert ws_env["type"] == "event"
        assert ws_env["name"] == "ui_block"
        assert ws_env["data"]["messageId"] == str(message_id)
        assert ws_env["data"]["schemaVersion"] == 1

        # Round-trip WS camelCase (minus messageId) -> Pydantic
        ws_without_msg = {k: v for k, v in ws_env["data"].items() if k != "messageId"}
        rehydrated_ws = validate_ui_block(ws_without_msg)
        assert rehydrated_ws == block


def test_kpi_explicit_null_raw_value_distinct_from_omitted(
    openapi_spec: dict[str, Any],
) -> None:
    block = _sample_kpi_block()
    rest = block.to_rest_dict()
    _openapi_validator(openapi_spec, "UiBlock").validate(rest)
    assert rest["cards"][0]["raw_value"] == "12400000.00"
    assert "raw_value" in rest["cards"][1] and rest["cards"][1]["raw_value"] is None


def test_message_with_ui_blocks_and_code_run_ids_validates_openapi(
    openapi_spec: dict[str, Any],
) -> None:
    msg_validator = _openapi_validator(openapi_spec, "Message")
    msg = {
        "id": str(uuid.uuid4()),
        "session_id": str(uuid.uuid4()),
        "role": "assistant",
        "content": "Here is the verified Q4 revenue breakdown [Q1].",
        "citations": [],
        "tool_invocations": [],
        "ui_blocks": [
            _sample_table_block().to_rest_dict(),
            redact_ui_block(_sample_kpi_block(), reason="source_expired").to_rest_dict(),
        ],
        "code_run_ids": [str(uuid.uuid4())],
        "created_at": "2026-12-12T20:00:00Z",
    }
    msg_validator.validate(msg)


def test_ws_schema_preserves_forward_compat_and_enforces_ui_block(
    ws_schema: dict[str, Any],
) -> None:
    ws_validate = _ws_validator(ws_schema)

    # Unknown future event remains valid (forward compatibility).
    ws_validate.validate(
        {
            "type": "event",
            "streamId": "s-1",
            "seq": 1,
            "name": "future_custom_event",
            "data": {"v": 99},
        }
    )

    # ui_block without data is rejected by root WS schema.
    assert not ws_validate.is_valid(
        {"type": "event", "streamId": "s-1", "seq": 2, "name": "ui_block"}
    )

    # ui_block with uncited active table is rejected by root WS schema.
    bad_table = _sample_table_block().to_ws_event_data(uuid.uuid4())
    bad_table["citationRefs"] = []
    assert not ws_validate.is_valid(
        {"type": "event", "streamId": "s-1", "seq": 3, "name": "ui_block", "data": bad_table}
    )


# --- Negative tests: INV-3 (evidence binding & redaction) -------------------


def test_rejects_missing_or_empty_citations_inv3(openapi_spec: dict[str, Any]) -> None:
    oa_validate = _openapi_validator(openapi_spec, "UiBlock")
    for block in (_sample_table_block(), _sample_chart_block(), _sample_kpi_block()):
        payload = block.to_rest_dict()

        empty_cites = {**payload, "citation_refs": []}
        with pytest.raises(ValidationError):
            validate_ui_block(empty_cites)
        assert not oa_validate.is_valid(empty_cites)

        missing_cites = {k: v for k, v in payload.items() if k != "citation_refs"}
        with pytest.raises(ValidationError):
            validate_ui_block(missing_cites)
        assert not oa_validate.is_valid(missing_cites)

        # envelopes.ui_block also fails closed before emitting
        with pytest.raises(ValidationError):
            envelopes.ui_block("s-1", 1, uuid.uuid4(), empty_cites)


def test_rejects_missing_provenance_and_invalid_dataset_cell_ref_inv3() -> None:
    payload = _sample_table_block().to_rest_dict()
    with pytest.raises(ValidationError):
        validate_ui_block({**payload, "provenance": "fabricated"})

    no_dataset = {k: v for k, v in payload.items() if k != "dataset_ref"}
    with pytest.raises(ValidationError):
        validate_ui_block(no_dataset)

    with pytest.raises(ValidationError):
        UiBlockCitationRef(handle="Q1", kind="dataset_cell", ref_id=uuid.uuid4())

    with pytest.raises(ValidationError):
        UiBlockCitationRef(handle="X9", kind="document_passage", ref_id=uuid.uuid4())


def test_redacted_shell_leaks_zero_metadata_and_rejects_extra_fields(
    openapi_spec: dict[str, Any],
) -> None:
    redacted = redact_ui_block(_sample_table_block(), reason="permission_revoked")
    rest = redacted.to_rest_dict()
    assert set(rest.keys()) == {"schema_version", "block_id", "kind", "status", "redacted_reason"}
    assert "title" not in rest
    assert "rows" not in rest
    assert "dataset_ref" not in rest
    assert "citation_refs" not in rest

    leaked = {**rest, "title": "Secret Q4 Revenue"}
    with pytest.raises(ValidationError):
        RedactedUiBlock.model_validate(leaked)
    assert not _openapi_validator(openapi_spec, "UiBlock").is_valid(leaked)


# --- Negative tests: INV-7 (risk-tier confirmation gating) ------------------


def test_action_risk_tier_confirmation_rules_inv7(ws_schema: dict[str, Any]) -> None:
    ws_validate = _ws_validator(ws_schema)

    for tier in ("T2", "T3"):
        with pytest.raises(ValidationError):
            UiBlockAction(
                id="dangerous",
                kind="refresh_query",
                label="Refresh query",
                risk_tier=tier,  # type: ignore[arg-type]
                requires_confirmation=False,
            )

        # Also rejected by WS JSON Schema
        bad_table = _sample_table_block().to_ws_event_data(uuid.uuid4())
        bad_table["actions"] = [
            {
                "id": "dangerous",
                "kind": "refresh_query",
                "label": "Refresh query",
                "riskTier": tier,
                "requiresConfirmation": False,
            }
        ]
        assert not ws_validate.is_valid(
            {"type": "event", "streamId": "s-1", "seq": 4, "name": "ui_block", "data": bad_table}
        )

    # requires_confirmation=True without prompt is rejected
    with pytest.raises(ValidationError):
        UiBlockAction(
            id="confirm-no-prompt",
            kind="open_in_sandbox",
            label="Open in sandbox",
            risk_tier="T1",
            requires_confirmation=True,
        )

    # Unknown action kind is rejected
    with pytest.raises(ValidationError):
        UiBlockAction.model_validate(
            {
                "id": "exec-sql",
                "kind": "execute_arbitrary_sql",
                "label": "Run SQL",
                "risk_tier": "T0",
                "requires_confirmation": False,
            }
        )


# --- Negative tests: INV-8 (XSS, HTML, script, URLs, extra keys, bounds) ----


@pytest.mark.parametrize(
    "malicious",
    [
        "<script>alert(1)</script>",
        "<svg onload=alert(1)>",
        "<img src=x onerror=alert(1)>",
        "javascript:alert(1)",
        "vbscript:msgbox(1)",
        "data:text/html,<script>alert(1)</script>",
        "Click me onclick=steal()",
        "https://evil.example/exfil?secret=1",
        "http://attacker.invalid/pixel.png",
        "//evil.example/beacon",
        "bad\x00byte",
        "spoofed\u202ereversed",
    ],
)
def test_rejects_xss_html_script_urls_and_controls_inv8(malicious: str) -> None:
    table_payload = _sample_table_block().to_rest_dict()

    # In title
    with pytest.raises(ValidationError):
        validate_ui_block({**table_payload, "title": malicious})

    # In table cell
    bad_rows = [{"row_index": 0, "cells": {"region": malicious, "revenue": 10}}]
    with pytest.raises(ValidationError):
        validate_ui_block({**table_payload, "rows": bad_rows})

    # In chart accessible table caption
    chart_payload = _sample_chart_block().to_rest_dict()
    bad_at = {**chart_payload["accessible_table"], "caption": malicious}
    with pytest.raises(ValidationError):
        validate_ui_block({**chart_payload, "accessible_table": bad_at})

    # In KPI card formatted_value
    kpi_payload = _sample_kpi_block().to_rest_dict()
    bad_cards = [{**kpi_payload["cards"][0], "formatted_value": malicious}]
    with pytest.raises(ValidationError):
        validate_ui_block({**kpi_payload, "cards": bad_cards})


def test_rejects_unapproved_expression_fields_and_extra_properties_inv8() -> None:
    chart_payload = _sample_chart_block().to_rest_dict()
    for extra in (
        {"expr": "datum.accounts * 2"},
        {"transform": [{"calculate": "1+1"}]},
        {"html": "<div>x</div>"},
        {"formatType": "custom"},
    ):
        with pytest.raises(ValidationError):
            validate_ui_block({**chart_payload, **extra})


def test_rejects_chart_cross_field_and_accessibility_violations_inv8() -> None:
    chart_payload = _sample_chart_block().to_rest_dict()

    # Missing accessible_table
    no_table = {k: v for k, v in chart_payload.items() if k != "accessible_table"}
    with pytest.raises(ValidationError):
        validate_ui_block(no_table)

    # Empty accessible_table rows when data is non-empty
    empty_at = {**chart_payload["accessible_table"], "rows": []}
    with pytest.raises(ValidationError):
        validate_ui_block({**chart_payload, "accessible_table": empty_at})

    # x_axis.field colliding with series field
    bad_x = {**chart_payload["x_axis"], "field": "accounts"}
    with pytest.raises(ValidationError):
        validate_ui_block({**chart_payload, "x_axis": bad_x})

    # Mixed y-axis units
    mixed_series = [
        {**chart_payload["series"][0], "unit": "USD"},
        {**chart_payload["series"][1], "unit": "EUR"},
    ]
    with pytest.raises(ValidationError):
        validate_ui_block({**chart_payload, "series": mixed_series})

    # Undeclared field in chart data point
    bad_data = [{"month": "2026-01", "accounts": 10, "injected_field": 999}]
    with pytest.raises(ValidationError):
        validate_ui_block({**chart_payload, "data": bad_data})

    # Non-finite float
    nan_data = [{"month": "2026-01", "accounts": float("nan")}]
    with pytest.raises(ValidationError):
        validate_ui_block({**chart_payload, "data": nan_data})


def test_rejects_table_unknown_columns_and_bounds_inv8() -> None:
    table_payload = _sample_table_block().to_rest_dict()

    # Unknown column in row
    with pytest.raises(ValidationError):
        validate_ui_block({**table_payload, "rows": [{"cells": {"unknown_col": "x"}}]})

    # Unknown column in sort
    with pytest.raises(ValidationError):
        validate_ui_block(
            {**table_payload, "sort": {"column_key": "nonexistent", "direction": "asc"}}
        )

    # Too many columns (> 12)
    too_many_cols = [
        {"key": f"c{i}", "label": f"Col {i}", "data_type": "string"}
        for i in range(MAX_TABLE_COLUMNS + 1)
    ]
    with pytest.raises(ValidationError):
        validate_ui_block({**table_payload, "columns": too_many_cols, "rows": [], "sort": None})

    # Too many rows (> 50)
    too_many_rows = [
        {"row_index": i, "cells": {"region": f"R{i}", "revenue": i}}
        for i in range(MAX_TABLE_ROWS + 1)
    ]
    with pytest.raises(ValidationError):
        validate_ui_block({**table_payload, "rows": too_many_rows})

    # Rows exceeding pagination.page_size
    with pytest.raises(ValidationError):
        validate_ui_block(
            {
                **table_payload,
                "pagination": {
                    "page": 1,
                    "page_size": 1,
                    "total_rows": 2,
                    "has_more": True,
                },
            }
        )


def test_rejects_chart_kpi_and_message_bounds_and_oversized_payload_inv8() -> None:
    chart_payload = _sample_chart_block().to_rest_dict()

    # > 4 chart series
    too_many_series = [
        {"id": f"s{i}", "label": f"S{i}", "field": f"f{i}", "unit": "accounts"}
        for i in range(MAX_CHART_SERIES + 1)
    ]
    with pytest.raises(ValidationError):
        validate_ui_block({**chart_payload, "series": too_many_series, "data": []})

    # > 100 chart data points
    too_many_points = [
        {"month": f"2026-{i:03d}", "accounts": i, "new_accounts": 1}
        for i in range(MAX_CHART_DATA_POINTS + 1)
    ]
    with pytest.raises(ValidationError):
        validate_ui_block({**chart_payload, "data": too_many_points})

    # > 6 KPI cards
    kpi_payload = _sample_kpi_block().to_rest_dict()
    too_many_cards = [
        {"id": f"k{i}", "label": f"Metric {i}", "formatted_value": str(i)}
        for i in range(MAX_KPI_CARDS + 1)
    ]
    with pytest.raises(ValidationError):
        validate_ui_block({**kpi_payload, "cards": too_many_cards})

    # > 64 KiB serialized payload
    table_payload = _sample_table_block().to_rest_dict()
    wide_cols = [{"key": f"c{i}", "label": f"Col {i}", "data_type": "string"} for i in range(10)]
    big_rows = [
        {"row_index": r, "cells": {f"c{c}": "A" * 800 for c in range(10)}} for r in range(10)
    ]
    with pytest.raises(ValidationError, match="MAX_UI_BLOCK_PAYLOAD_BYTES"):
        validate_ui_block(
            {
                **table_payload,
                "columns": wide_cols,
                "rows": big_rows,
                "pagination": {"page": 1, "page_size": 50, "total_rows": 10, "has_more": False},
                "sort": None,
            }
        )

    # Message-level bounds (> 4 blocks, duplicate block_id)
    blocks = [_sample_table_block() for _ in range(MAX_UI_BLOCKS_PER_MESSAGE + 1)]
    with pytest.raises(ValueError, match="maximum 4 UI blocks"):
        validate_ui_blocks_for_message(blocks)

    dup = _sample_table_block()
    with pytest.raises(ValueError, match="Duplicate UI block_id"):
        validate_ui_blocks_for_message([dup, dup])


# --- CSV formula-injection sanitization tests (ADR-0041 §2 / OWASP) ---------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
        ("+cmd|' /C calc'!A0", "'+cmd|' /C calc'!A0"),
        ("-2+3+cmd|' /C calc'!A0", "'-2+3+cmd|' /C calc'!A0"),
        ("@SUM(1+1)", "'@SUM(1+1)"),
        ("\t=1+1", "'\t=1+1"),
        ("\r=1+1", "'\r=1+1"),
        ("\n=1+1", "'\n=1+1"),
        ('   =HYPERLINK("a")', '\'   =HYPERLINK("a")'),
        ("\ufeff=1+1", "'\ufeff=1+1"),
        ("\u200b+1+1", "'\u200b+1+1"),
        ("\uff1d1+1", "'\uff1d1+1"),
        ("\u2212100", "'\u2212100"),
        ("North America", "North America"),
        (42, "42"),
        (-3.14, "-3.14"),
        (True, "true"),
        (False, "false"),
        (None, ""),
    ],
)
def test_sanitize_csv_cell_neutralizes_formula_injection(raw: Any, expected: str) -> None:
    assert sanitize_csv_cell(raw) == expected


def test_sanitize_csv_cell_rejects_non_finite_float() -> None:
    with pytest.raises(ValueError, match="non-finite"):
        sanitize_csv_cell(float("inf"))


def test_render_table_to_safe_csv_escapes_headers_cells_and_quotes() -> None:
    ds_ref = _sample_dataset_ref()
    block = TableUiBlock(
        block_id=uuid.uuid4(),
        title="Formula Defense Test",
        provenance="verbatim",
        citation_refs=(_sample_citation_ref(ds_ref),),
        dataset_ref=ds_ref,
        columns=(
            TableColumn(key="name", label="=Header", data_type="string"),
            TableColumn(key="note", label='Note, "quoted"', data_type="string"),
            TableColumn(key="amount", label="Amount", data_type="decimal"),
        ),
        rows=(
            TableRow(
                row_index=0,
                cells={"name": "+HYPERLINK(1)", "note": 'line1, "quoted"', "amount": -12.5},
            ),
        ),
        pagination=TablePagination(page=1, page_size=10, total_rows=1, has_more=False),
    )
    rendered = render_table_to_safe_csv(block)
    lines = rendered.splitlines()
    assert lines[0] == '\'=Header,"Note, ""quoted""",Amount'
    assert lines[1] == '\'+HYPERLINK(1),"line1, ""quoted""",-12.5'

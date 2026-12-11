"""#873: one native parse per ingestion — diagnostics reuse the parser's table walk.

The extraction-diagnostics coverage probe used to reload the whole OOXML package
the parser had just walked: an XLSX was loaded by openpyxl four times per
ingestion (two workbooks in the parser, two more in the probe), and DOCX/PPTX
were opened twice. These tests pin that the probe now consumes the native cell
inventory the parser already produced, and that every measured value is
identical to the reload path it replaces.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterator
from typing import Any
from zipfile import ZipFile

import pytest

from tests.test_ingestion_diagnostics import (
    _make_docx_table,
    _make_pptx_table,
    _make_sparse_formula_xlsx,
)

_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _make_merged_cached_formula_xlsx() -> bytes:
    """Covered merge values, a cached formula, a number format and a covered-only row.

    The parser hides merge-covered values (and skips a row holding only covered
    values) while the probe still counts them, so the shared walk must collect
    the probe's cells before the parser's own skip logic.
    """
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Main"
    sheet["A1"] = "Head"
    sheet["B1"] = "Hidden"
    sheet["C1"] = "=1+1"
    sheet["D1"] = 3.5
    sheet["D1"].number_format = "0.00"
    sheet["B3"] = "OnlyCovered"
    second = workbook.create_sheet("Second")
    second["A1"] = "Lonely value"
    workbook.create_sheet("Blank")
    raw = io.BytesIO()
    workbook.save(raw)
    output = io.BytesIO()
    with ZipFile(io.BytesIO(raw.getvalue())) as source, ZipFile(output, "w") as target:
        for name in source.namelist():
            body = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                body = body.replace(b"<f>1+1</f><v></v>", b"<f>1+1</f><v>2</v>").replace(
                    b"</sheetData>",
                    b'</sheetData><mergeCells count="2"><mergeCell ref="A1:B1"/>'
                    b'<mergeCell ref="A3:B3"/></mergeCells>',
                )
            target.writestr(name, body)
    return output.getvalue()


def _make_docx_nested_tables() -> bytes:
    import docx

    document = docx.Document()
    document.add_paragraph("Preamble")
    outer = document.add_table(rows=2, cols=2)
    outer.cell(0, 0).text = "outer head"
    outer.cell(0, 1).text = "second head"
    outer.cell(1, 0).text = "body"
    outer.cell(1, 0).add_table(rows=1, cols=1).cell(0, 0).text = "inner"
    document.add_table(rows=1, cols=1)
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


_CASES = [
    pytest.param(_XLSX, _make_sparse_formula_xlsx, id="xlsx-sparse-formula"),
    pytest.param(_XLSX, _make_merged_cached_formula_xlsx, id="xlsx-merged-cached"),
    pytest.param(_DOCX, _make_docx_table, id="docx-table"),
    pytest.param(_DOCX, _make_docx_nested_tables, id="docx-nested"),
    pytest.param(_PPTX, _make_pptx_table, id="pptx-table"),
]


class _LoadCounter:
    """Wrap each native package loader and count calls, by loader name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import docx
        import openpyxl
        import pptx

        self.calls: dict[str, int] = {"load_workbook": 0, "Document": 0, "Presentation": 0}
        for module, name in (
            (openpyxl, "load_workbook"),
            (docx, "Document"),
            (pptx, "Presentation"),
        ):
            monkeypatch.setattr(module, name, self._counting(name, getattr(module, name)))

    def reset(self) -> None:
        """Forget loads made while building a fixture (the builders use them too)."""
        self.calls = dict.fromkeys(self.calls, 0)

    def _counting(self, name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.calls[name] += 1
            return original(*args, **kwargs)

        return wrapper


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> Iterator[_LoadCounter]:
    yield _LoadCounter(monkeypatch)


@pytest.mark.parametrize(
    ("mime_type", "make", "expected"),
    [
        # openpyxl needs one workbook per view (cached values vs formulas): two,
        # down from four.
        pytest.param(_XLSX, _make_merged_cached_formula_xlsx, {"load_workbook": 2}, id="xlsx"),
        pytest.param(_DOCX, _make_docx_table, {"Document": 1}, id="docx"),
        pytest.param(_PPTX, _make_pptx_table, {"Presentation": 1}, id="pptx"),
    ],
)
def test_ingestion_parse_and_diagnostics_load_the_package_once(
    loads: _LoadCounter,
    mime_type: str,
    make: Callable[[], bytes],
    expected: dict[str, int],
) -> None:
    from app.ingestion.diagnostics import build_extraction_diagnostics
    from app.ingestion.parsers import parse_document_with_locations

    data = make()
    loads.reset()
    parsed = parse_document_with_locations(data, mime_type=mime_type)
    after_parse = dict(loads.calls)
    build_extraction_diagnostics(data, mime_type=mime_type, parsed=parsed)

    # The probe adds no package load of its own ...
    assert loads.calls == after_parse
    # ... and the parser itself loads the package only as often as it must.
    assert {name: count for name, count in loads.calls.items() if count} == expected


@pytest.mark.parametrize(("mime_type", "make"), _CASES)
def test_reused_inventory_measures_exactly_what_the_reload_probe_measured(
    mime_type: str, make: Callable[[], bytes]
) -> None:
    from app.domain.ingestion import ParsedDocument
    from app.ingestion.diagnostics import build_extraction_diagnostics
    from app.ingestion.parsers import parse_document, parse_document_with_locations

    data = make()
    parsed = parse_document_with_locations(data, mime_type=mime_type)
    assert parsed.native_tables is not None
    # Without an inventory the probe falls back to reloading the package — the
    # pre-#873 behaviour — so the two must agree on every measured value.
    reloaded = ParsedDocument(parsed.text, parsed.locations)
    assert reloaded.native_tables is None

    reused = build_extraction_diagnostics(data, mime_type=mime_type, parsed=parsed)
    reference = build_extraction_diagnostics(data, mime_type=mime_type, parsed=reloaded)

    assert reused == reference
    assert reused.table_cells
    # Building the inventory never changes the rendering.
    assert parsed.text == parse_document(data, mime_type=mime_type)


def test_merged_workbook_inventory_counts_cells_the_rendering_hides() -> None:
    from app.ingestion.diagnostics import build_extraction_diagnostics
    from app.ingestion.parsers import parse_document_with_locations

    data = _make_merged_cached_formula_xlsx()
    parsed = parse_document_with_locations(data, mime_type=_XLSX)
    diagnostics = build_extraction_diagnostics(data, mime_type=_XLSX, parsed=parsed)

    assert parsed.native_tables is not None
    assert parsed.native_tables.cells == (
        "Head",
        "Hidden",
        "2",
        "3.5",
        "OnlyCovered",
        "Lonely value",
    )
    assert diagnostics.table_regions == 2
    assert diagnostics.table_cells == 6
    # Merge-covered values are hidden by the rendering, and the probe says so.
    assert diagnostics.missing_table_cells == 2
    assert "Hidden" not in parsed.text and "OnlyCovered" not in parsed.text


def test_inventory_is_not_part_of_the_document_repr() -> None:
    from app.ingestion.parsers import parse_document_with_locations

    parsed = parse_document_with_locations(_make_docx_table(), mime_type=_DOCX)
    assert parsed.native_tables is not None
    assert "native_tables" not in repr(parsed)


def test_plain_parse_does_not_build_an_inventory(loads: _LoadCounter) -> None:
    """``parse_document`` (text only) keeps its single load and pays for no walk."""
    from app.ingestion.parsers import parse_document

    data = _make_docx_table()
    loads.reset()
    parse_document(data, mime_type=_DOCX)
    assert loads.calls["Document"] == 1

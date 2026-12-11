"""Native extraction inspection. Measurements never imply complete visual fidelity."""

from __future__ import annotations

import io
import unicodedata

from app.domain.ingestion import ExtractionDiagnostics, LocationKind, ParsedDocument, TableProbe
from app.ingestion.parsers import DocumentParseError, ooxml_table_inventory, sheet_probe_value

_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_PART_KIND: dict[str, LocationKind] = {"application/pdf": "page", _PPTX: "slide", _XLSX: "sheet"}


def _ooxml_tables(
    data: bytes, parsed: ParsedDocument, *, presentation: bool
) -> tuple[int, list[str]]:
    inventory = parsed.native_tables
    if inventory is None:
        # Native libraries discover parts through package relationships; legal
        # producers need not use the conventional document.xml / slideN.xml names.
        if presentation:
            from pptx import Presentation

            parts = [slide.part.blob for slide in Presentation(io.BytesIO(data)).slides]
        else:
            from docx import Document

            parts = [Document(io.BytesIO(data)).part.blob]
        inventory = ooxml_table_inventory(parts, presentation=presentation)
    return inventory.regions, list(inventory.cells)


def _sheet_cells(data: bytes, parsed: ParsedDocument) -> tuple[int, list[str]]:
    if parsed.native_tables is not None:
        return parsed.native_tables.regions, list(parsed.native_tables.cells)
    from openpyxl import load_workbook

    formulas = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    try:
        cached = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            regions = 0
            cells: list[str] = []
            for sheet, values in zip(formulas.worksheets, cached.worksheets, strict=True):
                before = len(cells)
                for row, cached_row in zip(sheet.iter_rows(), values.iter_rows(), strict=True):
                    for cell, cached_cell in zip(row, cached_row, strict=True):
                        value = sheet_probe_value(cell, cached_cell)
                        if value is not None:
                            cells.append(value)
                regions += len(cells) > before
            return regions, cells
        finally:
            cached.close()
    finally:
        formulas.close()


def _count_missing_cells(cells: list[str], source: str) -> int:
    """Count cells whose whitespace-normalized text is not a substring of ``source``.

    Linear in the common case (#847). Native parsers render cells in document
    order, so each cell is searched forward from the previous hit first; only a
    forward miss falls back to a whole-text search. The answer is identical to
    a whole-text ``in`` per cell — a substring exists iff it starts at or after
    the cursor or anywhere in the text — but restarting every search at offset 0
    walked ~cells x text/2 characters (an 80K-cell sheet took ~90 s).
    """
    missing = 0
    cursor = 0
    for cell in cells:
        needle = " ".join(cell.split())
        hit = source.find(needle, cursor)
        if hit < 0:
            hit = source.find(needle)
        if hit < 0:
            missing += 1
        else:
            cursor = hit
    return missing


def build_extraction_diagnostics(
    data: bytes, *, mime_type: str, parsed: ParsedDocument
) -> ExtractionDiagnostics:
    normalized = mime_type.split(";", 1)[0].strip().lower()
    kind = _PART_KIND.get(normalized)
    blank = tuple(
        part.number
        for part in parsed.locations
        if not parsed.text[part.char_start : part.char_end].strip()
    )
    total = len(parsed.locations) if kind is not None else None
    replacements = parsed.text.count("\ufffd")
    controls = sum(
        unicodedata.category(character) == "Cc" and character not in "\t\n\r"
        for character in parsed.text
    )
    probe: TableProbe = "unavailable"
    regions: int | None = None
    count: int | None = None
    missing: int | None = None
    try:
        cells: list[str] = []
        if normalized in (_DOCX, _PPTX):
            probe = "native_tables"
            regions, cells = _ooxml_tables(data, parsed, presentation=normalized == _PPTX)
        elif normalized == _XLSX:
            probe = "sheet_cells"
            regions, cells = _sheet_cells(data, parsed)
        if probe != "unavailable":
            count = len(cells)
            missing = _count_missing_cells(cells, " ".join(parsed.text.split()))
    except Exception as exc:  # noqa: BLE001 — fail closed on untrusted native bytes
        raise DocumentParseError(f"could not inspect native content: {type(exc).__name__}") from exc
    warnings: list[str] = []
    if blank:
        warnings.append("blank_native_parts")
    if replacements:
        warnings.append("replacement_characters")
    if controls:
        warnings.append("suspicious_controls")
    if missing:
        warnings.append("missing_native_table_text")
    if normalized == "application/pdf":
        warnings.append("pdf_table_coverage_unknown")
    return ExtractionDiagnostics(
        character_count=len(parsed.text),
        replacement_characters=replacements,
        suspicious_controls=controls,
        source_part_kind=kind,
        total_parts=total,
        parts_with_text=total - len(blank) if total is not None else None,
        blank_parts=blank,
        table_probe=probe,
        table_regions=regions,
        table_cells=count,
        missing_table_cells=missing,
        warnings=tuple(warnings),
    )

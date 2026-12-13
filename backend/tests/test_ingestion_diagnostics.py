"""Extraction measurements and native-table inspection (spec 0024 / #628)."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from uuid import UUID
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
import yaml
from jsonschema import Draft202012Validator
from sqlalchemy import select

from app.db import models
from app.db.repositories import AuditEventRepository
from app.domain.ingestion_diagnostics import IngestionSample, IngestionSummary
from tests import test_documents_api as api
from tests import test_ingestion_task as task_fixtures
from tests.test_document_diagnostics_access import _promote
from tests.test_ingestion_locations import _make_pdf_pages_with_blank_middle
from tests.test_ingestion_task import (
    _FakeGateway,
    _FakeObjectStore,
    _seed_document,
    _settings,
)

sqlite_engine = task_fixtures.sqlite_engine
_offline_index_store = task_fixtures._offline_index_store


def _diagnostics(data: bytes, mime_type: str):
    parsed = import_module("app.ingestion.parsers").parse_document_with_locations(
        data, mime_type=mime_type
    )
    diagnostics_module = import_module("app.ingestion.diagnostics")
    return diagnostics_module.build_extraction_diagnostics(data, mime_type=mime_type, parsed=parsed)


def _make_docx_table() -> bytes:
    import docx

    document = docx.Document()
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Region"
    table.cell(0, 1).text = "Revenue USD"
    table.cell(1, 0).text = "West"
    table.cell(1, 1).text = "Twelve"
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _make_docx_split_word_table() -> bytes:
    import docx

    document = docx.Document()
    cell = document.add_table(rows=1, cols=1).cell(0, 0)
    cell.text = ""
    paragraph = cell.paragraphs[0]
    paragraph.add_run("Rev")
    paragraph.add_run("enue USD")
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _make_pptx_table() -> bytes:
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table = slide.shapes.add_table(2, 2, Inches(1), Inches(1), Inches(5), Inches(2)).table
    table.cell(0, 0).text = "Division"
    table.cell(0, 1).text = "Margin CAD"
    table.cell(1, 0).text = "East"
    table.cell(1, 1).text = "Twenty"
    output = io.BytesIO()
    presentation.save(output)
    return output.getvalue()


def _make_sparse_formula_xlsx() -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sparse North"
    sheet["A1"] = "Product"
    sheet["C1"] = "Units"
    sheet["A4"] = "Widget"
    sheet["D7"] = "=SUM(C1:C6)"
    workbook.create_sheet("Empty Region")
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def test_pdf_reports_blank_native_page_and_unknown_table_coverage() -> None:
    diagnostics = _diagnostics(_make_pdf_pages_with_blank_middle(), mime_type="application/pdf")

    assert diagnostics.source_part_kind == "page"
    assert diagnostics.total_parts == 3
    assert diagnostics.parts_with_text == 2
    assert list(diagnostics.blank_parts) == [2]
    assert diagnostics.table_probe == "unavailable"
    assert diagnostics.table_regions is None
    assert diagnostics.table_cells is None
    assert diagnostics.missing_table_cells is None
    assert any(
        "table" in warning.lower() and "unknown" in warning.lower()
        for warning in diagnostics.warnings
    )


def test_plain_text_counts_replacement_and_suspicious_controls_without_table_warning() -> None:
    data = "A�\x01\t\n\r\x7fB".encode()
    diagnostics = _diagnostics(data, mime_type="text/plain")
    payload = diagnostics.to_dict()

    assert diagnostics.character_count == len("A�\x01\t\n\r\x7fB")
    assert diagnostics.replacement_characters == 1
    assert diagnostics.suspicious_controls == 2
    assert diagnostics.source_part_kind is None
    assert diagnostics.total_parts is None
    assert list(diagnostics.blank_parts) == []
    assert diagnostics.table_probe == "unavailable"
    assert diagnostics.table_regions is None
    assert diagnostics.table_cells is None
    assert diagnostics.missing_table_cells is None
    assert any("replacement" in warning.lower() for warning in diagnostics.warnings)
    assert any("control" in warning.lower() for warning in diagnostics.warnings)
    assert not any("table" in warning.lower() for warning in diagnostics.warnings)
    assert set(payload) == {
        "character_count",
        "replacement_characters",
        "suspicious_controls",
        "source_part_kind",
        "total_parts",
        "parts_with_text",
        "blank_parts",
        "table_probe",
        "table_regions",
        "table_cells",
        "missing_table_cells",
        "warnings",
    }


def test_empty_plain_text_is_distinguished_from_extracted_text() -> None:
    empty = _diagnostics(b"", mime_type="text/plain")
    ordinary = _diagnostics(b"ordinary text", mime_type="text/plain")

    assert empty.character_count == 0
    assert ordinary.character_count == len("ordinary text")
    assert empty.replacement_characters == ordinary.replacement_characters == 0
    assert empty.suspicious_controls == ordinary.suspicious_controls == 0
    assert empty.to_dict() != ordinary.to_dict()


@pytest.mark.parametrize(
    ("mime_type", "data", "cell_values"),
    [
        (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            _make_docx_table(),
            ["Region", "Revenue USD", "West", "Twelve"],
        ),
        (
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            _make_pptx_table(),
            ["Division", "Margin CAD", "East", "Twenty"],
        ),
    ],
    ids=["docx", "pptx"],
)
def test_native_tables_measure_omitted_cells_without_storing_cell_text(
    mime_type: str, data: bytes, cell_values: list[str]
) -> None:
    from app.domain.ingestion import ParsedDocument

    parsed = ParsedDocument("deliberately incomplete extraction")
    diagnostics = import_module("app.ingestion.diagnostics").build_extraction_diagnostics(
        data, mime_type=mime_type, parsed=parsed
    )
    payload = diagnostics.to_dict()

    assert diagnostics.table_probe == "native_tables"
    assert diagnostics.table_regions == 1
    assert diagnostics.table_cells == 4
    assert diagnostics.missing_table_cells == len(cell_values)
    assert all(value not in repr(payload) for value in cell_values)


def test_docx_split_runs_match_contiguous_parsed_cell_text() -> None:
    from app.domain.ingestion import ParsedDocument

    data = _make_docx_split_word_table()
    diagnostics = import_module("app.ingestion.diagnostics").build_extraction_diagnostics(
        data,
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        parsed=ParsedDocument("Revenue USD"),
    )

    assert diagnostics.table_cells == 1
    assert diagnostics.missing_table_cells == 0


def test_sparse_workbook_counts_nonempty_cells_and_formula_without_cached_value() -> None:
    diagnostics = _diagnostics(
        _make_sparse_formula_xlsx(),
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    assert diagnostics.source_part_kind == "sheet"
    assert diagnostics.total_parts == 2
    assert diagnostics.parts_with_text == 1
    assert list(diagnostics.blank_parts) == [2]
    assert diagnostics.table_probe == "sheet_cells"
    assert diagnostics.table_regions == 1
    assert diagnostics.table_cells == 4
    assert diagnostics.missing_table_cells == 0


@pytest.mark.parametrize(
    "mime_type",
    [
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ],
    ids=["docx", "pptx"],
)
def test_corrupt_ooxml_probe_raises_typed_parse_error(mime_type: str) -> None:
    from app.domain.ingestion import ParsedDocument
    from app.ingestion.parsers import DocumentParseError

    diagnostics_module = import_module("app.ingestion.diagnostics")
    with pytest.raises(DocumentParseError):
        diagnostics_module.build_extraction_diagnostics(
            b"not a valid OOXML container",
            mime_type=mime_type,
            parsed=ParsedDocument("already extracted native text"),
        )


def _rename_part(data: bytes, old: str, new: str) -> bytes:
    """Rename the part and every reference, including its relationship file."""
    output = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as source, ZipFile(output, "w") as target:
        for name in source.namelist():
            body = source.read(name)
            if name.endswith((".xml", ".rels")):
                body = body.replace(old.encode(), new.encode())
            target.writestr(name.replace(old, new), body)
    return output.getvalue()


@pytest.mark.parametrize("presentation", [False, True], ids=["docx", "pptx"])
async def test_renamed_ooxml_parts_ingest_and_count_native_cells(
    sqlite_engine: None, presentation: bool
) -> None:
    from app.db.repositories import DocumentRepository
    from app.db.session import session_scope
    from app.tasks.ingest import ingest_document_async

    mime_type = (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        if presentation
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    body = _rename_part(
        _make_pptx_table() if presentation else _make_docx_table(),
        "slide1.xml" if presentation else "document.xml",
        "cover.xml" if presentation else "main.xml",
    )
    tenant_id, document_id = await _seed_document(mime_type=mime_type, key="renamed-part")
    store = _FakeObjectStore()
    async with session_scope() as session:
        document = await DocumentRepository(session, tenant_id).get(document_id)
        assert document is not None
        store.put(str(tenant_id), document.storage_key, body)
    result = await ingest_document_async(
        tenant_id, document_id, settings=_settings(), object_store=store, gateway=_FakeGateway()
    )
    assert result.status.value == "ready"
    assert result.chunk_count > 0
    async with session_scope() as session:
        document = await DocumentRepository(session, tenant_id).get(document_id)
    assert document is not None
    diagnostics = document.ingestion_metadata["extraction_diagnostics"]
    assert diagnostics["table_regions"] == 1
    assert diagnostics["table_cells"] == 4
    assert diagnostics["missing_table_cells"] == 0


def test_presentation_inspects_only_relationship_referenced_slides() -> None:
    body = _make_pptx_table()
    output = io.BytesIO()
    with ZipFile(io.BytesIO(body)) as source, ZipFile(output, "w") as target:
        for name in source.namelist():
            target.writestr(name, source.read(name))
        target.writestr("ppt/slides/slide99.xml", source.read("ppt/slides/slide1.xml"))
    diagnostics = _diagnostics(
        output.getvalue(),
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )
    assert diagnostics.table_regions == 1
    assert diagnostics.table_cells == 4


@pytest.mark.parametrize("wrapper", ["tr", "tc"], ids=["row-controls", "cell-controls"])
def test_docx_content_controls_do_not_hide_missing_cell_text(wrapper: str) -> None:
    from app.domain.ingestion import ParsedDocument
    from app.ingestion.diagnostics import build_extraction_diagnostics

    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    output = io.BytesIO()
    with ZipFile(io.BytesIO(_make_docx_table())) as source, ZipFile(output, "w") as target:
        for name in source.namelist():
            body = source.read(name)
            if name == "word/document.xml":
                root = ElementTree.fromstring(body)
                for parent in list(root.iter()):
                    for index, child in enumerate(list(parent)):
                        if child.tag == f"{{{namespace}}}{wrapper}":
                            control = ElementTree.Element(f"{{{namespace}}}sdt")
                            content = ElementTree.SubElement(control, f"{{{namespace}}}sdtContent")
                            parent.remove(child)
                            content.append(child)
                            parent.insert(index, control)
                body = ElementTree.tostring(root)
            target.writestr(name, body)
    diagnostics = build_extraction_diagnostics(
        output.getvalue(),
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        parsed=ParsedDocument("Region"),
    )
    assert diagnostics.table_regions == 1
    assert diagnostics.table_cells == 4
    assert diagnostics.missing_table_cells == 3
    assert "missing_native_table_text" in diagnostics.warnings


def test_docx_nested_tables_keep_cells_owned_by_their_nearest_table() -> None:
    import docx

    from app.domain.ingestion import ParsedDocument
    from app.ingestion.diagnostics import build_extraction_diagnostics

    document = docx.Document()
    outer = document.add_table(rows=1, cols=1).cell(0, 0)
    outer.text = "outer"
    outer.add_table(rows=1, cols=1).cell(0, 0).text = "inner"
    output = io.BytesIO()
    document.save(output)
    diagnostics = build_extraction_diagnostics(
        output.getvalue(),
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        parsed=ParsedDocument("outer"),
    )
    assert diagnostics.table_regions == 2
    assert diagnostics.table_cells == 2
    assert diagnostics.missing_table_cells == 1


def test_unicode_c1_controls_are_counted_with_c0_and_del() -> None:
    diagnostics = _diagnostics("abc\x01\x7f\x80\x9f\t\n\r".encode(), "text/plain")
    assert diagnostics.suspicious_controls == 4
    assert "suspicious_controls" in diagnostics.warnings


@pytest.mark.asyncio
async def test_ingestion_persists_diagnostics_before_embedding_failure(
    sqlite_engine: None,
) -> None:
    db_session = import_module("app.db.session")
    repositories = import_module("app.db.repositories")
    ingest = import_module("app.tasks.ingest")
    from app.tasks.ingest import IngestionError

    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="diagnostics")
    store = _FakeObjectStore()
    gateway = _FakeGateway(fail=True)
    body = b"Native text survives model failure."
    async with db_session.session_scope() as session:
        document = await repositories.DocumentRepository(session, tenant_id).get(document_id)
        assert document is not None
        store.put(str(tenant_id), document.storage_key, body)

    with pytest.raises(IngestionError):
        await ingest.ingest_document_async(
            tenant_id,
            document_id,
            settings=_settings(),
            object_store=store,
            gateway=gateway,
        )

    async with db_session.session_scope() as session:
        document = await repositories.DocumentRepository(session, tenant_id).get(document_id)
    assert document is not None
    stored = document.ingestion_metadata["extraction_diagnostics"]
    expected = _diagnostics(body, "text/plain").to_dict()
    assert stored == expected


@pytest.mark.asyncio
async def test_embedding_failure_keeps_prior_extraction_and_chunks_but_updates_diagnostics(
    sqlite_engine: None,
) -> None:
    db_session = import_module("app.db.session")
    repositories = import_module("app.db.repositories")
    ingest = import_module("app.tasks.ingest")
    from app.tasks.ingest import IngestionError

    tenant_id, document_id = await _seed_document(mime_type="text/plain", key="diagnostics-rerun")
    store = _FakeObjectStore()
    storage_key: str
    async with db_session.session_scope() as session:
        document = await repositories.DocumentRepository(session, tenant_id).get(document_id)
        assert document is not None
        storage_key = document.storage_key

    old_body = ("Prior source with retained citation spans. " * 12).encode()
    store.put(str(tenant_id), storage_key, old_body)
    first = await ingest.ingest_document_async(
        tenant_id,
        document_id,
        settings=_settings(),
        object_store=store,
        gateway=_FakeGateway(),
    )
    assert first.chunk_count > 0
    async with db_session.session_scope() as session:
        document = await repositories.DocumentRepository(session, tenant_id).get(document_id)
        chunks = await repositories.ChunkRepository(session, tenant_id).list_for_document(
            document_id
        )
    assert document is not None and document.source_text is not None
    prior_text = document.source_text
    prior_locations = document.source_locations
    prior_fingerprint = document.ingestion_metadata["ingestion_fingerprint"]
    timing = document.ingestion_metadata["ingestion_timing"]
    assert timing["generation"] == 1
    assert timing["latency_ms"] >= 0
    assert set(timing["stage_ms"]) == {"fetch", "extract", "chunk", "embed", "persist", "index"}
    assert prior_fingerprint is not None
    prior_chunks = [(chunk.text, chunk.char_start, chunk.char_end, chunk.ord) for chunk in chunks]
    assert prior_chunks
    assert all(prior_text[item[1] : item[2]] == item[0] for item in prior_chunks)

    new_body = b"Latest extraction is measured before embeddings can fail."
    store.put(str(tenant_id), storage_key, new_body)
    with pytest.raises(IngestionError):
        await ingest.ingest_document_async(
            tenant_id,
            document_id,
            settings=_settings(),
            object_store=store,
            gateway=_FakeGateway(fail=True),
        )

    async with db_session.session_scope() as session:
        updated = await repositories.DocumentRepository(session, tenant_id).get(document_id)
        chunks = await repositories.ChunkRepository(session, tenant_id).list_for_document(
            document_id
        )
    assert updated is not None
    assert updated.source_text == prior_text
    assert updated.source_locations == prior_locations
    assert updated.ingestion_metadata["ingestion_fingerprint"] == prior_fingerprint
    timing = updated.ingestion_metadata["ingestion_timing"]
    assert timing["generation"] == 2
    assert set(timing["stage_ms"]) == {"fetch", "extract", "chunk", "embed"}
    assert all(ms >= 0 for ms in timing["stage_ms"].values())
    current_chunks = [(chunk.text, chunk.char_start, chunk.char_end, chunk.ord) for chunk in chunks]
    assert current_chunks == prior_chunks
    assert all(updated.source_text[item[1] : item[2]] == item[0] for item in current_chunks)
    diagnostics = updated.ingestion_metadata["extraction_diagnostics"]
    assert diagnostics["character_count"] == len(new_body.decode())
    assert diagnostics["character_count"] != len(prior_text)


class _ScanCountingStr(str):
    """A source string that tallies how many characters substring searches walk.

    Each ``in`` / ``find`` is charged from where it starts to the end of its hit
    (or to the end of the string on a miss) — the work a forward scan does.
    """

    scanned = 0

    def __contains__(self, sub: object) -> bool:
        assert isinstance(sub, str)
        return self.find(sub) >= 0

    def find(self, sub: str, start: int | None = None, end: int | None = None) -> int:  # type: ignore[override]
        assert end is None
        begin = start or 0
        hit = str.find(self, sub, begin)
        _ScanCountingStr.scanned += (hit + len(sub) - begin) if hit >= 0 else len(self) - begin
        return hit


def _naive_missing(cells: list[str], source: str) -> int:
    return sum(" ".join(cell.split()) not in source for cell in cells)


def test_missing_cell_probe_is_linear_in_the_extracted_text_not_quadratic() -> None:
    """#847: cells in extraction order cost ~one pass over the text, not one pass each.

    The pre-fix probe restarted every search at offset 0, walking ~cells x text/2
    characters (80K cells took ~90 s). Rendering order is document order in every
    native parser, so a forward search from the previous hit must suffice.
    """
    count_missing = import_module("app.ingestion.diagnostics")._count_missing_cells
    cells = [f"value-{index:05d}" for index in range(2_000)]
    source = _ScanCountingStr(" ".join(f"C{index}={cell}" for index, cell in enumerate(cells)))
    _ScanCountingStr.scanned = 0

    assert count_missing(cells, source) == 0

    cell_chars = sum(map(len, cells))
    assert _ScanCountingStr.scanned <= len(source) + cell_chars
    # The quadratic probe walks ~1,000x the text for 2,000 cells.
    assert _naive_missing(cells, str(source)) == 0


@pytest.mark.parametrize("seed", range(25))
def test_missing_cell_probe_matches_whole_text_substring_semantics(seed: int) -> None:
    """Out-of-order, repeated, overlapping, missing and whitespace-variant cells."""
    import random

    count_missing = import_module("app.ingestion.diagnostics")._count_missing_cells
    rng = random.Random(seed)
    alphabet = "ab \n\t"
    source = " ".join("".join(rng.choice(alphabet) for _ in range(rng.randint(0, 200))).split())
    cells: list[str] = []
    for _ in range(rng.randint(0, 40)):
        if source and rng.random() < 0.6:
            start = rng.randrange(len(source))
            fragment = source[start : start + rng.randint(1, 8)]
            # Re-inflate whitespace; the probe must normalize it away.
            cells.append(fragment.replace(" ", rng.choice([" ", "  ", "\n", "\t "])))
        else:
            cells.append("".join(rng.choice("abc ") for _ in range(rng.randint(1, 6))))

    assert count_missing(cells, source) == _naive_missing(cells, source)


def test_missing_cell_probe_counts_a_cell_found_only_before_the_previous_hit() -> None:
    count_missing = import_module("app.ingestion.diagnostics")._count_missing_cells

    # "late" advances the forward cursor past "early"; "early" must still count
    # as present, and only the genuinely absent cell is missing.
    assert count_missing(["late", "early", "absent", "late"], "early middle late") == 1


# Collection diagnostics (#964) use the real auth, SQL permission and audit paths.
sessionmaker = api.sessionmaker
seeded = api.seeded
store = api.store
app = api.app
client = api.client


def test_nearest_rank_and_ties_exclude_stale_measurements() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    summary = IngestionSummary(limit=2)
    for index in range(21, 0, -1):
        # A prior generation must not supply timings, even with a later updated_at.
        timing = {"generation": 1, "latency_ms": 90000} if index == 21 else None
        summary.add(
            IngestionSample(
                UUID(int=index),
                f"{index}.txt",
                "text/plain",
                "ready",
                2,
                start,
                start + timedelta(seconds=index),
                None,
                timing,
            )
        )
    result = summary.result(UUID(int=42))
    assert result.latency.samples == 20
    assert result.latency.p50_ms == 10000
    assert result.latency.p95_ms == 19000
    assert result.latency.max_ms == 20000
    summary.add(
        IngestionSample(
            UUID(int=1_000),
            "tie.txt",
            "text/plain",
            "ready",
            1,
            start,
            start + timedelta(seconds=20),
            None,
            None,
        )
    )
    assert [f.document_id.int for f in summary.result(UUID(int=42)).slow_files] == [20, 1_000]


@pytest.fixture
async def inspection(client, sessionmaker, seeded):
    await _promote(sessionmaker, seeded.tenant_a, seeded.alice_email)
    token = await api._login(client, seeded.alice_email)
    collection = await api._seed_collection(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice_email
    )
    return collection, f"/api/v1/collections/{collection}/ingestion-diagnostics", api._auth(token)


async def test_collection_ingestion_diagnostics(
    client, inspection, sessionmaker, seeded, durable_audit_ledger
) -> None:
    collection, url, headers = inspection
    start = datetime(2026, 1, 1, tzinfo=UTC)
    async with sessionmaker() as session:
        owner = await session.scalar(
            select(models.User.id).where(models.User.email == seeded.alice_email)
        )

        def add(name, status, seconds, *, attempts=1, code=None, stages=None, **extra):
            session.add(
                models.Document(
                    tenant_id=seeded.tenant_a,
                    owner_id=owner,
                    collection_id=collection,
                    filename=name,
                    storage_key="secret",
                    source_text="secret",
                    status=status,
                    created_at=start,
                    updated_at=start + timedelta(seconds=seconds),
                    mime_type=extra.pop("mime_type", "text/plain"),
                    acl_enforced=extra.pop("acl_enforced", False),
                    ingestion_attempts=attempts,
                    ingestion_failure={"code": code, "message": "secret"} if code else None,
                    error="Traceback secret",
                    ingestion_metadata={
                        "ingestion_timing": {
                            "generation": attempts,
                            "stage_ms": stages or {},
                            "latency_ms": 4000 if name == "retry" else seconds * 1000,
                        }
                    }
                    if stages
                    else None,
                    **extra,
                )
            )

        add("first", "ready", 1, stages={"extract": 20, "embed": None})
        add("second", "ready", 2)
        add("retry", "ready", 90, attempts=3, stages={"extract": 40, "secret": 5, "embed": -1})
        add("slow", "failed", 8, code="ingestion_embedding_error", mime_type="application/pdf")
        add("missing", "failed", -1, code="ingestion_embedding_error")
        add("unknown", "failed", 0, code="secret")
        add("cancel", "cancelled", 45)
        add("queue", "pending", 70, attempts=0)
        add("busy", "processing", 66)
        add("secret-private", "failed", 999, acl_enforced=True, acl_principals=[])
        add("secret-stale", "ready", 999, acl_enforced=True, acl_principals=["tenant"])
        await session.commit()

    response = await client.get(url, headers=headers, params={"limit": 2})
    assert response.status_code == 200, response.text
    assert "secret" not in response.text
    data = response.json()
    contract = Path(__file__).resolve().parents[2] / "contracts/openapi.yaml"
    spec = yaml.safe_load(contract.read_text(encoding="utf-8"))
    Draft202012Validator(
        {
            "$ref": "#/components/schemas/IngestionDiagnostics",
            "components": spec["components"],
        }
    ).validate(data)
    assert data["collection_id"] == str(collection)
    assert [data[key] for key in ("waiting", "processed", "failed", "cancelled", "retries")] == [
        2,
        3,
        3,
        1,
        2,
    ]
    assert data["latency"] == {"samples": 4, "p50_ms": 2000, "p95_ms": 8000, "max_ms": 8000}
    assert data["stages"] == {"extract": {"samples": 2, "p50_ms": 20, "p95_ms": 40, "max_ms": 40}}
    assert data["failures"] == [
        {"stage": "embed", "category": "embedding", "count": 2},
        {"stage": "unknown", "category": "unknown", "count": 1},
    ]
    assert [f["filename"] for f in data["slow_files"]] == ["slow", "retry"]
    assert data["slow_files"][1]["generation"] == 3
    assert data["slow_files"][1]["stage_ms"] == {"extract": 40}
    assert len(data["failed_files"]) == 2
    assert data["failed_files"][0]["failure_stage"] == "embed"
    assert data["failed_files"][1]["latency_ms"] is None
    async with sessionmaker() as session:
        events = await AuditEventRepository(session, seeded.tenant_a).list_recent()
    reads = [e for e in events if e.action == "collection.ingestion_diagnostics_viewed"]
    assert len(reads) == 1 and reads[0].actor_id == owner
    assert reads[0].resource_id == str(collection) and not reads[0].metadata
    assert not durable_audit_ledger.events

    filtered = await client.get(
        url,
        headers=headers,
        params={"since": "2026-01-01T01:00:00+01:00", "mime_type": "application/pdf"},
    )
    assert filtered.json()["latency"]["samples"] == 1
    assert filtered.json()["failed_files"][0]["filename"] == "slow"
    empty = await client.get(url, headers=headers, params={"until": start.isoformat()})
    assert empty.json()["latency"] == {"samples": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}
    assert not empty.json()["slow_files"] and not empty.json()["failures"]


@pytest.mark.parametrize("foreign", [True, False])
async def test_invisible_collection_is_audited_404(
    client, inspection, sessionmaker, seeded, foreign, durable_audit_ledger
) -> None:
    other = await api._seed_collection(
        sessionmaker,
        tenant_id=seeded.tenant_b if foreign else seeded.tenant_a,
        owner_email=seeded.carol_email if foreign else seeded.bob_email,
    )
    response = await client.get(
        f"/api/v1/collections/{other}/ingestion-diagnostics", headers=inspection[2]
    )
    assert response.status_code == 404
    [event] = durable_audit_ledger.events
    assert event.action == "permission.denied" and event.resource_id == str(other)


async def test_inspection_requires_authenticated_admin(
    client, inspection, seeded, durable_audit_ledger
) -> None:
    _, url, _ = inspection
    assert (await client.get(url)).status_code == 401
    member = api._auth(await api._login(client, seeded.bob_email))
    assert (await client.get(url, headers=member)).status_code == 403
    assert durable_audit_ledger.events[-1].action == "permission.denied"


async def test_invalid_inspection_filters(client, inspection) -> None:
    _, url, headers = inspection
    for params in (
        {"limit": 0},
        {"limit": 101},
        {"limit": "NaN"},
        {"mime_type": "*"},
        {"since": "2026-02-02T00:00:00"},
        {"tenant_id": "other"},
        {"since": "2026-02-02T00:00:00Z", "until": "2026-02-01T00:00:00Z"},
    ):
        assert (await client.get(url, headers=headers, params=params)).status_code == 422, params

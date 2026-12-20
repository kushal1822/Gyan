"""Tests for document extraction, contact redaction, and input preparation."""

from __future__ import annotations

import io
import threading
import time
import zipfile
import zlib
from pathlib import Path
from typing import Any

import docx
import pytest

from app.config import Settings
from app.interview.documents import (
    MAX_DOCX_ENTRY_BYTES,
    MAX_DOCX_UNCOMPRESSED_BYTES,
    MAX_FILE_BYTES,
    MAX_PDF_PAGE_CONTENT_BYTES,
    DocumentError,
    DocumentTooLargeError,
    ExtractionCancelledError,
    ExtractResult,
    InvalidDocumentError,
    ScannedDocumentError,
    extract_text,
    prepare_inputs,
    redact_contacts,
)


def _make_minimal_pdf(pages: list[str]) -> bytes:
    """Build a minimal valid PDF 1.4 with one Helvetica text stream per page."""
    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add_obj(b"")  # placeholder
    pages_id = add_obj(b"")  # placeholder
    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    page_ids: list[int] = []
    for page_text in pages:
        lines = page_text.splitlines() or [""]
        cmds = ["BT", "/F1 10 Tf", "50 750 Td", "14 TL"]
        for i, line in enumerate(lines):
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            if i == 0:
                cmds.append(f"({escaped}) Tj")
            else:
                cmds.append(f"T* ({escaped}) Tj")
        cmds.append("ET")
        stream = "\n".join(cmds).encode("latin-1")
        content_id = add_obj(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
        )
        page_id = add_obj(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>".encode("ascii")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode(
        "ascii"
    )
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")

    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(f"{idx} 0 obj\n".encode("ascii"))
        buf.write(obj)
        buf.write(b"\nendobj\n")
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return buf.getvalue()


def _make_docx_bytes(paragraphs: list[str], table_rows: list[list[str]] | None = None) -> bytes:
    document = docx.Document()
    for para in paragraphs:
        document.add_paragraph(para)
    if table_rows:
        table = document.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, cell in enumerate(row):
                table.cell(r_idx, c_idx).text = cell
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


LONG_RESUME_BODY = (
    "Rohan Deshmukh - Backend Engineer\n\n"
    "Experience at KaveriPay (2024-2026): Owned the payments settlement pipeline on Kafka "
    "with 32 partitions and exponential backoff retries, cutting consumer lag from 4 minutes "
    "40 seconds to 22 seconds at 1,800 events per second. Built Redis caching for routing."
)


def test_extract_text_plain_text() -> None:
    res = extract_text(LONG_RESUME_BODY.encode("utf-8"), "resume.txt")
    assert isinstance(res, ExtractResult)
    assert res.kind == "text"
    assert "KaveriPay" in res.text
    assert res.warnings == []


def test_extract_text_pdf_round_trip() -> None:
    pdf_bytes = _make_minimal_pdf([LONG_RESUME_BODY])
    res = extract_text(pdf_bytes, "resume.pdf")
    assert res.kind == "pdf"
    assert res.pages == 1
    assert "KaveriPay" in res.text
    assert "exponential backoff" in res.text


def test_extract_text_docx_paragraphs_and_tables() -> None:
    docx_bytes = _make_docx_bytes(
        [
            "Rohan Deshmukh - Backend Engineer",
            "Owned the payments settlement pipeline on Kafka with 32 partitions and retry queues, "
            "reducing consumer lag from 4 minutes to 22 seconds across 1,800 events per second.",
        ],
        table_rows=[
            ["Skills", "Kafka, Kubernetes, Redis, PostgreSQL, PgBouncer"],
            ["Role", "Backend Platform Engineer at KaveriPay"],
        ],
    )
    res = extract_text(docx_bytes, "candidate.docx")
    assert res.kind == "docx"
    assert "KaveriPay" in res.text
    assert "PgBouncer" in res.text


def test_extract_text_rejects_scanned_or_short_documents() -> None:
    short_pdf = _make_minimal_pdf(["Scanned cover only"])
    with pytest.raises(ScannedDocumentError):
        extract_text(short_pdf, "scan.pdf")

    with pytest.raises(ScannedDocumentError):
        extract_text(b"Too short text.", "tiny.txt")

    short_docx = _make_docx_bytes(["Just a title"])
    with pytest.raises(ScannedDocumentError):
        extract_text(short_docx, "tiny.docx")


def test_extract_text_rejects_oversize_file() -> None:
    oversize = b"a" * (MAX_FILE_BYTES + 1)
    with pytest.raises(DocumentTooLargeError):
        extract_text(oversize, "huge.txt")
    # Also satisfies InvalidDocumentError contract
    with pytest.raises(InvalidDocumentError):
        extract_text(oversize, "huge.pdf")


def test_extract_text_rejects_pdf_over_ten_pages() -> None:
    eleven_pages = _make_minimal_pdf(
        [f"Page {i} " + ("backend engineering " * 15) for i in range(11)]
    )
    with pytest.raises(InvalidDocumentError):
        extract_text(eleven_pages, "long.pdf")


def test_a_pdf_page_with_oversized_content_is_refused_before_text_extraction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pypdf import PageObject

    extracted_pages = 0
    real_extract = PageObject.extract_text

    def counting_extract(self: Any, *args: Any, **kwargs: Any) -> str:
        nonlocal extracted_pages
        extracted_pages += 1
        return str(real_extract(self, *args, **kwargs))

    monkeypatch.setattr(PageObject, "extract_text", counting_extract)
    crowded_page = "\n".join(["x"] * ((MAX_PDF_PAGE_CONTENT_BYTES // 10) + 1_000))
    pdf_bytes = _make_minimal_pdf([LONG_RESUME_BODY, crowded_page])
    assert len(pdf_bytes) < MAX_FILE_BYTES
    with pytest.raises(DocumentTooLargeError):
        extract_text(pdf_bytes, "crowded.pdf")
    assert extracted_pages == 1


def _make_pdf_calling_one_form(form_ops: str, calls: int) -> bytes:
    """One page whose content only draws the same form XObject `calls` times."""
    form = form_ops.encode("latin-1")
    page_ops = ("/Fm0 Do\n" * calls).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [6 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] "
        b"/Resources << /Font << /F1 3 0 R >> >> /Length %d >>\nstream\n"
        % len(form)
        + form
        + b"\nendstream",
        b"<< /Length %d >>\nstream\n" % len(page_ops) + page_ops + b"\nendstream",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 3 0 R >> /XObject << /Fm0 4 0 R >> >> /Contents 5 0 R >>",
    ]
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets: list[int] = []
    for idx, obj in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(b"%d 0 obj\n" % idx + obj + b"\nendobj\n")
    xref_pos = buf.tell()
    buf.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for off in offsets:
        buf.write(b"%010d 00000 n \n" % off)
    buf.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, xref_pos)
    )
    return buf.getvalue()


_FORM_LINE = "BT /F1 10 Tf 50 750 Td (Owned the Kafka settlement pipeline at KaveriPay) Tj ET\n"


def test_text_drawn_through_forms_counts_toward_the_pdf_parse_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.interview import documents

    monkeypatch.setattr(documents, "MAX_PDF_PARSE_WORK", 20_000)
    one_call = extract_text(_make_pdf_calling_one_form(_FORM_LINE * 10, calls=1), "form.pdf")
    assert "KaveriPay" in one_call.text

    # A few KB of page content that redraws one form hundreds of times.
    many_calls = _make_pdf_calling_one_form(_FORM_LINE * 200, calls=300)
    with pytest.raises(DocumentTooLargeError):
        extract_text(many_calls, "forms.pdf")


def test_a_form_of_bare_operands_drawn_many_times_counts_toward_the_parse_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.interview import documents

    monkeypatch.setattr(documents, "MAX_PDF_PARSE_WORK", 200_000)
    # pypdf parses the form again on every draw, but operands with no operator never
    # reach the operator callback.
    pdf_bytes = _make_pdf_calling_one_form("1 " * 20_000, calls=100)
    with pytest.raises(DocumentTooLargeError, match="too complex"):
        extract_text(pdf_bytes, "forms.pdf")


def test_a_form_larger_than_a_page_may_be_is_refused() -> None:
    pdf_bytes = _make_pdf_calling_one_form("1 " * 600_000, calls=1)
    assert len(pdf_bytes) < MAX_FILE_BYTES
    with pytest.raises(DocumentTooLargeError, match="too complex"):
        extract_text(pdf_bytes, "forms.pdf")


def _assemble_pdf(objects: list[bytes]) -> bytes:
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets: list[int] = []
    for idx, obj in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(b"%d 0 obj\n" % idx + obj + b"\nendobj\n")
    xref_pos = buf.tell()
    buf.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for off in offsets:
        buf.write(b"%010d 00000 n \n" % off)
    buf.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, xref_pos)
    )
    return buf.getvalue()


def _stream(body: bytes) -> bytes:
    return b"<< /Length %d >>\nstream\n" % len(body) + body + b"\nendstream"


def test_a_long_text_run_counts_toward_a_pdf_text_budget() -> None:
    run = "BT /F1 10 Tf 50 750 Td (" + "A" * 300_000 + ") Tj ET\n"
    with pytest.raises(DocumentTooLargeError, match="too complex"):
        extract_text(_make_pdf_calling_one_form(run, calls=1), "run.pdf")


def test_a_font_map_cannot_expand_one_code_into_hundreds_of_characters() -> None:
    cmap = (
        b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        b"/CMapName /Expand def\n1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"1 beginbfchar\n<41> <" + b"4E2D" * 256 + b">\nendbfchar\n"
        b"endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    )
    pdf_bytes = _assemble_pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 5 0 R >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents 6 0 R >>",
            _stream(cmap),
            _stream(b"BT /F1 10 Tf 50 750 Td (" + b"A" * 300 + b") Tj ET"),
        ]
    )
    try:
        result = extract_text(pdf_bytes, "font.pdf")
    except DocumentError:
        return
    assert len(result.text) < 10_000


def _page_with_forms(xobjects: bytes, forms: list[bytes]) -> bytes:
    """One page (object 3) whose resources list `xobjects`; forms are objects 5, 6, ..."""
    return _assemble_pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /XObject << " + xobjects + b" >> >> /Contents 4 0 R >>",
            _stream(b"q Q"),
            *forms,
        ]
    )


def _compressed_form(body: bytes) -> bytes:
    packed = zlib.compress(body, 9)
    return (
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Filter /FlateDecode "
        b"/Length %d >>\nstream\n" % len(packed) + packed + b"\nendstream"
    )


def test_reading_form_sizes_cannot_hold_much_decoded_data() -> None:
    forms = [_compressed_form(b" " * 900_000) for _ in range(10)]
    names = b" ".join(b"/F%d %d 0 R" % (i, 5 + i) for i in range(10))
    pdf_bytes = _page_with_forms(names, forms)
    assert len(pdf_bytes) < 200_000
    with pytest.raises(DocumentTooLargeError, match="too complex"):
        extract_text(pdf_bytes, "forms.pdf")


def test_a_page_listing_tens_of_thousands_of_xobjects_is_refused() -> None:
    names = b" ".join(b"/X%d 5 0 R" % i for i in range(25_000))
    pdf_bytes = _page_with_forms(names, [_compressed_form(b"q Q")])
    with pytest.raises(DocumentTooLargeError, match="too complex"):
        extract_text(pdf_bytes, "forms.pdf")


def _page_with_font(font: bytes, text_ops: bytes, *, font_entries: int = 1) -> bytes:
    fonts = b" ".join(b"/F%d 3 0 R" % i for i in range(font_entries))
    return _assemble_pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
            font,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << " + fonts + b" >> >> /Contents 5 0 R >>",
            _stream(text_ops),
        ]
    )


def test_an_unknown_glyph_name_cannot_expand_one_byte_into_thousands_of_characters() -> None:
    font = (
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
        b"/Encoding << /Type /Encoding /Differences [65 /" + b"Q" * 4000 + b"] >> >>"
    )
    pdf_bytes = _page_with_font(font, b"BT /F0 10 Tf 50 750 Td (" + b"A" * 300 + b") Tj ET")
    try:
        result = extract_text(pdf_bytes, "glyphs.pdf")
    except DocumentError:
        return
    assert len(result.text) < 10_000


def test_a_page_naming_hundreds_of_fonts_is_refused() -> None:
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    text = ("BT /F0 10 Tf 50 750 Td (" + LONG_RESUME_BODY.replace("\n", " ") + ") Tj ET").encode()
    assert "Kafka" in extract_text(_page_with_font(font, text, font_entries=5), "a.pdf").text
    # The same font under many names is built once; distinct fonts are what cost.
    assert "Kafka" in extract_text(_page_with_font(font, text, font_entries=1_200), "a.pdf").text
    distinct = 1_200
    names = b" ".join(b"/F%d %d 0 R" % (i, 6 + i) for i in range(distinct))
    pdf_bytes = _assemble_pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << " + names + b" >> >> /Contents 4 0 R >>",
            _stream(text),
            b"<< /Type /Catalog >>",
            *[font] * distinct,
        ]
    )
    with pytest.raises(DocumentTooLargeError, match="too complex"):
        extract_text(pdf_bytes, "fonts.pdf")


def _peak_mib_while_reading(pdf_bytes: bytes) -> float:
    import tracemalloc

    tracemalloc.start()
    try:
        extract_text(pdf_bytes, "fonts.pdf")
    except DocumentError:
        pass
    finally:
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    return peak / (1024 * 1024)


def test_a_font_named_many_times_on_a_page_is_built_once() -> None:
    # pypdf fills a 65,536-entry width table per build; one build per name would hold 30.
    cid_font = (
        b"<< /Type /Font /Subtype /Type0 /BaseFont /Arial /Encoding /Identity-H "
        b"/DescendantFonts [<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Arial "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
        b"/W [0 65535 500] >>] >>"
    )
    pdf_bytes = _page_with_font(cid_font, b"BT /F0 10 Tf 50 750 Td <0041> Tj ET", font_entries=30)
    assert _peak_mib_while_reading(pdf_bytes) < 60


def test_a_huge_embedded_type1_font_file_is_not_split_into_millions_of_lines() -> None:
    program = zlib.compress(b"%!PS-AdobeFont-1.0: Foo\n/Encoding " + b"ab\n" * 2_700_000, 9)
    font = (
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Foo /FontDescriptor "
        b"<< /Type /FontDescriptor /FontName /Foo /Flags 4 /FontFile 6 0 R >> >>"
    )
    pdf_bytes = _assemble_pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
            font,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F0 3 0 R >> >> /Contents 5 0 R >>",
            _stream(b"BT /F0 10 Tf 50 750 Td (Kafka) Tj ET"),
            b"<< /Filter /FlateDecode /Length %d >>\nstream\n" % len(program)
            + program
            + b"\nendstream",
        ]
    )
    assert _peak_mib_while_reading(pdf_bytes) < 60


def test_a_font_with_a_full_identity_unicode_map_still_reads() -> None:
    # tFPDF, mPDF and TCPDF (common in résumé builders) map all 65,536 codes this way.
    cmap = (
        b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        b"/CMapName /Identity def\n1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        b"1 beginbfrange\n<0000> <FFFF> <0000>\nendbfrange\n"
        b"endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    )
    body = LONG_RESUME_BODY.replace("\n", " ")
    codes = "".join(f"{ord(ch):04X}" for ch in body).encode()
    font = (
        b"<< /Type /Font /Subtype /Type0 /BaseFont /Arial /Encoding /Identity-H "
        b"/DescendantFonts [6 0 R] /ToUnicode 5 0 R >>"
    )
    pdf_bytes = _assemble_pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
            font,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F0 3 0 R /F1 3 0 R >> >> /Contents 7 0 R >>",
            _stream(cmap),
            b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Arial "
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>",
            _stream(b"BT /F0 10 Tf 50 750 Td <" + codes + b"> Tj ET"),
        ]
    )
    assert "KaveriPay" in extract_text(pdf_bytes, "tfpdf.pdf").text


def test_decoded_stream_data_counts_toward_a_per_file_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.interview import documents

    monkeypatch.setattr(documents, "MAX_PDF_DECODED_BYTES", 50_000)
    packed = zlib.compress(b" " * 100_000 + b"BT /F0 10 Tf 50 750 Td (Kafka) Tj ET", 9)
    content = b"<< /Filter /FlateDecode /Length %d >>\nstream\n" % len(packed)
    pdf_bytes = _page_with_font(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>", b"q Q"
    ).replace(_stream(b"q Q"), content + packed + b"\nendstream")
    with pytest.raises(DocumentTooLargeError, match="too complex"):
        extract_text(pdf_bytes, "decoded.pdf")


def test_a_non_form_xobject_pypdf_would_parse_is_sized_too() -> None:
    packed = zlib.compress(b" " * 1_200_000, 9)
    postscript = (
        b"<< /Type /XObject /Subtype /PS /Filter /FlateDecode /Length %d >>\nstream\n" % len(packed)
        + packed
        + b"\nendstream"
    )
    with pytest.raises(DocumentTooLargeError, match="too complex"):
        extract_text(_page_with_forms(b"/P0 5 0 R", [postscript]), "ps.pdf")


def test_the_sample_resume_pdf_and_docx_still_read_cleanly() -> None:
    samples = Path(__file__).resolve().parents[3] / "samples"
    for name in ("sample-resume.pdf", "sample-resume.docx"):
        result = extract_text((samples / name).read_bytes(), name)
        assert len(result.text) > 500


def test_pypdf_warnings_about_a_crafted_file_stay_out_of_the_logs() -> None:
    import logging

    assert logging.getLogger("pypdf").getEffectiveLevel() >= logging.ERROR


def test_cancelling_stops_pdf_extraction_inside_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.interview import documents

    monkeypatch.setattr(documents, "MAX_PDF_PARSE_WORK", 10**12)
    monkeypatch.setattr(documents, "MAX_PDF_TEXT_BYTES", 10**12)
    pdf_bytes = _make_pdf_calling_one_form(_FORM_LINE * 2000, calls=4000)
    assert len(pdf_bytes) < MAX_FILE_BYTES
    cancel = threading.Event()
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            extract_text(pdf_bytes, "forms.pdf", cancel=cancel)
        except BaseException as exc:  # noqa: BLE001
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    time.sleep(0.3)
    cancel.set()
    worker.join(timeout=3.0)
    assert not worker.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], ExtractionCancelledError)


def test_a_docx_cell_spanning_a_billion_columns_is_read_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docx.table import _Row

    def expands_spans(_: Any) -> Any:
        raise AssertionError("row.cells repeats a cell once per spanned grid column")

    document = docx.Document()
    document.add_paragraph(LONG_RESUME_BODY)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Skills"
    table.cell(0, 1).text = "Kafka, Redis, PgBouncer"
    table.cell(0, 0)._tc.grid_span = 1_000_000_000
    buf = io.BytesIO()
    document.save(buf)

    monkeypatch.setattr(_Row, "cells", property(expands_spans))
    res = extract_text(buf.getvalue(), "spans.docx")
    assert "Skills | Kafka, Redis, PgBouncer" in res.text


def test_extract_text_rejects_docx_zip_bomb_before_parsing() -> None:
    buf = io.BytesIO()
    payload = b"A" * (MAX_DOCX_UNCOMPRESSED_BYTES + 1024)
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", payload)
    compressed = buf.getvalue()
    assert len(compressed) < MAX_FILE_BYTES  # small compressed, huge uncompressed
    with pytest.raises(DocumentTooLargeError):
        extract_text(compressed, "bomb.docx")


def test_cancelled_extraction_stops_between_pdf_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    from pypdf import PageObject

    cancel = threading.Event()
    pages_read = 0
    real_extract = PageObject.extract_text

    def extract_then_cancel(self: Any, *args: Any, **kwargs: Any) -> str:
        nonlocal pages_read
        pages_read += 1
        cancel.set()
        return str(real_extract(self, *args, **kwargs))

    monkeypatch.setattr(PageObject, "extract_text", extract_then_cancel)
    three_pages = _make_minimal_pdf([LONG_RESUME_BODY] * 3)
    with pytest.raises(ExtractionCancelledError):
        extract_text(three_pages, "resume.pdf", cancel=cancel)
    assert pages_read == 1


def test_cancelled_or_oversized_docx_is_not_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    def never_parse(*_: Any, **__: Any) -> Any:
        raise AssertionError("DOCX must not be parsed")

    monkeypatch.setattr(docx, "Document", never_parse)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ExtractionCancelledError):
        extract_text(_make_docx_bytes_raw(b"<w:document/>"), "resume.docx", cancel=cancel)

    oversized_body = b"A" * (MAX_DOCX_ENTRY_BYTES + 1)
    assert len(oversized_body) < MAX_DOCX_UNCOMPRESSED_BYTES
    with pytest.raises(DocumentTooLargeError):
        extract_text(_make_docx_bytes_raw(oversized_body), "resume.docx")
    # The relationships, not the file name, decide which part gets parsed as the document.
    with pytest.raises(DocumentTooLargeError):
        extract_text(
            _make_docx_bytes_raw(b"<w:document/>", {"word/main.part": oversized_body}),
            "resume.docx",
        )


def test_docx_xml_parts_have_a_tighter_cap_than_pictures() -> None:
    # Each tiny element costs ~130 bytes once parsed, so XML size is what bounds memory.
    with pytest.raises(DocumentTooLargeError):
        extract_text(
            _make_docx_bytes_raw(b"<w:document>" + b"<w:p/>" * 400_000 + b"</w:document>"),
            "resume.docx",
        )
    # Leading whitespace is legal before the root element, so a peek at the start can't
    # tell XML from binary: only known picture/object signatures are exempt.
    padded = b" " * 100 + b"<w:document>" + b"<w:p/>" * 400_000 + b"</w:document>"
    with pytest.raises(DocumentTooLargeError):
        extract_text(_make_docx_bytes_raw(padded), "resume.docx")
    part = b"<x>" + b"<y/>" * 300_000 + b"</x>"
    with pytest.raises(DocumentTooLargeError):
        extract_text(
            _make_docx_bytes_raw(
                b"<w:document/>",
                {"word/a.xml": part, "word/b.xml": part, "word/c.part": part, "word/d.bin": part},
            ),
            "resume.docx",
        )

    document = docx.Document()
    document.add_paragraph(LONG_RESUME_BODY)
    buf = io.BytesIO()
    document.save(buf)
    with zipfile.ZipFile(buf, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/media/photo.jpeg", b"\xff\xd8\xff\xe0" + b"\x00" * (4 * 1024 * 1024))
    assert "Kafka" in extract_text(buf.getvalue(), "resume.docx").text


def _make_docx_bytes_raw(document_xml: bytes, extra: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", document_xml)
        for name, body in (extra or {}).items():
            zf.writestr(name, body)
    return buf.getvalue()


def test_extract_text_rejects_corrupt_and_unsupported_files() -> None:
    with pytest.raises(InvalidDocumentError):
        extract_text(b"not a real pdf " * 30, "broken.pdf")
    with pytest.raises(InvalidDocumentError):
        extract_text(b"not a real docx " * 30, "broken.docx")
    with pytest.raises(InvalidDocumentError):
        extract_text(b"\x00\x01\x02" * 100, "binary.txt")
    with pytest.raises(InvalidDocumentError):
        extract_text(LONG_RESUME_BODY.encode("utf-8"), "resume.doc")


def test_redact_contacts_strips_pii_and_preserves_technical_content() -> None:
    raw = (
        "Rohan Deshmukh\n"
        "Email: rohan.d+work@kaveripay.io | Phone: +91 98765 43210 / (415) 555-0199 / 9876543210\n"
        "Links: https://rohan.dev/cv, www.portfolio.example, "
        "linkedin.com/in/rohan-deshmukh, github.com/rohan-d\n"
        "Experience (2021-2024, shipped 2023-06-15): built Node.js and Next.js APIs handling "
        "1,800 req/s with 99.95% uptime and 68ms p99 latency on v3.0."
    )
    redacted = redact_contacts(raw)
    assert "rohan.d+work@kaveripay.io" not in redacted
    assert "98765 43210" not in redacted
    assert "555-0199" not in redacted
    assert "9876543210" not in redacted
    assert "https://rohan.dev/cv" not in redacted
    assert "www.portfolio.example" not in redacted
    assert "linkedin.com/in/rohan-deshmukh" not in redacted
    assert "github.com/rohan-d" not in redacted
    assert redacted.count("[contact removed]") >= 7

    # Non-contact content survives intact
    assert "2021-2024" in redacted
    assert "2023-06-15" in redacted
    assert "Node.js" in redacted
    assert "Next.js" in redacted
    assert "1,800" in redacted
    assert "99.95%" in redacted
    assert "68ms" in redacted
    assert "v3.0" in redacted


def test_prepare_inputs_redacts_and_trims_at_paragraph_boundaries() -> None:
    settings = Settings(_env_file=None, resume_max_chars=500, jd_max_chars=300)
    p1 = "Paragraph one with email test@example.com and strong Kafka experience."
    p2 = "Paragraph two describes Redis cluster caching and PostgreSQL indexing work in detail."
    p3 = "Paragraph three " + ("extra detail " * 40)
    resume = f"{p1}\n\n{p2}\n\n{p3}"

    j1 = "Senior Backend Engineer at VerveLedger."
    j2 = "Must have event-driven Kafka pipelines and production Kubernetes operations."
    j3 = "Bonus details " + ("more context " * 30)
    jd = f"{j1}\n\n{j2}\n\n{j3}"

    clean_r, clean_j, trimmed = prepare_inputs(resume, jd, settings)
    assert trimmed == {"resume": True, "jd": True}
    assert len(clean_r) <= 500
    assert len(clean_j) <= 300
    assert "test@example.com" not in clean_r
    assert "[contact removed]" in clean_r
    assert clean_r.endswith(p2)
    assert clean_j.endswith(j2)


def test_contact_redaction_stays_fast_on_hostile_input() -> None:
    # Dots are legal in an email's local part, so a long "a.a.a." run with no "@" is the
    # worst case for the email pattern.
    hostile = "a." * 20_000
    started = time.perf_counter()
    redact_contacts(hostile)
    assert time.perf_counter() - started < 0.5

    settings = Settings(_env_file=None, resume_max_chars=6000, jd_max_chars=3500)
    started = time.perf_counter()
    clean_r, clean_j, trimmed = prepare_inputs("a." * 500_000, "a." * 500_000, settings)
    assert time.perf_counter() - started < 1.0
    assert trimmed == {"resume": True, "jd": True}
    assert len(clean_r) <= 6000 and len(clean_j) <= 3500


def test_prepare_inputs_never_lets_a_contact_cut_in_half_slip_past_redaction() -> None:
    settings = Settings(_env_file=None, resume_max_chars=600, jd_max_chars=300)
    # Blank lines collapse during cleaning, pulling text near the raw cut point into the kept part.
    lead = "\n" * (2 * 600 - len("Contact john.doe@exam"))
    raw = lead + "Contact john.doe@example.com for references on the Kafka work."
    clean_r, _, _ = prepare_inputs(raw, "Short JD.", settings)
    assert "john.doe" not in clean_r


def test_prepare_inputs_untrimmed_when_within_limits() -> None:
    settings = Settings(_env_file=None, resume_max_chars=6000, jd_max_chars=3500)
    clean_r, clean_j, trimmed = prepare_inputs(LONG_RESUME_BODY, "Short JD about Kafka.", settings)
    assert trimmed == {"resume": False, "jd": False}
    assert clean_r == LONG_RESUME_BODY


def test_prepare_inputs_handles_single_giant_paragraph() -> None:
    settings = Settings(_env_file=None, resume_max_chars=500, jd_max_chars=300)
    wall = " ".join(f"word{i}" for i in range(300))
    clean_r, _, trimmed = prepare_inputs(wall, "Short JD.", settings)
    assert trimmed == {"resume": True, "jd": False}
    assert 0 < len(clean_r) <= 500


def test_prepare_inputs_fills_multiline_bullet_section_after_short_header() -> None:
    settings = Settings(_env_file=None, resume_max_chars=1000, jd_max_chars=600)
    bullets = "\n".join(
        f"- Requirement {i}: operate Kafka and Kubernetes services reliably in prod."
        for i in range(1, 20)
    )
    jd = f"Senior Engineer\n\nAbout us: fast-growing team.\n\n{bullets}"
    _, clean_j, trimmed = prepare_inputs(LONG_RESUME_BODY, jd, settings)
    assert trimmed["jd"] is True
    assert 400 <= len(clean_j) <= 600
    assert "Requirement 1" in clean_j


def test_extract_text_docx_reads_word_content_controls() -> None:
    document = docx.Document()
    document.add_paragraph("Rohan Deshmukh - Backend Engineer")
    sdt = docx.oxml.OxmlElement("w:sdt")
    sdt_content = docx.oxml.OxmlElement("w:sdtContent")
    p = docx.oxml.OxmlElement("w:p")
    r = docx.oxml.OxmlElement("w:r")
    t = docx.oxml.OxmlElement("w:t")
    t.text = (
        "Owned the KaveriPay Apache Kafka settlement pipeline with 32 partitions and "
        "dead-letter retry queues with exponential backoff, cutting end-to-end settlement lag "
        "from 4 minutes 40 seconds to 22 seconds at 1,800 events per second in production."
    )
    r.append(t)
    p.append(r)
    sdt_content.append(p)
    sdt.append(sdt_content)
    document.element.body.append(sdt)
    buf = io.BytesIO()
    document.save(buf)

    res = extract_text(buf.getvalue(), "template.docx")
    assert res.kind == "docx"
    assert "KaveriPay" in res.text
    assert "32 partitions" in res.text


def test_redact_contacts_handles_github_io_linkedin_path_and_preserves_years_and_ips() -> None:
    raw = (
        "Portfolio: rohan-d.github.io and in/rohan-deshmukh. "
        "Hackathon finalist 2019 2020 2021; lab subnet 192.168.100.200."
    )
    redacted = redact_contacts(raw)
    assert "rohan-d.github.io" not in redacted
    assert "in/rohan-deshmukh" not in redacted
    assert "2019 2020 2021" in redacted
    assert "192.168.100.200" in redacted

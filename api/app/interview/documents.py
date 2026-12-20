"""Synchronous document extraction, PII contact redaction, and input budgeting."""

from __future__ import annotations

import io
import logging
import re
import threading
import zipfile
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import docx
import pypdf._cmap as pypdf_cmap
import pypdf.filters as pypdf_filters
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from pypdf import PageObject, PdfReader, apply_configuration
from pypdf.errors import LimitReachedError, PdfReadError

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

# pypdf lets a font's ToUnicode map turn one character code into 256 characters, so a few
# KB of text could become hundreds of MB. 64 hex digits = 16 UTF-16 units, enough for
# ligatures. pypdf reads this module global on every call.
pypdf_cmap.MAX_CMAP_STRING_BYTES_LIMIT = 64
# pypdf logs details of malformed objects, some at ERROR; one crafted file could flood the logs.
logging.getLogger("pypdf").setLevel(logging.CRITICAL)

MAX_FILE_BYTES = 3 * 1024 * 1024
MAX_PDF_PAGES = 10
MAX_PDF_PAGE_CONTENT_BYTES = 1024 * 1024
# Operators plus operands text extraction may visit in one PDF, form XObjects included.
MAX_PDF_PARSE_WORK = 1_500_000
# Bytes of text-showing strings in one PDF; a 10-page résumé uses well under 100K.
MAX_PDF_TEXT_BYTES = 200_000
# Sizing forms decodes them (pypdf keeps the result), so that scan is capped per file too.
MAX_PDF_FORMS = 1_000
MAX_PDF_FORM_BYTES = 8 * 1024 * 1024
MAX_PDF_XOBJECT_ENTRIES = 20_000
# Everything pypdf decodes while reading one PDF (object streams, contents, forms, fonts).
MAX_PDF_DECODED_BYTES = 64 * 1024 * 1024
# Distinct fonts built per file, and the code mappings and widths they hold: résumé builders
# using tFPDF, mPDF or TCPDF map all 65,536 codes per font.
MAX_PDF_FONT_BUILDS = 1_000
MAX_PDF_FONT_MAPPINGS = 500_000
# An embedded Type1 font declares its encoding near the start of its clear-text part.
MAX_TYPE1_ENCODING_SCAN_BYTES = 256 * 1024
# A code maps to one glyph; an unknown glyph name is otherwise kept as the "character".
MAX_PDF_GLYPH_CHARS = 8
MAX_PDF_STREAM_BYTES = 16 * 1024 * 1024
_PDF_LIMITS: dict[str, int] = {
    "maximum_declared_stream_length": MAX_PDF_STREAM_BYTES,
    "array_based_stream_maximum_output_length": MAX_PDF_STREAM_BYTES,
    "zlib_maximum_output_length": MAX_PDF_STREAM_BYTES,
    "lzw_maximum_output_length": MAX_PDF_STREAM_BYTES,
    "run_length_maximum_output_length": MAX_PDF_STREAM_BYTES,
    "brotli_maximum_output_length": MAX_PDF_STREAM_BYTES,
    "jbig2_maximum_output_length": MAX_PDF_STREAM_BYTES,
    "ascii85_maximum_output_length": MAX_PDF_STREAM_BYTES,
    "stream_decoding_work_maximum_length": 4 * MAX_PDF_STREAM_BYTES,
    "stream_parsing_work_maximum_count": 500_000,
    "xform_maximum_invocations_per_extraction": 200,
    "page_tree_maximum_entries": 100,
    "page_tree_maximum_page_entries": 20_000,
    "array_maximum_element_count": 10_000,
    "dictionary_maximum_element_count": 10_000,
}
MAX_DOCX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
MAX_DOCX_ZIP_ENTRIES = 500
MAX_DOCX_ENTRY_BYTES = 5 * 1024 * 1024
# python-docx parses every XML part up front, at ~20x its size in memory for tiny elements.
MAX_DOCX_XML_PART_BYTES = 2 * 1024 * 1024
MAX_DOCX_XML_TOTAL_BYTES = 4 * 1024 * 1024
# Parts that start like these can't parse as XML; anything else counts as XML.
_DOCX_BINARY_SIGNATURES = (
    b"\x89PNG",
    b"\xff\xd8\xff",  # JPEG
    b"GIF8",
    b"BM",
    b"II*\x00",  # TIFF
    b"MM\x00*",
    b"\x01\x00\x00\x00",  # EMF
    b"\xd7\xcd\xc6\x9a",  # WMF
    b"\x01\x00\x09\x00",
    b"\x02\x00\x09\x00",
    b"\xd0\xcf\x11\xe0",  # OLE embedded object
    b"PK\x03\x04",
    b"RIFF",
    b"%PDF",
)
MIN_EXTRACTED_CHARS = 200
CONTACT_PLACEHOLDER = "[contact removed]"

DocumentKind = Literal["pdf", "docx", "text"]


class DocumentError(ValueError):
    """Base error for rejected uploaded documents."""


class InvalidDocumentError(DocumentError):
    """Raised for unsupported, corrupt, or invalid documents."""


class DocumentTooLargeError(InvalidDocumentError):
    """Raised when a document exceeds byte, page, or uncompressed zip caps."""


class ScannedDocumentError(DocumentError):
    """Raised when extracted readable text is below the minimum threshold."""


class ExtractionCancelledError(DocumentError):
    """Raised when the caller gave up waiting (parse timeout) and asked the parser to stop."""


@dataclass(frozen=True, slots=True)
class ExtractResult:
    text: str
    pages: int | None
    kind: DocumentKind
    warnings: list[str] = field(default_factory=list)


# Starts only where a local part starts and bounds every run, so it stays linear on
# crafted input such as "a.a.a." with no "@".
_EMAIL_RE = re.compile(
    r"(?i)(?:mailto:)?(?<![A-Z0-9._%+-])[A-Z0-9._%+-]{1,64}@[A-Z0-9.-]{1,253}\.[A-Z]{2,24}\b",
)

_URL_RE = re.compile(
    r"(?i)(?:"
    r"\bhttps?://[^\s<>\"'\]})]+"
    r"|\bwww\.[^\s<>\"'\]})]+"
    r"|\b[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.(?:github|gitlab)\.io(?:/[^\s<>\"'\]})]*)?"
    r"|\b(?:linkedin\.com|github\.com|gitlab\.com|bitbucket\.org|x\.com|twitter\.com"
    r"|leetcode\.com|kaggle\.com|medium\.com|stackoverflow\.com)/[^\s<>\"'\]})]+"
    r"|(?<![/\w])in/[A-Z0-9][A-Z0-9._-]{2,}"
    r")",
)

_PHONE_RE = re.compile(
    r"(?i)(?<!\w)(?:tel:\s*)?"
    r"(?:\+\d{1,3}[\s.\-]?)?"
    r"(?:\(\d{2,4}\)[\s.\-]?|\d{2,5}[\s.\-])?"
    r"\d{3,5}(?:[\s.\-]\d{2,5}){1,3}"
    r"(?!\w)"
    r"|(?<!\w)\+?\d{10,15}(?!\w)",
)

_ISO_DATE_RE = re.compile(r"^\d{4}[-/.]\d{2}[-/.]\d{2}$")
_YEAR_RANGE_RE = re.compile(r"^\d{4}\s*[-–]\s*\d{4}$")
_YEAR_LIST_RE = re.compile(r"^(?:19|20)\d{2}(?:\s+(?:19|20)\d{2})+$")
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS_RE.sub("", text)
    lines = [line.rstrip() for line in text.split("\n")]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _replace_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    stripped = raw.rstrip(".,;:!?")
    trailing = raw[len(stripped) :]
    return f"{CONTACT_PLACEHOLDER}{trailing}"


def _replace_phone(match: re.Match[str]) -> str:
    raw = match.group(0).strip()
    if (
        _ISO_DATE_RE.match(raw)
        or _YEAR_RANGE_RE.match(raw)
        or _YEAR_LIST_RE.match(raw)
        or _IPV4_RE.match(raw)
    ):
        return match.group(0)
    digits = re.sub(r"\D", "", raw)
    has_plus = raw.lstrip().startswith("+") or raw.lower().startswith("tel:")
    if has_plus and 8 <= len(digits) <= 15:
        return CONTACT_PLACEHOLDER
    if 10 <= len(digits) <= 15:
        return CONTACT_PLACEHOLDER
    return match.group(0)


def redact_contacts(text: str) -> str:
    """Redact emails, phone numbers, and URLs/profile links before LLM calls."""
    redacted = _EMAIL_RE.sub(CONTACT_PLACEHOLDER, text)
    redacted = _URL_RE.sub(_replace_url, redacted)
    redacted = _PHONE_RE.sub(_replace_phone, redacted)
    return redacted


def _check_cancelled(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise ExtractionCancelledError("Document parsing was stopped.")


def _page_content_bytes(page: PageObject) -> int:
    """Decompressed size of a page's content stream; 0 if unreadable (extraction reports it)."""
    try:
        contents = page.get_contents()
        return len(contents.get_data()) if contents is not None else 0
    except LimitReachedError:
        return MAX_PDF_PAGE_CONTENT_BYTES + 1
    except Exception:  # noqa: BLE001
        return 0


class _StopPdfParse(BaseException):
    """Raised from inside pypdf (operator callback, decoding, font building). Not an
    Exception, so pypdf's own `except Exception` handlers cannot swallow it."""


@dataclass
class _PdfBudget:
    cancel: threading.Event | None
    decoded: int = 0
    font_builds: int = 0
    font_mappings: int = 0
    # pypdf builds a font once per name, per page and per form draw; fonts are never changed
    # after they are built (we pass no space_width), so one build per font dictionary is reused.
    fonts: dict[int, Any] = field(default_factory=dict)

    def check(self) -> None:
        if (
            self.decoded > MAX_PDF_DECODED_BYTES
            or self.font_builds > MAX_PDF_FONT_BUILDS
            or self.font_mappings > MAX_PDF_FONT_MAPPINGS
            or (self.cancel is not None and self.cancel.is_set())
        ):
            raise _StopPdfParse


# Set only while this module reads a PDF; the pypdf hooks below do nothing otherwise.
_PDF_BUDGET: ContextVar[_PdfBudget | None] = ContextVar("pdf_budget", default=None)
_pypdf_decode_stream_data = pypdf_filters.decode_stream_data
_pypdf_font_from_resource: Any = None


def _budgeted_decode_stream_data(stream: Any) -> bytes:
    budget = _PDF_BUDGET.get()
    if budget is not None:
        budget.check()
    data: bytes = _pypdf_decode_stream_data(stream)
    if budget is not None:
        budget.decoded += len(data)
        budget.check()
    return data


def _budgeted_font_from_resource(cls: Any, pdf_font_dict: Any) -> Any:
    budget = _PDF_BUDGET.get()
    if budget is None:
        return _pypdf_font_from_resource(cls, pdf_font_dict)
    cached = budget.fonts.get(id(pdf_font_dict))
    if cached is not None:
        return cached
    budget.font_builds += 1
    budget.check()
    font = _pypdf_font_from_resource(cls, pdf_font_dict)
    encoding = font.encoding
    if isinstance(encoding, dict):
        for code, glyph in list(encoding.items()):
            if isinstance(glyph, str) and len(glyph) > MAX_PDF_GLYPH_CHARS:
                encoding[code] = ""
        budget.font_mappings += len(encoding)
    budget.font_mappings += len(font.character_map) + len(font.character_widths)
    budget.check()
    budget.fonts[id(pdf_font_dict)] = font
    return font


_pypdf_type1_encoding: Any = None


def _bounded_type1_encoding(font_data: bytes) -> Any:
    return _pypdf_type1_encoding(font_data[:MAX_TYPE1_ENCODING_SCAN_BYTES])


def _install_pypdf_hooks() -> bool:
    """pypdf imports decode_stream_data inside the function that calls it and reaches
    Font.from_font_resource through the class, so both hooks apply everywhere. These are
    pypdf internals: if a future version moves them, leave pypdf as it is (the child
    process still bounds the damage) rather than fail to start."""
    global _pypdf_font_from_resource, _pypdf_type1_encoding
    try:
        from pypdf.generic._font import Font  # noqa: PLC0415

        original = Font.__dict__["from_font_resource"].__func__
        type1_encoding = pypdf_cmap._derive_encoding_from_type1_font_file
    except (ImportError, KeyError, AttributeError):
        logger.warning("pypdf internals changed; PDF font and decode budgets are off")
        return False
    _pypdf_font_from_resource = original
    _pypdf_type1_encoding = type1_encoding
    pypdf_filters.decode_stream_data = _budgeted_decode_stream_data
    pypdf_cmap._derive_encoding_from_type1_font_file = _bounded_type1_encoding
    Font.from_font_resource = classmethod(_budgeted_font_from_resource)  # type: ignore[method-assign,assignment]
    return True


PYPDF_HOOKS_INSTALLED = _install_pypdf_hooks()


class _PdfFormSizes:
    """Decoded size of the form XObjects each page can draw. Decoding is what sizing costs
    (pypdf keeps the result), so forms, bytes and entries looked at are capped per file."""

    def __init__(self, cancel: threading.Event | None) -> None:
        self._cancel = cancel
        self._size_by_form: dict[int, int] = {}
        self._decoded = 0
        self._entries = 0

    def for_page(self, page: PageObject) -> dict[str, int] | None:
        """Sizes by name (the largest when nested resources reuse a name); None when the
        page is too complex to read safely."""
        sizes: dict[str, int] = {}
        visited: set[int] = set()
        pending: list[Any] = [page.get("/Resources")]
        while pending:
            _check_cancelled(self._cancel)
            try:
                resources = pending.pop()
                resources = resources.get_object() if resources is not None else None
                if resources is None or id(resources) in visited:
                    continue
                visited.add(id(resources))
                xobjects = resources.get("/XObject")
                xobjects = xobjects.get_object() if xobjects is not None else {}
                self._entries += len(xobjects)
                if self._entries > MAX_PDF_XOBJECT_ENTRIES:
                    return None
                entries = list(xobjects.items())
            except Exception:  # noqa: BLE001
                continue  # Malformed resources: extraction reports the page.
            for name, ref in entries:
                try:
                    form = ref.get_object()
                    # pypdf parses any drawn XObject that is not an image.
                    if form.get("/Subtype") == "/Image":
                        continue
                    size = self._size_by_form.get(id(form))
                    if size is None:
                        size = len(form.get_data())
                        self._size_by_form[id(form)] = size
                        self._decoded += size
                except LimitReachedError:
                    return None
                except Exception:  # noqa: BLE001
                    continue
                if (
                    size > MAX_PDF_PAGE_CONTENT_BYTES
                    or self._decoded > MAX_PDF_FORM_BYTES
                    or len(self._size_by_form) > MAX_PDF_FORMS
                ):
                    return None
                sizes[str(name)] = max(sizes.get(str(name), 0), size)
                pending.append(form.get("/Resources"))
        return sizes


def _text_bytes(operands: Any) -> int:
    total = 0
    for op in operands:
        if isinstance(op, (str, bytes)):
            total += len(op)
        elif isinstance(op, list):
            total += sum(len(item) for item in op if isinstance(item, (str, bytes)))
    return total


class _PdfWorkMeter:
    """pypdf's operator callback: stops text extraction once the file has cost too much
    parsing or text, or the caller has given up."""

    def __init__(self, cancel: threading.Event | None) -> None:
        self._cancel = cancel
        self._used = 0
        self._text_used = 0
        self._form_sizes: dict[str, int] = {}
        self._draws = 0

    def start_page(self, form_sizes: dict[str, int]) -> None:
        self._form_sizes = form_sizes
        self._draws = 0

    def __call__(self, operator: Any, operands: Any, _cm: Any, _tm: Any) -> None:
        self._used += 1 + sum(len(op) if isinstance(op, list) else 1 for op in operands)
        self._text_used += _text_bytes(operands)
        if operator == b"Do" and operands:
            self._draws += 1
            # pypdf parses the form again on every draw (up to its per-page limit), and
            # operands no operator follows never reach this callback: charge about one
            # token per 2 bytes.
            if self._draws <= _PDF_LIMITS["xform_maximum_invocations_per_extraction"]:
                self._used += self._form_sizes.get(str(operands[0]), 0) // 2
        if (
            self._used > MAX_PDF_PARSE_WORK
            or self._text_used > MAX_PDF_TEXT_BYTES
            or (self._cancel is not None and self._cancel.is_set())
        ):
            raise _StopPdfParse


def _extract_pdf(data: bytes, cancel: threading.Event | None = None) -> ExtractResult:
    if not data.lstrip().startswith(b"%PDF-"):
        raise InvalidDocumentError("File is not a valid PDF document.")
    budget = _PDF_BUDGET.set(_PdfBudget(cancel))
    try:
        with apply_configuration(None, **_PDF_LIMITS):
            return _extract_pdf_within_limits(data, cancel)
    except (_StopPdfParse, LimitReachedError):
        _check_cancelled(cancel)
        raise DocumentTooLargeError(
            "This PDF is too complex to read; paste your résumé text instead."
        ) from None
    finally:
        _PDF_BUDGET.reset(budget)


def _extract_pdf_within_limits(data: bytes, cancel: threading.Event | None) -> ExtractResult:
    try:
        reader = PdfReader(io.BytesIO(data))
    except (PdfReadError, ValueError, OSError) as exc:
        raise InvalidDocumentError("Could not read PDF file.") from exc

    if reader.is_encrypted:
        raise InvalidDocumentError("Encrypted PDF files are not supported.")

    page_count = len(reader.pages)
    if page_count == 0:
        raise InvalidDocumentError("PDF contains no pages.")
    if page_count > MAX_PDF_PAGES:
        raise DocumentTooLargeError(
            f"PDF has {page_count} pages; maximum allowed is {MAX_PDF_PAGES}."
        )

    warnings: list[str] = []
    page_texts: list[str] = []
    empty_pages = 0
    form_sizes = _PdfFormSizes(cancel)
    meter = _PdfWorkMeter(cancel)
    for idx, page in enumerate(reader.pages, start=1):
        _check_cancelled(cancel)
        # A content stream is parsed in one uninterruptible step, so refuse oversized pages
        # and forms.
        page_forms = form_sizes.for_page(page)
        if _page_content_bytes(page) > MAX_PDF_PAGE_CONTENT_BYTES or page_forms is None:
            raise DocumentTooLargeError(
                f"PDF page {idx} is too complex to read; paste your résumé text instead."
            )
        meter.start_page(page_forms)
        try:
            content = page.extract_text(visitor_operand_before=meter) or ""
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Page {idx} text extraction failed.")
            content = ""
            if idx == 1 and page_count == 1:
                raise InvalidDocumentError("Could not extract text from PDF.") from exc
        cleaned_page = _clean_text(content)
        if cleaned_page:
            page_texts.append(cleaned_page)
        else:
            empty_pages += 1

    if empty_pages and page_texts:
        warnings.append(f"{empty_pages} PDF page(s) contained no extractable text.")

    full_text = _clean_text("\n\n".join(page_texts))
    if len(full_text) < MIN_EXTRACTED_CHARS:
        raise ScannedDocumentError(
            "Too little readable text found in PDF (it may be scanned); paste your résumé text."
        )
    return ExtractResult(text=full_text, pages=page_count, kind="pdf", warnings=warnings)


def _collect_docx_blocks(
    container: object,
    document: object,
    blocks: list[str],
    cancel: threading.Event | None = None,
) -> None:
    """Walk DOCX body and nested Word content controls (w:sdt) in reading order."""
    iterchildren = getattr(container, "iterchildren", None)
    if iterchildren is None:
        return
    for child in iterchildren():
        _check_cancelled(cancel)
        if isinstance(child, CT_P):
            para = Paragraph(child, document)  # type: ignore[arg-type]
            text = para.text.strip()
            if text:
                blocks.append(text)
        elif isinstance(child, CT_Tbl):
            table = Table(child, document)  # type: ignore[arg-type]
            # Cells straight from the XML: `row.cells` repeats a cell once per spanned grid
            # column (w:gridSpan), so a few-KB file could ask for billions of entries.
            for tr in child.tr_lst:
                _check_cancelled(cancel)
                row_parts: list[str] = []
                for tc in tr.tc_lst:
                    cell_text = " ".join(_Cell(tc, table).text.split())
                    if cell_text:
                        row_parts.append(cell_text)
                if row_parts:
                    blocks.append(" | ".join(row_parts))
        elif getattr(child, "tag", "").endswith("}sdt"):
            for sub in child.iterchildren():
                if getattr(sub, "tag", "").endswith("}sdtContent"):
                    _collect_docx_blocks(sub, document, blocks, cancel)


def _docx_entry_is_xml(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    if info.file_size == 0 or info.is_dir():
        return False
    with zf.open(info) as fh:
        head = fh.read(8)
    return not head.startswith(_DOCX_BINARY_SIGNATURES)


def _extract_docx(data: bytes, cancel: threading.Event | None = None) -> ExtractResult:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_DOCX_ZIP_ENTRIES:
                raise DocumentTooLargeError("DOCX archive contains too many entries.")
            total_uncompressed = 0
            total_xml = 0
            names: set[str] = set()
            for info in infos:
                if info.file_size < 0:
                    raise InvalidDocumentError("Corrupt DOCX archive entry size.")
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
                    raise DocumentTooLargeError(
                        "DOCX uncompressed content exceeds the 20 MB safety limit."
                    )
                if info.file_size > MAX_DOCX_ENTRY_BYTES:
                    # The XML parse below cannot be interrupted, and the package relationships
                    # (not file names) decide which parts get parsed, so bound every part.
                    raise DocumentTooLargeError("DOCX content exceeds the 5 MB per-part limit.")
                # Judged by content, not name: any part that could be parsed as XML.
                if _docx_entry_is_xml(zf, info):
                    total_xml += info.file_size
                    if (
                        info.file_size > MAX_DOCX_XML_PART_BYTES
                        or total_xml > MAX_DOCX_XML_TOTAL_BYTES
                    ):
                        raise DocumentTooLargeError(
                            "DOCX is too large to read; paste your résumé text instead."
                        )
                names.add(info.filename)
            if "word/document.xml" not in names:
                raise InvalidDocumentError("File is not a valid DOCX document.")
    except zipfile.BadZipFile as exc:
        raise InvalidDocumentError("File is not a valid DOCX archive.") from exc

    _check_cancelled(cancel)
    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise InvalidDocumentError("Could not parse DOCX document.") from exc

    blocks: list[str] = []
    _collect_docx_blocks(document.element.body, document, blocks, cancel)

    full_text = _clean_text("\n\n".join(blocks))
    if len(full_text) < MIN_EXTRACTED_CHARS:
        raise ScannedDocumentError(
            "Too little readable text found in DOCX; paste your résumé text."
        )
    return ExtractResult(text=full_text, pages=None, kind="docx", warnings=[])


def _extract_plain_text(data: bytes) -> ExtractResult:
    if b"\x00" in data:
        raise InvalidDocumentError("Binary content is not valid plain text.")
    try:
        decoded = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InvalidDocumentError("Text file must be UTF-8 encoded.") from exc

    full_text = _clean_text(decoded)
    if len(full_text) < MIN_EXTRACTED_CHARS:
        raise ScannedDocumentError(
            "Document has fewer than 200 readable characters; provide more detail."
        )
    return ExtractResult(text=full_text, pages=None, kind="text", warnings=[])


def extract_text(
    data: bytes, filename: str, *, cancel: threading.Event | None = None
) -> ExtractResult:
    """Extract readable text synchronously from a PDF, DOCX, or plain text file.

    `cancel` lets a caller that stopped waiting end the parse between pages/blocks.
    """
    if len(data) > MAX_FILE_BYTES:
        raise DocumentTooLargeError(f"File size ({len(data)} bytes) exceeds the 3 MB limit.")

    suffix = Path(filename or "").suffix.lower()
    if suffix == ".pdf":
        return _extract_pdf(data, cancel)
    if suffix == ".docx":
        return _extract_docx(data, cancel)
    if suffix in (".txt", ".md"):
        return _extract_plain_text(data)
    raise InvalidDocumentError(
        "Unsupported file type; upload a PDF (.pdf), Word (.docx), or plain text (.txt) file."
    )


def trim_at_paragraph_boundary(text: str, max_chars: int) -> tuple[str, bool]:
    """Trim text to <= max_chars at paragraph boundaries (filling multi-line blocks at lines)."""
    if len(text) <= max_chars:
        return text, False

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    kept: list[str] = []
    current_len = 0
    next_idx = 0
    for idx, para in enumerate(paragraphs):
        sep = 2 if kept else 0
        if current_len + sep + len(para) <= max_chars:
            kept.append(para)
            current_len += sep + len(para)
            next_idx = idx + 1
        else:
            break

    prefix = "\n\n".join(kept)
    remaining_budget = max_chars - len(prefix) - (2 if prefix else 0)
    if next_idx < len(paragraphs) and remaining_budget > 0:
        overflow = paragraphs[next_idx]
        if "\n" in overflow:
            # Multi-line section (e.g. JD bullet list or PDF page): fill at line boundaries.
            line_kept: list[str] = []
            line_len = 0
            for line in overflow.split("\n"):
                sep = 1 if line_kept else 0
                if line_len + sep + len(line) <= remaining_budget:
                    line_kept.append(line)
                    line_len += sep + len(line)
                else:
                    break
            if line_kept:
                chunk = "\n".join(line_kept).strip()
                combined = f"{prefix}\n\n{chunk}" if prefix else chunk
                return combined, True
        if not kept or current_len < max_chars // 4:
            cut = overflow[:remaining_budget]
            if " " in cut:
                cut = cut.rsplit(" ", 1)[0]
            chunk = cut.strip()
            if chunk:
                combined = f"{prefix}\n\n{chunk}" if prefix else chunk
                return combined, True

    if prefix:
        return prefix, True

    cut = text[:max_chars]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.strip(), True


def prepare_inputs(
    resume_text: str,
    jd_text: str,
    settings: Settings | None = None,
) -> tuple[str, str, dict[str, bool]]:
    """Clean, redact contacts, and trim résumé + JD to configured char budgets."""
    cfg = settings or get_settings()
    # Cleaning is linear; bound the redaction work after it (only max_chars survive the trim).
    full_resume = _clean_text(resume_text)
    full_jd = _clean_text(jd_text)
    bounded_resume = _cut_before_partial_word(full_resume, 2 * cfg.resume_max_chars)
    bounded_jd = _cut_before_partial_word(full_jd, 2 * cfg.jd_max_chars)
    clean_resume = redact_contacts(bounded_resume)
    clean_jd = redact_contacts(bounded_jd)

    trimmed_resume, r_trimmed = trim_at_paragraph_boundary(clean_resume, cfg.resume_max_chars)
    trimmed_jd, j_trimmed = trim_at_paragraph_boundary(clean_jd, cfg.jd_max_chars)
    trimmed = {
        "resume": r_trimmed or len(bounded_resume) < len(full_resume),
        "jd": j_trimmed or len(bounded_jd) < len(full_jd),
    }
    return trimmed_resume, trimmed_jd, trimmed


def _cut_before_partial_word(text: str, limit: int) -> str:
    """At most `limit` chars, dropping a word the cut splits (half a contact would not redact)."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    boundary = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
    return cut[:boundary] if boundary > 0 else cut

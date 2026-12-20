"""Generate demo sample files (PDF, DOCX, TXT) in R\\samples\\ from sample_data."""

from __future__ import annotations

import io
import textwrap
from pathlib import Path

import docx

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[3]
SAMPLES_DIR = REPO_ROOT / "samples"


def _ascii_safe(text: str) -> str:
    return (
        text.replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )


def _escape_pdf_str(line: str) -> str:
    return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_minimal_pdf(
    text: str, *, max_chars_per_line: int = 86, lines_per_page: int = 48
) -> bytes:
    """Write a minimal valid PDF 1.4 using Type1 Helvetica so pypdf extracts text cleanly."""
    safe_text = _ascii_safe(text)
    wrapped_lines: list[str] = []
    for raw_line in safe_text.splitlines():
        if not raw_line.strip():
            wrapped_lines.append("")
            continue
        indent = "  " if raw_line.startswith("- ") else ""
        parts = textwrap.wrap(
            raw_line,
            width=max_chars_per_line,
            subsequent_indent=indent,
            break_long_words=False,
            break_on_hyphens=False,
        )
        wrapped_lines.extend(parts or [""])

    pages: list[list[str]] = []
    for i in range(0, max(1, len(wrapped_lines)), lines_per_page):
        pages.append(wrapped_lines[i : i + lines_per_page])

    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add_obj(b"")
    pages_id = add_obj(b"")
    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    page_ids: list[int] = []
    for page_lines in pages:
        cmds = ["BT", "/F1 10 Tf", "48 756 Td", "14 TL"]
        for idx, line in enumerate(page_lines):
            escaped = _escape_pdf_str(line)
            if idx == 0:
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
    for idx, body in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(f"{idx} 0 obj\n".encode("ascii"))
        buf.write(body)
        buf.write(b"\nendobj\n")

    xref_offset = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        buf.write(f"{offset:010d} 00000 n \n".encode("ascii"))

    buf.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return buf.getvalue()


def build_docx(text: str) -> bytes:
    """Create a clean Word DOCX from the sample résumé text."""
    document = docx.Document()
    blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
    for idx, block in enumerate(blocks):
        lines = block.splitlines()
        if idx == 0:
            document.add_heading(lines[0], level=1)
            for rest in lines[1:]:
                document.add_paragraph(rest)
            continue
        if len(lines) == 1 and lines[0].isupper():
            document.add_heading(lines[0], level=2)
            continue
        for line in lines:
            if line.startswith("- "):
                document.add_paragraph(line[2:], style="List Bullet")
            else:
                document.add_paragraph(line)
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def generate_sample_files(output_dir: Path | None = None) -> tuple[Path, Path, Path]:
    """Generate sample-resume.pdf, sample-resume.docx, and sample-jd.txt."""
    target = output_dir or SAMPLES_DIR
    target.mkdir(parents=True, exist_ok=True)

    resume_text = (HERE / "resume.txt").read_text(encoding="utf-8")
    jd_text = (HERE / "jd.txt").read_text(encoding="utf-8")

    pdf_path = target / "sample-resume.pdf"
    docx_path = target / "sample-resume.docx"
    jd_path = target / "sample-jd.txt"

    pdf_path.write_bytes(build_minimal_pdf(resume_text))
    docx_path.write_bytes(build_docx(resume_text))
    jd_path.write_text(jd_text, encoding="utf-8")
    return pdf_path, docx_path, jd_path


if __name__ == "__main__":
    paths = generate_sample_files()
    for p in paths:
        print(f"Wrote {p} ({p.stat().st_size} bytes)")

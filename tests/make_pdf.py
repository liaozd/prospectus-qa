"""Build small PDFs whose text layer is exactly known.

pdfium reads the text of each ``Tj`` as its own text object and puts a line
break between objects, so a page built here has one line per entry, in the order
given. Helvetica at 10 pt gives a character box about 7.2 pt tall.
"""

from __future__ import annotations

from pathlib import Path

Line = tuple[float, float, str]
"""``(x, y_baseline, text)`` in the unrotated page, origin at the bottom-left."""

Page = tuple[float, float, int, list[Line]]
"""``(width, height, rotation, lines)``."""

UNMAPPABLE = "\x00"
"""A byte a page counts as a glyph but leaves out of its extracted text.

pdfium drops codes it cannot map while ``count_chars()`` still counts them, so a
line holding this has one more glyph than a character. Real prospectus pages do
this with private-use glyph codes; the code points here are what those pages
carry."""


def _stream(lines: list[Line]) -> bytes:
    parts = [b"BT /F1 10 Tf"]
    for x, y, text in lines:
        escaped = text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
        parts.append(f"1 0 0 1 {x:g} {y:g} Tm ({escaped}) Tj".encode("latin-1"))
    parts.append(b"ET")
    return b"\n".join(parts)


def make_pdf(path: Path, pages: list[Page]) -> Path:
    """Write a PDF with the given pages and return ``path``."""
    page_count = len(pages)
    font_id = 3 + 2 * page_count
    objects: list[bytes] = [b""] * (font_id + 1)  # objects are numbered from 1
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{3 + 2 * index} 0 R" for index in range(page_count))
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode()
    for index, (width, height, rotation, lines) in enumerate(pages):
        page_id = 3 + 2 * index
        content = _stream(lines)
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width:g} {height:g}] /Rotate {rotation} "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {page_id + 1} 0 R >>"
        ).encode()
        objects[page_id + 1] = f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream"
    objects[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0] * len(objects)
    for number in range(1, len(objects)):
        offsets[number] = len(out)
        out += f"{number} 0 obj\n".encode() + objects[number] + b"\nendobj\n"
    start_xref = len(out)
    out += f"xref\n0 {len(objects)}\n0000000000 65535 f \n".encode()
    for number in range(1, len(objects)):
        out += f"{offsets[number]:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects)} /Root 1 0 R >>\nstartxref\n{start_xref}\n%%EOF\n".encode()
    Path(path).write_bytes(out)
    return Path(path)

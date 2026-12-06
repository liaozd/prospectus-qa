"""Check that re-aligning an ingested document reproduces its stored block boxes.

P3 changed how canonical blocks get their character boxes and their position on
the page, and it must not move one stored value: the documents already in the
knowledge base were aligned by the old code and ingestion skips them on a rerun,
so a silent change would leave the corpus built two different ways. This reads a
cached parse, aligns it again against the PDF, and compares every block with the
row already stored. Nothing is written; the database is opened read-only.

    uv run python scripts/check_bbox_stability.py [doc_id_prefix ...]
"""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path

from prospectus_qa.config import load_settings
from prospectus_qa.ingest import (
    CanonicalDocument,
    MineruParser,
    canonical_document,
    fidelity_stats,
)

DEFAULT_DOCS = ("07d29cd6", "f5872902", "d336d607", "eec23035")
"""One with characters drawn off the page, and three of the sample corpus."""


def stored_blocks(connection: sqlite3.Connection, doc_id: str) -> dict[tuple[int, int], tuple]:
    rows = connection.execute(
        "SELECT page_no, block_no, bbox_x0, bbox_top, bbox_x1, bbox_bottom, ranges, text "
        "FROM blocks WHERE doc_id = ? ORDER BY page_no, block_no",
        (doc_id,),
    )
    stored = {}
    for page_no, block_no, x0, top, x1, bottom, ranges, text in rows:
        stored[(page_no, block_no)] = (x0, top, x1, bottom, ranges, text)
    return stored


def aligned_blocks(canonical: CanonicalDocument) -> Iterator[tuple[tuple[int, int], tuple]]:
    """Every freshly aligned block as ``((page_no, block_no), stored-column-values)``."""
    for page in canonical.pages:
        for block_no, block in enumerate(page.blocks):
            box = block.bbox
            bbox = (box.x0, box.top, box.x1, box.bottom) if box else (None,) * 4
            ranges = str([[span.start, span.end] for span in block.ranges])
            yield (page.page_no, block_no), (*bbox, ranges, block.text)


def main(argv: list[str]) -> int:
    settings = load_settings()
    doc_ids = list(argv) or list(DEFAULT_DOCS)
    parser = MineruParser(settings.ingest.mineru_kit)
    pdf_dir = Path(settings.dataset.dir) / "pdf"
    connection = sqlite3.connect(f"file:{settings.ingest.kb_path}?mode=ro", uri=True)

    problems = 0
    for prefix in doc_ids:
        matches = [pdf for pdf in pdf_dir.glob("*.PDF") if pdf.stem.startswith(prefix)]
        if len(matches) != 1:
            print(f"{prefix}: matches {len(matches)} PDFs, skipped")
            continue
        pdf = matches[0]
        doc_id = pdf.stem
        work = Path(settings.ingest.work_dir)
        parsed = parser.from_zip(parser.output_zip(pdf, work), doc_id=doc_id, source_file=pdf.name).document
        stored = stored_blocks(connection, doc_id)
        canonical = canonical_document(pdf, parsed)
        differences = [
            (key, value, stored.get(key))
            for key, value in aligned_blocks(canonical)
            if stored.get(key) != value
        ]
        stats = fidelity_stats(canonical, parsed)
        problems += len(differences)
        print(
            f"{doc_id[:8]}: {len(stored)} blocks compared, {len(differences)} changed "
            f"(off-page boxes {stats.off_page_boxes}, unmapped glyphs {stats.unmapped_glyphs}, "
            f"degraded pages {stats.degraded_pages})"
        )
        for key, new, old in differences[:5]:
            print(f"    page {key[0]} block {key[1]}\n      stored: {old}\n      fresh:  {new}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

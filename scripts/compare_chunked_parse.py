"""Compare a chunked parse's knowledge base with the whole-document one, for one document.

A page-range parse shows MinerU fewer pages at a time, so a chunk boundary could
change its layout claims — and with them the cross-page table merge, the section
tree and what a citation can be copied from. Ingestion skips documents already in
the knowledge base, so the chunked side is built into a throwaway database:

    uv run python -m prospectus_qa ingest run --docs <id> --chunk-pages <N> \\
        --kb /tmp/chunked.sqlite --work-dir /tmp/chunks
    uv run python scripts/compare_chunked_parse.py <doc_id> \\
        artifacts/kb/kb.sqlite /tmp/chunked.sqlite

Exit code 0 means every stored row of the document is identical in both.
"""

from __future__ import annotations

import sqlite3
import sys

ASPECTS = {
    "pages": (
        (
            "SELECT page_no, width_pt, height_pt, rotation, scanned, printed_label, label_source, text "
            "FROM pages WHERE doc_id = ?"
        ),
        0,
    ),
    "blocks": (
        (
            "SELECT page_no, block_no, kind, source_type, table_no, bbox_x0, bbox_top, bbox_x1, bbox_bottom, "
            "ranges, text, parser_verbatim FROM blocks WHERE doc_id = ?"
        ),
        (0, 1),
    ),
    "tables": (
        (
            "SELECT table_no, pages, format, has_merged_cells, fragment_count, dropped_repeated_headers, "
            "row_count FROM tables WHERE doc_id = ?"
        ),
        0,
    ),
    "table_rows": ("SELECT table_no, row_no, cells FROM table_rows WHERE doc_id = ?", (0, 1)),
    "sections": (
        (
            "SELECT section_no, title, level, level_inferred, page_no, parent FROM sections WHERE doc_id = ?"
        ),
        0,
    ),
    "chunks": (
        "SELECT page_no, block_no, section_no, kind, text FROM chunks WHERE doc_id = ?",
        (0, 1),
    ),
}


def rows(connection: sqlite3.Connection, query: str, doc_id: str, key) -> dict[tuple, tuple]:
    keyed: dict[tuple, tuple] = {}
    for row in connection.execute(query, (doc_id,)):
        ident = row[key] if isinstance(key, int) else tuple(row[part] for part in key)
        keyed[ident] = row
    return keyed


def compare(whole: str, chunked: str, doc_id: str) -> int:
    first = sqlite3.connect(f"file:{whole}?mode=ro", uri=True)
    second = sqlite3.connect(f"file:{chunked}?mode=ro", uri=True)
    problems = 0
    print(f"{'aspect':12} {'whole':>7} {'chunks':>7} {'differ':>7} {'only-whole':>11} {'only-chunks':>12}")
    for aspect, (query, key) in ASPECTS.items():
        a = rows(first, query, doc_id, key)
        b = rows(second, query, doc_id, key)
        shared = set(a) & set(b)
        different = [row_key for row_key in sorted(shared, key=str) if a[row_key] != b[row_key]]
        only_a, only_b = set(a) - set(b), set(b) - set(a)
        problems += len(different) + len(only_a) + len(only_b)
        print(f"{aspect:12} {len(a):>7} {len(b):>7} {len(different):>7} {len(only_a):>11} {len(only_b):>12}")
        for row_key in different[:3]:
            print(f"    {aspect} {row_key}\n      whole:   {a[row_key]}\n      chunks:  {b[row_key]}")
        for row_key in list(only_a)[:3] + list(only_b)[:3]:
            present = a.get(row_key) or b.get(row_key)
            side = "missing from the chunked parse" if row_key in only_a else "extra in the chunked parse"
            print(f"    {aspect} {row_key}: {side} — {str(present)[:120]}")
    for label, connection in (("whole", first), ("chunks", second)):
        doc = connection.execute(
            "SELECT page_count, parser_version, extractor FROM docs WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        print(f"{label:12} {doc}")
    first.close()
    second.close()
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    doc_id, whole, chunked = argv
    problems = compare(whole, chunked, doc_id)
    print("identical" if not problems else f"{problems} rows differ")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

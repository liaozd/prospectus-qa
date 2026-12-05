"""The knowledge base: one SQLite file per corpus build.

Everything the rule layers produced lands here: the parse contract, the
canonical page text, printed labels, merged logical tables and the section
tree. The QA tools read from these tables; nothing re-derives layout at
question time.

Spans follow D8: a block is identified by ``(doc_id, page_no, block_no)`` and
its exact character ranges in the page text are kept alongside, so a citation
is copied out of the database and verified against ``pages.text`` with the one
normalization rule. Chunks are the searchable text — body text only, since
headers, page numbers, TOC entries and tables are not search hits — indexed by
FTS5 with the trigram tokenizer, which matches Chinese substrings without a
dictionary.

Rows are inserted in document order in one transaction per document, so a
rebuild of the same inputs yields the same content.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from ..ingest.contract import BlockKind, ParsedBlock, ParsedDocument
from ..ingest.merge import MergeReport
from ..ingest.page_labels import PageLabel
from ..ingest.page_text import CanonicalBlock, CanonicalDocument
from ..ingest.registry import RegistryEntry
from ..ingest.sections import SectionTree, _titles_of
from ..text import normalize_for_match

SCHEMA_VERSION = "1"
CHUNK_KINDS = frozenset({BlockKind.TEXT})
"""Blocks whose text becomes a search chunk: body text, including unclaimed notes."""
TRIGRAM_CHARS = 3
"""A trigram index has nothing to match a shorter query against."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS docs (
    doc_id          TEXT PRIMARY KEY,
    source_file     TEXT NOT NULL,
    page_count      INTEGER NOT NULL,
    issuer_full     TEXT NOT NULL DEFAULT '',
    issuer_short    TEXT NOT NULL DEFAULT '',
    doc_type        TEXT NOT NULL DEFAULT '',
    parser_name     TEXT NOT NULL,
    parser_version  TEXT NOT NULL,
    parser_options  TEXT NOT NULL,
    extractor       TEXT NOT NULL,
    ingested_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pages (
    doc_id        TEXT NOT NULL REFERENCES docs(doc_id) ON DELETE CASCADE,
    page_no       INTEGER NOT NULL,
    width_pt      REAL NOT NULL,
    height_pt     REAL NOT NULL,
    rotation      INTEGER NOT NULL,
    scanned       INTEGER NOT NULL,
    printed_label TEXT NOT NULL DEFAULT '',
    label_source  TEXT NOT NULL DEFAULT 'none',
    text          TEXT NOT NULL,
    PRIMARY KEY (doc_id, page_no)
);

CREATE TABLE IF NOT EXISTS blocks (
    doc_id     TEXT NOT NULL REFERENCES docs(doc_id) ON DELETE CASCADE,
    page_no    INTEGER NOT NULL,
    block_no   INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT '',
    table_no   INTEGER,
    bbox_x0    REAL,
    bbox_top   REAL,
    bbox_x1    REAL,
    bbox_bottom REAL,
    text       TEXT NOT NULL,
    ranges     TEXT NOT NULL,
    parser_verbatim INTEGER,
    PRIMARY KEY (doc_id, page_no, block_no)
);

CREATE TABLE IF NOT EXISTS tables (
    doc_id            TEXT NOT NULL REFERENCES docs(doc_id) ON DELETE CASCADE,
    table_no          INTEGER NOT NULL,
    pages             TEXT NOT NULL,
    format            TEXT NOT NULL,
    has_merged_cells  INTEGER NOT NULL,
    fragment_count    INTEGER NOT NULL,
    dropped_repeated_headers INTEGER NOT NULL,
    row_count         INTEGER NOT NULL,
    PRIMARY KEY (doc_id, table_no)
);

CREATE TABLE IF NOT EXISTS table_rows (
    doc_id  TEXT NOT NULL REFERENCES docs(doc_id) ON DELETE CASCADE,
    table_no INTEGER NOT NULL,
    row_no  INTEGER NOT NULL,
    cells   TEXT NOT NULL,
    PRIMARY KEY (doc_id, table_no, row_no)
);

CREATE TABLE IF NOT EXISTS sections (
    doc_id     TEXT NOT NULL REFERENCES docs(doc_id) ON DELETE CASCADE,
    section_no INTEGER NOT NULL,
    title      TEXT NOT NULL,
    level      INTEGER NOT NULL,
    level_inferred INTEGER NOT NULL,
    page_no    INTEGER NOT NULL,
    parent     INTEGER,
    PRIMARY KEY (doc_id, section_no)
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id  INTEGER PRIMARY KEY,
    doc_id    TEXT NOT NULL REFERENCES docs(doc_id) ON DELETE CASCADE,
    page_no   INTEGER NOT NULL,
    block_no  INTEGER NOT NULL,
    section_no INTEGER,
    kind      TEXT NOT NULL,
    text      TEXT NOT NULL,
    UNIQUE (doc_id, page_no, block_no)
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, tokenize='trigram');

CREATE INDEX IF NOT EXISTS idx_blocks_page ON blocks(doc_id, page_no);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id, chunk_id);
CREATE INDEX IF NOT EXISTS idx_table_rows_table ON table_rows(doc_id, table_no, row_no);
"""


@dataclass(frozen=True)
class DocumentStats:
    """Row counts of one document, for the audit report to cross-check."""

    doc_id: str
    pages: int
    blocks: int
    text_chunks: int
    logical_tables: int
    merged_tables: int
    table_rows: int
    sections: int
    scanned_pages: int
    labelled_pages: int
    rejected_table_pieces: int


class KnowledgeBase:
    """Writes and reads the knowledge base schema of one SQLite file."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._open_connections: list[sqlite3.Connection] = []
        self._closed = False
        self._open()

    @property
    def connection(self) -> sqlite3.Connection:
        """The calling thread's own connection to the file.

        The QA tools run in worker threads, and a model's batch of parallel tool
        calls runs several of them at once. On one shared connection two threads
        step the same prepared statement concurrently: SQLite answers
        ``InterfaceError: bad parameter or other API misuse`` or, worse, returns
        no rows at all. So every thread gets its own connection. Reads are then
        independent, and a write keeps its transaction on the thread that
        opened it.
        """
        if self._closed:
            raise RuntimeError("the knowledge base is closed")
        connection = getattr(self._local, "connection", None)
        return connection if connection is not None else self._open()

    def _open(self) -> sqlite3.Connection:
        """A new connection for the calling thread, registered so ``close`` reaches it."""
        with self._lock:
            connection = sqlite3.connect(self.path, check_same_thread=False)
            connection.execute("PRAGMA foreign_keys = ON")
            if not self._open_connections:
                connection.executescript(SCHEMA)
            self._open_connections.append(connection)
        self._local.connection = connection
        return connection

    def close(self) -> None:
        with self._lock:
            for connection in self._open_connections:
                connection.close()
            self._open_connections.clear()
            self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def document_ids(self) -> list[str]:
        return [row[0] for row in self.connection.execute("SELECT doc_id FROM docs ORDER BY doc_id")]

    def counts(self) -> dict[str, int]:
        tables = ("docs", "pages", "blocks", "tables", "table_rows", "sections", "chunks")
        return {
            name: self.connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for name in tables
        }

    def search_chunks(
        self, query: str, limit: int = 5, doc_id: str | None = None
    ) -> list[tuple[str, int, int, str]]:
        """FTS5 hits for a literal substring, as ``(doc_id, page_no, block_no, text)``.

        Both sides are matched in their normalized form (the one rule of
        ``text.normalize_for_match``), so a term a line break splits in the page
        text is still found; the returned ``text`` is the block's verbatim text.
        The query is one quoted phrase, which under the trigram tokenizer means
        ordinary substring search; FTS query syntax is not exposed. A phrase
        shorter than three characters cannot use the index and is answered by a
        scan of the normalized chunks, the most frequent ones first. ``doc_id``
        scopes the search to one document.
        """
        needle = normalize_for_match(query)
        if not needle:
            return []
        source = "FROM chunks_fts f JOIN chunks c ON c.chunk_id = f.rowid "
        columns = "SELECT c.doc_id, c.page_no, c.block_no, c.text "
        if len(needle) < TRIGRAM_CHARS:
            frequency = "(length(f.text) - length(replace(f.text, ?, ''))) DESC, c.page_no"
            condition, parameters = "WHERE instr(f.text, ?) > 0", [needle]
            if doc_id is not None:
                condition, parameters = "WHERE c.doc_id = ? AND instr(f.text, ?) > 0", [doc_id, needle]
            return self.connection.execute(
                f"{columns}{source}{condition} ORDER BY {frequency} LIMIT ?", [*parameters, needle, limit]
            ).fetchall()
        condition, parameters = "WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?", [f'"{needle}"', limit]
        if doc_id is not None:
            condition, parameters = (
                "WHERE chunks_fts MATCH ? AND c.doc_id = ? ORDER BY rank LIMIT ?",
                [f'"{needle}"', doc_id, limit],
            )
        return self.connection.execute(f"{columns}{source}{condition}", parameters).fetchall()

    def replace_document(
        self,
        parsed: ParsedDocument,
        canonical: CanonicalDocument,
        labels: list[PageLabel],
        merge_report: MergeReport,
        tree: SectionTree,
        registry: RegistryEntry | None = None,
    ) -> DocumentStats:
        """Write one document, replacing any previous version of it."""
        if parsed.doc_id != canonical.doc_id:
            raise ValueError(f"inputs disagree on doc_id: {parsed.doc_id!r} vs {canonical.doc_id!r}")
        if len(labels) != parsed.page_count:
            raise ValueError(f"{parsed.doc_id}: {len(labels)} labels for {parsed.page_count} pages")
        with self.connection:
            # The FTS index is not a content-linked table: cascade-deleting the
            # chunks leaves its rows behind, and they must go first.
            self.connection.execute(
                "DELETE FROM chunks_fts WHERE rowid IN (SELECT chunk_id FROM chunks WHERE doc_id = ?)",
                (parsed.doc_id,),
            )
            self.connection.execute("DELETE FROM docs WHERE doc_id = ?", (parsed.doc_id,))
            return self._write(parsed, canonical, labels, merge_report, tree, registry)

    def _write(
        self,
        parsed: ParsedDocument,
        canonical: CanonicalDocument,
        labels: list[PageLabel],
        merge_report: MergeReport,
        tree: SectionTree,
        registry: RegistryEntry | None,
    ) -> DocumentStats:
        entry = registry or RegistryEntry(doc_id=parsed.doc_id, source_file=parsed.source_file)
        self.connection.execute(
            "INSERT INTO docs (doc_id, source_file, page_count, issuer_full, issuer_short, doc_type, "
            "parser_name, parser_version, parser_options, extractor, ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                parsed.doc_id,
                parsed.source_file,
                parsed.page_count,
                entry.issuer_full,
                entry.issuer_short,
                entry.doc_type,
                parsed.parser.name,
                parsed.parser.version,
                json.dumps(parsed.parser.options, ensure_ascii=False, sort_keys=True),
                canonical.extractor,
                datetime.now(UTC).isoformat(timespec="seconds"),
            ),
        )
        head_numbers = {table.table_no for table in merge_report.tables}
        table_order = 0
        for page, layout, label in zip(canonical.pages, parsed.pages, labels, strict=True):
            self.connection.execute(
                "INSERT INTO pages (doc_id, page_no, width_pt, height_pt, rotation, scanned, printed_label, "
                "label_source, text) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    parsed.doc_id, page.page_no, page.width_pt, page.height_pt, page.rotation,
                    int(page.scanned), label.label, label.source, page.text,
                ),
            )
            for block_no, block in enumerate(page.blocks):
                layout_block = layout.blocks[block.source] if block.source is not None else None
                own_table_no = None
                if layout_block is not None and layout_block.kind is BlockKind.TABLE:
                    table_order += 1
                    if table_order in head_numbers:
                        own_table_no = table_order
                self.connection.execute(
                    "INSERT INTO blocks (doc_id, page_no, block_no, kind, source_type, table_no, bbox_x0, bbox_top, "
                    "bbox_x1, bbox_bottom, text, ranges, parser_verbatim) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    _block_row(parsed.doc_id, page.page_no, block_no, block, layout_block, own_table_no),
                )
        for table in merge_report.tables:
            self.connection.execute(
                "INSERT INTO tables (doc_id, table_no, pages, format, has_merged_cells, fragment_count, "
                "dropped_repeated_headers, row_count) VALUES (?,?,?,?,?,?,?,?)",
                (
                    parsed.doc_id, table.table_no, json.dumps(table.pages), table.format,
                    int(table.has_merged_cells), table.fragment_count, table.dropped_repeated_headers,
                    len(table.rows),
                ),
            )
            self.connection.executemany(
                "INSERT INTO table_rows (doc_id, table_no, row_no, cells) VALUES (?,?,?,?)",
                [
                    (parsed.doc_id, table.table_no, row_no, json.dumps(cells, ensure_ascii=False))
                    for row_no, cells in enumerate(table.rows)
                ],
            )
        self.connection.executemany(
            "INSERT INTO sections (doc_id, section_no, title, level, level_inferred, page_no, parent) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (
                    parsed.doc_id, section.section_no, section.title, section.level,
                    int(section.level_inferred), section.page_no, section.parent,
                )
                for section in tree.sections
            ],
        )
        chunk_rows, scanned = _chunk_rows(parsed, canonical, tree)
        first_chunk = self.connection.execute("SELECT coalesce(max(chunk_id), -1) + 1 FROM chunks").fetchone()[0]
        for offset, (page_no, block_no, section_no, text) in enumerate(chunk_rows):
            chunk_id = first_chunk + offset
            self.connection.execute(
                "INSERT INTO chunks (chunk_id, doc_id, page_no, block_no, section_no, kind, text) "
                "VALUES (?,?,?,?,?,?,?)",
                (chunk_id, parsed.doc_id, page_no, block_no, section_no, BlockKind.TEXT.value, text),
            )
            self.connection.execute(
                "INSERT INTO chunks_fts (rowid, text) VALUES (?,?)", (chunk_id, normalize_for_match(text))
            )
        self.connection.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
            [("schema_version", SCHEMA_VERSION), ("written_at", datetime.now(UTC).isoformat(timespec="seconds"))],
        )
        return DocumentStats(
            doc_id=parsed.doc_id,
            pages=len(canonical.pages),
            blocks=sum(len(page.blocks) for page in canonical.pages),
            text_chunks=len(chunk_rows),
            logical_tables=len(merge_report.tables),
            merged_tables=merge_report.merged_count,
            table_rows=sum(len(table.rows) for table in merge_report.tables),
            sections=len(tree.sections),
            scanned_pages=scanned,
            labelled_pages=sum(1 for label in labels if label.label),
            rejected_table_pieces=len(merge_report.rejected),
        )


def _block_row(
    doc_id: str,
    page_no: int,
    block_no: int,
    block: CanonicalBlock,
    layout_block: ParsedBlock | None,
    own_table_no: int | None,
) -> tuple:
    """One ``blocks`` row.

    ``own_table_no`` links a table block to its logical table: it is set only
    for the head piece of a logical table, never for a merged continuation.
    """
    bbox = (block.bbox.x0, block.bbox.top, block.bbox.x1, block.bbox.bottom) if block.bbox else (None, None, None, None)
    return (
        doc_id,
        page_no,
        block_no,
        block.kind.value,
        layout_block.source_type if layout_block else "",
        own_table_no,
        *bbox,
        block.text,
        json.dumps([[text_range.start, text_range.end] for text_range in block.ranges]),
        None if block.parser_verbatim is None else int(block.parser_verbatim),
    )


def _chunk_rows(
    parsed: ParsedDocument, canonical: CanonicalDocument, tree: SectionTree
) -> tuple[list[tuple[int, int, int | None, str]], int]:
    """Body-text blocks as chunk rows ``(page_no, block_no, section_no, text)``.

    The section assignment walks the tree in document order and claims each
    title block by its position — the same walk ``build_sections`` did, so the
    two can never disagree.
    """
    section_pos = 0
    current = None
    rows: list[tuple[int, int, int | None, str]] = []
    scanned = 0
    for page, layout in zip(canonical.pages, parsed.pages, strict=True):
        scanned += page.scanned
        titles = _titles_of(page, layout)
        title_pos = 0
        for block_no, block in enumerate(page.blocks):
            if title_pos < len(titles) and block is titles[title_pos]:
                title_pos += 1
                if section_pos < len(tree.sections):
                    current = tree.sections[section_pos].section_no
                    section_pos += 1
            if block.kind in CHUNK_KINDS and block.ranges:
                rows.append((page.page_no, block_no, current, block.text))
    if section_pos != len(tree.sections):
        raise ValueError(f"section tree has {len(tree.sections)} sections but the pages account for {section_pos}")
    return rows, scanned

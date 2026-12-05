"""The reading tools of the document specialist, with their return discipline.

Every result carries a span ``doc_id:page_no:block_no`` so the answer can cite
it, and every function enforces the caps of D6: at most five search hits of 150
characters, one page read of about 1200 tokens' worth of text, at most 40 table
rows, at most 80 section items. The caps are the context budget of a 14B-class
model; the specialist paginates with the offsets the results carry.

Body text is the only thing the full-text index holds: headings and tables are
not search hits. ``find_sections`` is how the specialist reaches a chapter, and
a page read hands back the ``table_no`` that ``read_table`` needs, so a table is
always reachable from the page it sits on. A page read also names the headings
above the page, because where a table sits is part of what it means — the
income statement two pages after ``（二）母公司财务报表`` is the parent company's,
and nothing on the page itself says so.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from ..retrieval.search import SearchHit, search_document
from ..storage.kb import KnowledgeBase

MAX_SEARCH_HITS = 5
MAX_PAGE_CHARS = 1600
"""About 1200 tokens of mixed Chinese and digits (D6: "约 1200 token")."""
MAX_TABLE_ROWS = 40
MAX_SECTION_ITEMS = 80
MAX_SECTION_MATCHES = 20
MAX_CONTEXT_HEADINGS = 4
"""How many of the headings above a page are enough to place it."""


def search_doc(kb: KnowledgeBase, doc_id: str, query: str, *, limit: int = MAX_SEARCH_HITS) -> list[SearchHit]:
    """At most ``limit`` (capped at 5) snippets of one document, best first."""
    return search_document(kb, doc_id, query, limit=min(max(1, limit), MAX_SEARCH_HITS))


@dataclass(frozen=True)
class PageSlice:
    """One page's blocks from ``start_block`` on, within the character budget."""

    doc_id: str
    page_no: int
    printed_label: str
    context: list[dict]
    """The last headings at or before this page, in document order: where the page sits."""

    blocks: list[dict]
    """``{block_no, kind, span, table_no, text}`` in reading order; ``span`` is ``doc:page:block``."""

    next_block: int | None
    """Where a continuation read would start; ``None`` when the page is exhausted."""


def page_headings(kb: KnowledgeBase, doc_id: str, page_no: int, *, limit: int = MAX_CONTEXT_HEADINGS) -> list[dict]:
    """The last ``limit`` section headings at or before a page, in document order."""
    rows = kb.connection.execute(
        "SELECT section_no, title, level, page_no FROM sections WHERE doc_id = ? AND page_no <= ? "
        "ORDER BY page_no DESC, section_no DESC LIMIT ?",
        (doc_id, page_no, max(1, limit)),
    ).fetchall()
    return [
        {"section_no": section_no, "title": title, "level": level, "page_no": page}
        for section_no, title, level, page in reversed(rows)
    ]


def read_page(
    kb: KnowledgeBase, doc_id: str, page_no: int, *, start_block: int = 0, max_chars: int = MAX_PAGE_CHARS
) -> PageSlice:
    """The blocks of one page from ``start_block`` on, at most ``max_chars`` of text."""
    page = kb.connection.execute(
        "SELECT printed_label, scanned FROM pages WHERE doc_id = ? AND page_no = ?", (doc_id, page_no)
    ).fetchone()
    if page is None:
        raise ValueError(f"{doc_id} has no page {page_no}")
    printed_label, _scanned = page
    blocks: list[dict] = []
    budget = max(1, max_chars)
    used = 0
    next_block = None
    for block_no, kind, table_no, text in kb.connection.execute(
        "SELECT block_no, kind, table_no, text FROM blocks "
        "WHERE doc_id = ? AND page_no = ? AND block_no >= ? ORDER BY block_no",
        (doc_id, page_no, start_block),
    ):
        if not text.strip():
            continue
        if used + len(text) > budget and blocks:
            next_block = block_no
            break
        blocks.append(
            {
                "block_no": block_no,
                "kind": kind,
                "table_no": table_no,
                "span": f"{doc_id}:{page_no}:{block_no}",
                "text": text,
            }
        )
        used += len(text)
    return PageSlice(
        doc_id=doc_id,
        page_no=page_no,
        printed_label=printed_label,
        context=page_headings(kb, doc_id, page_no),
        blocks=blocks,
        next_block=next_block,
    )


@dataclass(frozen=True)
class TableRowset:
    """A logical table's header and rows, optionally filtered by a keyword."""

    doc_id: str
    table_no: int
    pages: list[int]
    header: list[str]
    rows: list[dict]
    """``{row_no, cells}``, in table order, at most ``max_rows`` of them."""

    total_rows: int
    truncated: bool


def read_table(
    kb: KnowledgeBase, doc_id: str, table_no: int, *, keyword: str | None = None, max_rows: int = MAX_TABLE_ROWS
) -> TableRowset:
    """One logical table's rows, at most ``max_rows`` of them, optionally filtered."""
    table = kb.connection.execute(
        "SELECT pages, row_count FROM tables WHERE doc_id = ? AND table_no = ?", (doc_id, table_no)
    ).fetchone()
    if table is None:
        raise ValueError(f"{doc_id} has no table {table_no}")
    all_rows = [
        (row_no, json_cells)
        for row_no, json_cells in kb.connection.execute(
            "SELECT row_no, cells FROM table_rows WHERE doc_id = ? AND table_no = ? ORDER BY row_no",
            (doc_id, table_no),
        )
    ]
    header = [cell for cell in json.loads(all_rows[0][1])] if all_rows else []
    body = all_rows[1:]
    if keyword:
        body = [
            (row_no, cells)
            for row_no, cells in body
            if keyword in cells or any(keyword in cell for cell in json.loads(cells))
        ]
    rows = [
        {"row_no": row_no, "cells": json.loads(cells)}
        for row_no, cells in body[: max(1, max_rows)]
    ]
    return TableRowset(
        doc_id=doc_id,
        table_no=table_no,
        pages=json.loads(table[0]),
        header=header,
        rows=rows,
        total_rows=len(body),
        truncated=len(body) > len(rows),
    )


@dataclass(frozen=True)
class SectionItem:
    section_no: int
    title: str
    level: int
    page_no: int
    parent: int | None
    block_no: int | None = None
    """The block the title was cut from, when that block is in the text layer."""
    doc_id: str = ""
    """Set by ``list_section``, which is also what resolves ``block_no``."""

    @property
    def span(self) -> str | None:
        """``doc:page:block`` of the heading block, when it is known."""
        return None if self.block_no is None or not self.doc_id else f"{self.doc_id}:{self.page_no}:{self.block_no}"


@dataclass(frozen=True)
class SectionListing:
    """A section and its descendants, in document order."""

    doc_id: str
    root: SectionItem
    items: list[SectionItem]
    """The root first, then the subtree preorder; at most ``max_items`` of them."""

    truncated: bool


def _heading_blocks(kb: KnowledgeBase, doc_id: str, page_no: int) -> dict[str, int]:
    """Whitespace-collapsed title text → block number, for one page's title blocks.

    A section's title is its title block's text with the whitespace collapsed
    (``ingest.sections.build_sections``), so this is how a title finds its block.
    """
    rows = kb.connection.execute(
        "SELECT block_no, text FROM blocks WHERE doc_id = ? AND page_no = ? AND kind = 'title'", (doc_id, page_no)
    ).fetchall()
    return {" ".join(text.split()): block_no for block_no, text in rows}


def list_section(
    kb: KnowledgeBase, doc_id: str, section_no: int, *, max_items: int = MAX_SECTION_ITEMS
) -> SectionListing:
    """One section's subtree as titles with pages, at most ``max_items`` entries.

    The subtree is every section that follows the root in document order and
    sits deeper than it; the first title at the root's level or above ends it.
    Each item carries the span of its heading block, so a heading is quotable.
    """
    row = kb.connection.execute(
        "SELECT section_no, title, level, page_no, parent FROM sections WHERE doc_id = ? AND section_no = ?",
        (doc_id, section_no),
    ).fetchone()
    if row is None:
        raise ValueError(f"{doc_id} has no section {section_no}")
    headings: dict[int, dict[str, int]] = {}

    def located(section_no: int, title: str, level: int, page: int, parent: int | None) -> SectionItem:
        blocks = headings.setdefault(page, _heading_blocks(kb, doc_id, page))
        return SectionItem(
            section_no=section_no, title=title, level=level, page_no=page, parent=parent,
            block_no=blocks.get(title), doc_id=doc_id,
        )

    root = located(*row)
    items = [root]
    truncated = False
    for no, title, level, page, parent in kb.connection.execute(
        "SELECT section_no, title, level, page_no, parent FROM sections WHERE doc_id = ? AND section_no > ? "
        "ORDER BY section_no",
        (doc_id, section_no),
    ):
        if level <= root.level:
            break
        if len(items) >= max(1, max_items):
            truncated = True
            break
        items.append(located(no, title, level, page, parent))
    return SectionListing(doc_id=doc_id, root=root, items=items, truncated=truncated)


def find_sections(
    kb: KnowledgeBase, doc_id: str, text: str, *, limit: int = MAX_SECTION_MATCHES
) -> list[SectionItem]:
    """At most ``limit`` sections whose title contains ``text``, in document order.

    TOC entries are not sections, so a title is found where it is written out,
    not in the contents pages that repeat it.
    """
    rows = kb.connection.execute(
        "SELECT section_no, title, level, page_no, parent FROM sections WHERE doc_id = ? AND instr(title, ?) > 0 "
        "ORDER BY section_no LIMIT ?",
        (doc_id, text, max(1, limit)),
    ).fetchall()
    return [
        SectionItem(section_no=no, title=title, level=level, page_no=page, parent=parent)
        for no, title, level, page, parent in rows
    ]

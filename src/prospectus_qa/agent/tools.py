"""The four reading tools of the document specialist, with their return discipline.

Every result carries a span ``(doc_id, page_no, block_no)`` so the answer can
cite it, and every function enforces the caps of D6: at most five search hits of
150 characters, one page read of about 1200 tokens' worth of text, at most 40
table rows, at most 80 section items. The caps are the context budget of a
14B-class model; the specialist paginates with the offsets the results carry.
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


def search_doc(kb: KnowledgeBase, doc_id: str, query: str, *, limit: int = MAX_SEARCH_HITS) -> list[SearchHit]:
    """At most ``limit`` (capped at 5) snippets of one document, best first."""
    return search_document(kb, doc_id, query, limit=min(max(1, limit), MAX_SEARCH_HITS))


@dataclass(frozen=True)
class PageSlice:
    """One page's blocks from ``start_block`` on, within the character budget."""

    doc_id: str
    page_no: int
    printed_label: str
    blocks: list[dict]
    """``{block_no, kind, span, text}`` in reading order."""

    next_block: int | None
    """Where a continuation read would start; ``None`` when the page is exhausted."""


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
    for block_no, kind, text in kb.connection.execute(
        "SELECT block_no, kind, text FROM blocks WHERE doc_id = ? AND page_no = ? AND block_no >= ? ORDER BY block_no",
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
                "span": {"doc_id": doc_id, "page_no": page_no, "block_no": block_no},
                "text": text,
            }
        )
        used += len(text)
    return PageSlice(
        doc_id=doc_id, page_no=page_no, printed_label=printed_label, blocks=blocks, next_block=next_block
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


@dataclass(frozen=True)
class SectionListing:
    """A section and its descendants, in document order."""

    doc_id: str
    root: SectionItem
    items: list[SectionItem]
    """The root first, then the subtree preorder; at most ``max_items`` of them."""

    truncated: bool


def list_section(
    kb: KnowledgeBase, doc_id: str, section_no: int, *, max_items: int = MAX_SECTION_ITEMS
) -> SectionListing:
    """One section's subtree as titles with pages, at most ``max_items`` entries.

    The subtree is every section that follows the root in document order and
    sits deeper than it; the first title at the root's level or above ends it.
    """
    row = kb.connection.execute(
        "SELECT section_no, title, level, page_no, parent FROM sections WHERE doc_id = ? AND section_no = ?",
        (doc_id, section_no),
    ).fetchone()
    if row is None:
        raise ValueError(f"{doc_id} has no section {section_no}")
    root = SectionItem(section_no=row[0], title=row[1], level=row[2], page_no=row[3], parent=row[4])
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
        items.append(SectionItem(section_no=no, title=title, level=level, page_no=page, parent=parent))
    return SectionListing(doc_id=doc_id, root=root, items=items, truncated=truncated)


def find_sections(kb: KnowledgeBase, doc_id: str, text: str) -> list[SectionItem]:
    """Sections whose title contains ``text``, for the specialist to pick from."""
    rows = kb.connection.execute(
        "SELECT section_no, title, level, page_no, parent FROM sections "
        "WHERE doc_id = ? AND title LIKE ? ORDER BY section_no",
        (doc_id, f"%{text}%"),
    ).fetchall()
    return [
        SectionItem(section_no=no, title=title, level=level, page_no=page, parent=parent)
        for no, title, level, page, parent in rows
    ]

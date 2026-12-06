"""Merging the pieces of a table that a page break cut in two.

MinerU marks a table piece with ``continues_prev`` when it continues the previous
table, and marks nothing else: two unrelated tables on facing pages carry no
flag at all, and one flagged piece turned out to be a row that the page break
had cut mid-cell, its remainder parked in a first row whose cells are empty
(东微 page 29). So the flag is the signal and these rules are the check:
the piece must sit on the page right after, have as many columns, and start
with a row that has content in its first cell. A piece whose first row repeats
the table's header is merged without that row; anything else that passes is
merged as it is, because these documents have many genuine headerless tables
(glossaries, key-value facts) that run on across pages. A piece that fails a
check stays its own table and lands in the audit report. No model is called.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel

from ..text import normalize_for_match
from .contract import BlockKind, ParsedDocument, ParsedTable

ADJACENT_PAGES = 1
"""A continuation may start on the same page or the one after; anything else is a different table."""


class RejectReason(StrEnum):
    NO_PREVIOUS_TABLE = "no_previous_table"
    """Marked as a continuation but there is no table before it."""
    NOT_ADJACENT = "not_adjacent"
    COLUMN_MISMATCH = "column_mismatch"
    MALFORMED_FIRST_ROW = "malformed_first_row"
    """The page break cut a row mid-cell; the piece starts with empty leading cells."""


class LogicalTable(BaseModel):
    """One table as the reader sees it, possibly assembled from pieces."""

    table_no: int
    """Position of the table's head piece in the document's reading order, from 1."""

    pages: list[int]
    """Every page a merged piece came from, in order, possibly with repeats."""

    rows: list[list[str]]
    format: Literal["markdown", "html"]
    has_merged_cells: bool = False

    fragment_count: int = 1
    dropped_repeated_headers: int = 0

    @property
    def merged(self) -> bool:
        return self.fragment_count > 1


class RejectedPiece(BaseModel):
    table_no: int
    page_no: int
    reason: RejectReason
    detail: str = ""


class MergeReport(BaseModel):
    tables: list[LogicalTable]
    rejected: list[RejectedPiece] = []

    @property
    def merged_count(self) -> int:
        return sum(table.merged for table in self.tables)


def merge_tables(parsed: ParsedDocument) -> MergeReport:
    """Assemble the table pieces of one parsed document into logical tables."""
    tables: list[LogicalTable] = []
    rejected: list[RejectedPiece] = []
    order = 0
    for page in parsed.pages:
        for block in page.blocks:
            if block.kind is not BlockKind.TABLE or block.table is None:
                continue
            order += 1
            grid = block.table
            if not grid.rows:
                continue
            head = tables[-1] if tables else None
            if block.continues_prev and head is not None:
                reason = _reject_reason(head, page.page_no, grid)
                if reason is None:
                    add = grid.rows
                    dropped = 0
                    if _same_row(grid.rows[0], head.rows[0]):
                        add, dropped = grid.rows[1:], 1
                    head.rows.extend(add)
                    head.pages.append(page.page_no)
                    head.fragment_count += 1
                    head.dropped_repeated_headers += dropped
                    head.has_merged_cells = head.has_merged_cells or grid.has_merged_cells
                    continue
                rejected.append(
                    RejectedPiece(
                        table_no=order,
                        page_no=page.page_no,
                        reason=reason,
                        detail=_detail(reason, head, grid),
                    )
                )
            elif block.continues_prev:
                rejected.append(
                    RejectedPiece(table_no=order, page_no=page.page_no, reason=RejectReason.NO_PREVIOUS_TABLE)
                )
            tables.append(
                LogicalTable(
                    table_no=order,
                    pages=[page.page_no],
                    rows=[list(row) for row in grid.rows],
                    format=grid.format,
                    has_merged_cells=grid.has_merged_cells,
                )
            )
    return MergeReport(tables=tables, rejected=rejected)


def boundary_split_candidates(
    parsed: ParsedDocument, report: MergeReport, boundaries: Iterable[int]
) -> int:
    """How many logical tables *may* be the tail half of a table a chunk boundary cut.

    A chunked parse cannot see the previous range, so MinerU leaves
    ``continues_prev`` off the first page of every range and a table cut by a
    boundary stays two tables — silently, because no flag was ever set for the
    merge rules to check. A table that starts on a range's first page directly
    after a page holding a table is counted; it is a bound on what a whole-document
    parse might have merged, not a verdict on any one of them.
    """
    starts = set(boundaries)
    if not starts:
        return 0
    with_tables = {
        page.page_no
        for page in parsed.pages
        if any(block.kind is BlockKind.TABLE and block.table is not None for block in page.blocks)
    }
    return sum(
        1
        for table in report.tables
        if table.fragment_count == 1
        and table.pages
        and table.pages[0] in starts
        and table.pages[0] - 1 in with_tables
    )


def _reject_reason(head: LogicalTable, page_no: int, grid: ParsedTable) -> RejectReason | None:
    if page_no - head.pages[-1] > ADJACENT_PAGES:
        return RejectReason.NOT_ADJACENT
    if len(grid.rows[0]) != len(head.rows[0]) or not head.rows[0]:
        return RejectReason.COLUMN_MISMATCH
    if not grid.rows[0][0].strip() and any(cell.strip() for cell in grid.rows[0]):
        return RejectReason.MALFORMED_FIRST_ROW
    return None


def _detail(reason: RejectReason, head: LogicalTable, grid: ParsedTable) -> str:
    match reason:
        case RejectReason.NOT_ADJACENT:
            return f"table {head.table_no} ends on page {head.pages[-1]}, piece starts on {max(head.pages) + ADJACENT_PAGES + 1} or later"
        case RejectReason.COLUMN_MISMATCH:
            return f"table {head.table_no} has {len(head.rows[0])} columns, piece has {len(grid.rows[0])}"
        case RejectReason.MALFORMED_FIRST_ROW:
            return f"piece starts with an empty first cell: {grid.rows[0]}"
    return ""


def _same_row(one: list[str], other: list[str]) -> bool:
    return normalize_for_match("".join(one)) == normalize_for_match("".join(other))

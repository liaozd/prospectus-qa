"""The parse contract rejects whatever would silently corrupt the knowledge base."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from prospectus_qa.ingest import (
    BBox,
    BlockKind,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
    ParsedTable,
    ParserInfo,
)


def document(pages: list[ParsedPage]) -> ParsedDocument:
    return ParsedDocument(
        doc_id="doc",
        source_file="doc.PDF",
        parser=ParserInfo(name="mineru", version="4.3.0"),
        page_count=len(pages),
        pages=pages,
    )


def test_bbox_takes_fractions_in_the_order_parsers_report() -> None:
    bbox = BBox.from_list([0.1, 0.2, 0.3, 0.4])

    assert (bbox.x0, bbox.top, bbox.x1, bbox.bottom) == (0.1, 0.2, 0.3, 0.4)


@pytest.mark.parametrize(
    "sides",
    [[-0.01, 0.0, 0.5, 0.5], [0.0, 0.0, 1.01, 0.5], [0.3, 0.0, 0.2, 0.5], [0.0, 0.5, 0.5, 0.2]],
)
def test_bbox_outside_the_page_or_inverted_is_rejected(sides: list[float]) -> None:
    with pytest.raises(ValidationError):
        BBox.from_list(sides)


def test_bbox_needs_four_sides() -> None:
    with pytest.raises(ValueError, match="4 sides"):
        BBox.from_list([0.1, 0.2, 0.3])


def test_pages_are_numbered_from_one_without_gaps_or_repeats() -> None:
    with pytest.raises(ValidationError, match="1..page_count"):
        document([ParsedPage(page_no=1), ParsedPage(page_no=3)])
    with pytest.raises(ValidationError, match="1..page_count"):
        document([ParsedPage(page_no=1), ParsedPage(page_no=1)])
    with pytest.raises(ValidationError):
        document([])


def test_table_kind_and_table_cells_come_together() -> None:
    cells = ParsedTable(format="html", rows=[["a"]])

    with pytest.raises(ValidationError, match="if and only if"):
        ParsedBlock(kind=BlockKind.TABLE, text="| a |")
    with pytest.raises(ValidationError, match="if and only if"):
        ParsedBlock(kind=BlockKind.TEXT, table=cells)
    assert ParsedBlock(kind=BlockKind.TABLE, table=cells).table is cells


def test_ragged_table_is_rejected() -> None:
    with pytest.raises(ValidationError, match="ragged"):
        ParsedTable(format="markdown", rows=[["a", "b"], ["c"]])


def test_block_defaults_are_neutral() -> None:
    block = ParsedBlock(kind=BlockKind.TEXT)

    assert (block.source_type, block.text, block.bbox) == ("", "", None)
    assert (block.level, block.continues_prev, block.table) == (None, False, None)
    assert (block.captions, block.footnotes) == ([], [])


def test_list_fields_are_not_shared_between_blocks() -> None:
    ParsedBlock(kind=BlockKind.TABLE, table=ParsedTable(format="html", rows=[])).captions.append("表 1")

    assert ParsedBlock(kind=BlockKind.TEXT).captions == []

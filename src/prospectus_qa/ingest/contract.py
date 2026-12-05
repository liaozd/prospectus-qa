"""The unified parse contract.

Whatever the parser (MinerU today), it hands back a :class:`ParsedDocument` and
the rest of the pipeline reads nothing else of it. The contract carries layout
and structure. Its text is the parser's rendering of a block and is *not*
guaranteed to be verbatim: MinerU rewrites punctuation and occasionally drops a
character (Spike B: 94.1% of text blocks found verbatim in the PDF text layer).
Citations are copied from the canonical page text instead, which is extracted
from the PDF by a single extractor (``prospectus_qa.ingest.page_text``).

Physical pages are numbered from 1, as in a PDF viewer and in the output schema.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class BlockKind(StrEnum):
    """The kinds of block the rule layer tells apart; every parser type maps onto one."""

    TEXT = "text"
    TITLE = "title"
    TABLE = "table"
    IMAGE = "image"
    CHART = "chart"
    HEADER = "header"
    FOOTER = "footer"
    PAGE_NUMBER = "page_number"
    FOOTNOTE = "footnote"
    TOC_ENTRY = "toc_entry"
    OTHER = "other"


class BBox(BaseModel):
    """Position on the page; each side is a fraction of the page width or height."""

    x0: float = Field(ge=0, le=1)
    top: float = Field(ge=0, le=1)
    x1: float = Field(ge=0, le=1)
    bottom: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def _ordered(self) -> BBox:
        if self.x1 < self.x0 or self.bottom < self.top:
            raise ValueError(f"inverted bbox: {self.model_dump()}")
        return self

    @classmethod
    def from_list(cls, sides: list[float]) -> BBox:
        """Build from ``[x0, top, x1, bottom]``, the order layout parsers report."""
        if len(sides) != 4:
            raise ValueError(f"a bbox needs 4 sides, got {len(sides)}")
        return cls(x0=sides[0], top=sides[1], x1=sides[2], bottom=sides[3])


class ParsedTable(BaseModel):
    """Table cells as a rectangular grid.

    ``rows[0]`` is the header as the parser laid it out. A cell covered by a
    merged cell (``rowspan``/``colspan``) is the empty string; its text sits in
    the top-left cell of the merged area and ``has_merged_cells`` says whether
    the table has any.
    """

    format: Literal["markdown", "html"]
    rows: list[list[str]]
    has_merged_cells: bool = False

    @model_validator(mode="after")
    def _rectangular(self) -> ParsedTable:
        widths = {len(row) for row in self.rows}
        if len(widths) > 1:
            raise ValueError(f"ragged table: row widths {sorted(widths)}")
        return self


class ParsedBlock(BaseModel):
    kind: BlockKind
    source_type: str = ""
    """The parser's own block type, kept for the audit trail."""

    text: str = ""
    """The parser's rendering of the block. Not guaranteed to be verbatim."""

    bbox: BBox | None = None
    level: int | None = None
    """Title level as the parser reports it; MinerU's basic tier gives every title 2."""

    continues_prev: bool = False
    captions: list[str] = Field(default_factory=list)
    footnotes: list[str] = Field(default_factory=list)
    table: ParsedTable | None = None

    @model_validator(mode="after")
    def _table_iff_table(self) -> ParsedBlock:
        if (self.kind is BlockKind.TABLE) != (self.table is not None):
            raise ValueError(f"block of kind {self.kind} must have a table if and only if it is a table")
        return self


class ParsedPage(BaseModel):
    page_no: int = Field(ge=1)
    """Physical PDF page, numbered from 1."""

    width_pt: float | None = None
    height_pt: float | None = None
    """Page size in points, needed to turn a bbox into a position on the page."""

    blocks: list[ParsedBlock] = Field(default_factory=list)


class ParserInfo(BaseModel):
    name: str
    version: str
    options: dict[str, str] = Field(default_factory=dict)
    """Parse settings as the parser reports them in its output."""


class ParsedDocument(BaseModel):
    doc_id: str
    source_file: str
    parser: ParserInfo
    page_count: int = Field(ge=1)
    pages: list[ParsedPage]

    @model_validator(mode="after")
    def _pages_numbered(self) -> ParsedDocument:
        numbers = [page.page_no for page in self.pages]
        if numbers != list(range(1, self.page_count + 1)):
            raise ValueError("pages must be numbered 1..page_count, in order, one entry per page")
        return self

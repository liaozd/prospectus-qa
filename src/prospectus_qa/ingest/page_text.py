"""Canonical page text: the PDF's own text layer, cut into blocks.

This is the only text a citation may be copied from. The layout parser says
where the blocks are; pypdfium2 says what they say. Each canonical block is a
list of character ranges in the page's text, so a fragment copied from one range
is by construction a verbatim substring of the page. That is what the quote
check (``prospectus_qa.text.is_verbatim``) tests at question time and again at
evaluation time.

A character belongs to the layout block that covers the largest part of its box.
Characters that no layout block claims become blocks of their own instead of
being dropped: table notes, which MinerU attaches to a table as strings outside
the table's box, and text on pages whose boxes it misplaced. A page without a
text layer (scanned signature pages) is OCR'd by the parser; that text is not in
the text layer, so the block gets no characters and nothing can be cited from it.

Coordinates: pypdfium2 reports character boxes in the unrotated page with the
origin at the bottom-left, while the page size and MinerU's boxes describe the
displayed page. On a page rotated by 90° a character at ``x, y`` therefore sits
at ``x' = y, y' = W - x`` on the displayed page, with ``W`` the unrotated width.

The page's glyph list and its text are two index spaces, not one: pdfium counts a
glyph it cannot map while leaving it out of the extracted text. Boxes are found
per position of the text, which is what a citation is cut from.
"""

from __future__ import annotations

import itertools
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from pydantic import BaseModel, Field, model_validator

from ..text import normalize_for_match
from .contract import BBox, BlockKind, ParsedBlock, ParsedDocument, ParsedPage

GRID_CELL_PT = 16.0
SUPPORTED_ROTATIONS = (0, 90)
MIN_AGREEMENT = 0.5
"""A block keeps its characters only if they read at least this much like its own text."""
SCANNED_PAGE_RATIO = 2.0
"""A page whose parsed text exceeds its text layer by this factor was read by OCR, not from the text layer."""
ORPHAN_GAP_LINES = 3.0
"""Unclaimed characters further apart than this many line heights belong to different blocks."""
NO_BOX: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
"""The box of a text position with no glyph behind it: no area, so nothing claims it."""
_RUN = re.compile(r"(.)\1+")


class PageTextError(Exception):
    """The text layer of a PDF could not be read or aligned with its blocks."""


@dataclass(frozen=True)
class RawPage:
    """The text layer of one page, before it is cut into blocks."""

    page_no: int
    width_pt: float
    height_pt: float
    """Size of the page as displayed."""

    rotation: int
    text: str
    boxes: tuple[tuple[float, float, float, float], ...]
    """One ``(left, bottom, right, top)`` box per character of ``text``, displayed-page coordinates."""

    unmapped_glyphs: int = 0
    """Glyphs the page counts that its text leaves out, so they have no box and no character."""


class TextRange(BaseModel):
    """A half-open ``[start, end)`` range of characters in the page text."""

    start: int = Field(ge=0)
    end: int = Field(ge=1)

    @model_validator(mode="after")
    def _not_empty(self) -> TextRange:
        if self.end <= self.start:
            raise ValueError(f"empty range [{self.start}, {self.end})")
        return self


class CanonicalBlock(BaseModel):
    source: int | None
    """Position of the layout block in ``ParsedPage.blocks``; ``None`` if no block claimed the text."""

    kind: BlockKind
    ranges: list[TextRange]
    """Sorted, disjoint ranges. A citation is copied from one range, never across two."""

    text: str
    bbox: BBox | None = None
    """Box of the characters on the displayed page; ``None`` when the block has none."""

    parser_verbatim: bool | None = None
    """Whether the parser's own text for the block is on the page. ``None`` when there is nothing to check."""


class CanonicalPage(BaseModel):
    page_no: int = Field(ge=1)
    width_pt: float = Field(gt=0)
    height_pt: float = Field(gt=0)
    rotation: int = 0
    text: str
    """The whole text layer of the page: the reference for every verbatim check."""

    scanned: bool = False
    """More parsed text than the text layer holds, so the parser read most of the page by OCR."""

    unmapped_glyphs: int = 0
    """Glyphs the text layer counts but its text leaves out, so nothing cites from them."""

    off_page_boxes: int = 0
    """Blocks whose characters are drawn partly outside the page, so their box was clamped."""

    degraded: bool = False
    """The layout could not be made to explain this page, so no block carries the parser's claim."""

    blocks: list[CanonicalBlock]

    @model_validator(mode="after")
    def _blocks_are_cut_from_the_page_text(self) -> CanonicalPage:
        for block in self.blocks:
            cut = ""
            for index, text_range in enumerate(block.ranges):
                if index and block.ranges[index - 1].end > text_range.start:
                    raise ValueError(f"overlapping ranges in block {block.source}")
                cut += self.text[text_range.start : text_range.end]
            if cut != block.text:
                raise ValueError(f"block {block.source} text is not its ranges of the page text")
        return self


class CanonicalDocument(BaseModel):
    doc_id: str
    source_file: str
    extractor: str
    """The library and build that read the text layer, pinned in the audit trail."""

    page_count: int = Field(ge=1)
    pages: list[CanonicalPage]

    @model_validator(mode="after")
    def _pages_numbered(self) -> CanonicalDocument:
        if [page.page_no for page in self.pages] != list(range(1, self.page_count + 1)):
            raise ValueError("pages must be numbered 1..page_count, in order, one entry per page")
        return self


class VerbatimCount(BaseModel):
    """How many blocks of one kind were checked, and how many were on the page."""

    checked: int = 0
    verbatim: int = 0

    @property
    def rate(self) -> float | None:
        return self.verbatim / self.checked if self.checked else None


class FidelityStats(BaseModel):
    """Block text fidelity of one document, for the audit report."""

    by_kind: dict[BlockKind, VerbatimCount] = Field(default_factory=dict)
    without_characters: int = 0
    """Layout blocks with parser text but no characters: OCR'd pages, misplaced boxes."""

    scanned_pages: int = 0
    """Pages the parser had to read by OCR; nothing on them can be cited."""

    unclaimed_blocks: int = 0
    """Canonical blocks no layout block claimed; their text would otherwise be lost."""

    unmapped_glyphs: int = 0
    """Text-layer glyphs the extractor leaves out of its text; they have no position."""

    off_page_boxes: int = 0
    """Blocks whose characters are drawn beyond the page, so their box was clamped to it."""

    degraded_pages: int = 0
    """Pages kept without the layout's claims, because alignment failed on them."""

    unclaimed_chars: int = 0
    page_chars: int = 0
    """Non-whitespace characters in the text layers of all pages."""

    @property
    def checked(self) -> int:
        return sum(count.checked for count in self.by_kind.values())

    @property
    def verbatim(self) -> int:
        return sum(count.verbatim for count in self.by_kind.values())

    @property
    def rate(self) -> float | None:
        return self.verbatim / self.checked if self.checked else None

    @property
    def unclaimed_rate(self) -> float | None:
        return self.unclaimed_chars / self.page_chars if self.page_chars else None


def extractor_id() -> str:
    """Identifies the code that reads the text layer: the wrapper and the pdfium build."""
    return f"pypdfium2 {pdfium.PYPDFIUM_INFO} / pdfium {pdfium.PDFIUM_INFO}"


def read_page(page: pdfium.PdfPage, page_no: int) -> RawPage:
    """Read the text layer of one open page, with one box per character of its text."""
    rotation = page.get_rotation()
    if rotation not in SUPPORTED_ROTATIONS:
        raise PageTextError(f"page {page_no} is rotated by {rotation}°, which is not supported")
    width, height = (float(side) for side in page.get_size())
    left, _, right, _ = page.get_mediabox()
    textpage = page.get_textpage()
    text = textpage.get_text_range()
    # A glyph pdfium cannot map is counted but left out of the text, so the glyph
    # list and the text are two index spaces that drift apart. The text is the
    # reference a citation is cut from, so boxes follow it position by position
    # rather than assuming the two lists agree.
    glyphs = [
        pdfium_c.FPDFText_GetCharIndexFromTextIndex(textpage.raw, position) for position in range(len(text))
    ]
    mapped = [glyph for glyph in glyphs if glyph >= 0]
    if any(before >= after for before, after in itertools.pairwise(mapped)):
        raise PageTextError(f"page {page_no}: its text positions do not map onto its glyphs in order")
    unrotated_width = float(right - left)
    boxes = tuple(
        NO_BOX if glyph < 0 else _display_box(textpage.get_charbox(glyph), rotation, unrotated_width)
        for glyph in glyphs
    )
    return RawPage(page_no, width, height, rotation, text, boxes, textpage.count_chars() - len(mapped))


def extract_pages(pdf_path: Path, page_numbers: Iterable[int] | None = None) -> Iterator[RawPage]:
    """Read the text layer of the given pages (1-based), or of every page, one at a time."""
    wanted = None if page_numbers is None else sorted(set(page_numbers))
    pdf = None
    try:
        pdf = pdfium.PdfDocument(pdf_path)
        for index in range(len(pdf)) if wanted is None else (number - 1 for number in wanted):
            if not 0 <= index < len(pdf):
                raise PageTextError(f"page {index + 1} is outside the {len(pdf)} pages of {pdf_path}")
            yield read_page(pdf[index], index + 1)
    except pdfium.PdfiumError as exc:
        raise PageTextError(f"cannot read the text layer of {pdf_path}: {exc}") from exc
    finally:
        if pdf is not None:
            pdf.close()


def canonical_document(pdf_path: Path, parsed: ParsedDocument) -> CanonicalDocument:
    """Cut the text layer of ``pdf_path`` into blocks, guided by the layout in ``parsed``."""
    raw_pages = list(extract_pages(pdf_path))
    if len(raw_pages) != parsed.page_count:
        raise PageTextError(
            f"{parsed.source_file}: the PDF has {len(raw_pages)} pages, the parse has {parsed.page_count}"
        )
    return CanonicalDocument(
        doc_id=parsed.doc_id,
        source_file=parsed.source_file,
        extractor=extractor_id(),
        page_count=parsed.page_count,
        pages=[
            _align_or_degrade(raw, layout) for raw, layout in zip(raw_pages, parsed.pages, strict=True)
        ],
    )


def _align_or_degrade(raw: RawPage, layout: ParsedPage) -> CanonicalPage:
    """Align one page, or keep its text alone when the layout cannot be made to explain it.

    One page's bad geometry costs that page the layout's claims, never the
    document: the text stays, cut into blocks of its own, so it remains
    searchable and citable.
    """
    try:
        return align_page(raw, layout)
    except ValueError:
        return degraded_page(raw, layout)


def degraded_page(raw: RawPage, layout: ParsedPage) -> CanonicalPage:
    """A page whose layout is not trusted: every character is unclaimed, so groups become blocks."""
    page_norm = normalize_for_match(raw.text)
    indices = [char for char in range(len(raw.text)) if not raw.text[char].isspace()]
    blocks = []
    for group in _orphan_groups(indices, raw.text, raw.boxes):
        ranges = _ranges(group, raw.text)
        if ranges:
            block, _clamped = _canonical_block(
                ranges, raw, kind=BlockKind.TEXT, source=None, parser=None, page_norm=page_norm
            )
            blocks.append(block)
    return CanonicalPage(
        page_no=layout.page_no,
        width_pt=raw.width_pt,
        height_pt=raw.height_pt,
        rotation=raw.rotation,
        text=raw.text,
        blocks=blocks,
        unmapped_glyphs=raw.unmapped_glyphs,
        degraded=True,
    )


def align_page(raw: RawPage, layout: ParsedPage) -> CanonicalPage:
    """Assign every character of ``raw.text`` to a block of ``layout``; leftovers become blocks."""
    text = raw.text
    page_norm = normalize_for_match(text)
    # A scanned page carries more parsed text than the text layer holds: the rest
    # came from OCR. No block of it can explain real characters, so none claims any.
    parsed_chars = sum(len(_comparable_text(block)) for block in layout.blocks)
    scanned = parsed_chars > SCANNED_PAGE_RATIO * len(page_norm)

    owner = [-1] * len(text)
    overlap = [0.0] * len(text)
    areas: list[float] = []
    grid = None if scanned else _CharacterGrid(raw.boxes)
    for index, block in enumerate(layout.blocks):
        if grid is None or block.bbox is None:
            areas.append(0.0)
            continue
        rect = (
            block.bbox.x0 * raw.width_pt,
            raw.height_pt - block.bbox.bottom * raw.height_pt,
            block.bbox.x1 * raw.width_pt,
            raw.height_pt - block.bbox.top * raw.height_pt,
        )
        areas.append((rect[2] - rect[0]) * (rect[3] - rect[1]))
        for char in grid.near(rect):
            covered = _overlap(raw.boxes[char], rect)
            if covered <= 0:
                continue
            current = owner[char]
            takes = covered > overlap[char] or (
                covered == overlap[char] and current >= 0 and areas[index] < areas[current]
            )
            if takes:
                owner[char], overlap[char] = index, covered

    claimed: list[list[int]] = [[] for _ in layout.blocks]
    for char, block in enumerate(owner):
        if block >= 0:
            claimed[block].append(char)

    # A layout block keeps only the characters its own text explains: an image or
    # a chart cannot explain any text, and a block whose box was misplaced over
    # other text must not take that text with it.
    for index, (block, indices) in enumerate(zip(layout.blocks, claimed, strict=True)):
        claimed_text = normalize_for_match("".join(text[char] for char in indices))
        if indices and _agreement(block, claimed_text) < MIN_AGREEMENT:
            for char in indices:
                owner[char] = -1
            claimed[index] = []

    blocks: list[CanonicalBlock] = []
    off_page = 0
    for index, (block, indices) in enumerate(zip(layout.blocks, claimed, strict=True)):
        canonical, clamped = _canonical_block(
            _ranges(indices, text), raw, kind=block.kind, source=index, parser=block, page_norm=page_norm
        )
        blocks.append(canonical)
        off_page += clamped
    unclaimed = [char for char, block in enumerate(owner) if block < 0 and not text[char].isspace()]
    for indices in _orphan_groups(unclaimed, text, raw.boxes):
        ranges = _ranges(indices, text)
        canonical, clamped = _canonical_block(
            ranges, raw, kind=BlockKind.TEXT, source=None, parser=None, page_norm=page_norm
        )
        blocks.append(canonical)
        off_page += clamped

    return CanonicalPage(
        page_no=layout.page_no,
        width_pt=raw.width_pt,
        height_pt=raw.height_pt,
        rotation=raw.rotation,
        text=text,
        blocks=blocks,
        scanned=scanned,
        unmapped_glyphs=raw.unmapped_glyphs,
        off_page_boxes=off_page,
    )


def fidelity_stats(canonical: CanonicalDocument, parsed: ParsedDocument) -> FidelityStats:
    """Count, per kind, the layout blocks whose parser text is on their page."""
    stats = FidelityStats()
    for page, layout in zip(canonical.pages, parsed.pages, strict=True):
        stats.page_chars += sum(1 for char in page.text if not char.isspace())
        stats.scanned_pages += page.scanned
        stats.unmapped_glyphs += page.unmapped_glyphs
        stats.off_page_boxes += page.off_page_boxes
        stats.degraded_pages += page.degraded
        for block in page.blocks:
            if block.source is None:
                stats.unclaimed_blocks += 1
                stats.unclaimed_chars += sum(1 for char in block.text if not char.isspace())
                continue
            parser_text = layout.blocks[block.source].text
            if parser_text.strip() and not block.ranges:
                stats.without_characters += 1
            if block.parser_verbatim is None:
                continue
            count = stats.by_kind.setdefault(block.kind, VerbatimCount())
            count.checked += 1
            count.verbatim += block.parser_verbatim
    return stats


def _comparable_text(block: ParsedBlock) -> str:
    """The parser's text of a block as plain characters; a table counts its cells, not its markup."""
    if block.kind is BlockKind.TABLE and block.table is not None:
        return normalize_for_match("".join(cell for row in block.table.rows for cell in row))
    return normalize_for_match(block.text)


def _agreement(block: ParsedBlock, claimed: str) -> float:
    """How much the characters a block claimed read like the block's own text.

    The characters both have in common, counted without regard to order and
    divided by the longer of the two. Order is ignored because the text layer
    lists a table cell by cell while the parser lists it row by row. The longer
    side is the denominator so that a block whose box swept up unrelated text
    lets go of it. Runs of one character are collapsed first: a contents page
    has thousands of dot leaders in the text layer that the parser leaves out.
    """
    expected = _RUN.sub(r"\1", _comparable_text(block))
    claimed = _RUN.sub(r"\1", claimed)
    if not expected or not claimed:
        return 0.0
    common = Counter(expected) & Counter(claimed)
    return sum(common.values()) / max(len(expected), len(claimed))


def _display_box(
    box: tuple[float, float, float, float], rotation: int, unrotated_width: float
) -> tuple[float, float, float, float]:
    left, bottom, right, top = box
    if rotation == 0:
        return box
    return bottom, unrotated_width - right, top, unrotated_width - left


class _CharacterGrid:
    """Characters with an area, bucketed by position, so a block only meets the characters near it."""

    def __init__(self, boxes: tuple[tuple[float, float, float, float], ...]) -> None:
        self._cells: dict[tuple[int, int], list[int]] = {}
        for index, (left, bottom, right, top) in enumerate(boxes):
            if right <= left or top <= bottom:  # line breaks, and spaces in most fonts
                continue
            for row in range(int(bottom // GRID_CELL_PT), int(top // GRID_CELL_PT) + 1):
                for column in range(int(left // GRID_CELL_PT), int(right // GRID_CELL_PT) + 1):
                    self._cells.setdefault((row, column), []).append(index)

    def near(self, rect: tuple[float, float, float, float]) -> Iterator[int]:
        left, bottom, right, top = rect
        rows = range(max(0, int(bottom // GRID_CELL_PT)), int(top // GRID_CELL_PT) + 1)
        columns = range(max(0, int(left // GRID_CELL_PT)), int(right // GRID_CELL_PT) + 1)
        seen: set[int] = set()
        for row in rows:
            for column in columns:
                for index in self._cells.get((row, column), ()):
                    if index not in seen:
                        seen.add(index)
                        yield index


def _overlap(
    box: tuple[float, float, float, float], rect: tuple[float, float, float, float]
) -> float:
    width = min(box[2], rect[2]) - max(box[0], rect[0])
    height = min(box[3], rect[3]) - max(box[1], rect[1])
    return max(0.0, width) * max(0.0, height)


def _is_quoteable(char: str) -> bool:
    """Whether a character can take part in a quotation: normalization keeps it.

    Whitespace and the non-text code points (control characters, private-use
    glyph codes, noncharacters) normalize away, so a range that holds only them
    cannot back a citation and is not emitted at all.
    """
    return bool(normalize_for_match(char))


def _ranges(indices: list[int], text: str) -> list[TextRange]:
    """Merge indices into ranges, bridging the unquotable gap between two characters of one block."""
    ranges: list[list[int]] = []
    for char in indices:
        if ranges and all(not _is_quoteable(text[gap]) for gap in range(ranges[-1][1], char)):
            ranges[-1][1] = char + 1
        else:
            ranges.append([char, char + 1])
    trimmed = []
    for start, end in ranges:
        while start < end and not _is_quoteable(text[start]):
            start += 1
        while end > start and not _is_quoteable(text[end - 1]):
            end -= 1
        if start < end:
            trimmed.append(TextRange(start=start, end=end))
    return trimmed


def _orphan_groups(
    indices: list[int], text: str, boxes: tuple[tuple[float, float, float, float], ...]
) -> Iterator[list[int]]:
    """Group unclaimed characters into blocks.

    Neighbours separated only by whitespace belong together; a blank line or a
    vertical gap of several lines does not, so a running head and the page number
    at the foot of a scanned page stay two blocks.
    """
    group: list[int] = []
    for char in indices:
        if group and _apart(group[-1], char, text, boxes):
            yield group
            group = []
        group.append(char)
    if group:
        yield group


def _apart(
    previous: int, char: int, text: str, boxes: tuple[tuple[float, float, float, float], ...]
) -> bool:
    if "\n\n" in text[previous:char].replace("\r", ""):
        return True
    top, bottom = boxes[previous][3], boxes[previous][1]
    next_top, next_bottom = boxes[char][3], boxes[char][1]
    height = max(top - bottom, next_top - next_bottom, 1.0)
    gap = max(bottom - next_top, next_bottom - top)
    return gap > ORPHAN_GAP_LINES * height


def _project(
    boxes: list[tuple[float, float, float, float]], raw: RawPage
) -> tuple[BBox | None, bool]:
    """The box the characters cover on the displayed page, and whether a side was clamped in.

    A page can draw characters beyond its own rectangle. The box is then the
    characters' projection onto the page, because a position outside it means
    nothing to a reader; a block lying wholly outside has no box at all.
    """
    if not boxes:
        return None, False
    sides = (
        min(box[0] for box in boxes) / raw.width_pt,
        1 - max(box[3] for box in boxes) / raw.height_pt,
        max(box[2] for box in boxes) / raw.width_pt,
        1 - min(box[1] for box in boxes) / raw.height_pt,
    )
    clamped = tuple(min(1.0, max(0.0, side)) for side in sides)
    x0, top, x1, bottom = clamped
    return (
        None if x1 <= x0 or bottom <= top else BBox(x0=x0, top=top, x1=x1, bottom=bottom),
        clamped != sides,
    )


def _canonical_block(
    ranges: list[TextRange],
    raw: RawPage,
    *,
    kind: BlockKind,
    source: int | None,
    parser: ParsedBlock | None,
    page_norm: str,
) -> tuple[CanonicalBlock, bool]:
    """One canonical block and whether its characters sit partly off the page."""
    boxes = [
        raw.boxes[char]
        for text_range in ranges
        for char in range(text_range.start, text_range.end)
        if raw.boxes[char][2] > raw.boxes[char][0] and raw.boxes[char][3] > raw.boxes[char][1]
    ]
    bbox, clamped = _project(boxes, raw)
    return (
        CanonicalBlock(
            source=source,
            kind=kind,
            ranges=ranges,
            text="".join(raw.text[text_range.start : text_range.end] for text_range in ranges),
            bbox=bbox,
            parser_verbatim=None if parser is None else _parser_verbatim(parser, page_norm),
        ),
        clamped,
    )


def _parser_verbatim(block: ParsedBlock, page_norm: str) -> bool | None:
    """Whether the parser's text for ``block`` is on the page; tables are judged by their cells.

    ``page_norm`` is the page text already passed through ``normalize_for_match``.
    """
    if block.kind is BlockKind.TABLE and block.table is not None:
        cells = [normalize_for_match(cell) for row in block.table.rows for cell in row]
        cells = [cell for cell in cells if cell]
        return all(cell in page_norm for cell in cells) if cells else None
    text = normalize_for_match(block.text)
    return text in page_norm if text else None

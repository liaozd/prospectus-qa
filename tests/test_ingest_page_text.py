"""Canonical page text: cutting the text layer along the layout blocks."""

from __future__ import annotations

from pathlib import Path

import pytest
from make_pdf import UNMAPPABLE, Line, Page, make_pdf
from pydantic import ValidationError

from prospectus_qa.ingest import (
    BBox,
    BlockKind,
    CanonicalBlock,
    CanonicalPage,
    PageTextError,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
    ParsedTable,
    ParserInfo,
    RawPage,
    TextRange,
    VerbatimCount,
    align_page,
    canonical_document,
    extract_pages,
    fidelity_stats,
    page_text,
)
from prospectus_qa.text import is_verbatim

TWO_LINES_AND_A_NOTE: list[Line] = [
    (10, 70, "First block, line one"),
    (10, 55, "and line two"),
    (120, 20, "Note under table"),
]
NOTE_PAGE: Page = (200, 100, 0, TWO_LINES_AND_A_NOTE)
PAGE_TEXT = "First block, line one\r\nand line two\r\nNote under table"
# Normalized boxes (x0, top, x1, bottom) around the lines above.
AROUND_FIRST_TWO_LINES = BBox(x0=0.04, top=0.20, x1=0.50, bottom=0.50)
AROUND_THE_NOTE = BBox(x0=0.60, top=0.70, x1=0.98, bottom=0.82)
EMPTY_AREA = BBox(x0=0.60, top=0.40, x1=0.98, bottom=0.50)
AROUND_THE_SECOND_LINE = BBox(x0=0.04, top=0.35, x1=0.40, bottom=0.50)
AROUND_THE_TOP_LINE = BBox(x0=0.04, top=0.20, x1=0.50, bottom=0.32)


def close(values: tuple[float, ...]):
    """Compare against expected values that were rounded to 0.1 pt."""
    return pytest.approx(values, abs=0.06)


def text_block(text: str, bbox: BBox | None, kind: BlockKind = BlockKind.TEXT) -> ParsedBlock:
    return ParsedBlock(kind=kind, text=text, bbox=bbox)


def layout(blocks: list[ParsedBlock], page_no: int = 1) -> ParsedPage:
    return ParsedPage(page_no=page_no, blocks=blocks)


def parsed(pages: list[ParsedPage]) -> ParsedDocument:
    return ParsedDocument(
        doc_id="doc",
        source_file="doc.PDF",
        parser=ParserInfo(name="mineru", version="4.3.0"),
        page_count=len(pages),
        pages=pages,
    )


def first_page(tmp_path: Path, page: Page = NOTE_PAGE):
    pdf_path = make_pdf(tmp_path / "doc.pdf", [page])
    return pdf_path, next(extract_pages(pdf_path))


def test_read_page_gives_the_text_layer_with_one_box_per_character(tmp_path: Path) -> None:
    _, raw = first_page(tmp_path)

    assert raw.text == PAGE_TEXT
    assert (raw.width_pt, raw.height_pt, raw.rotation) == (200, 100, 0)
    assert len(raw.boxes) == len(raw.text)
    assert raw.boxes[0] == close((10.8, 70.0, 15.6, 77.2))
    # A line break is two characters with no area, at the end of the line.
    assert raw.text[21:23] == "\r\n"
    assert raw.boxes[21] == raw.boxes[22]
    assert raw.boxes[21] == close((96.1, 70.0, 96.1, 70.0))


def test_a_glyph_left_out_of_the_page_text_does_not_shift_the_others(tmp_path: Path) -> None:
    page: Page = (200, 100, 0, [(10, 70, f"Head{UNMAPPABLE}line"), (10, 55, "Second line")])
    _, raw = first_page(tmp_path, page)

    assert UNMAPPABLE not in raw.text
    assert len(raw.boxes) == len(raw.text)
    # The blocks of a page after the dropped glyph must still find their own characters.
    aligned = align_page(raw, layout([text_block("Second line", AROUND_THE_SECOND_LINE)]))
    block = aligned.blocks[0]
    assert block.text == "Second line"
    assert block.parser_verbatim is True


def test_text_drawn_beyond_the_page_is_still_citable(tmp_path: Path) -> None:
    page: Page = (200, 100, 0, [(10, 70, "On the page"), (210, 55, "Off the edge")])
    _, raw = first_page(tmp_path, page)

    aligned = align_page(raw, layout([text_block("On the page", AROUND_THE_TOP_LINE)]))

    off = [block for block in aligned.blocks if block.source is None]
    assert [block.text for block in off] == ["Off the edge"]
    assert off[0].bbox is None  # nothing of it lies on the page, so it has no position
    assert aligned.off_page_boxes == 1
    assert is_verbatim(off[0].text, aligned.text)


def test_a_block_partly_off_the_page_gets_a_box_at_the_edge(tmp_path: Path) -> None:
    page: Page = (200, 100, 0, [(190, 55, "Runs past the edge")])
    _, raw = first_page(tmp_path, page)

    aligned = align_page(raw, layout([]))

    assert aligned.blocks[0].bbox is not None
    assert aligned.blocks[0].bbox.x1 == 1.0
    assert aligned.off_page_boxes == 1


def test_a_page_that_cannot_be_aligned_keeps_its_text_citable(tmp_path: Path, monkeypatch) -> None:
    pdf_path, raw = first_page(tmp_path)
    source = parsed([layout([text_block("First block, line one and line two", AROUND_FIRST_TWO_LINES)])])

    def broken(_raw: RawPage, _layout: ParsedPage) -> CanonicalPage:
        raise ValueError("the layout does not fit this page")

    monkeypatch.setattr(page_text, "align_page", broken)
    canonical = page_text.canonical_document(pdf_path, source)
    page = canonical.pages[0]

    assert page.degraded is True
    assert page.text == raw.text
    assert page.blocks and all(block.source is None for block in page.blocks)
    assert all(is_verbatim(block.text, page.text) for block in page.blocks)
    assert fidelity_stats(canonical, source).degraded_pages == 1


def test_a_block_keeps_its_lines_as_one_range_including_the_line_break(tmp_path: Path) -> None:
    _, raw = first_page(tmp_path)

    page = align_page(raw, layout([text_block("First block, line one and line two", AROUND_FIRST_TWO_LINES)]))

    block = page.blocks[0]
    assert (block.source, block.kind, block.parser_verbatim) == (0, BlockKind.TEXT, True)
    assert block.ranges == [TextRange(start=0, end=35)]
    assert block.text == "First block, line one\r\nand line two"
    assert block.bbox is not None
    assert (block.bbox.x0, block.bbox.top, block.bbox.x1, block.bbox.bottom) == close(
        (0.052, 0.228, 0.4785, 0.451)
    )


def test_text_no_layout_block_claims_becomes_a_block_of_its_own(tmp_path: Path) -> None:
    _, raw = first_page(tmp_path)

    page = align_page(raw, layout([text_block("First block, line one and line two", AROUND_FIRST_TWO_LINES)]))

    assert len(page.blocks) == 2
    note = page.blocks[1]
    assert (note.source, note.kind, note.parser_verbatim) == (None, BlockKind.TEXT, None)
    assert note.text == "Note under table"
    assert note.bbox is not None
    assert (note.bbox.x0, note.bbox.top, note.bbox.x1, note.bbox.bottom) == close(
        (0.604, 0.728, 0.9675, 0.801)
    )


def test_every_range_is_verbatim_on_its_page(tmp_path: Path) -> None:
    _, raw = first_page(tmp_path)
    blocks = [
        text_block("First block, line one and line two", AROUND_FIRST_TWO_LINES),
        text_block("Note under table", AROUND_THE_NOTE),
    ]

    page = align_page(raw, layout(blocks))

    assert [block.text for block in page.blocks] == [
        "First block, line one\r\nand line two",
        "Note under table",
    ]
    assert all(is_verbatim(page.text[r.start : r.end], page.text) for b in page.blocks for r in b.ranges)


FIRST_TWO_LINES = text_block("First block, line one and line two", AROUND_FIRST_TWO_LINES)


def test_a_block_that_cannot_explain_its_characters_loses_them(tmp_path: Path) -> None:
    # The block's box lies over text that is not its own, so it cannot keep it.
    _, raw = first_page(tmp_path)
    stranger = text_block("A long paragraph read from a scanned image", AROUND_THE_NOTE)

    page = align_page(raw, layout([FIRST_TWO_LINES, stranger]))

    assert page.scanned is False
    assert page.blocks[1].ranges == []
    assert (page.blocks[1].text, page.blocks[1].parser_verbatim) == ("", False)
    assert page.blocks[2].text == "Note under table"


def test_a_scanned_page_claims_no_characters_for_its_blocks(tmp_path: Path) -> None:
    # Far more parsed text than the text layer holds: the parser read the page by
    # OCR, and none of its blocks can explain the few real characters.
    pdf_path, raw = first_page(tmp_path)
    source = parsed(
        [
            layout(
                [
                    FIRST_TWO_LINES,
                    text_block(
                        "A scanned paragraph that the parser read by OCR from an image of a signed page",
                        AROUND_THE_NOTE,
                    ),
                ]
            )
        ]
    )

    page = align_page(raw, source.pages[0])

    assert page.scanned is True
    assert [block.ranges for block in page.blocks[:2]] == [[], []]
    # The note sits several lines below the rest, so it is a block of its own.
    assert [block.text for block in page.blocks[2:]] == [
        "First block, line one\r\nand line two",
        "Note under table",
    ]
    assert fidelity_stats(canonical_document(pdf_path, source), source).scanned_pages == 1


def raw_page(lines: list[str | tuple[float, str]]) -> RawPage:
    """A page of 8 pt by 7 pt characters. A line given as text sits 15 pt below the one before; as a tuple it sits at the given height."""
    text = ""
    boxes: list[tuple[float, float, float, float]] = []
    bottom = 70.0
    for number, line in enumerate(lines):
        if number:
            text += "\r\n"
            boxes += [(0.0, 0.0, 0.0, 0.0)] * 2
        bottom = line[0] if isinstance(line, tuple) else bottom
        line_text = line[1] if isinstance(line, tuple) else line
        for column in range(len(line_text)):
            boxes.append((10 + 8.0 * column, bottom, 18 + 8.0 * column, bottom + 7))
        text += line_text
        if not isinstance(line, tuple):
            bottom -= 15.0
    return RawPage(page_no=1, width_pt=200, height_pt=100, rotation=0, text=text, boxes=tuple(boxes))


def test_unclaimed_text_far_apart_becomes_separate_blocks() -> None:
    # A running head at the top and the page number at the foot: nothing between them.
    raw = raw_page([(70, "苏州东微半导体股份有限公司 招股意向书"), (20, "1-1-358")])

    page = align_page(raw, layout([]))

    assert [block.text for block in page.blocks] == ["苏州东微半导体股份有限公司 招股意向书", "1-1-358"]
    assert [block.bbox.top if block.bbox else None for block in page.blocks] == close((0.23, 0.73))


def test_a_block_of_only_non_text_code_points_gets_no_range() -> None:
    # A symbol-font glyph without a Unicode mapping: nothing to quote, no range.
    raw = raw_page([(70, "正文"), (55, "\uf0b2")])
    owner = text_block("\uf0b2", BBox(x0=0.0, top=0.36, x1=0.98, bottom=0.47))

    page = align_page(raw, layout([owner]))

    assert page.blocks[0].ranges == []  # the code point alone quotes nothing
    assert page.blocks[1].ranges == [TextRange(start=0, end=2)]  # the real text survives as an orphan


def test_a_block_whose_text_reads_unlike_its_characters_loses_them() -> None:
    # An OCR fragment of about the same length lying over a real line.
    raw = raw_page(["苏州东微半导体股份有限公司", "招股意向书"])
    stranger = text_block("PAN-CHINA", BBox(x0=0.04, top=0.20, x1=0.98, bottom=0.35))
    own = text_block("招股意向书", BBox(x0=0.04, top=0.36, x1=0.98, bottom=0.47))

    page = align_page(raw, layout([stranger, own]))

    assert page.blocks[0].ranges == []
    assert page.blocks[1].text == "招股意向书"
    assert page.blocks[2].text == "苏州东微半导体股份有限公司"


def test_a_block_whose_box_swept_up_other_text_lets_go_of_it() -> None:
    # The block's own text is all there, but so is three times as much else.
    raw = raw_page(["苏州东微半导体股份有限公司", "招股意向书", "二〇二二年一月十四日"])
    greedy = text_block("招股意向书", BBox(x0=0.04, top=0.20, x1=0.98, bottom=0.62))

    page = align_page(raw, layout([greedy]))

    assert page.blocks[0].ranges == []
    assert page.blocks[1].text == "苏州东微半导体股份有限公司\r\n招股意向书\r\n二〇二二年一月十四日"


def test_a_contents_page_keeps_its_characters_despite_the_dot_leaders() -> None:
    # The text layer has long dot leaders; the parser rebuilt the page as a list.
    raw = raw_page(["第一节释义..........15", "第二节概览..........20"])
    toc = ParsedBlock(
        kind=BlockKind.TOC_ENTRY,
        text="-第一节释义.....\n-第二节概览.....",
        bbox=BBox(x0=0.04, top=0.20, x1=0.98, bottom=0.47),
    )

    page = align_page(raw, layout([toc]))

    assert len(page.blocks) == 1
    assert page.blocks[0].text == raw.text


def test_a_block_that_rewrote_punctuation_keeps_its_characters(tmp_path: Path) -> None:
    # Matching characters are counted wherever they are, so a few rewritten
    # punctuation marks do not make a block let go of its text.
    _, raw = first_page(tmp_path)
    lines = [(10, 70, 'Says "one thing", then (two)'), (10, 55, "and - three - things")]
    page_spec: Page = (200, 100, 0, lines)
    _, raw = first_page(tmp_path, page_spec)
    whole_width = BBox(x0=0.0, top=0.15, x1=1.0, bottom=0.55)
    rewritten = text_block("Says “one thing”，then（two） and — three — things", whole_width)

    page = align_page(raw, layout([rewritten]))

    assert page.blocks[0].ranges == [TextRange(start=0, end=50)]
    assert page.blocks[0].parser_verbatim is False


def test_a_block_that_explains_most_of_its_text_keeps_its_characters(tmp_path: Path) -> None:
    # The parser dropped the last word; the characters are still the block's.
    _, raw = first_page(tmp_path)

    page = align_page(raw, layout([text_block("Note under", AROUND_THE_NOTE)]))

    assert page.blocks[0].text == "Note under table"
    assert page.blocks[0].parser_verbatim is True


def test_an_image_explains_no_text(tmp_path: Path) -> None:
    _, raw = first_page(tmp_path)
    picture = ParsedBlock(kind=BlockKind.IMAGE, text="", bbox=AROUND_THE_NOTE)

    page = align_page(raw, layout([FIRST_TWO_LINES, picture]))

    assert page.blocks[1].ranges == []
    assert page.blocks[2].text == "Note under table"


def test_characters_interleaved_in_the_text_layer_give_two_ranges(tmp_path: Path) -> None:
    page_spec: Page = (200, 100, 0, [(10, 70, "Top line"), (120, 55, "Side note"), (10, 40, "Bottom line")])
    _, raw = first_page(tmp_path, page_spec)
    tall = BBox(x0=0.04, top=0.20, x1=0.50, bottom=0.65)
    side = BBox(x0=0.60, top=0.38, x1=0.98, bottom=0.50)

    page = align_page(raw, layout([text_block("Top line Bottom line", tall), text_block("Side note", side)]))

    tall_block, side_block = page.blocks
    assert tall_block.ranges == [TextRange(start=0, end=8), TextRange(start=21, end=32)]
    assert tall_block.text == "Top lineBottom line"
    assert side_block.ranges == [TextRange(start=10, end=19)]
    assert side_block.text == "Side note"


def test_a_table_is_judged_by_its_cells_not_by_its_markup(tmp_path: Path) -> None:
    page_spec: Page = (
        200,
        100,
        0,
        [(10, 70, "Item"), (60, 70, "2021"), (10, 55, "Revenue"), (60, 55, "42,035.57")],
    )
    _, raw = first_page(tmp_path, page_spec)
    whole = BBox(x0=0.04, top=0.20, x1=0.50, bottom=0.50)

    def table(rows: list[list[str]]) -> ParsedBlock:
        cells = ParsedTable(format="markdown", rows=rows)
        return ParsedBlock(kind=BlockKind.TABLE, text="| --- |", bbox=whole, table=cells)

    # pdfium joins texts on one baseline with a space and puts a line break between baselines.
    good = align_page(raw, layout([table([["Item", "2021"], ["Revenue", "42,035.57"]])]))
    assert good.blocks[0].text == "Item 2021\r\nRevenue 42,035.57"
    assert good.blocks[0].parser_verbatim is True

    wrong = align_page(raw, layout([table([["Item", "2021"], ["Revenue", "42,035.58"]])]))
    assert wrong.blocks[0].parser_verbatim is False


def test_a_rotated_page_is_aligned_in_display_coordinates(tmp_path: Path) -> None:
    page_spec: Page = (200, 100, 90, [(10, 70, "Rotated page text")])
    _, raw = first_page(tmp_path, page_spec)

    assert (raw.width_pt, raw.height_pt, raw.rotation) == (100, 200, 90)
    # x' = y, y' = 200 - x: the text runs down the displayed page, near its top.
    assert raw.boxes[0] == close((70.0, 182.9, 77.2, 189.2))

    box = BBox(x0=0.69, top=0.05, x1=0.78, bottom=0.45)
    page = align_page(raw, layout([text_block("Rotated page text", box)]))

    assert page.blocks[0].text == "Rotated page text"
    assert page.blocks[0].bbox is not None
    assert (page.blocks[0].bbox.x0, page.blocks[0].bbox.top) == close((0.699, 0.054))


def test_a_rotation_other_than_90_is_an_error(tmp_path: Path) -> None:
    pdf_path = make_pdf(tmp_path / "doc.pdf", [(200, 100, 180, [(10, 70, "Upside down")])])

    with pytest.raises(PageTextError, match="rotated by 180"):
        next(extract_pages(pdf_path))


def test_page_count_must_match_the_parse(tmp_path: Path) -> None:
    pdf_path = make_pdf(tmp_path / "doc.pdf", [NOTE_PAGE, NOTE_PAGE])

    with pytest.raises(PageTextError, match="2 pages, the parse has 1"):
        canonical_document(pdf_path, parsed([layout([text_block("x", None)])]))


def test_a_page_outside_the_document_is_an_error(tmp_path: Path) -> None:
    pdf_path = make_pdf(tmp_path / "doc.pdf", [NOTE_PAGE])

    with pytest.raises(PageTextError, match="outside the 1 pages"):
        list(extract_pages(pdf_path, [2]))


def test_selected_pages_can_be_read_in_any_order(tmp_path: Path) -> None:
    pdf_path = make_pdf(tmp_path / "doc.pdf", [NOTE_PAGE, NOTE_PAGE])

    pages = list(extract_pages(pdf_path, [2, 1]))

    assert [page.page_no for page in pages] == [1, 2]


def test_canonical_document_numbers_its_pages_and_names_its_extractor(tmp_path: Path) -> None:
    pdf_path = make_pdf(tmp_path / "doc.pdf", [NOTE_PAGE, NOTE_PAGE])
    blocks = [text_block("First block, line one and line two", AROUND_FIRST_TWO_LINES)]

    document = canonical_document(pdf_path, parsed([layout(blocks, 1), layout(blocks, 2)]))

    assert [page.page_no for page in document.pages] == [1, 2]
    assert document.extractor.startswith("pypdfium2 ")
    assert all(page.text == PAGE_TEXT for page in document.pages)


def test_block_text_must_be_exactly_its_ranges() -> None:
    with pytest.raises(ValidationError, match="not its ranges"):
        CanonicalPage(
            page_no=1,
            width_pt=200,
            height_pt=100,
            text="abc",
            blocks=[CanonicalBlock(source=0, kind=BlockKind.TEXT, ranges=[TextRange(start=0, end=3)], text="abd")],
        )


def test_a_range_cannot_be_empty() -> None:
    with pytest.raises(ValidationError):
        TextRange(start=3, end=3)


def test_fidelity_stats_count_blocks_by_kind(tmp_path: Path) -> None:
    pdf_path, _ = first_page(tmp_path)
    source = parsed(
        [
            layout(
                [
                    text_block("First block, line one and line two", AROUND_FIRST_TWO_LINES),
                    text_block("Scanned words that are not on this page", EMPTY_AREA),
                ]
            )
        ]
    )
    stats = fidelity_stats(canonical_document(pdf_path, source), source)

    assert stats.by_kind == {BlockKind.TEXT: VerbatimCount(checked=2, verbatim=1)}
    assert (stats.checked, stats.verbatim, stats.rate) == (2, 1, 0.5)
    assert (stats.without_characters, stats.unclaimed_blocks) == (1, 1)
    assert (stats.unclaimed_chars, stats.page_chars, stats.unclaimed_rate) == (14, 42, 14 / 42)


def test_unmapped_glyphs_are_counted_for_the_audit_report(tmp_path: Path) -> None:
    page: Page = (200, 100, 0, [(10, 70, f"Head{UNMAPPABLE}line"), (10, 55, "Second line")])
    pdf_path, _ = first_page(tmp_path, page)
    source = parsed([layout([text_block("Second line", AROUND_THE_SECOND_LINE)])])

    stats = fidelity_stats(canonical_document(pdf_path, source), source)

    assert stats.unmapped_glyphs == 1
    assert canonical_document(pdf_path, source).pages[0].unmapped_glyphs == 1

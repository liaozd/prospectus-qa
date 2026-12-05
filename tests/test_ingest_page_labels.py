"""Printed page labels: reading a page number, and telling it from anything else."""

from __future__ import annotations

import pytest

from prospectus_qa.ingest import (
    BBox,
    BlockKind,
    CanonicalBlock,
    CanonicalDocument,
    CanonicalPage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
    ParserInfo,
    TextRange,
    candidates_of,
    label_pages,
    parse_label,
)

BOTTOM = BBox(x0=0.48, top=0.93, x1=0.52, bottom=0.94)
TOP = BBox(x0=0.10, top=0.05, x1=0.40, bottom=0.065)


def margin_block(text: str) -> CanonicalBlock:
    """A piece of text at the foot of the page that no layout block claimed."""
    return CanonicalBlock(
        source=None, kind=BlockKind.TEXT, ranges=[TextRange(start=0, end=len(text))], text=text, bbox=BOTTOM
    )


def document(texts: list[str | None]) -> list[str]:
    """Labels of a document with this text at the foot of each page (``None``: nothing)."""
    pages = [
        CanonicalPage(
            page_no=index + 1,
            width_pt=595,
            height_pt=842,
            text=text or "",
            blocks=[] if text is None else [margin_block(text)],
        )
        for index, text in enumerate(texts)
    ]
    layouts = [ParsedPage(page_no=page.page_no, blocks=[]) for page in pages]
    return [label.label for label in label_pages(parsed_of(layouts), canonical_of(pages))]


def parsed_of(pages: list[ParsedPage]) -> ParsedDocument:
    return ParsedDocument(
        doc_id="d", source_file="d.PDF", parser=ParserInfo(name="mineru", version="4.3.0"), page_count=len(pages), pages=pages
    )


def canonical_of(pages: list[CanonicalPage]) -> CanonicalDocument:
    return CanonicalDocument(
        doc_id="d", source_file="d.PDF", extractor="test", page_count=len(pages), pages=pages
    )


@pytest.mark.parametrize(
    ("text", "label", "series", "value"),
    [
        ("1-1-35", "1-1-35", "1-1-", 35),
        ("1—1—35", "1—1—35", "1-1-", 35),
        ("1－1－35", "1-1-35", "1-1-", 35),
        ("1-1-1-7", "1-1-1-7", "1-1-1-", 7),
        ("1-12", "1-12", "1-", 12),
        ("35", "35", "", 35),
        ("1100", "1100", "", 1100),
        ("XII", "XII", "roman", 12),
        ("IV", "IV", "roman", 4),
        ("MCMXCIV", "MCMXCIV", "roman", 1994),
    ],
)
def test_page_label_shapes_found_in_the_corpus(text: str, label: str, series: str, value: int) -> None:
    parsed = parse_label(text)

    assert parsed is not None
    assert (parsed.label, parsed.series, parsed.value) == (label, series, value)


@pytest.mark.parametrize("text", ["2022年", "第 35 页", "VIIX", "abc", "1-1-35 1-1-36", "", " ", "I am", "123456"])
def test_what_is_not_a_page_label(text: str) -> None:
    assert parse_label(text) is None


def test_a_page_that_prints_its_number_twice_and_one_with_dashes_around_it() -> None:
    assert parse_label("1-1-646 1-1-646").label == "1-1-646"
    assert parse_label("\\- 1-1-647").label == "1-1-647"
    assert parse_label("— 12 —").label == "12"


def test_the_last_line_that_reads_as_a_label_wins() -> None:
    assert parse_label("天健会计师事务所\n住所：杭州市\n1-1-377").label == "1-1-377"


def test_a_series_of_page_numbers_are_kept() -> None:
    assert document(["1-1-34", "1-1-35", "1-1-36"]) == ["1-1-34", "1-1-35", "1-1-36"]
    assert document(["33", "34", "35"]) == ["33", "34", "35"]
    assert document(["X", "XI", "XII"]) == ["X", "XI", "XII"]


def test_a_page_without_a_number_gets_an_empty_label() -> None:
    assert document([None, "1-1-1", "1-1-2"]) == ["", "1-1-1", "1-1-2"]
    assert document(["招股意向书", "1-1-1", "1-1-2"]) == ["", "1-1-1", "1-1-2"]


def test_a_year_in_the_footer_is_not_a_page_number() -> None:
    assert document(["2022", "1-1-1", "1-1-2"]) == ["", "1-1-1", "1-1-2"]
    assert document(["二〇二二年一月十四日", "1-1-1", "1-1-2"]) == ["", "1-1-1", "1-1-2"]


def test_a_number_nobody_confirms_is_not_a_page_number() -> None:
    assert document(["1-1-7", None, None]) == ["", "", ""]
    assert document(["1-1-10", "1-1-11", "1-1-99", "1-1-13"]) == ["1-1-10", "1-1-11", "", "1-1-13"]


def test_a_few_unnumbered_pages_do_not_break_a_series() -> None:
    assert document(["1-1-10", None, None, None, "1-1-14"]) == ["1-1-10", "", "", "", "1-1-14"]
    assert document(["1-1-10", None, None, None, None, None, "1-1-16"]) == [""] * 7


def test_numbering_that_restarts_keeps_both_series() -> None:
    pages = ["I", "II", "III", "1", "2", "3-1", "3-2"]

    assert document(pages) == pages


def test_labels_come_from_the_page_number_block_first() -> None:
    layout = ParsedPage(page_no=1, blocks=[ParsedBlock(kind=BlockKind.PAGE_NUMBER, text="1 - 1 - 3", bbox=BOTTOM)])
    page = CanonicalPage(
        page_no=1,
        width_pt=595,
        height_pt=842,
        text="2022\r\n1-1-3",
        blocks=[
            CanonicalBlock(
                source=0, kind=BlockKind.PAGE_NUMBER, ranges=[TextRange(start=6, end=11)], text="1-1-3", bbox=BOTTOM
            ),
            CanonicalBlock(
                source=None,
                kind=BlockKind.TEXT,
                ranges=[TextRange(start=0, end=4)],
                text="2022",
                bbox=BBox(x0=0.0, top=0.95, x1=0.05, bottom=0.97),
            ),
        ],
    )

    candidates = candidates_of(layout, page)

    assert [(candidate.source, candidate.text) for candidate in candidates] == [
        ("page_number_block", "1-1-3"),
        ("margin_text", "1-1-3"),
        ("margin_text", "2022"),
    ]


def test_only_text_wholly_inside_the_margins_is_a_candidate() -> None:
    texts_and_boxes = [
        ("running head", TOP),
        ("first body line", BBox(x0=0.0, top=0.09, x1=0.5, bottom=0.11)),
        ("page number", BBox(x0=0.0, top=0.92, x1=0.1, bottom=0.93)),
        ("a paragraph reaching the foot", BBox(x0=0.0, top=0.80, x1=0.5, bottom=0.93)),
    ]
    blocks, offset = [], 0
    for text, bbox in texts_and_boxes:
        blocks.append(
            CanonicalBlock(
                source=None,
                kind=BlockKind.TEXT,
                ranges=[TextRange(start=offset, end=offset + len(text))],
                text=text,
                bbox=bbox,
            )
        )
        offset += len(text) + 1
    page = CanonicalPage(page_no=1, width_pt=595, height_pt=842, text="\n".join(text for text, _ in texts_and_boxes), blocks=blocks)

    assert [candidate.text for candidate in candidates_of(ParsedPage(page_no=1, blocks=[]), page)] == [
        "running head",
        "page number",
    ]


def test_the_parser_text_is_the_last_resort_for_a_page_without_a_text_layer() -> None:
    layout = ParsedPage(page_no=1, blocks=[ParsedBlock(kind=BlockKind.PAGE_NUMBER, text="1-1-9", bbox=BOTTOM)])
    page = CanonicalPage(
        page_no=1,
        width_pt=595,
        height_pt=842,
        text="",
        blocks=[CanonicalBlock(source=0, kind=BlockKind.PAGE_NUMBER, ranges=[], text="")],
    )

    candidates = candidates_of(layout, page)

    assert [(candidate.source, candidate.text) for candidate in candidates] == [("parser_text", "1-1-9")]


def test_a_page_number_read_by_the_parser_alone_still_needs_a_neighbour() -> None:
    def pages(*texts: str) -> tuple[list[ParsedPage], list[CanonicalPage]]:
        layouts, canonical = [], []
        for index, text in enumerate(texts):
            layouts.append(ParsedPage(page_no=index + 1, blocks=[ParsedBlock(kind=BlockKind.PAGE_NUMBER, text=text, bbox=BOTTOM)]))
            canonical.append(CanonicalPage(page_no=index + 1, width_pt=595, height_pt=842, text="", blocks=[]))
        return layouts, canonical

    layouts, canonical = pages("", "1-1-8", "1-1-9")

    labels = label_pages(parsed_of(layouts), canonical_of(canonical))

    assert [(label.page_no, label.label, label.source) for label in labels] == [
        (1, "", "none"),
        (2, "1-1-8", "parser_text"),
        (3, "1-1-9", "parser_text"),
    ]


def test_layout_and_text_pages_must_match() -> None:
    parsed = parsed_of([ParsedPage(page_no=1, blocks=[]), ParsedPage(page_no=2, blocks=[])])
    canonical = canonical_of([CanonicalPage(page_no=1, width_pt=595, height_pt=842, text="", blocks=[])])

    with pytest.raises(ValueError, match="2 layout pages but 1 text pages"):
        label_pages(parsed, canonical)

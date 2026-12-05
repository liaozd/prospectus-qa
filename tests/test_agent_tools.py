"""The reading tools: spans on everything, and the caps of D6 enforced."""

from __future__ import annotations

import pytest

from prospectus_qa.agent import (
    find_sections,
    list_section,
    page_headings,
    read_page,
    read_table,
    search_doc,
)

DOC = "d"


def test_search_scopes_to_one_document_and_trims_snippets(sample_kb) -> None:
    hits = search_doc(sample_kb, DOC, "募集资金投向超级结")

    assert len(hits) == 1
    hit = hits[0]
    assert hit.span == (DOC, 2, 2)
    assert len(hit.text) <= 150
    assert "超级结" in hit.text
    assert search_doc(sample_kb, DOC, "不存在的字串XYZ") == []


def test_search_never_exceeds_five_hits(sample_kb) -> None:
    hits = search_doc(sample_kb, DOC, "募集资金", limit=10)

    assert len(hits) <= 5


def test_read_page_carries_the_label_spans_and_table_numbers(sample_kb) -> None:
    slice_ = read_page(sample_kb, DOC, 1)

    assert slice_.printed_label == "1-1-1"
    assert slice_.next_block is None
    # Spans come in the one form every prompt teaches, not as parts to assemble.
    assert [block["span"] for block in slice_.blocks] == [f"{DOC}:1:{block_no}" for block_no in range(5)]
    assert slice_.blocks[2]["text"] == "第九节 募集资金运用"
    # A table block names its logical table, so read_table is one call away.
    assert slice_.blocks[3]["kind"] == "table"
    assert slice_.blocks[3]["table_no"] == 1
    assert slice_.blocks[2]["table_no"] is None
    assert read_table(sample_kb, DOC, slice_.blocks[3]["table_no"]).total_rows == 2


def test_read_page_respects_the_budget_and_paged_read_continues(sample_kb) -> None:
    slice_ = read_page(sample_kb, DOC, 1, max_chars=20)

    assert slice_.blocks
    assert slice_.next_block is not None
    used = sum(len(block["text"]) for block in slice_.blocks)
    assert used <= 20

    rest = read_page(sample_kb, DOC, 1, start_block=slice_.next_block)
    assert rest.blocks
    assert rest.next_block is None
    assert slice_.blocks[0]["block_no"] < rest.blocks[0]["block_no"]


def test_read_page_of_an_unknown_page_is_an_error(sample_kb) -> None:
    with pytest.raises(ValueError, match="no page 99"):
        read_page(sample_kb, DOC, 99)


def test_read_table_returns_header_and_rows_with_a_keyword_filter(sample_kb) -> None:
    table = read_table(sample_kb, DOC, 1)

    assert table.header == ["项目", "金额（万元）"]
    assert table.total_rows == 2
    assert table.truncated is False

    filtered = read_table(sample_kb, DOC, 1, keyword="补充")

    assert [row["cells"] for row in filtered.rows] == [["补充流动资金", "10,000.00"]]

    capped = read_table(sample_kb, DOC, 1, max_rows=1)

    assert len(capped.rows) == 1
    assert capped.truncated is True
    with pytest.raises(ValueError, match="no table 9"):
        read_table(sample_kb, DOC, 9)


def test_list_section_walks_the_subtree_and_stops_at_the_root_level(sample_kb) -> None:
    found = find_sections(sample_kb, DOC, "募集资金")
    assert [item.title for item in found] == ["第九节 募集资金运用"]

    listing = list_section(sample_kb, DOC, found[0].section_no)

    assert listing.items[0] == listing.root
    assert listing.root.title == "第九节 募集资金运用"
    assert listing.root.span == f"{DOC}:1:2"  # the heading block on its page
    assert listing.truncated is False

    capped = list_section(sample_kb, DOC, found[0].section_no, max_items=1)

    assert len(capped.items) == 1
    assert capped.truncated is False  # the section has no children to truncate
    with pytest.raises(ValueError, match="no section 999"):
        list_section(sample_kb, DOC, 999)


def test_a_page_read_names_the_headings_above_it(outline_kb) -> None:
    # Page 3 carries the parent company's income statement; only the headings
    # of the two pages before it say so.
    headings = page_headings(outline_kb, DOC, 3)

    assert [heading["title"] for heading in headings] == [
        "（一）合并财务报表",
        "合并利润表",
        "（二）母公司财务报表",
        "资产负债表",
    ]
    assert [heading["title"] for heading in page_headings(outline_kb, DOC, 3, limit=2)] == ["（二）母公司财务报表", "资产负债表"]
    assert page_headings(outline_kb, DOC, 1)[0]["page_no"] == 1  # a page never borrows a later heading
    assert read_page(outline_kb, DOC, 3).context == headings


def test_find_section_reaches_a_chapter_the_index_does_not_hold(outline_kb) -> None:
    # Headings are not search hits: find_sections is how a chapter is located.
    assert search_doc(outline_kb, DOC, "利润表") == []

    found = find_sections(outline_kb, DOC, "利润表")

    assert [(item.section_no, item.title, item.page_no) for item in found] == [(4, "合并利润表", 1)]
    assert len(find_sections(outline_kb, DOC, "报表", limit=2)) == 2
    assert find_sections(outline_kb, DOC, "目 录") == []


def test_list_section_resolves_each_heading_to_a_quotable_block(outline_kb) -> None:
    root = find_sections(outline_kb, DOC, "财务会计信息")[0]
    listing = list_section(outline_kb, DOC, root.section_no)

    assert [(item.title, item.span) for item in listing.items] == [
        ("第九节 财务会计信息", f"{DOC}:1:0"),
        ("一、发行人最近三年主要财务报表", f"{DOC}:1:1"),
        ("（一）合并财务报表", f"{DOC}:1:2"),
        ("合并利润表", f"{DOC}:1:3"),
        ("（二）母公司财务报表", f"{DOC}:2:0"),
        ("资产负债表", f"{DOC}:2:1"),
    ]

"""The four reading tools: spans on everything, and the caps of D6 enforced."""

from __future__ import annotations

import pytest

from prospectus_qa.agent import (
    find_sections,
    list_section,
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


def test_read_page_carries_the_label_and_spans(sample_kb) -> None:
    slice_ = read_page(sample_kb, DOC, 1)

    assert slice_.printed_label == "1-1-1"
    assert slice_.next_block is None
    spans = [block["span"] for block in slice_.blocks]
    assert spans[2] == {"doc_id": DOC, "page_no": 1, "block_no": 2}
    assert slice_.blocks[2]["text"] == "第九节 募集资金运用"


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
    assert listing.truncated is False

    capped = list_section(sample_kb, DOC, found[0].section_no, max_items=1)

    assert len(capped.items) == 1
    assert capped.truncated is False  # the section has no children to truncate
    with pytest.raises(ValueError, match="no section 999"):
        list_section(sample_kb, DOC, 999)

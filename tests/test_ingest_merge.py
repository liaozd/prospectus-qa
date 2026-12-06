"""Cross-page table merging: the flag is the signal, the rules are the check."""

from __future__ import annotations

from prospectus_qa.ingest import (
    BlockKind,
    LogicalTable,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
    ParsedTable,
    ParserInfo,
    RejectReason,
    boundary_split_candidates,
    merge_tables,
)


def table(rows: list[list[str]], *, continues_prev: bool = False, merged: bool = False) -> ParsedBlock:
    return ParsedBlock(
        kind=BlockKind.TABLE,
        text="| x |",
        table=ParsedTable(format="html", rows=rows, has_merged_cells=merged),
        continues_prev=continues_prev,
    )


def document(pages: list[list[ParsedBlock]]) -> ParsedDocument:
    return ParsedDocument(
        doc_id="d",
        source_file="d.PDF",
        parser=ParserInfo(name="mineru", version="4.3.0"),
        page_count=len(pages),
        pages=[ParsedPage(page_no=index + 1, blocks=blocks) for index, blocks in enumerate(pages)],
    )


def test_a_repeated_header_is_merged_and_dropped() -> None:
    doc = document(
        [
            [table([["项目", "金额（万元）"], ["募集资金", "93,869.10"]])],
            [table([["项目", "金额（万元）"], ["超出部分", "0.00"]], continues_prev=True)],
        ]
    )

    report = merge_tables(doc)

    assert report.rejected == []
    assert len(report.tables) == 1
    merged = report.tables[0]
    assert (merged.pages, merged.fragment_count, merged.dropped_repeated_headers) == ([1, 2], 2, 1)
    assert merged.rows == [["项目", "金额（万元）"], ["募集资金", "93,869.10"], ["超出部分", "0.00"]]
    assert merged.merged is True


def test_a_headerless_continuation_is_merged_as_it_is() -> None:
    doc = document(
        [
            [table([["发行人", "指", "苏州东微半导体股份有限公司"], ["东微有限", "指", "东微半导体前身"]])],
            [table([["高维", "指", "苏州工业园区高维企业管理合伙企业"]], continues_prev=True)],
        ]
    )

    report = merge_tables(doc)

    assert report.rejected == []
    assert report.tables[0].rows == [
        ["发行人", "指", "苏州东微半导体股份有限公司"],
        ["东微有限", "指", "东微半导体前身"],
        ["高维", "指", "苏州工业园区高维企业管理合伙企业"],
    ]
    assert (report.tables[0].dropped_repeated_headers, report.tables[0].merged) == (0, True)


def test_two_unrelated_tables_on_facing_pages_stay_separate() -> None:
    doc = document(
        [
            [table([["科目一", "数值一"]])],
            [table([["科目二", "数值二"]])],
        ]
    )

    report = merge_tables(doc)

    assert report.rejected == []
    assert [table.rows for table in report.tables] == [[["科目一", "数值一"]], [["科目二", "数值二"]]]
    assert all(not table.merged for table in report.tables)


def test_a_continuation_with_a_different_column_count_is_rejected() -> None:
    doc = document(
        [
            [table([["发行市盈率", "【】倍", "", ""]])],
            [table([["项目", "2021年", "2020年", "2019年", "2018年"]], continues_prev=True)],
        ]
    )

    report = merge_tables(doc)

    assert [table.merged for table in report.tables] == [False, False]
    assert len(report.rejected) == 1
    assert (report.rejected[0].reason, report.rejected[0].page_no) == (RejectReason.COLUMN_MISMATCH, 2)
    assert "4 columns, piece has 5" in report.rejected[0].detail


def test_a_row_the_page_break_cut_mid_cell_is_not_merged() -> None:
    # 东微 page 29: the remainder of the previous row's cell arrived as a first
    # row whose leading cells are empty.
    doc = document(
        [
            [table([["研发人员占比", "√是", "发行人研发人"]])],
            [table([["", "", "员占当年员工总数的比例分别为55.56%"]], continues_prev=True)],
        ]
    )

    report = merge_tables(doc)

    assert len(report.tables) == 2
    assert report.tables[0].pages == [1]
    assert [piece.reason for piece in report.rejected] == [RejectReason.MALFORMED_FIRST_ROW]


def test_a_piece_far_from_its_table_is_not_merged() -> None:
    doc = document(
        [
            [table([["项目", "数值"]])],
            [],
            [],
            [table([["项目", "数值"], ["另一行", "另值"]], continues_prev=True)],
        ]
    )

    report = merge_tables(doc)

    assert [piece.reason for piece in report.rejected] == [RejectReason.NOT_ADJACENT]
    assert report.tables[0].pages == [1]
    assert report.tables[1].pages == [4]


def test_a_continuation_without_a_table_before_it_is_rejected() -> None:
    doc = document([[table([["孤行", "无前表"]], continues_prev=True)]])

    report = merge_tables(doc)

    assert [piece.reason for piece in report.rejected] == [RejectReason.NO_PREVIOUS_TABLE]
    assert report.tables[0].rows == [["孤行", "无前表"]]


def test_a_rejected_piece_becomes_the_next_continuation_reference() -> None:
    # After a rejection the chain continues from the rejected piece, not from
    # the table two pages back.
    doc = document(
        [
            [table([["表头", "列二"]])],
            [table([["项目", "2021年", "2020年"]], continues_prev=True)],  # rejected: 2 vs 3 columns
            [table([["项目", "2021年", "2020年"], ["行", "1", "2"]], continues_prev=True)],  # merges into the rejected piece
        ]
    )

    report = merge_tables(doc)

    assert [table.merged for table in report.tables] == [False, True]
    assert report.tables[1].pages == [2, 3]
    assert report.tables[1].rows == [["项目", "2021年", "2020年"], ["行", "1", "2"]]
    assert [piece.reason for piece in report.rejected] == [RejectReason.COLUMN_MISMATCH]


def test_merged_cells_and_formats_are_carried_over() -> None:
    doc = document(
        [
            [table([["一、词汇", "", ""]], merged=True)],
            [
                ParsedBlock(
                    kind=BlockKind.TABLE,
                    text="| x |",
                    table=ParsedTable(format="markdown", rows=[["术语", "指", "释义"]]),
                    continues_prev=True,
                )
            ],
        ]
    )

    report = merge_tables(doc)

    merged = report.tables[0]
    assert (merged.format, merged.has_merged_cells) == ("html", True)


def test_an_empty_first_cell_alone_is_not_malformed() -> None:
    # A first row that is empty throughout is merged (it carries nothing), and
    # the check only fires when the row has content somewhere else.
    doc = document(
        [
            [table([["词", "释义"]])],
            [table([["", ""], ["术语", "解释"]], continues_prev=True)],
        ]
    )

    report = merge_tables(doc)

    assert report.rejected == []
    assert report.tables[0].rows == [["词", "释义"], ["", ""], ["术语", "解释"]]


def test_a_logical_table_is_a_pydantic_model_with_defaults() -> None:
    table = LogicalTable(table_no=1, pages=[3], rows=[["a"]], format="markdown")

    assert (table.fragment_count, table.dropped_repeated_headers, table.merged) == (1, 0, False)
    assert table.has_merged_cells is False


def prose(text: str) -> ParsedBlock:
    return ParsedBlock(kind=BlockKind.TEXT, text=text)


def test_a_table_on_a_chunk_start_after_a_table_page_is_counted() -> None:
    # Pages 1-3 are one chunk, 4-6 the next. The table on page 4 continues the one
    # on page 3, but the parse of chunk 2 cannot see page 3, so no flag was ever set.
    doc = document(
        [
            [prose("前言")],
            [table([["项目", "金额"], ["营业收入", "100"]])],
            [table([["项目", "金额"], ["净利润", "10"]])],
            [table([["项目", "金额"], ["总资产", "300"]])],
            [prose("之后是正文")],
            [table([["项目", "金额"], ["负债", "50"]])],
        ]
    )
    report = merge_tables(doc)

    assert boundary_split_candidates(doc, report, (4,)) == 1
    assert boundary_split_candidates(doc, report, []) == 0
    assert boundary_split_candidates(doc, report, [4, 4, 4]) == 1
    # A chunk start after prose is an ordinary table head, not a boundary artifact.
    assert boundary_split_candidates(doc, report, (6,)) == 0
    # Page 2's table follows prose on page 1, so it is a real head too.
    assert boundary_split_candidates(doc, report, (2,)) == 0

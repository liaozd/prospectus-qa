"""Table text as MinerU renders it, in either of its two formats, becomes a grid of cells."""

from __future__ import annotations

from prospectus_qa.ingest import cells_from_html, cells_from_markdown, parse_table


def test_markdown_table_drops_the_separator_row() -> None:
    content = (
        "| 项目 | 2021年 | 2020年 |\n| --- | --- | --- |\n"
        "| 营业收入 | 42,035.57 | 30,374.73 |\n| 净利润 | 4,981.12 | 2,437.27 |"
    )

    assert cells_from_markdown(content) == [
        ["项目", "2021年", "2020年"],
        ["营业收入", "42,035.57", "30,374.73"],
        ["净利润", "4,981.12", "2,437.27"],
    ]


def test_dash_placeholders_in_data_rows_are_kept() -> None:
    content = "| 姓名 | 职务 | 持股数 |\n| --- | --- | --- |\n| 王某 | 董事 | - |\n| - | 监事 | --- |"

    rows = cells_from_markdown(content)

    # The separator row is gone, so the data rows start at index 1.
    assert rows == [
        ["姓名", "职务", "持股数"],
        ["王某", "董事", "-"],
        ["-", "监事", "---"],
    ]


def test_short_rows_are_padded_to_the_widest_row() -> None:
    assert cells_from_markdown("| a | b | c |\n| --- | --- | --- |\n| 1 |") == [
        ["a", "b", "c"],
        ["1", "", ""],
    ]


def test_escaped_pipe_stays_inside_its_cell() -> None:
    assert cells_from_markdown("| a | b \\| c |\n| --- | --- |") == [["a", "b | c"]]


def test_inline_tags_are_dropped_and_their_text_kept() -> None:
    content = (
        "| 租赁面积（m<sup>2</sup>） | 备注 |\n| --- | --- |\n"
        "| 金光杰<sup>1</sup> | 见<b>本节</b> |"
    )

    assert cells_from_markdown(content)[1:] == [["金光杰1", "见本节"]]
    assert cells_from_markdown(content)[0] == ["租赁面积（m2）", "备注"]


def test_markdown_emphasis_is_left_as_written() -> None:
    # `*` is ordinary text in financial tables (footnote markers, multiplication).
    assert cells_from_markdown("| a* |\n| --- |") == [["a*"]]


def test_html_table_without_spans() -> None:
    content = "<table><tbody><tr><td>充电类别</td><td>充电能力</td></tr><tr><td>1级</td></tr></tbody></table>"

    assert cells_from_html(content) == ([["充电类别", "充电能力"], ["1级", ""]], False)


def test_colspan_leaves_the_covered_cells_empty() -> None:
    content = (
        '<table><tr><td colspan="3">一、一般词汇</td></tr>'
        "<tr><td>发行人</td><td>指</td><td>苏州东微</td></tr></table>"
    )

    assert cells_from_html(content) == ([["一、一般词汇", "", ""], ["发行人", "指", "苏州东微"]], True)


def test_rowspan_pushes_the_next_row_past_the_covered_cell() -> None:
    content = (
        '<table><tr><td rowspan="2">归属于母公司</td><td>营业收入</td><td>100</td></tr>'
        "<tr><td>净利润</td><td>20</td></tr></table>"
    )

    assert cells_from_html(content) == (
        [["归属于母公司", "营业收入", "100"], ["", "净利润", "20"]],
        True,
    )


def test_entities_line_breaks_and_inline_tags_in_cells() -> None:
    content = "<table><tr><td>a &lt; b</td><td>第一行<br>第二行</td><td><b>加粗</b> 文本</td></tr></table>"

    assert cells_from_html(content)[0] == [["a < b", "第一行 第二行", "加粗 文本"]]


def test_unclosed_cells_do_not_lose_text() -> None:
    assert cells_from_html("<table><tr><td>a<td>b<tr><td>c</table>") == ([["a", "b"], ["c", ""]], False)


def test_a_rowspan_on_the_last_row_does_not_add_empty_rows() -> None:
    assert cells_from_html('<table><tr><td rowspan="3">合计</td><td>1</td></tr></table>') == (
        [["合计", "1"]],
        True,
    )


def test_parse_table_recognises_the_format() -> None:
    assert parse_table("| a |\n| --- |").model_dump() == {
        "format": "markdown",
        "rows": [["a"]],
        "has_merged_cells": False,
    }
    assert parse_table("<table><tr><td>a</td></tr></table>").format == "html"

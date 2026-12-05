"""The section tree: levels read off the numbering, parents off the levels."""

from __future__ import annotations

import pytest

from prospectus_qa.ingest import (
    BlockKind,
    CanonicalBlock,
    CanonicalDocument,
    CanonicalPage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
    ParserInfo,
    TextRange,
    build_sections,
    level_of,
)


def titled_document(pages: list[list[tuple[str, str]]]) -> tuple[ParsedDocument, CanonicalDocument]:
    """Pages of ``(title, source_type)`` pairs; each title is one line of page text."""
    layouts, canonical = [], []
    for index, entries in enumerate(pages):
        text = ""
        canonical_blocks, layout_blocks = [], []
        for position, (title, source_type) in enumerate(entries):
            start = len(text)
            text += title + "\r\n"
            canonical_blocks.append(
                CanonicalBlock(
                    source=position,
                    kind=BlockKind.TITLE,
                    ranges=[TextRange(start=start, end=start + len(title))],
                    text=title,
                )
            )
            layout_blocks.append(ParsedBlock(kind=BlockKind.TITLE, text=title, source_type=source_type))
        canonical.append(
            CanonicalPage(page_no=index + 1, width_pt=595, height_pt=842, text=text, blocks=canonical_blocks)
        )
        layouts.append(ParsedPage(page_no=index + 1, blocks=layout_blocks))
    return (
        ParsedDocument(
            doc_id="d",
            source_file="d.PDF",
            parser=ParserInfo(name="mineru", version="4.3.0"),
            page_count=len(pages),
            pages=layouts,
        ),
        CanonicalDocument(
            doc_id="d", source_file="d.PDF", extractor="test", page_count=len(pages), pages=canonical
        ),
    )


@pytest.mark.parametrize(
    ("title", "level"),
    [
        ("第四节 风险因素", 1),
        ("第一节 释义", 1),
        ("一、技术风险", 2),
        ("十一、其他", 2),
        ("（一）新产品研发不及预期的风险", 3),
        ("(三)技术泄密的风险", 3),
        ("1、2018 年 5 月增资", 4),
        ("2. 本次发行的背景", 4),
        ("（1）整体变更为股份公司存在的不确定性", 5),
        ("1）工艺进步、器件结构改进所带来的影响", 5),
    ],
)
def test_numbered_titles_carry_five_levels(title: str, level: int) -> None:
    assert level_of(title) == level


@pytest.mark.parametrize("title", ["重大事项提示", "发行人声明", "目 录", "（三）历史沿革情况".replace("（三）", "")])
def test_titles_without_a_number_have_no_level_of_their_own(title: str) -> None:
    assert level_of(title) is None


def test_a_tree_is_built_from_numbered_titles() -> None:
    parsed, canonical = titled_document(
        [
            [("第四节 风险因素", "paragraph_title")],
            [("一、技术风险", "paragraph_title"), ("（一）新产品研发不及预期的风险", "paragraph_title")],
            [("（二）技术升级迭代的风险", "paragraph_title"), ("二、经营风险", "paragraph_title")],
        ]
    )

    tree = build_sections(parsed, canonical)

    assert [s.title for s in tree.roots()] == ["第四节 风险因素"]
    root = tree.sections[0]
    assert (root.level, root.page_no, root.parent) == (1, 1, None)
    children = tree.children(root.section_no)
    assert [child.title for child in children] == ["一、技术风险", "二、经营风险"]
    assert [(child.level, child.page_no, child.parent) for child in children] == [(2, 2, 1), (2, 3, 1)]
    grandchildren = tree.children(children[0].section_no)
    assert [child.title for child in grandchildren] == [
        "（一）新产品研发不及预期的风险",
        "（二）技术升级迭代的风险",
    ]
    assert tree.path(grandchildren[0].section_no)[0].title == "（一）新产品研发不及预期的风险"
    assert [s.title for s in tree.path(grandchildren[0].section_no)] == [
        "（一）新产品研发不及预期的风险",
        "一、技术风险",
        "第四节 风险因素",
    ]


def test_a_title_without_a_number_takes_the_level_of_the_one_before_it() -> None:
    parsed, canonical = titled_document(
        [
            [("重大事项提示", "paragraph_title")],
            [("一、特别风险提示", "paragraph_title"), ("发行人声明", "paragraph_title")],
        ]
    )

    tree = build_sections(parsed, canonical)

    front = tree.sections[0]
    assert (front.level, front.level_inferred, front.parent) == (1, True, None)
    statement = tree.sections[-1]
    assert (statement.level, statement.level_inferred, statement.page_no) == (2, True, 2)
    assert tree.inherited == [front.section_no, statement.section_no]


def test_toc_entries_and_cover_titles_do_not_become_sections() -> None:
    parsed, canonical = titled_document(
        [
            [("东微半导体招股意向书", "doc_title"), ("目 录", "paragraph_title")],
            [("第一节 释义", "paragraph_title")],
        ]
    )
    # A TOC page: its entries are a different kind of block, so the page
    # contributes the "目 录" heading only.
    canonical.pages[0].blocks.append(
        CanonicalBlock(source=None, kind=BlockKind.TOC_ENTRY, ranges=[TextRange(start=0, end=1)], text="")
    )

    tree = build_sections(parsed, canonical)

    assert [s.title for s in tree.sections] == ["目 录", "第一节 释义"]
    assert tree.sections[1].parent is None  # 目 录 carries no number, 第一节 restarts at level 1


def test_a_title_that_never_reached_the_text_layer_is_skipped() -> None:
    parsed, canonical = titled_document([[("第一节 释义", "paragraph_title")], []])
    # A scanned page: the parser saw a title, but the text layer holds nothing.
    parsed.pages[1].blocks.append(ParsedBlock(kind=BlockKind.TITLE, text="第二节 概览", source_type="paragraph_title"))
    canonical.pages[1].blocks.append(
        CanonicalBlock(source=0, kind=BlockKind.TITLE, ranges=[], text="")
    )

    tree = build_sections(parsed, canonical)

    assert [s.title for s in tree.sections] == ["第一节 释义"]


def test_find_and_children_on_an_empty_tree() -> None:
    parsed, canonical = titled_document([[]])

    tree = build_sections(parsed, canonical)

    assert tree.sections == []
    assert tree.roots() == []
    assert tree.find("风险因素") == []
    assert tree.inherited == []

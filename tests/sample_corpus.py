"""The small sample document the knowledge base tests share."""

from __future__ import annotations

from prospectus_qa.ingest import (
    BlockKind,
    CanonicalBlock,
    CanonicalDocument,
    CanonicalPage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
    ParsedTable,
    ParserInfo,
    TextRange,
)


def line_block(text: str, line: str, source: int | None, kind: BlockKind) -> CanonicalBlock:
    start = text.index(line)
    return CanonicalBlock(source=source, kind=kind, ranges=[TextRange(start=start, end=start + len(line))], text=line)


def outline_document() -> tuple[ParsedDocument, CanonicalDocument]:
    """A three-page document shaped like the financial statements of a prospectus.

    The parent company's income statement sits on page 3, two pages after the
    heading that says it is the parent company's — and nothing on page 3 itself
    does. That is the case a page's headings exist for.
    """
    pages: list[list[tuple[BlockKind, str]]] = [
        [
            (BlockKind.TITLE, "第九节 财务会计信息"),
            (BlockKind.TITLE, "一、发行人最近三年主要财务报表"),
            (BlockKind.TITLE, "（一）合并财务报表"),
            (BlockKind.TITLE, "合并利润表"),
            (BlockKind.TEXT, "营业收入 48,902.67 36,708.74 18,083.26"),
        ],
        [
            (BlockKind.TITLE, "（二）母公司财务报表"),
            (BlockKind.TITLE, "资产负债表"),
            (BlockKind.TEXT, "资产总计 100.00 90.00"),
        ],
        [(BlockKind.TEXT, "营业收入 422,334,503.58 367,087,371.75 180,832,631.58")],
    ]
    parsed_pages, canonical_pages = [], []
    for index, blocks in enumerate(pages):
        page_no, text = index + 1, ""
        layout: list[ParsedBlock] = []
        canonical: list[CanonicalBlock] = []
        for position, (kind, line) in enumerate(blocks):
            start = len(text)
            text += line + "\r\n"
            layout.append(ParsedBlock(kind=kind, text=line, source_type="paragraph_title" if kind is BlockKind.TITLE else "paragraph"))
            canonical.append(
                CanonicalBlock(source=position, kind=kind, ranges=[TextRange(start=start, end=start + len(line))], text=line)
            )
        parsed_pages.append(ParsedPage(page_no=page_no, blocks=layout))
        canonical_pages.append(
            CanonicalPage(page_no=page_no, width_pt=595, height_pt=842, text=text, blocks=canonical)
        )
    return (
        ParsedDocument(
            doc_id="d", source_file="outline.PDF", parser=ParserInfo(name="mineru", version="4.3.0"),
            page_count=len(pages), pages=parsed_pages,
        ),
        CanonicalDocument(
            doc_id="d", source_file="outline.PDF", extractor="test", page_count=len(pages), pages=canonical_pages
        ),
    )


def sample_documents() -> tuple[ParsedDocument, CanonicalDocument]:
    """A two-page document: a section with a cross-page table and body text.

    Page 2 is scanned: its page number has no text-layer ranges, so its label
    falls back to the parser's own text.
    """
    page1_text = "1-1-1\r\n苏州东微半导体股份有限公司 招股意向书\r\n第九节 募集资金运用\r\n项目 金额\r\n募集资"
    page2_text = "1-1-2\r\n项目 金额\r\n募集资金投向超级结与屏蔽栅功率器件产品升级及产业化项目。"
    parsed_pages = [
        ParsedPage(
            page_no=1,
            blocks=[
                ParsedBlock(kind=BlockKind.PAGE_NUMBER, text="1-1-1", bbox=None),
                ParsedBlock(kind=BlockKind.HEADER, text="苏州东微半导体股份有限公司 招股意向书"),
                ParsedBlock(kind=BlockKind.TITLE, text="第九节 募集资金运用", source_type="paragraph_title"),
                ParsedBlock(kind=BlockKind.TABLE, text="| 项目 | 金额 |", source_type="table", table=ParsedTable(
                    format="html", rows=[["项目", "金额（万元）"], ["募集资金", "93,869.10"]]
                )),
            ],
        ),
        ParsedPage(
            page_no=2,
            blocks=[
                ParsedBlock(kind=BlockKind.PAGE_NUMBER, text="1-1-2", bbox=None),
                ParsedBlock(kind=BlockKind.TABLE, text="| 项目 | 金额 |", source_type="table", continues_prev=True,
                            table=ParsedTable(format="html", rows=[["项目", "金额（万元）"], ["补充流动资金", "10,000.00"]])),
                ParsedBlock(kind=BlockKind.TEXT, text="募集资金投向超级结与屏蔽栅功率器件产品升级及产业化项目。"),
            ],
        ),
    ]
    parsed = ParsedDocument(
        doc_id="d", source_file="d.PDF", parser=ParserInfo(name="mineru", version="4.3.0"),
        page_count=2, pages=parsed_pages,
    )
    canonical = CanonicalDocument(
        doc_id="d", source_file="d.PDF", extractor="test", page_count=2,
        pages=[
            CanonicalPage(
                page_no=1, width_pt=595, height_pt=842, scanned=False, text=page1_text,
                blocks=[
                    line_block(page1_text, "1-1-1", 0, BlockKind.PAGE_NUMBER),
                    line_block(page1_text, "苏州东微半导体股份有限公司 招股意向书", 1, BlockKind.HEADER),
                    line_block(page1_text, "第九节 募集资金运用", 2, BlockKind.TITLE),
                    line_block(page1_text, "项目 金额", 3, BlockKind.TABLE),
                    line_block(page1_text, "募集资", None, BlockKind.TEXT),
                ],
            ),
            CanonicalPage(
                page_no=2, width_pt=595, height_pt=842, scanned=True, text=page2_text,
                blocks=[
                    CanonicalBlock(source=0, kind=BlockKind.PAGE_NUMBER, ranges=[], text=""),
                    line_block(page2_text, "项目 金额", 1, BlockKind.TABLE),
                    line_block(page2_text, "募集资金投向超级结与屏蔽栅功率器件产品升级及产业化项目。", 2, BlockKind.TEXT),
                ],
            ),
        ],
    )
    return parsed, canonical

"""The knowledge base: what lands in SQLite, and what can be read back."""

from __future__ import annotations

import concurrent.futures
import json
import threading
from pathlib import Path

import pytest
from sample_corpus import sample_documents

from prospectus_qa.ingest import (
    CanonicalDocument,
    ParsedDocument,
    RegistryEntry,
    build_sections,
    label_pages,
    merge_tables,
)
from prospectus_qa.storage import KnowledgeBase


@pytest.fixture
def kb(tmp_path: Path) -> KnowledgeBase:
    parsed, canonical = sample_documents()
    labels = label_pages(parsed, canonical)
    base = KnowledgeBase(tmp_path / "kb.sqlite")
    base.replace_document(
        parsed, canonical, labels, merge_tables(parsed), build_sections(parsed, canonical),
        RegistryEntry(doc_id="d", source_file="d.PDF", issuer_full="苏州东微半导体股份有限公司", issuer_short="东微", doc_type="招股意向书"),
    )
    yield base
    base.close()


def test_row_counts_match_the_inputs(kb: KnowledgeBase) -> None:
    counts = kb.counts()

    assert counts == {"docs": 1, "pages": 2, "blocks": 8, "tables": 1, "table_rows": 3, "sections": 1, "chunks": 2}
    assert kb.document_ids() == ["d"]


def test_stats_match_the_rows(kb: KnowledgeBase, tmp_path: Path) -> None:
    parsed, canonical = sample_documents()
    stats = kb.replace_document(
        parsed, canonical, label_pages(parsed, canonical), merge_tables(parsed), build_sections(parsed, canonical)
    )

    assert stats.doc_id == "d"
    assert (stats.pages, stats.blocks) == (2, 8)
    assert (stats.logical_tables, stats.merged_tables, stats.table_rows) == (1, 1, 3)
    assert (stats.sections, stats.scanned_pages, stats.labelled_pages) == (1, 1, 2)
    assert stats.text_chunks == kb.counts()["chunks"]
    assert kb.document_ids() == ["d"]  # replaced, not duplicated
    assert len(kb.search_chunks("投向超级结")) == 1  # the replaced document's stale index rows are gone


def test_pages_carry_the_printed_label_and_the_scanned_flag(kb: KnowledgeBase) -> None:
    rows = kb.connection.execute(
        "SELECT page_no, printed_label, label_source, scanned FROM pages ORDER BY page_no"
    ).fetchall()

    assert rows == [(1, "1-1-1", "page_number_block", 0), (2, "1-1-2", "parser_text", 1)]


def test_a_block_row_is_identified_by_its_span(kb: KnowledgeBase) -> None:
    row = kb.connection.execute(
        "SELECT kind, source_type, text, ranges, parser_verbatim FROM blocks WHERE page_no = 1 AND block_no = 2"
    ).fetchone()

    kind, source_type, text, ranges, _verbatim = row
    assert (kind, source_type) == ("title", "paragraph_title")
    assert text == "第九节 募集资金运用"
    assert json.loads(ranges) == [[28, 38]]


def test_the_table_head_links_to_its_logical_table_and_a_merged_piece_does_not(kb: KnowledgeBase) -> None:
    rows = kb.connection.execute(
        "SELECT page_no, block_no, table_no FROM blocks WHERE kind = 'table' ORDER BY page_no"
    ).fetchall()

    assert rows == [(1, 3, 1), (2, 1, None)]  # the merged continuation is reachable through the logical table only

    table = kb.connection.execute(
        "SELECT pages, fragment_count, dropped_repeated_headers, row_count FROM tables"
    ).fetchone()
    assert table == (json.dumps([1, 2]), 2, 1, 3)
    cells = [
        json.loads(row[0])
        for row in kb.connection.execute("SELECT cells FROM table_rows ORDER BY row_no")
    ]
    assert cells[0] == ["项目", "金额（万元）"]  # the repeated header produced no data row
    assert cells[-1] == ["补充流动资金", "10,000.00"]


def test_text_chunks_carry_their_section_and_exclude_non_text(kb: KnowledgeBase) -> None:
    rows = kb.connection.execute(
        "SELECT page_no, block_no, section_no, text FROM chunks ORDER BY chunk_id"
    ).fetchall()

    assert len(rows) == 2
    assert rows[0] == (1, 4, 1, "募集资")  # the unclaimed note under the table is kept
    assert rows[1][0] == 2 and rows[1][2] == 1
    header_chunks = kb.connection.execute("SELECT count(*) FROM chunks WHERE text LIKE '苏州东微%'").fetchone()[0]
    assert header_chunks == 0  # headers exist as blocks but never become chunks


def test_the_fts_index_finds_a_chinese_substring_even_across_a_line_break(kb: KnowledgeBase) -> None:
    hits = kb.search_chunks("投向超级结")

    assert len(hits) == 1
    doc_id, page_no, block_no, text = hits[0]
    assert (doc_id, page_no, block_no) == ("d", 2, 2)
    assert "超级结与屏蔽栅" in text
    # The indexed text is normalized, so a term the page breaks across lines is found.
    assert kb.search_chunks("募集资金投向超级结")[0][3] == text
    assert kb.search_chunks("不存在的字串XYZ") == []


def test_a_short_query_is_answered_by_a_scan(kb: KnowledgeBase) -> None:
    # Two characters cannot form a trigram, so the index has nothing to match
    # them against; the document's normalized chunks are scanned instead.
    hits = kb.search_chunks("投向")

    assert [(doc_id, page_no, block_no) for doc_id, page_no, block_no, _text in hits] == [("d", 2, 2)]
    assert kb.search_chunks("投向", doc_id="d") == hits
    assert kb.search_chunks("不存在的字串XY") == []
    assert kb.search_chunks("") == []
    assert kb.search_chunks("  \r\n") == []


def test_threads_do_not_share_one_connection(kb: KnowledgeBase) -> None:
    # The QA tools run a model's batch of parallel tool calls in several threads
    # at once. On one shared connection that raised "bad parameter or other API
    # misuse" or silently returned no rows; every thread now has its own.
    workers, rounds = 8, 25
    barrier = threading.Barrier(workers)

    def hammer(_worker: int) -> list[int]:
        counts = []
        for _round in range(rounds):
            barrier.wait()  # every thread issues the same query at the same moment
            counts.append(len(kb.search_chunks("募集资金投向超级结")))
        return counts

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(hammer, range(workers)))

    assert results == [[1] * rounds] * workers


def test_close_reaches_the_connections_of_every_thread(tmp_path: Path) -> None:
    base = KnowledgeBase(tmp_path / "threads.sqlite")
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(base.counts).result()["docs"] == 0  # a worker opens a connection of its own

    base.close()

    with pytest.raises(RuntimeError, match="closed"):
        base.counts()
    with pytest.raises(RuntimeError, match="closed"), concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(base.counts).result()


def test_a_second_document_appends_and_chunk_ids_continue(kb: KnowledgeBase) -> None:
    parsed, canonical = sample_documents()
    other = ParsedDocument(
        doc_id="e", source_file="e.PDF", parser=parsed.parser, page_count=parsed.page_count, pages=parsed.pages
    )
    other_canonical = CanonicalDocument(
        doc_id="e", source_file="e.PDF", extractor="test", page_count=canonical.page_count, pages=canonical.pages
    )

    kb.replace_document(
        other, other_canonical, label_pages(parsed, canonical), merge_tables(parsed), build_sections(parsed, canonical)
    )

    assert sorted(kb.document_ids()) == ["d", "e"]
    assert kb.counts()["chunks"] == 4


def test_inputs_from_different_documents_are_refused(kb: KnowledgeBase, tmp_path: Path) -> None:
    parsed, canonical = sample_documents()
    other = CanonicalDocument(
        doc_id="other", source_file=canonical.source_file, extractor="test", page_count=canonical.page_count,
        pages=canonical.pages,
    )

    with pytest.raises(ValueError, match="disagree on doc_id"):
        kb.replace_document(parsed, other, label_pages(parsed, canonical), merge_tables(parsed), build_sections(parsed, canonical))


def test_label_count_must_match_the_pages(kb: KnowledgeBase, tmp_path: Path) -> None:
    parsed, canonical = sample_documents()

    with pytest.raises(ValueError, match="labels for"):
        kb.replace_document(parsed, canonical, [], merge_tables(parsed), build_sections(parsed, canonical))


def test_rebuilding_the_same_inputs_yields_the_same_content(tmp_path: Path) -> None:
    parsed, canonical = sample_documents()

    def dump(base: KnowledgeBase) -> list[tuple]:
        tables = ("docs", "pages", "blocks", "tables", "table_rows", "sections", "chunks")
        return [
            row
            for name in tables
            for row in base.connection.execute(f"SELECT * FROM {name}")
        ]

    first = KnowledgeBase(tmp_path / "a.sqlite")
    second = KnowledgeBase(tmp_path / "b.sqlite")
    for base in (first, second):
        base.replace_document(
            parsed, canonical, label_pages(parsed, canonical), merge_tables(parsed), build_sections(parsed, canonical)
        )

    assert dump(first) == dump(second)
    first.close()
    second.close()

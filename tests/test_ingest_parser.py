"""The MinerU adapter: what it asks the parser for, and how it reads the answer."""

from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest
from make_pdf import make_pdf

from prospectus_qa.ingest import BLOCK_KINDS, BlockKind, MineruParser, ParsedDocument, ParseError
from prospectus_qa.ingest import parser as parser_module
from prospectus_qa.ingest.parser import STRUCTURED_CONTENT, page_ranges


def structured_content(pages: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    page_count = overrides.pop("page_count", len(pages))
    raw: dict[str, Any] = {
        "pages": pages,
        "metadata": {
            "producer": {"name": "mineru", "version": "4.3.0"},
            "document": {"languages": ["zh-CN"], "page_count": page_count},
        },
        "extensions": {
            "mineru": {"tier": "basic", "parse_mode": "txt"},
            "docvortex_layout": {
                "version": 1,
                "pages": [
                    {"page_idx": index, "width_pt": 595, "height_pt": 842} for index in range(page_count)
                ],
            },
        },
        "is_full_document": True,
    }
    return {**raw, **overrides}


def write_zip(tmp_path: Path, raw: dict[str, Any]) -> Path:
    zip_path = tmp_path / "work" / "doc" / "doc.zip"
    zip_path.parent.mkdir(parents=True)
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("structured_content.json", json.dumps(raw, ensure_ascii=False))
        archive.writestr("markdown.md", "# not read by the adapter")
    return zip_path


def convert(tmp_path: Path, raw: dict[str, Any]) -> ParsedDocument:
    """The contract MinerU output converts to; the dropped blocks a parse leaves out are read off
    ``from_zip`` directly."""
    return MineruParser().from_zip(
        write_zip(tmp_path, raw), doc_id="doc", source_file="doc.PDF"
    ).document


class FakeMineruKit:
    """``subprocess.run`` replaced by the child MinerU would be: records the page ranges and writes their zips."""

    def __init__(self, total_pages: int, *, time_out_on_all: bool = False) -> None:
        self.total_pages = total_pages
        self.time_out_on_all = time_out_on_all
        self.ranges: list[str] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> Any:
        pages = argv[argv.index("--pages") + 1]
        out_dir = Path(argv[argv.index("--output") + 1])
        stem = Path(argv[argv.index("parse") + 1]).stem
        if self.time_out_on_all and pages == "all":
            raise subprocess.TimeoutExpired(argv, 3600, output="reading page 213 of 330\nstill working")
        self.ranges.append(pages)
        indexes = _indexes(pages, self.total_pages)
        raw = structured_content(
            [
                {
                    "page_idx": index,
                    "blocks": [{"type": "text", "bbox": [0.1, 0.1, 0.9, 0.2], "content": f"page {index + 1}"}],
                }
                for index in indexes
            ],
            page_count=self.total_pages,
        )
        raw["is_full_document"] = pages == "all"
        out_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_dir / f"{stem}.zip", "w") as archive:
            archive.writestr(STRUCTURED_CONTENT, json.dumps(raw))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr=None)


def _indexes(pages: str, total: int) -> list[int]:
    if pages == "all":
        return list(range(total))
    first, _, last = pages.partition("-")
    low, high = int(first), int(last or first)
    return list(range(low - 1, min(high, total)))


@pytest.fixture
def five_page_pdf(tmp_path: Path) -> Path:
    return make_pdf(
        tmp_path / "doc.PDF",
        [(200, 100, 0, [(10, 70, f"line {number}")]) for number in range(5)],
    )


def test_chunked_parse_asks_for_page_ranges_and_caches_each_one(tmp_path, monkeypatch, five_page_pdf) -> None:
    kit = FakeMineruKit(5)
    monkeypatch.setattr(parser_module.subprocess, "run", kit)
    monkeypatch.setattr(parser_module.shutil, "which", lambda _: "/bin/mineru-kit")
    work = tmp_path / "work"

    result = MineruParser(chunk_pages=2).parse_chunks(five_page_pdf, work_dir=work)

    assert kit.ranges == ["1-2", "3-4", "5-5"]
    assert result.document.page_count == 5
    assert [page.page_no for page in result.document.pages] == [1, 2, 3, 4, 5]
    assert [page.blocks[0].text for page in result.document.pages] == [f"page {n}" for n in range(1, 6)]
    assert (result.source, result.chunks) == ("chunks", 3)
    assert result.boundaries == (3, 5)  # each range's first page is where a table can be cut
    assert (work / "doc" / "chunks" / "1-2" / "doc.zip").is_file()

    kit.ranges.clear()
    again = MineruParser(chunk_pages=2).parse_chunks(five_page_pdf, work_dir=work)
    assert kit.ranges == []  # a finished chunk is never parsed twice
    assert again.document.page_count == 5
    assert again.boundaries == (3, 5)


def test_a_chunk_only_run_skips_the_whole_document_attempt(tmp_path, monkeypatch, five_page_pdf) -> None:
    kit = FakeMineruKit(5)
    monkeypatch.setattr(parser_module.subprocess, "run", kit)
    monkeypatch.setattr(parser_module.shutil, "which", lambda _: "/bin/mineru-kit")

    result = MineruParser(chunk_pages=2, chunk_first=True).parse(five_page_pdf, work_dir=tmp_path / "work")

    assert kit.ranges == ["1-2", "3-4", "5-5"]
    assert result.source == "chunks"


def test_a_whole_document_parse_has_no_chunk_boundaries(tmp_path, monkeypatch, five_page_pdf) -> None:
    kit = FakeMineruKit(5)
    monkeypatch.setattr(parser_module.subprocess, "run", kit)
    monkeypatch.setattr(parser_module.shutil, "which", lambda _: "/bin/mineru-kit")

    result = MineruParser(chunk_pages=2).parse(five_page_pdf, work_dir=tmp_path / "work")

    assert kit.ranges == ["all"]
    assert (result.source, result.chunks, result.boundaries) == ("full", 1, ())


def test_chunks_assemble_by_absolute_page_number(tmp_path: Path) -> None:
    first = tmp_path / "1-2.zip"
    second = tmp_path / "3-4.zip"
    _write(tmp_path, first, [0, 1], total=4)
    _write(tmp_path, second, [2, 3], total=4)

    result = MineruParser().assemble_chunks(
        [first, second], doc_id="doc", source_file="doc.PDF", page_count=4
    )

    assert [page.page_no for page in result.document.pages] == [1, 2, 3, 4]
    assert [page.blocks[0].text for page in result.document.pages] == ["page 1", "page 2", "page 3", "page 4"]
    assert result.chunks == 2


def test_chunks_that_disagree_are_refused(tmp_path: Path) -> None:
    short = tmp_path / "short.zip"
    _write(tmp_path, short, [0], total=9)
    overlap = tmp_path / "overlap.zip"
    _write(tmp_path, overlap, [0], total=9)
    other_tier = tmp_path / "tier.zip"
    _write(tmp_path, other_tier, [1], total=9, tier="standard")
    not_mineu = tmp_path / "other.zip"
    _write(tmp_path, not_mineu, [1], total=9, producer="docling")
    missing = tmp_path / "missing.zip"
    _write(tmp_path, missing, [0], total=2)

    with pytest.raises(ParseError, match="reports 9 pages, the PDF has 4"):
        MineruParser().assemble_chunks([short], doc_id="doc", source_file="doc.PDF", page_count=4)
    with pytest.raises(ParseError, match="more than one chunk"):
        MineruParser().assemble_chunks([short, overlap], doc_id="doc", source_file="doc.PDF", page_count=9)
    with pytest.raises(ParseError, match=r"tier='standard'"):
        MineruParser().assemble_chunks([other_tier], doc_id="doc", source_file="doc.PDF", page_count=9)
    with pytest.raises(ParseError, match="not MinerU output"):
        MineruParser().assemble_chunks([not_mineu], doc_id="doc", source_file="doc.PDF", page_count=9)
    # A page no chunk reported stays an empty page, as a blank page does in a whole parse.
    hole = MineruParser().assemble_chunks([missing], doc_id="doc", source_file="doc.PDF", page_count=2)
    assert [len(page.blocks) for page in hole.document.pages] == [1, 0]


def _write(
    tmp_path: Path, path: Path, indexes: list[int], *, total: int, tier: str = "basic", producer: str = "mineru"
) -> None:
    raw = structured_content(
        [
            {
                "page_idx": index,
                "blocks": [{"type": "text", "bbox": [0.1, 0.1, 0.9, 0.2], "content": f"page {index + 1}"}],
            }
            for index in indexes
        ],
        page_count=total,
    )
    raw["is_full_document"] = False
    raw["extensions"]["mineru"]["tier"] = tier
    raw["metadata"]["producer"]["name"] = producer
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(STRUCTURED_CONTENT, json.dumps(raw))


def test_a_timeout_falls_back_to_chunks_and_keeps_the_output(tmp_path, monkeypatch, five_page_pdf) -> None:
    kit = FakeMineruKit(5, time_out_on_all=True)
    monkeypatch.setattr(parser_module.subprocess, "run", kit)
    monkeypatch.setattr(parser_module.shutil, "which", lambda _: "/bin/mineru-kit")

    result = MineruParser(chunk_pages=2, timeout=3600.0).parse(five_page_pdf, work_dir=tmp_path / "work")

    assert kit.ranges == ["1-2", "3-4", "5-5"]
    assert result.source == "chunks" and result.chunks == 3
    assert "timed out after 3600s" in result.note
    assert "reading page 213" in result.note  # the child's own last words survive


def test_without_the_fallback_a_timeout_names_the_rerun_command(tmp_path, monkeypatch, five_page_pdf) -> None:
    kit = FakeMineruKit(5, time_out_on_all=True)
    monkeypatch.setattr(parser_module.subprocess, "run", kit)
    monkeypatch.setattr(parser_module.shutil, "which", lambda _: "/bin/mineru-kit")

    with pytest.raises(ParseError, match="retry in chunks") as raised:
        MineruParser(chunk_pages=2, chunk_on_timeout=False).parse(five_page_pdf, work_dir=tmp_path / "work")

    assert "--docs doc --chunk-pages 2" in str(raised.value)
    assert kit.ranges == []


def test_cached_chunks_are_assembled_without_calling_mineru(tmp_path, monkeypatch, five_page_pdf) -> None:
    kit = FakeMineruKit(5)
    monkeypatch.setattr(parser_module.subprocess, "run", kit)
    monkeypatch.setattr(parser_module.shutil, "which", lambda _: "/bin/mineru-kit")
    work = tmp_path / "work"
    MineruParser(chunk_pages=2, chunk_first=True).parse(five_page_pdf, work_dir=work)
    kit.ranges.clear()

    result = MineruParser(chunk_pages=2).parse(five_page_pdf, work_dir=work)

    assert kit.ranges == []  # no child process at all
    assert result.document.page_count == 5
    assert result.note == "assembled from cached page chunks"
    assert result.boundaries == (3, 5)


def test_page_ranges_cover_the_document_once(tmp_path: Path) -> None:
    assert page_ranges(5, 2) == [(1, 2), (3, 4), (5, 5)]
    assert page_ranges(4, 2) == [(1, 2), (3, 4)]
    assert page_ranges(0, 3) == []
    with pytest.raises(ValueError, match="at least one page"):
        page_ranges(3, 0)


def test_command_passes_every_setting_explicitly() -> None:
    parser = MineruParser("/opt/mineru/bin/mineru-kit", tier="basic", ocr_mode="txt")

    command = parser.command("/opt/mineru/bin/mineru-kit", Path("a.PDF"), Path("out"))

    assert command == [
        "/opt/mineru/bin/mineru-kit",
        "parse",
        "a.PDF",
        "--output",
        "out",
        "--pages",
        "all",
        "--format",
        "zip",
        "--tier",
        "basic",
        "--ocr-mode",
        "txt",
    ]
    assert "--remote" not in command and "--remote-url" not in command


def test_environment_pins_what_would_otherwise_depend_on_the_machine() -> None:
    env = MineruParser().environment(
        {"PATH": "/usr/bin", "MINERU_MODEL_SOURCE": "huggingface", "MINERU_TELEMETRY_DISABLED": ""}
    )

    assert env["PATH"] == "/usr/bin"
    assert env["MINERU_MODEL_SOURCE"] == "modelscope"
    assert env["MINERU_TELEMETRY_DISABLED"] == "1"
    assert env["MINERU_UPDATE_CHECK_ENABLED"] == "false"
    assert env["MINERU_LLM_AIDED_FEATURES_TITLE_LEVELING"] == "false"
    assert env["MINERU_LLM_AIDED_FEATURES_CROSS_PAGE_TABLE_CELL_MERGE"] == "false"


def test_output_zip_sits_in_a_directory_of_its_own() -> None:
    assert MineruParser().output_zip(Path("a/b.PDF"), Path("work")) == Path("work/b/b.zip")


def test_from_zip_maps_blocks_pages_and_settings(tmp_path: Path) -> None:
    pages = [
        {
            "page_idx": 0,
            "blocks": [
                {
                    "type": "paragraph_title",
                    "bbox": [0.2, 0.1, 0.8, 0.15],
                    "level": 2,
                    "content": "首次公开发行股票并在科创板上市招股意向书",
                },
                {
                    "type": "table",
                    "bbox": [0.1, 0.2, 0.9, 0.4],
                    "content": "| 发行股票类型 | 人民币普通股（A股） |\n| --- | --- |",
                    "captions": [],
                    "footnotes": ["注：placeholder"],
                    "image_source": "images/page_0_table_1.jpg",
                    "continues_prev": True,
                },
                {"type": "hologram", "bbox": [0.5, 0.5, 0.6, 0.6], "content": "unknown to the contract"},
                {"type": "text", "bbox": [0.1, 0.5, 0.9, 0.6], "content": "正文"},
            ],
        },
        {
            "page_idx": 1,
            "blocks": [{"type": "page_number", "bbox": [0.48, 0.93, 0.52, 0.94], "content": "1-1-1"}],
        },
    ]

    doc = convert(tmp_path, structured_content(pages))

    assert doc.page_count == 2
    assert [page.page_no for page in doc.pages] == [1, 2]
    assert (doc.pages[0].width_pt, doc.pages[0].height_pt) == (595, 842)
    assert doc.parser.model_dump() == {
        "name": "mineru",
        "version": "4.3.0",
        "options": {"tier": "basic", "parse_mode": "txt"},
    }
    title, table, unknown, text = doc.pages[0].blocks
    assert title.kind is BlockKind.TITLE
    assert (title.level, title.bbox.x0, title.text) == (
        2,
        pytest.approx(0.2),
        "首次公开发行股票并在科创板上市招股意向书",
    )
    assert table.kind is BlockKind.TABLE
    assert table.table.rows == [["发行股票类型", "人民币普通股（A股）"]]
    assert (table.continues_prev, table.captions, table.footnotes) == (True, [], ["注：placeholder"])
    assert unknown.kind is BlockKind.OTHER
    assert (unknown.source_type, unknown.text) == ("hologram", "unknown to the contract")
    assert (text.continues_prev, text.level, text.table) == (False, None, None)
    assert doc.pages[1].blocks[0].kind is BlockKind.PAGE_NUMBER


def test_a_block_box_outside_the_page_is_projected_not_rejected(tmp_path: Path) -> None:
    pages = [
        {
            "page_idx": 0,
            "blocks": [
                {"type": "text", "bbox": [0.8, 0.1, 1.4, 0.3], "content": "past the edge"},
                {"type": "text", "bbox": [0.8, 0.0, 0.2, 0.5], "content": "corners the wrong way round"},
                {"type": "text", "bbox": [1.2, 0.1, 1.6, 0.4], "content": "wholly off the page"},
                {"type": "text", "content": "no box at all"},
            ],
        }
    ]

    doc = convert(tmp_path, structured_content(pages))

    past, inverted, outside, missing = doc.pages[0].blocks
    assert (past.bbox.x0, past.bbox.x1) == (pytest.approx(0.8), 1.0)
    assert (inverted.bbox.x0, inverted.bbox.x1) == (pytest.approx(0.2), pytest.approx(0.8))
    assert (outside.bbox, missing.bbox) == (None, None)
    assert [block.text for block in doc.pages[0].blocks] == [
        "past the edge",
        "corners the wrong way round",
        "wholly off the page",
        "no box at all",
    ]


def test_a_block_the_contract_cannot_hold_is_dropped_not_fatal(tmp_path: Path) -> None:
    pages = [
        {
            "page_idx": 0,
            "blocks": [
                {"type": "text", "bbox": [0.1, 0.1, 0.9, 0.2], "content": "before the bad one"},
                {"type": "paragraph_title", "level": "second", "content": "a level MinerU never numbers"},
                {"type": "text", "bbox": [0.1, 0.3, 0.9, 0.4], "content": "after the bad one"},
            ],
        }
    ]

    result = MineruParser().from_zip(
        write_zip(tmp_path, structured_content(pages)), doc_id="doc", source_file="doc.PDF"
    )

    assert [block.text for block in result.document.pages[0].blocks] == [
        "before the bad one",
        "after the bad one",
    ]
    assert [(drop.page_no, drop.source_type) for drop in result.dropped] == [(1, "paragraph_title")]
    assert "level" in result.dropped[0].reason


def test_a_page_left_out_by_the_parser_keeps_its_number(tmp_path: Path) -> None:
    pages = [
        {"page_idx": 0, "blocks": [{"type": "text", "content": "a"}]},
        {"page_idx": 2, "blocks": [{"type": "text", "content": "c"}]},
    ]

    doc = convert(tmp_path, structured_content(pages, page_count=3))

    assert [page.page_no for page in doc.pages] == [1, 2, 3]
    assert doc.pages[1].blocks == []


MINERU_PAGE_BLOCK_TYPES = {
    "text": BlockKind.TEXT,
    "list": BlockKind.TEXT,
    "ref_text": BlockKind.TEXT,
    "paragraph_title": BlockKind.TITLE,
    "doc_title": BlockKind.TITLE,
    "table": BlockKind.TABLE,
    "image": BlockKind.IMAGE,
    "chart": BlockKind.CHART,
    "code": BlockKind.OTHER,
    "equation": BlockKind.OTHER,
    "header": BlockKind.HEADER,
    "footer": BlockKind.FOOTER,
    "page_number": BlockKind.PAGE_NUMBER,
    "page_footnote": BlockKind.FOOTNOTE,
    "aside_text": BlockKind.FOOTNOTE,
    "index": BlockKind.TOC_ENTRY,
}
"""MinerU 4.3's ``PAGE_BLOCK_TYPES``, each with the contract kind it must map onto."""


def test_every_block_type_mineru_puts_on_a_page_has_a_known_kind(tmp_path: Path) -> None:
    assert BLOCK_KINDS == MINERU_PAGE_BLOCK_TYPES
    pages = [{"page_idx": 0, "blocks": [{"type": kind, "content": "x"} for kind in MINERU_PAGE_BLOCK_TYPES]}]

    doc = convert(tmp_path, structured_content(pages))

    assert [block.kind for block in doc.pages[0].blocks] == list(MINERU_PAGE_BLOCK_TYPES.values())


def test_a_block_type_mineru_adds_later_is_kept_as_other(tmp_path: Path) -> None:
    pages = [{"page_idx": 0, "blocks": [{"type": "hologram", "bbox": [0.5, 0.5, 0.6, 0.6], "content": "x"}]}]

    doc = convert(tmp_path, structured_content(pages))

    assert (doc.pages[0].blocks[0].kind, doc.pages[0].blocks[0].source_type) == (BlockKind.OTHER, "hologram")


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda raw: {**raw, "is_full_document": False}, "part of the document"),
        (
            lambda raw: {**raw, "metadata": {"producer": {"name": "docling", "version": "1.0"}}},
            "not MinerU output",
        ),
        (
            lambda raw: {**raw, "extensions": {**raw["extensions"], "mineru": {"tier": "standard"}}},
            r"parsed with tier='standard', asked for 'basic'",
        ),
        (
            lambda raw: {
                **raw,
                "pages": [{"page_idx": 0, "blocks": []}, {"page_idx": 2, "blocks": []}],
                "metadata": {"producer": {"name": "mineru"}, "document": {"page_count": 2}},
            },
            "bad or repeated page_idx 2",
        ),
    ],
)
def test_output_that_is_not_a_whole_well_formed_document_is_rejected(
    tmp_path: Path, mutate: Any, message: str
) -> None:
    with pytest.raises(ParseError, match=message):
        convert(tmp_path, mutate(structured_content([{"page_idx": 0, "blocks": []}])))


def test_unreadable_output_is_a_parse_error(tmp_path: Path) -> None:
    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"not a zip")
    empty = tmp_path / "empty.zip"
    zipfile.ZipFile(empty, "w").close()

    with pytest.raises(ParseError, match="cannot read MinerU output"):
        MineruParser().from_zip(broken, doc_id="doc", source_file="doc.PDF")
    with pytest.raises(ParseError, match="cannot read MinerU output"):
        MineruParser().from_zip(empty, doc_id="doc", source_file="doc.PDF")


def test_a_missing_executable_is_a_parse_error(tmp_path: Path) -> None:
    with pytest.raises(ParseError, match="MinerU executable not found"):
        MineruParser(str(tmp_path / "no-such-mineru-kit")).parse(tmp_path / "doc.PDF", work_dir=tmp_path)

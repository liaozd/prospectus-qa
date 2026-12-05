"""The MinerU adapter: what it asks the parser for, and how it reads the answer."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from prospectus_qa.ingest import BLOCK_KINDS, BlockKind, MineruParser, ParseError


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


def convert(tmp_path: Path, raw: dict[str, Any]) -> Any:
    return MineruParser().from_zip(
        write_zip(tmp_path, raw), doc_id="doc", source_file="doc.PDF"
    )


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
        (
            lambda raw: {
                **raw,
                "pages": [{"page_idx": 0, "blocks": [{"type": "text", "bbox": [0.8, 0, 0.2, 0.5]}]}],
            },
            "breaks the contract",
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

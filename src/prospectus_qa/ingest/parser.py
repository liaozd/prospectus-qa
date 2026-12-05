"""The ``Parser`` interface and the MinerU adapter.

MinerU runs as a separate process out of its own environment: mineru 4.3 pins
``openai<3`` while pydantic-ai needs ``openai>=3.50``, so the two cannot share
one. ``tools/mineru/`` holds that environment (``make mineru``) and nothing of
MinerU is imported here; the adapter reads the zip that ``mineru-kit parse``
writes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from .contract import (
    BBox,
    BlockKind,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
    ParserInfo,
)
from .tables import parse_table

STRUCTURED_CONTENT = "structured_content.json"
PRODUCER = "mineru"
ERROR_TAIL_LINES = 15

# Every block type MinerU 4.3 puts on a page (`PAGE_BLOCK_TYPES`), and the
# contract kind each maps onto. Code and equations do not occur in a prospectus
# and have no kind of their own; they keep their type name in ``source_type``.
BLOCK_KINDS: dict[str, BlockKind] = {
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

# Pinned in the child's environment rather than left to MinerU's defaults or to
# a configuration file on the machine: the source it downloads models from (the
# default probes huggingface.co and then persists the answer), usage telemetry
# (on by default), the version check (on by default in an interactive shell) and
# the two LLM-aided post-processing steps, which would send page text to a
# hosted model and make the output depend on it.
PINNED_ENV = {
    "MINERU_MODEL_SOURCE": "modelscope",
    "MINERU_TELEMETRY_DISABLED": "1",
    "MINERU_UPDATE_CHECK_ENABLED": "false",
    "MINERU_LLM_AIDED_FEATURES_TITLE_LEVELING": "false",
    "MINERU_LLM_AIDED_FEATURES_CROSS_PAGE_TABLE_CELL_MERGE": "false",
}


class ParseError(Exception):
    """A document could not be parsed into the contract."""


class Parser(Protocol):
    """Turns one PDF into the unified contract."""

    name: str

    def parse(self, pdf: Path, *, work_dir: Path) -> ParsedDocument: ...


def _section(raw: Any, *keys: str) -> dict[str, Any]:
    node: Any = raw
    for key in keys:
        node = node.get(key, {}) if isinstance(node, dict) else {}
    return node if isinstance(node, dict) else {}


class MineruParser:
    """``Parser`` backed by ``mineru-kit parse``.

    Every parse setting is passed explicitly because MinerU's defaults differ:
    without ``--tier`` it parses with the ``standard`` tier (a VLM), without
    ``--ocr-mode`` it decides per page whether to run OCR. Both are slower and
    produce a different layout. ``basic`` with ``--ocr-mode txt`` reads the text
    layer, which is what a born-digital prospectus has.
    """

    name = PRODUCER

    def __init__(
        self,
        executable: str | Path = "mineru-kit",
        *,
        tier: str = "basic",
        ocr_mode: str = "txt",
        model_source: str = "modelscope",
        timeout: float = 3600.0,
    ) -> None:
        self.executable = str(executable)
        self.tier = tier
        self.ocr_mode = ocr_mode
        self.model_source = model_source
        self.timeout = timeout

    def output_zip(self, pdf: Path, work_dir: Path) -> Path:
        """Where ``parse`` writes MinerU's zip for ``pdf`` under ``work_dir``."""
        pdf = Path(pdf)
        return Path(work_dir) / pdf.stem / f"{pdf.stem}.zip"

    def command(self, executable: str, pdf: Path, out_dir: Path) -> list[str]:
        return [
            executable,
            "parse",
            str(pdf),
            "--output",
            str(out_dir),
            "--pages",
            "all",
            "--format",
            "zip",
            "--tier",
            self.tier,
            "--ocr-mode",
            self.ocr_mode,
        ]

    def environment(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ if base is None else base)
        env.update(PINNED_ENV)
        env["MINERU_MODEL_SOURCE"] = self.model_source
        return env

    def parse(self, pdf: Path, *, work_dir: Path) -> ParsedDocument:
        pdf = Path(pdf)
        executable = shutil.which(self.executable)
        if executable is None:
            raise ParseError(
                f"MinerU executable not found: {self.executable!r}. "
                "Run `make mineru`, or point PROSPECTUS_QA_INGEST__MINERU_KIT at mineru-kit."
            )
        zip_path = self.output_zip(pdf, work_dir)
        out_dir = zip_path.parent
        out_dir.mkdir(parents=True, exist_ok=True)
        zip_path.unlink(missing_ok=True)
        try:
            run = subprocess.run(  # argv is built here, not from user input
                self.command(executable, pdf, out_dir),
                env=self.environment(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ParseError(f"MinerU timed out after {self.timeout:g}s on {pdf.name}") from exc
        if run.returncode != 0:
            tail = "\n".join(run.stdout.strip().splitlines()[-ERROR_TAIL_LINES:])
            raise ParseError(f"MinerU exited with status {run.returncode} on {pdf.name}:\n{tail}")
        if not zip_path.is_file():
            raise ParseError(f"MinerU wrote no zip for {pdf.name} at {zip_path}")
        return self.from_zip(zip_path, doc_id=pdf.stem, source_file=pdf.name)

    def from_zip(self, zip_path: Path, *, doc_id: str, source_file: str) -> ParsedDocument:
        """Convert a zip MinerU already wrote, so a finished parse is never repeated."""
        try:
            with zipfile.ZipFile(zip_path) as archive:
                raw = json.loads(archive.read(STRUCTURED_CONTENT))
        except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
            raise ParseError(f"cannot read MinerU output {zip_path}: {exc}") from exc
        return self.from_structured_content(raw, doc_id=doc_id, source_file=source_file)

    def from_structured_content(
        self, raw: Mapping[str, Any], *, doc_id: str, source_file: str
    ) -> ParsedDocument:
        producer = _section(raw, "metadata", "producer")
        if producer.get("name") != PRODUCER:
            raise ParseError(f"{source_file}: not MinerU output (producer {producer!r})")
        if raw.get("is_full_document") is not True:
            raise ParseError(f"{source_file}: MinerU returned part of the document, not all of it")

        reported = _section(raw, "extensions", "mineru")
        for key, requested in (("tier", self.tier), ("parse_mode", self.ocr_mode)):
            if key in reported and reported[key] != requested:
                raise ParseError(
                    f"{source_file}: parsed with {key}={reported[key]!r}, asked for {requested!r}"
                )

        page_count = _section(raw, "metadata", "document").get("page_count")
        raw_pages = raw.get("pages")
        if not isinstance(page_count, int) or page_count < 1 or not isinstance(raw_pages, list):
            raise ParseError(f"{source_file}: no page count or no pages in MinerU output")
        sizes = {
            page.get("page_idx"): page
            for page in _section(raw, "extensions", "docvortex_layout").get("pages", [])
        }
        # A blank page has no blocks and may be left out; every other page must be there.
        by_index: dict[int, dict[str, Any]] = {}
        for raw_page in raw_pages:
            index = raw_page.get("page_idx") if isinstance(raw_page, dict) else None
            if not isinstance(index, int) or not 0 <= index < page_count or index in by_index:
                raise ParseError(f"{source_file}: bad or repeated page_idx {index!r}")
            by_index[index] = raw_page

        try:
            pages = []
            for index in range(page_count):
                size = sizes.get(index, {})
                pages.append(
                    ParsedPage(
                        page_no=index + 1,
                        width_pt=size.get("width_pt"),
                        height_pt=size.get("height_pt"),
                        blocks=[
                            _block(block) for block in by_index.get(index, {}).get("blocks", [])
                        ],
                    )
                )
            return ParsedDocument(
                doc_id=doc_id,
                source_file=source_file,
                parser=ParserInfo(
                    name=PRODUCER,
                    version=str(producer.get("version", "")),
                    options={key: str(value) for key, value in reported.items()},
                ),
                page_count=page_count,
                pages=pages,
            )
        except ValidationError as exc:
            raise ParseError(f"{source_file}: MinerU output breaks the contract: {exc}") from exc


def _block(raw: Mapping[str, Any]) -> ParsedBlock:
    source_type = str(raw.get("type", ""))
    kind = BLOCK_KINDS.get(source_type, BlockKind.OTHER)
    text = str(raw.get("content", ""))
    bbox = raw.get("bbox")
    return ParsedBlock(
        kind=kind,
        source_type=source_type,
        text=text,
        bbox=BBox.from_list([float(side) for side in bbox]) if bbox else None,
        level=raw.get("level"),
        continues_prev=bool(raw.get("continues_prev", False)),
        captions=[str(caption) for caption in raw.get("captions", [])],
        footnotes=[str(note) for note in raw.get("footnotes", [])],
        table=parse_table(text) if kind is BlockKind.TABLE else None,
    )

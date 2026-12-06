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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

import pypdfium2 as pdfium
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
DEFAULT_CHUNK_PAGES = 120
"""Pages per MinerU run when a document is parsed in chunks.

Large enough that the per-run model start-up is amortized, small enough that a
200-page document fits in two runs and a stuck run only costs that many pages."""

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


@dataclass(frozen=True)
class DroppedBlock:
    """One layout block the parser reported that the contract cannot hold."""

    page_no: int
    source_type: str
    reason: str


@dataclass(frozen=True)
class ParseResult:
    """A parsed document and the blocks the parse left out to reach a valid contract.

    Dropping a block does not lose its text: the characters it sat on stay in the
    page's canonical text and surface as blocks of their own, citable and
    searchable, only without the parser's claim about what they are.
    """

    document: ParsedDocument
    dropped: tuple[DroppedBlock, ...] = ()
    source: str = "full"
    """How the parse was obtained: ``full``, or ``chunks`` when page ranges were stitched."""

    chunks: int = 1
    """How many page ranges were parsed to produce this document."""

    boundaries: tuple[int, ...] = ()
    """1-based pages where a chunk started, after the first — what a whole parse could have merged across."""

    note: str = ""
    """Why a document was not parsed whole, for the audit report."""


class ParseTimeout(ParseError):
    """MinerU ran out of time on one document."""


class Parser(Protocol):
    """Turns one PDF into the unified contract."""

    name: str

    def parse(self, pdf: Path, *, work_dir: Path) -> ParseResult:
        """Parse ``pdf``, reusing whatever ``work_dir`` already holds."""
        ...

    def from_zip(self, zip_path: Path, *, doc_id: str, source_file: str) -> ParseResult:
        """Rebuild the contract from a finished parse, so it is never repeated."""
        ...


def _section(raw: Any, *keys: str) -> dict[str, Any]:
    node: Any = raw
    for key in keys:
        node = node.get(key, {}) if isinstance(node, dict) else {}
    return node if isinstance(node, dict) else {}


def _tail(output: str | None) -> str:
    """The last lines of the child's output, which is all a timeout leaves to diagnose by."""
    return "\n".join((output or "").strip().splitlines()[-ERROR_TAIL_LINES:])


def page_ranges(page_count: int, chunk_pages: int) -> list[tuple[int, int]]:
    """The 1-based inclusive page ranges that cover a document in chunks."""
    if chunk_pages < 1:
        raise ValueError(f"a chunk needs at least one page, got {chunk_pages}")
    return [(start, min(start + chunk_pages - 1, page_count)) for start in range(1, page_count + 1, chunk_pages)]


def _boundaries(ranges: Sequence[tuple[int, int]]) -> tuple[int, ...]:
    """The 1-based pages where a range after the first starts."""
    return tuple(start for start, _ in ranges[1:])


def pdf_page_count(pdf: Path) -> int:
    """How many pages the PDF itself has, which is what the chunks must add up to."""
    try:
        document = pdfium.PdfDocument(str(pdf))
    except (pdfium.PdfiumError, OSError) as exc:
        raise ParseError(f"cannot open {Path(pdf).name}: {exc}") from exc
    try:
        return len(document)
    finally:
        document.close()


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
        chunk_pages: int = DEFAULT_CHUNK_PAGES,
        chunk_first: bool = False,
        chunk_on_timeout: bool = True,
    ) -> None:
        self.executable = str(executable)
        self.tier = tier
        self.ocr_mode = ocr_mode
        self.model_source = model_source
        self.timeout = timeout
        self.chunk_pages = chunk_pages
        """Pages per MinerU run when a document is parsed in chunks."""

        self.chunk_first = chunk_first
        """Parse in chunks right away, instead of only after a whole-document parse times out."""

        self.chunk_on_timeout = chunk_on_timeout
        """Fall back to chunks when a whole-document parse runs out of time."""

    def output_zip(self, pdf: Path, work_dir: Path) -> Path:
        """Where ``parse`` writes MinerU's zip for ``pdf`` under ``work_dir``."""
        pdf = Path(pdf)
        return Path(work_dir) / pdf.stem / f"{pdf.stem}.zip"

    def chunk_output_zip(self, pdf: Path, work_dir: Path, start: int, end: int) -> Path:
        """Where a chunked parse's zip for pages ``start`` to ``end`` lands.

        MinerU names its output after the PDF regardless of the page range, so each
        range needs a directory of its own or the chunks would overwrite one another.
        """
        pdf = Path(pdf)
        return Path(work_dir) / pdf.stem / "chunks" / f"{start}-{end}" / f"{pdf.stem}.zip"

    def rerun_command(self, pdf: Path, chunk_pages: int | None = None) -> str:
        """The ingestion command that retries ``pdf`` in page chunks."""
        size = chunk_pages or self.chunk_pages
        return f"uv run python -m prospectus_qa ingest run --docs {Path(pdf).stem} --chunk-pages {size}"

    def command(self, executable: str, pdf: Path, out_dir: Path, pages: str = "all") -> list[str]:
        return [
            executable,
            "parse",
            str(pdf),
            "--output",
            str(out_dir),
            "--pages",
            pages,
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

    def _executable(self) -> str:
        executable = shutil.which(self.executable)
        if executable is None:
            raise ParseError(
                f"MinerU executable not found: {self.executable!r}. "
                "Run `make mineru`, or point PROSPECTUS_QA_INGEST__MINERU_KIT at mineru-kit."
            )
        return executable

    def _run_to_zip(self, pdf: Path, out_dir: Path, executable: str, pages: str) -> Path:
        """Run ``mineru-kit parse`` for ``pages`` of ``pdf`` into ``out_dir`` and return its zip."""
        zip_path = out_dir / f"{pdf.stem}.zip"
        out_dir.mkdir(parents=True, exist_ok=True)
        zip_path.unlink(missing_ok=True)
        try:
            run = subprocess.run(  # argv is built here, not from user input
                self.command(executable, pdf, out_dir, pages=pages),
                env=self.environment(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ParseTimeout(
                f"MinerU timed out after {self.timeout:g}s on {pdf.name} parsing pages {pages}.\n{_tail(exc.output)}"
            ) from exc
        if run.returncode != 0:
            raise ParseError(f"MinerU exited with status {run.returncode} on {pdf.name}:\n{_tail(run.stdout)}")
        if not zip_path.is_file():
            raise ParseError(f"MinerU wrote no zip for {pdf.name} at {zip_path}")
        return zip_path

    def chunk_plan(
        self, pdf: Path, work_dir: Path, chunk_pages: int | None = None
    ) -> tuple[list[tuple[int, int]], list[Path], int]:
        """The page ranges to parse, the zip each one lands in, and the PDF's page count."""
        total = pdf_page_count(pdf)
        ranges = page_ranges(total, chunk_pages or self.chunk_pages)
        return ranges, [self.chunk_output_zip(pdf, work_dir, start, end) for start, end in ranges], total

    def parse(self, pdf: Path, *, work_dir: Path) -> ParseResult:
        """Parse one PDF, reusing whatever the work directory already holds."""
        pdf = Path(pdf)
        executable = self._executable()  # a missing MinerU is a configuration error, said first
        if self.chunk_first:
            return self.parse_chunks(pdf, work_dir=work_dir)
        ranges, zips, total = self.chunk_plan(pdf, work_dir)
        if zips and all(zip_path.is_file() for zip_path in zips):
            result = self.assemble_chunks(zips, doc_id=pdf.stem, source_file=pdf.name, page_count=total)
            return replace(
                result, note="assembled from cached page chunks", boundaries=_boundaries(ranges)
            )
        try:
            out_dir = self.output_zip(pdf, work_dir).parent
            zip_path = self._run_to_zip(pdf, out_dir, executable, "all")
        except ParseTimeout as exc:
            if not self.chunk_on_timeout:
                raise ParseError(f"{exc}\nretry in chunks: {self.rerun_command(pdf)}") from exc
            return self.parse_chunks(pdf, work_dir=work_dir, note=str(exc))
        return self.from_zip(zip_path, doc_id=pdf.stem, source_file=pdf.name)

    def parse_chunks(
        self, pdf: Path, *, work_dir: Path, chunk_pages: int | None = None, note: str = ""
    ) -> ParseResult:
        """Parse in page ranges, so a slow document makes progress that a rerun keeps."""
        pdf = Path(pdf)
        ranges, zips, total = self.chunk_plan(pdf, work_dir, chunk_pages)
        executable = self._executable()
        for (start, end), zip_path in zip(ranges, zips, strict=True):
            if not zip_path.is_file():
                self._run_to_zip(pdf, zip_path.parent, executable, pages=f"{start}-{end}")
        result = self.assemble_chunks(zips, doc_id=pdf.stem, source_file=pdf.name, page_count=total)
        return replace(result, note=note or result.note, boundaries=_boundaries(ranges))

    def assemble_chunks(
        self, zips: Sequence[Path], *, doc_id: str, source_file: str, page_count: int
    ) -> ParseResult:
        """One contract out of several partial parses of the same PDF.

        MinerU numbers pages absolutely even when it is shown a range, so this is a
        union: the ranges may not overlap and each must report the same page count
        as the PDF. A chunk that is not MinerU output, or was parsed with another
        tier, is refused rather than quietly mixed in.
        """
        if not zips:
            raise ParseError(f"{source_file}: no page chunks to assemble")
        pages: list[Any] = []
        sizes: list[Any] = []
        seen: set[int] = set()
        producer: dict[str, Any] = {}
        reported: dict[str, Any] = {}
        for zip_path in zips:
            raw = self._read_zip(zip_path, source_file)
            producer = _section(raw, "metadata", "producer")
            if producer.get("name") != PRODUCER:
                raise ParseError(f"{zip_path}: not MinerU output (producer {producer!r})")
            reported = _section(raw, "extensions", "mineru")
            for key, requested in (("tier", self.tier), ("parse_mode", self.ocr_mode)):
                if key in reported and reported[key] != requested:
                    raise ParseError(
                        f"{zip_path}: parsed with {key}={reported[key]!r}, asked for {requested!r}"
                    )
            chunk_total = _section(raw, "metadata", "document").get("page_count")
            if chunk_total != page_count:
                raise ParseError(f"{zip_path}: reports {chunk_total} pages, the PDF has {page_count}")
            for page in raw.get("pages", []):
                index = page.get("page_idx") if isinstance(page, dict) else None
                if index in seen:
                    raise ParseError(f"{zip_path}: page {index!r} was parsed by more than one chunk")
                seen.add(index)
                pages.append(page)
            sizes.extend(_section(raw, "extensions", "docvortex_layout").get("pages", []))
        merged: dict[str, Any] = {
            "pages": pages,
            "metadata": {"producer": producer, "document": {"page_count": page_count}},
            "extensions": {"mineru": reported, "docvortex_layout": {"pages": sizes}},
            "is_full_document": False,
        }
        result = self.from_structured_content(
            merged, doc_id=doc_id, source_file=source_file, require_full=False
        )
        return replace(result, source="chunks", chunks=len(zips))

    def from_zip(self, zip_path: Path, *, doc_id: str, source_file: str) -> ParseResult:
        """Convert a zip MinerU already wrote, so a finished parse is never repeated."""
        return self.from_structured_content(
            self._read_zip(zip_path, source_file), doc_id=doc_id, source_file=source_file
        )

    def _read_zip(self, zip_path: Path, source_file: str) -> dict[str, Any]:
        try:
            with zipfile.ZipFile(zip_path) as archive:
                raw = json.loads(archive.read(STRUCTURED_CONTENT))
        except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
            raise ParseError(f"cannot read MinerU output {zip_path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ParseError(f"{source_file}: MinerU output is not an object")
        return raw

    def from_structured_content(
        self, raw: Mapping[str, Any], *, doc_id: str, source_file: str, require_full: bool = True
    ) -> ParseResult:
        producer = _section(raw, "metadata", "producer")
        if producer.get("name") != PRODUCER:
            raise ParseError(f"{source_file}: not MinerU output (producer {producer!r})")
        if require_full and raw.get("is_full_document") is not True:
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

        dropped: list[DroppedBlock] = []
        try:
            pages = []
            for index in range(page_count):
                size = sizes.get(index, {})
                blocks = []
                for raw_block in by_index.get(index, {}).get("blocks", []):
                    try:
                        blocks.append(_block(raw_block))
                    except ValueError as exc:
                        # One block the contract cannot hold costs the document its
                        # structure there, not the document: its text stays on the
                        # page and is citable as an unclaimed block.
                        dropped.append(
                            DroppedBlock(
                                page_no=index + 1,
                                source_type=str(raw_block.get("type", "")),
                                reason=_reason(exc),
                            )
                        )
                pages.append(
                    ParsedPage(
                        page_no=index + 1,
                        width_pt=size.get("width_pt"),
                        height_pt=size.get("height_pt"),
                        blocks=blocks,
                    )
                )
            document = ParsedDocument(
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
        return ParseResult(document, tuple(dropped))


def _reason(exc: ValueError) -> str:
    """Why the contract rejected something, named by field where pydantic says so."""
    if isinstance(exc, ValidationError):
        parts = [".".join(str(part) for part in error["loc"]) for error in exc.errors()]
        return "; ".join(f"{name}: {error['msg']}" for name, error in zip(parts, exc.errors(), strict=True))
    return str(exc).splitlines()[0]


def _block_bbox(sides: Any) -> BBox | None:
    """MinerU's box for a block, projected onto the page.

    The box arrives normalized to the page but not always inside it: a block can
    run past an edge, and one came back with its corners the wrong way round. That
    says nothing about the block's text, so the sides are ordered and clamped
    rather than the block rejected; a block lying wholly off the page gets no box.
    """
    if not isinstance(sides, (list, tuple)) or len(sides) != 4:
        return None
    try:
        values = [float(side) for side in sides]
    except (TypeError, ValueError):
        return None

    def span(first: float, second: float) -> tuple[float, float]:
        low, high = sorted((first, second))
        return min(1.0, max(0.0, low)), min(1.0, max(0.0, high))

    x0, x1 = span(values[0], values[2])
    top, bottom = span(values[1], values[3])
    return BBox(x0=x0, top=top, x1=x1, bottom=bottom) if x1 > x0 and bottom > top else None


def _block(raw: Mapping[str, Any]) -> ParsedBlock:
    source_type = str(raw.get("type", ""))
    kind = BLOCK_KINDS.get(source_type, BlockKind.OTHER)
    text = str(raw.get("content", ""))
    return ParsedBlock(
        kind=kind,
        source_type=source_type,
        text=text,
        bbox=_block_bbox(raw.get("bbox")),
        level=raw.get("level"),
        continues_prev=bool(raw.get("continues_prev", False)),
        captions=[str(caption) for caption in raw.get("captions", [])],
        footnotes=[str(note) for note in raw.get("footnotes", [])],
        table=parse_table(text) if kind is BlockKind.TABLE else None,
    )

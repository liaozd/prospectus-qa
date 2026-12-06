"""The ingestion pipeline: parse, align and store one document at a time.

The pipeline owns the two resume layers. A document already in the knowledge
base is skipped, so a rerun after an interruption only parses what is missing;
and a finished MinerU zip under the work directory is reused, so the expensive
step is never repeated even when the knowledge row is absent. Any failure of
one document — the parser, the text layer, a rule layer — is recorded in the
audit report and the batch goes on.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from ..config import Settings
from ..storage.kb import DocumentStats, KnowledgeBase
from ..text import is_verbatim
from .merge import boundary_split_candidates, merge_tables
from .page_labels import label_pages
from .page_text import PageTextError, canonical_document, fidelity_stats
from .parser import MineruParser, ParseError, Parser
from .registry import Registry, load_registry
from .sections import build_sections

PIPELINE_ERRORS = (ParseError, PageTextError, ValueError)


@dataclass(frozen=True)
class DocumentResult:
    """The outcome for one document of the input list."""

    doc_id: str
    source_file: str
    status: Literal["ok", "failed", "skipped"]
    stats: DocumentStats | None = None
    fidelity_rate: float | None = None
    blocks_without_characters: int | None = None
    unclaimed_chars: int | None = None
    unmapped_glyphs: int | None = None
    """Text-layer glyphs the extractor leaves out of its text, so they hold no citation."""

    off_page_boxes: int = 0
    """Blocks whose characters are drawn beyond the page, so their box was clamped to it."""

    dropped_blocks: int = 0
    """Layout blocks the contract could not hold; their text stayed on the page as unclaimed blocks."""

    dropped_block_pages: list[int] = field(default_factory=list)
    degraded_pages: list[int] = field(default_factory=list)
    """Pages kept without the layout's claims because aligning them failed."""

    boundary_table_candidates: int = 0
    """Tables starting on a chunk's first page after a page with a table.

    A chunked parse cannot see the previous range, so a table cut by the boundary
    keeps no continuation flag and stays two tables; this counts what a
    whole-document parse might have merged.
    """

    parse_source: str = "full"
    """``full`` when MinerU parsed the document in one run, ``chunks`` when ranges were stitched."""

    parse_chunks: int = 1
    parse_note: str = ""
    """Why the document was not parsed whole, when it was not."""

    error: str = ""

    @property
    def parse_origin(self) -> dict[str, object]:
        """How the parse behind this document was obtained."""
        origin: dict[str, object] = {"source": self.parse_source, "chunks": self.parse_chunks}
        if self.parse_note:
            origin["note"] = self.parse_note
        return origin

    @property
    def degradation(self) -> dict[str, object]:
        """What this document lost to contract violations; empty when it lost nothing."""
        if not (self.dropped_blocks or self.degraded_pages or self.off_page_boxes or self.boundary_table_candidates):
            return {}
        return {
            "dropped_blocks": self.dropped_blocks,
            "dropped_block_pages": self.dropped_block_pages,
            "degraded_pages": self.degraded_pages,
            "off_page_boxes": self.off_page_boxes,
            "boundary_table_candidates": self.boundary_table_candidates,
        }


@dataclass
class AuditReport:
    """Every document of the run, for the audit trail and the exit summary."""

    documents: list[DocumentResult] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""

    @property
    def ok(self) -> int:
        return sum(r.status == "ok" for r in self.documents)

    @property
    def failed(self) -> int:
        return sum(r.status == "failed" for r in self.documents)

    @property
    def skipped(self) -> int:
        return sum(r.status == "skipped" for r in self.documents)

    @property
    def complete(self) -> bool:
        return not self.failed

    def save(self, path: Path) -> None:
        """Write the report as JSON, one entry per document of the input list."""
        payload = {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "totals": {"ok": self.ok, "failed": self.failed, "skipped": self.skipped},
            "documents": [
                {
                    "doc_id": r.doc_id,
                    "source_file": r.source_file,
                    "status": r.status,
                    **({"stats": asdict(r.stats) if r.stats else None} if r.status == "ok" else {}),
                    **(
                        {
                            "fidelity_rate": r.fidelity_rate,
                            "blocks_without_characters": r.blocks_without_characters,
                            "unclaimed_chars": r.unclaimed_chars,
                            "unmapped_glyphs": r.unmapped_glyphs,
                            "parse": r.parse_origin,
                            **({"degradation": r.degradation} if r.degradation else {}),
                        }
                        if r.status == "ok"
                        else {}
                    ),
                    **({"error": r.error} if r.error else {}),
                }
                for r in self.documents
            ],
        }
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def summary_lines(self) -> list[str]:
        lines = [
            f"{r.status.upper()}: {r.doc_id} ({r.source_file})"
            + (f" — {r.error.splitlines()[0]}" if r.error else "")
            for r in self.documents
            if r.status != "ok"
        ]
        lines += [
            f"DEGRADED: {r.doc_id} ({r.source_file}) — {describe_degradation(r)}"
            for r in self.documents
            if r.status == "ok" and r.degradation
        ]
        lines.append(f"total {len(self.documents)}: {self.ok} ingested, {self.skipped} skipped, {self.failed} failed")
        return lines


PAGE_SAMPLE = 5
"""How many page numbers one summary line names before it says how many more there are."""


def describe_degradation(result: DocumentResult) -> str:
    """One line on what a document lost to contract violations, and where."""
    parts = []
    if result.dropped_blocks:
        parts.append(f"{result.dropped_blocks} blocks dropped on pages {_pages(result.dropped_block_pages)}")
    if result.degraded_pages:
        parts.append(f"pages {_pages(result.degraded_pages)} kept without layout claims")
    if result.off_page_boxes:
        parts.append(f"{result.off_page_boxes} boxes clamped to the page")
    if result.boundary_table_candidates:
        parts.append(f"{result.boundary_table_candidates} tables may be cut by a chunk boundary")
    return ", ".join(parts)


def _pages(numbers: list[int]) -> str:
    shown = ", ".join(str(number) for number in numbers[:PAGE_SAMPLE])
    return f"{shown} (+{len(numbers) - PAGE_SAMPLE} more)" if len(numbers) > PAGE_SAMPLE else shown


def plan_documents(pdf_dir: Path, doc_ids: list[str] | None = None) -> list[Path]:
    """The PDFs to ingest, in document order.

    ``doc_ids`` selects a sample: full ids or unique prefixes, as the dataset
    file names are long hashes.
    """
    pdfs = sorted(Path(pdf_dir).glob("*.PDF"))
    if not doc_ids:
        return pdfs
    selected = []
    for doc_id in doc_ids:
        matches = [pdf for pdf in pdfs if pdf.stem == doc_id or pdf.stem.startswith(doc_id)]
        if len(matches) != 1:
            raise ValueError(f"doc id {doc_id!r} matches {len(matches)} PDFs in {pdf_dir}; ids must be unique prefixes")
        selected.append(matches[0])
    return selected


def ingest_corpus(
    pdfs: list[Path],
    kb: KnowledgeBase,
    parser: Parser,
    work_dir: Path,
    registry: Registry | None = None,
) -> AuditReport:
    """Ingest every PDF of the list into the knowledge base, isolating failures."""
    report = AuditReport(started_at=datetime.now(UTC).isoformat(timespec="seconds"))
    for pdf in pdfs:
        doc_id = pdf.stem
        if doc_id in kb.document_ids():
            report.documents.append(DocumentResult(doc_id=doc_id, source_file=pdf.name, status="skipped"))
            continue
        try:
            result = _ingest_one(pdf, doc_id, kb, parser, work_dir, registry)
        except PIPELINE_ERRORS as exc:
            report.documents.append(
                DocumentResult(doc_id=doc_id, source_file=pdf.name, status="failed", error=str(exc))
            )
            continue
        report.documents.append(result)
    report.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
    return report


def _ingest_one(
    pdf: Path, doc_id: str, kb: KnowledgeBase, parser: Parser, work_dir: Path, registry: Registry | None
) -> DocumentResult:
    zip_path = parser.output_zip(pdf, work_dir)
    if zip_path.is_file():
        result = parser.from_zip(zip_path, doc_id=doc_id, source_file=pdf.name)
    else:
        result = parser.parse(pdf, work_dir=work_dir)
    parsed = result.document
    canonical = canonical_document(pdf, parsed)
    labels = label_pages(parsed, canonical)
    tables = merge_tables(parsed)
    tree = build_sections(parsed, canonical)
    entry = registry.lookup(doc_id) if registry else None
    stats = kb.replace_document(parsed, canonical, labels, tables, tree, entry)
    fidelity = fidelity_stats(canonical, parsed)
    return DocumentResult(
        doc_id=doc_id,
        source_file=pdf.name,
        status="ok",
        stats=stats,
        fidelity_rate=fidelity.rate,
        blocks_without_characters=fidelity.without_characters,
        unclaimed_chars=fidelity.unclaimed_chars,
        unmapped_glyphs=fidelity.unmapped_glyphs,
        off_page_boxes=fidelity.off_page_boxes,
        dropped_blocks=len(result.dropped),
        dropped_block_pages=sorted({drop.page_no for drop in result.dropped}),
        degraded_pages=[page.page_no for page in canonical.pages if page.degraded],
        boundary_table_candidates=boundary_split_candidates(parsed, tables, result.boundaries),
        parse_source=result.source,
        parse_chunks=result.chunks,
        parse_note=result.note,
    )


def run_ingestion(
    settings: Settings,
    config_dir: Path,
    *,
    doc_ids: list[str] | None = None,
    dataset_dir: Path | None = None,
    kb_path: Path | None = None,
    work_dir: Path | None = None,
    report_path: Path | None = None,
    force: bool = False,
    chunk_pages: int | None = None,
    timeout: float | None = None,
) -> AuditReport:
    """One ingestion run, wired from settings: the command-line entry point.

    The caller is responsible for making the dataset present (the CLI runs
    ``ensure`` first). ``force`` rebuilds the knowledge base from scratch. Giving
    ``chunk_pages`` parses every document in page ranges from the start instead of
    only after a whole-document run times out.
    """
    ingest = settings.ingest
    kb_file = Path(kb_path or ingest.kb_path)
    work = Path(work_dir or ingest.work_dir)
    report_file = Path(report_path or ingest.report_path)
    pdfs = plan_documents(Path(dataset_dir or settings.dataset.dir) / "pdf", doc_ids)
    if force:
        kb_file.unlink(missing_ok=True)
    parser = MineruParser(
        ingest.mineru_kit,
        timeout=timeout or ingest.mineru_timeout_s,
        chunk_pages=chunk_pages or ingest.chunk_pages,
        chunk_first=chunk_pages is not None,
        chunk_on_timeout=ingest.chunk_on_timeout,
    )
    registry = Registry([])
    if (config_dir / "registry.yaml").exists():
        registry = load_registry(config_dir / "registry.yaml")
    with KnowledgeBase(kb_file) as kb:
        report = ingest_corpus(pdfs, kb, parser, work, registry)
    report.save(report_file)
    return report


def citation_spot_check(kb: KnowledgeBase) -> int:
    """Count stored block ranges that fail the verbatim check on their page.

    A number above zero means the knowledge base holds text a citation could
    not be verified against; the audit report should stay at zero.
    """
    bad = 0
    for doc_id, page_no, ranges in kb.connection.execute(
        "SELECT doc_id, page_no, ranges FROM blocks WHERE ranges != '[]'"
    ):
        page_text = kb.connection.execute(
            "SELECT text FROM pages WHERE doc_id = ? AND page_no = ?", (doc_id, page_no)
        ).fetchone()[0]
        for start, end in json.loads(ranges):
            bad += not is_verbatim(page_text[start:end], page_text)
    return bad

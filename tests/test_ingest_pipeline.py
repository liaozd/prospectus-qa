"""The ingestion pipeline: resume, failure isolation and the audit report.

MinerU is stubbed; the PDFs, the text-layer alignment, the labels, the sections
and the knowledge base are the real code paths.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from make_pdf import make_pdf

from prospectus_qa.ingest import (
    BBox,
    BlockKind,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
    ParseError,
    ParserInfo,
)
from prospectus_qa.ingest.pipeline import citation_spot_check, ingest_corpus, plan_documents
from prospectus_qa.storage import KnowledgeBase

DOCS = ("1111", "1122", "2222", "3333")
AMBIGUOUS_PREFIX = "11"


def source_pages(doc_id: str) -> list[list[tuple[float, str, BlockKind]]]:
    """Each page as ``(y_baseline, line, kind)``; the PDF and the parse agree."""
    return [
        [
            (70, "1-1-1", BlockKind.PAGE_NUMBER),
            (55, f"Issuer {doc_id} Prospectus", BlockKind.HEADER),
            (40, "Section One Definitions", BlockKind.TITLE),
        ],
        [
            (70, "1-1-2", BlockKind.PAGE_NUMBER),
            (55, f"The company raises proceeds for projects of {doc_id}.", BlockKind.TEXT),
        ],
    ]


class StubParser:
    """The two entry points MineruParser offers, with failure injection."""

    name = "stub"

    def __init__(self) -> None:
        self.documents: dict[str, ParsedDocument] = {}
        self.parse_calls: list[str] = []

    def add(self, pdf_dir: Path, doc_id: str, *, page_count: int = 2) -> ParsedDocument:
        """Build a real PDF of the doc and a parse contract describing it."""
        pages_spec = source_pages(doc_id)[:page_count]
        make_pdf(
            pdf_dir / f"{doc_id}.PDF",
            [(200, 100, 0, [(10, y, text) for y, text, _ in lines]) for lines in pages_spec],
        )
        pages = [
            ParsedPage(
                page_no=page_no + 1,
                blocks=[
                    ParsedBlock(
                        kind=kind,
                        text=text,
                        source_type="paragraph_title" if kind is BlockKind.TITLE else kind.value,
                        bbox=BBox(x0=0.04, top=1 - (y + 9) / 100, x1=0.9, bottom=1 - y / 100),
                    )
                    for y, text, kind in lines
                ],
            )
            for page_no, lines in enumerate(pages_spec)
        ]
        doc = ParsedDocument(
            doc_id=doc_id,
            source_file=f"{doc_id}.PDF",
            parser=ParserInfo(name="stub", version="0"),
            page_count=len(pages),
            pages=pages,
        )
        self.documents[doc_id] = doc
        return doc

    def output_zip(self, pdf: Path, work_dir: Path) -> Path:
        return Path(work_dir) / pdf.stem / f"{pdf.stem}.zip"

    def parse(self, pdf: Path, *, work_dir: Path) -> ParsedDocument:
        self.parse_calls.append(pdf.stem)
        doc = self.documents.get(pdf.stem)
        if doc is None:
            raise ParseError(f"no parse available for {pdf.stem}")
        zip_path = self.output_zip(pdf, work_dir)
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        zip_path.write_bytes(b"stub")
        return doc

    def from_zip(self, zip_path: Path, *, doc_id: str, source_file: str) -> ParsedDocument:
        if doc_id not in self.documents:
            raise ParseError(f"no parse available for {doc_id}")
        return self.documents[doc_id]


@pytest.fixture
def corpus(tmp_path: Path) -> tuple[Path, StubParser]:
    pdf_dir = tmp_path / "pdf"
    pdf_dir.mkdir()
    parser = StubParser()
    for doc_id in DOCS:
        parser.add(pdf_dir, doc_id)
    return pdf_dir, parser


def test_ingest_then_resume_parses_only_the_missing_documents(tmp_path: Path, corpus) -> None:
    pdf_dir, parser = corpus
    del parser.documents[DOCS[0]]  # the parse of the first document is unavailable for now

    with KnowledgeBase(tmp_path / "kb.sqlite") as kb:
        first = ingest_corpus(plan_documents(pdf_dir), kb, parser, tmp_path / "work")

        assert (first.ok, first.failed, first.skipped) == (3, 1, 0)
        assert sorted(kb.document_ids()) == sorted(DOCS[1:])

        # The parse of the failing document is repaired; the rerun must not
        # parse the three finished documents again.
        parser.add(pdf_dir, DOCS[0])
        second = ingest_corpus(plan_documents(pdf_dir), kb, parser, tmp_path / "work")

        assert (second.ok, second.failed, second.skipped) == (1, 0, 3)
        # One failed attempt for the first document, the three good parses, and
        # finally the repaired document.
        assert parser.parse_calls == [DOCS[0], *sorted(DOCS[1:]), DOCS[0]]
        assert sorted(kb.document_ids()) == sorted(DOCS)


def test_a_failing_document_is_isolated_and_reported(tmp_path: Path, corpus) -> None:
    pdf_dir, parser = corpus
    # A real parse contract for a file that is not a PDF: the text layer cannot
    # be read, which is exactly the failure isolation is for.
    broken = tmp_path / "broken.PDF"
    parser.add(tmp_path, "broken")
    broken.write_bytes(b"not a pdf")

    with KnowledgeBase(tmp_path / "kb.sqlite") as kb:
        report = ingest_corpus([broken, pdf_dir / f"{DOCS[0]}.PDF"], kb, parser, tmp_path / "work")

        assert [r.status for r in report.documents] == ["failed", "ok"]
        assert "cannot read the text layer" in report.documents[0].error
        assert report.complete is False
        assert kb.document_ids() == [DOCS[0]]  # only the good document is stored


def test_the_audit_report_lists_every_document_of_the_list(tmp_path: Path, corpus) -> None:
    pdf_dir, parser = corpus

    with KnowledgeBase(tmp_path / "kb.sqlite") as kb:
        report = ingest_corpus(plan_documents(pdf_dir), kb, parser, tmp_path / "work")
    report.save(tmp_path / "ingest-report.json")

    payload = json.loads((tmp_path / "ingest-report.json").read_text(encoding="utf-8"))
    assert sorted(entry["doc_id"] for entry in payload["documents"]) == sorted(DOCS)
    assert payload["totals"] == {"ok": 4, "failed": 0, "skipped": 0}
    stats = payload["documents"][0]["stats"]
    assert stats["pages"] == 2 and stats["sections"] == 1
    assert payload["documents"][0]["fidelity_rate"] == 1.0
    assert report.summary_lines()[-1] == "total 4: 4 ingested, 0 skipped, 0 failed"


def test_sample_mode_ingests_only_the_selected_documents(tmp_path: Path, corpus) -> None:
    pdf_dir, _ = corpus

    selected = plan_documents(pdf_dir, [DOCS[2][:2]])

    assert [pdf.stem for pdf in selected] == [DOCS[2]]
    with pytest.raises(ValueError, match="matches 0 PDFs"):
        plan_documents(pdf_dir, ["zzzz"])
    with pytest.raises(ValueError, match="matches 2 PDFs"):
        plan_documents(pdf_dir, [AMBIGUOUS_PREFIX])


def test_a_stored_knowledge_base_passes_the_citation_spot_check(tmp_path: Path, corpus) -> None:
    pdf_dir, parser = corpus

    with KnowledgeBase(tmp_path / "kb.sqlite") as kb:
        ingest_corpus(plan_documents(pdf_dir), kb, parser, tmp_path / "work")

        assert citation_spot_check(kb) == 0

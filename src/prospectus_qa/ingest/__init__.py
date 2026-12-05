"""PDF ingestion: the parse contract, the ``Parser`` interface and the rule layers."""

from __future__ import annotations

from .contract import (
    BBox,
    BlockKind,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
    ParsedTable,
    ParserInfo,
)
from .kb import DocumentStats, KnowledgeBase
from .merge import (
    ADJACENT_PAGES,
    LogicalTable,
    MergeReport,
    RejectedPiece,
    RejectReason,
    merge_tables,
)
from .page_labels import (
    LabelCandidate,
    PageLabel,
    ParsedLabel,
    candidates_of,
    label_pages,
    parse_label,
)
from .page_text import (
    CanonicalBlock,
    CanonicalDocument,
    CanonicalPage,
    FidelityStats,
    PageTextError,
    RawPage,
    TextRange,
    VerbatimCount,
    align_page,
    canonical_document,
    extract_pages,
    fidelity_stats,
    read_page,
)
from .parser import BLOCK_KINDS, PINNED_ENV, MineruParser, ParseError, Parser
from .pipeline import (
    AuditReport,
    DocumentResult,
    citation_spot_check,
    ingest_corpus,
    plan_documents,
)
from .registry import RegistryEntry
from .sections import Section, SectionTree, build_sections, level_of
from .tables import cells_from_html, cells_from_markdown, parse_table

__all__ = [
    "ADJACENT_PAGES",
    "BLOCK_KINDS",
    "PINNED_ENV",
    "AuditReport",
    "BBox",
    "BlockKind",
    "CanonicalBlock",
    "CanonicalDocument",
    "CanonicalPage",
    "DocumentResult",
    "DocumentStats",
    "FidelityStats",
    "KnowledgeBase",
    "LabelCandidate",
    "LogicalTable",
    "MergeReport",
    "MineruParser",
    "PageLabel",
    "PageTextError",
    "ParseError",
    "ParsedBlock",
    "ParsedDocument",
    "ParsedLabel",
    "ParsedPage",
    "ParsedTable",
    "Parser",
    "ParserInfo",
    "RawPage",
    "RegistryEntry",
    "RejectReason",
    "RejectedPiece",
    "Section",
    "SectionTree",
    "TextRange",
    "VerbatimCount",
    "align_page",
    "build_sections",
    "candidates_of",
    "canonical_document",
    "cells_from_html",
    "cells_from_markdown",
    "citation_spot_check",
    "extract_pages",
    "fidelity_stats",
    "ingest_corpus",
    "label_pages",
    "level_of",
    "merge_tables",
    "parse_label",
    "parse_table",
    "plan_documents",
    "read_page",
]

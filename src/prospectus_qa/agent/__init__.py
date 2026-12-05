"""The QA agent layer: tools, the deterministic calculator and the orchestration."""

from __future__ import annotations

from .calc import CalcError, CalcResult, calc
from .routing import RouteDecision, resolve_company
from .schema import (
    Answer,
    AnswerError,
    AnswerValue,
    Citation,
    TokenUsage,
    check_discipline,
    read_questions,
    write_answers,
)
from .tools import (
    MAX_PAGE_CHARS,
    MAX_SEARCH_HITS,
    MAX_SECTION_ITEMS,
    MAX_TABLE_ROWS,
    PageSlice,
    TableRowset,
    find_sections,
    list_section,
    read_page,
    read_table,
    search_doc,
)

__all__ = [
    "MAX_PAGE_CHARS",
    "MAX_SEARCH_HITS",
    "MAX_SECTION_ITEMS",
    "MAX_TABLE_ROWS",
    "Answer",
    "AnswerError",
    "AnswerValue",
    "CalcError",
    "CalcResult",
    "Citation",
    "PageSlice",
    "RouteDecision",
    "TableRowset",
    "TokenUsage",
    "calc",
    "check_discipline",
    "find_sections",
    "list_section",
    "read_page",
    "read_questions",
    "read_table",
    "resolve_company",
    "search_doc",
    "write_answers",
]

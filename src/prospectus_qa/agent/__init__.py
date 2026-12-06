"""The QA agent layer: routing, tools, the calculator, roles and the pipeline."""

from __future__ import annotations

from .calc import CalcError, CalcResult, calc
from .pipeline import QuestionTrace, answer_batch, answer_question
from .roles import (
    Draft,
    Roles,
    SpecialistDeps,
    SpecialistReport,
    Verification,
    build_answerer,
    build_roles,
    build_specialist,
    build_verifier,
)
from .routing import RouteDecision, resolve_company
from .schema import (
    Answer,
    AnswerError,
    AnswerValue,
    Citation,
    TokenUsage,
    check_discipline,
    read_answers,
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
    page_headings,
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
    "Draft",
    "PageSlice",
    "QuestionTrace",
    "Roles",
    "RouteDecision",
    "SpecialistDeps",
    "SpecialistReport",
    "TableRowset",
    "TokenUsage",
    "Verification",
    "answer_batch",
    "answer_question",
    "build_answerer",
    "build_roles",
    "build_specialist",
    "build_verifier",
    "calc",
    "check_discipline",
    "find_sections",
    "list_section",
    "page_headings",
    "read_answers",
    "read_page",
    "read_questions",
    "read_table",
    "resolve_company",
    "search_doc",
    "write_answers",
]

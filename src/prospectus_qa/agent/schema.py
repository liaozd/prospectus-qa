"""The output contract of the assignment, and the JSONL harness around it.

The schema is the one the assignment prints; ``extra="forbid"`` keeps the output
honest — a field we add without removing shows up as a validation error instead
of silently leaving the required shape. On top of the shape, the discipline
gates check what the schema alone cannot: a number answer carries a number, a
list answer carries items, and a refusal that names no document carries no
citations.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator


class TokenUsage(BaseModel):
    input: int = 0
    output: int = 0


class AnswerValue(BaseModel):
    number: float | None = None
    unit: Literal["元", "万元", "亿元", "%", "股"] | None = None


class Citation(BaseModel):
    doc_id: str
    pdf_page: int = Field(ge=1)
    printed_page: str
    quote: str


class Answer(BaseModel):
    question_id: str
    answer: str
    answer_type: Literal["number", "text", "list", "refusal"]
    value: AnswerValue = AnswerValue()
    items: list[str] = []
    citations: list[Citation] = []
    sql: str | None = None
    route: Literal["doc", "sql", "hybrid", "none"] = "none"
    confidence: float = Field(default=0.0, ge=0, le=1)
    latency_ms: int = Field(default=0, ge=0)
    tokens: TokenUsage = TokenUsage()

    model_config = {"extra": "forbid"}

    @field_validator("citations")
    @classmethod
    def _citations_only_for_named_documents(cls, citations: list[Citation]) -> list[Citation]:
        if citations and not all(citation.doc_id for citation in citations):
            raise ValueError("a citation needs a doc_id")
        return citations


class AnswerError(ValueError):
    """An answer violates the output discipline the assignment grades."""


def check_discipline(answer: Answer) -> None:
    """Raise ``AnswerError`` when an answer breaks the per-type and per-route discipline.

    The routing dimension (P1): a sql answer's provenance is its query, not a
    document citation; a hybrid answer must carry both; doc and none answers
    must not carry sql at all. A refusal on the sql or hybrid route may keep
    its ``sql`` field — the query that proved the emptiness is exactly what a
    refusal should be able to show.
    """
    if answer.answer_type == "number" and answer.value.number is None:
        raise AnswerError("a number answer must carry value.number")
    if answer.answer_type == "list" and not answer.items:
        raise AnswerError("a list answer must carry items")
    if answer.answer_type == "refusal" and answer.value.number is not None:
        raise AnswerError("a refusal must not carry a number")
    route = answer.route
    if route == "sql":
        if answer.answer_type != "refusal" and not answer.sql:
            raise AnswerError("a sql answer must carry its query in sql")
        if answer.citations:
            raise AnswerError("a sql answer must not carry document citations")
        return
    if route == "hybrid":
        if answer.answer_type != "refusal" and not answer.sql:
            raise AnswerError("a hybrid answer must carry its query in sql")
        if answer.answer_type != "refusal" and not answer.citations:
            raise AnswerError("a hybrid answer must cite at least one span")
        return
    if route == "doc" and answer.sql is not None:
        raise AnswerError("a doc answer must not carry sql")
    if route == "none" and answer.sql is not None:
        raise AnswerError("a none-route answer must not carry sql")
    if answer.answer_type != "refusal" and not answer.citations:
        raise AnswerError(f"a {answer.answer_type} answer must cite at least one span")


def read_questions(path: Path) -> list[tuple[str, str]]:
    """``(question_id, question)`` pairs of a questions JSONL, in file order."""
    pairs: list[tuple[str, str]] = []
    with open(path, encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            if "question_id" not in record or "question" not in record:
                raise ValueError(f"{path}:{line_no}: a question line needs question_id and question")
            pairs.append((str(record["question_id"]), str(record["question"])))
    return pairs


def read_answers(path: Path) -> list[Answer]:
    """The answers of a JSONL file, validated, in file order.

    A line that is not a valid answer is an ``AnswerError`` naming the file
    and the line, so a scoring run stops on the broken line instead of
    quietly skipping it.
    """
    answers: list[Answer] = []
    with open(path, encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                answers.append(Answer.model_validate_json(line))
            except ValidationError as exc:
                reason = str(exc).splitlines()[-1].strip()
                raise AnswerError(f"{path}:{line_no}: not a valid answer ({reason})") from exc
    return answers


def write_answers(path: Path, answers: list[Answer]) -> None:
    """One answer object per line, in the order given."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.writelines(json.dumps(answer.model_dump(), ensure_ascii=False) + "\n" for answer in answers)


__all__ = [
    "Answer",
    "AnswerError",
    "AnswerValue",
    "Citation",
    "TokenUsage",
    "check_discipline",
    "read_answers",
    "read_questions",
    "write_answers",
]

# Validation errors are part of the harness surface; re-exported for callers.
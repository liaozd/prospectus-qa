"""The gold set: human-verified answers the metrics are computed against.

One JSONL file per subset (``questions/gold/official.jsonl`` for the
assignment's eight self-test questions, ``questions/gold/supplementary.jsonl``
for the hand-labeled rest). Every line carries the question, its category and
the standard answer — a number with its unit, a list of items (each with
optional aliases, because a heading can be phrased slightly differently), or
the refusal note — plus the PDF pages a correct citation may point at and the
review status: a line a human has not confirmed yet is still loaded, but the
report says how much of the gold is actually verified.

The loader is strict about shape and forgiving about nothing else: a line that
misses a required field, breaks its category's contract or is not JSON at all
is an error naming the file and the line number.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

Category = Literal["number", "text", "list", "refusal", "undisclosed"]
Route = Literal["doc", "sql", "hybrid", "none"]
DATABASE_ROUTES = ("sql", "hybrid")
"""Routes whose provenance is a query on the dataset database."""

UNITS = ("元", "万元", "亿元", "%", "股")


class GoldItem(BaseModel):
    """One gold line, validated; ``subset`` is stamped by the loader."""

    model_config = ConfigDict(extra="forbid")

    question_id: str
    question: str
    category: Category
    answer: str = ""
    """The factual or refusal wording of the standard answer."""
    value: float | None = None
    alt_values: list[float] = []
    """Alternative numbers a correct answer may state. A prospectus can
    contradict itself — the management discussion names one increase, the
    balance sheet subtracts to another — and a run that derived the figure
    from the table must not lose the question to the prose. Each shares
    ``value``'s unit."""
    unit: Literal["元", "万元", "亿元", "%", "股"] | None = None
    items: list[str] = []
    aliases: dict[str, list[str]] = {}
    """Alternative spellings per list item; matching counts an alias as a hit."""
    citation_pages: list[int] = []
    """The PDF pages a correct citation may point at; empty means unchecked."""
    reviewed: bool = False
    subset: str = ""
    route: Route
    """The route a correct run takes: doc, sql, hybrid, or none for an
    unanswerable question (both sources hold nothing)."""
    check_sql: str | None = None
    """A database gold's reference query (P1): read-only on the dataset, and
    the provenance of a predicted query is judged against its result."""


class GoldError(ValueError):
    """A gold file breaks its contract; the message names file and line."""


def load_gold(path: Path, subset: str | None = None) -> list[GoldItem]:
    """Load one gold JSONL file, stamping every item with its subset.

    ``subset`` defaults to the file's stem, so ``official.jsonl`` loads as the
    ``official`` subset without repeating the name at every call site.
    """
    path = Path(path)
    subset = subset if subset is not None else path.stem
    items: list[GoldItem] = []
    with open(path, encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            item = _validated(line, path, line_no)
            item.subset = subset
            items.append(item)
    return items


def _validated(line: str, path: Path, line_no: int) -> GoldItem:
    def fail(message: str) -> GoldError:
        return GoldError(f"{path}:{line_no}: {message}")

    try:
        record = json.loads(line)
    except json.JSONDecodeError as exc:
        raise fail(f"not JSON ({exc.msg})") from exc
    if not isinstance(record, dict):
        raise fail("a gold line must be a JSON object")
    try:
        item = GoldItem.model_validate(record)
    except Exception as exc:
        raise fail(f"invalid gold record ({str(exc).splitlines()[-1].strip()})") from exc
    _check_category(item, fail)
    return item


def _check_category(item: GoldItem, fail) -> None:
    if item.category == "number":
        if item.value is None:
            raise fail("a number gold needs value")
        # unit stays optional: a count (243 trading days) has none to give
    elif item.category == "list":
        if not item.items:
            raise fail("a list gold needs items")
    elif item.category in ("refusal", "undisclosed"):
        if item.value is not None or item.items:
            raise fail(f"a {item.category} gold carries no value or items")
        if not item.answer:
            raise fail(f"a {item.category} gold needs the refusal wording in answer")
    if item.alt_values and item.category != "number":
        raise fail("alt_values belongs to a number gold")
    if item.route == "none" and item.category != "refusal":
        raise fail("a none-route gold is a refusal: neither source can answer it")
    if item.check_sql is not None:
        if item.route not in DATABASE_ROUTES:
            raise fail("check_sql belongs to a sql or hybrid gold")
        if not item.check_sql.strip():
            raise fail("check_sql must not be empty")
    if item.unit is not None and item.unit not in UNITS:
        raise fail(f"unit must be one of {'/'.join(UNITS)}")

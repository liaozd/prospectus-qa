"""The metrics the assignment demands, computed over answers against gold.

Five verdicts per question, each derived from structured fields only — the
prediction's own ``value``/``items``/``citations``, never its prose:

- number: relative error at most 0.5% after both sides are unified to 元
  (money units convert; a unitless count compares as-is);
- list: item-level precision/recall/F1, matching normalized items with the
  gold entry's aliases accepted;
- citations: a citation is correct when its quote is verbatim on the page it
  names (and, when the gold names pages, that page is one of them); reported
  per citation and per question;
- refusal: gold categories refusal and undisclosed both count as "should
  refuse", so precision and recall fall out of the confusion pair;
- latency and tokens as reported by the run, cost via an optional price table;
- route: whether the run took the route the gold names;
- provenance (P1): a sql or hybrid answer's query is replayed read-only on the
  dataset database and judged against the gold — reported apart from the
  number verdict, so a right number with an unverifiable query shows up as
  exactly that.

Aggregates are grouped by subset and category, with an overall line: the
assignment grades the classes separately because one blended accuracy hides
exactly the refusals and lists it cares about.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..agent.schema import Answer
from ..agent.sql import SqlValidationError, connect_dataset, execute_validated
from ..storage.kb import KnowledgeBase
from ..text import is_verbatim, normalize_for_match
from .gold import DATABASE_ROUTES, GoldItem

NUMBER_TOLERANCE = 0.005
"""Relative error the assignment allows on a number answer."""
_MONEY_TO_YUAN = {"元": 1.0, "万元": 10_000.0, "亿元": 100_000_000.0}
P95 = 0.95
REFUSAL_CATEGORIES = ("refusal", "undisclosed")
PROVENANCE_CORRECT = "correct"
PROVENANCE_MISMATCH = "mismatch"
PROVENANCE_FAILED = "failed"
PROVENANCE_MISSING = "missing"
"""Why a query does not prove the answer: its result disagrees with the gold
(mismatch), it does not run under the read-only rules (failed), or the answer
carries no query at all (missing)."""


def number_correct(gold: GoldItem, answer: Answer) -> bool:
    """True when the predicted number is within the tolerance of the gold.

    Money units unify to 元 before comparing; anything else (%, 股, no unit)
    compares as-is, trusting both sides to count the same thing. The gold's
    ``alt_values`` count too: a prospectus that contradicts itself accepts the
    figure derived from either statement, in the gold value's unit.
    """
    if answer.value.number is None or gold.value is None:
        return False
    gold_scale = _MONEY_TO_YUAN.get(gold.unit or "", 1.0)
    pred_scale = _MONEY_TO_YUAN.get(answer.value.unit or "", 1.0)
    predicted = answer.value.number * pred_scale
    return any(_within(base * gold_scale, predicted) for base in [gold.value, *gold.alt_values])


def _within(base: float, predicted: float) -> bool:
    if base == 0:
        return predicted == 0
    return abs(predicted - base) / abs(base) <= NUMBER_TOLERANCE


def list_counts(gold: GoldItem, answer: Answer) -> tuple[int, int, int]:
    """(matched, predicted, gold) — the inputs of list precision and recall.

    A prediction matches a gold entry when its normalized text equals the
    entry or one of its aliases; each gold entry matches at most once, so a
    repeated prediction cannot inflate recall.
    """
    remaining: set[str] = set()
    for item in gold.items:
        remaining.add(normalize_for_match(item))
        for alias in gold.aliases.get(item, []):
            remaining.add(normalize_for_match(alias))
    matched = 0
    for predicted in answer.items:
        key = normalize_for_match(predicted)
        if key in remaining:
            matched += 1
            remaining.discard(key)
    return matched, len(answer.items), len(gold.items)


def citation_correct(kb: KnowledgeBase, citation: dict, gold_pages: list[int]) -> bool:
    """Verbatim on the named page, and that page is one the gold allows."""
    row = kb.connection.execute(
        "SELECT text FROM pages WHERE doc_id = ? AND page_no = ?",
        (citation["doc_id"], citation["pdf_page"]),
    ).fetchone()
    if row is None or not is_verbatim(citation["quote"], row[0]):
        return False
    return not gold_pages or citation["pdf_page"] in gold_pages


def sql_provenance(connection, sql: str | None, gold: GoldItem, answer: Answer) -> str:
    """Replay a predicted query read-only and judge it against the gold.

    With a ``check_sql`` on the gold, both queries run and their results are
    compared: on the columns they share, row for row as multisets; with no
    column in common, either the prediction's result holds the gold (it
    derived the figure itself) or every number it read is one the gold's query
    read (it fetched the inputs and the figure was derived outside SQL).
    Without a ``check_sql``, the result must contain the gold's value under
    one of the money units, or — for a list — the gold's items.

    The verdict never touches the number verdict: it says whether the query on
    record supports the answer, not whether the answer is right.
    """
    if not sql or not sql.strip():
        return PROVENANCE_MISSING
    try:
        predicted = execute_validated(connection, sql)
    except (SqlValidationError, sqlite3.Error):
        return PROVENANCE_FAILED
    if gold.check_sql is None:
        return PROVENANCE_CORRECT if _holds_the_gold(predicted, gold) else PROVENANCE_MISMATCH
    try:
        checked = execute_validated(connection, gold.check_sql)
    except (SqlValidationError, sqlite3.Error):
        return PROVENANCE_FAILED  # the gold's own query must run; the gold file is broken
    if not predicted.rows and not checked.rows:
        return PROVENANCE_CORRECT  # both queries prove the same emptiness
    shared = [name for name in predicted.columns if name in checked.columns]
    if shared:
        theirs = [_project(checked, shared, row) for row in checked.rows]
        mine = [_project(predicted, shared, row) for row in predicted.rows]
        for row in mine:
            if not any(_same_row(row, other) for other in theirs):
                return PROVENANCE_MISMATCH
        return PROVENANCE_CORRECT if mine else PROVENANCE_MISMATCH
    # No column in common. A query that derives the figure itself is proven when
    # its result holds the gold; one that only reads the inputs is proven when
    # every number it read is a number the gold's query read.
    if _holds_the_gold(predicted, gold):
        return PROVENANCE_CORRECT
    read = [cell for row in checked.rows for cell in row if isinstance(cell, (int, float))]
    return PROVENANCE_CORRECT if all(
        any(_close(cell, other) for other in read)
        for row in predicted.rows for cell in row if isinstance(cell, (int, float))
    ) else PROVENANCE_MISMATCH


def _holds_the_gold(result, gold: GoldItem) -> bool:
    cells = [cell for row in result.rows for cell in row]
    if gold.category == "list":
        texts = {normalize_for_match(str(cell)) for cell in cells}
        return all(
            any(normalize_for_match(text) in candidate for candidate in texts)
            for text in [item for item in gold.items] + [a for aliases in gold.aliases.values() for a in aliases]
        )
    if gold.value is None:
        return not result.rows  # an empty database is what a sql-route refusal claims
    scales = [10_000.0**index for index in (0, 1, 2)] if gold.unit in _MONEY_TO_YUAN else [1.0]
    return any(
        isinstance(cell, (int, float)) and any(_close(cell, gold.value * scale) for scale in scales)
        for cell in cells
    )


def _project(result, shared: list[str], row: tuple) -> tuple:
    index = [result.columns.index(name) for name in shared]
    return tuple(row[i] for i in index)


def _same_row(left: tuple, right: tuple) -> bool:
    return all(
        _close(a, b) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else a == b
        for a, b in zip(left, right, strict=True)
    )


def _close(cell: float, target: float) -> bool:
    if target == 0:
        return cell == 0
    return abs(cell - target) / abs(target) <= NUMBER_TOLERANCE


def _prf(matched: int, predicted: int, gold_total: int) -> tuple[float, float, float]:
    precision = matched / predicted if predicted else 0.0
    recall = matched / gold_total if gold_total else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


@dataclass
class QuestionVerdict:
    """One question's five verdicts, kept whole for the refusal confusion."""

    question_id: str
    subset: str
    category: str
    answer_type: str
    refused: bool
    should_refuse: bool
    latency_ms: int
    tokens_in: int
    tokens_out: int
    number_correct: bool | None = None
    list_precision: float | None = None
    list_recall: float | None = None
    list_f1: float | None = None
    list_matched: int = 0
    list_predicted: int = 0
    list_gold: int = 0
    citations_correct: int | None = None
    citations_total: int | None = None
    cost: float | None = None
    route_expected: str = ""
    route_correct: bool = True
    """False when the run took another route than the gold names."""
    provenance: str | None = None
    """One of the ``PROVENANCE_*`` verdicts for a sql or hybrid question; None otherwise."""


@dataclass
class SliceMetrics:
    """One (subset, category) or overall line of the report."""

    count: int = 0
    number_correct: int = 0
    number_total: int = 0
    list_matched: int = 0
    list_predicted: int = 0
    list_gold: int = 0
    citations_correct: int = 0
    citations_total: int = 0
    citation_questions: int = 0
    citation_questions_clean: int = 0
    refused: int = 0
    should_refuse: int = 0
    latency_ms: list[int] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0
    cost_known: int = 0
    routes_correct: int = 0
    provenance_total: int = 0
    provenance_correct: int = 0
    number_right_provenance_wrong: int = 0

    def add(self, verdict: QuestionVerdict) -> None:
        self.count += 1
        if verdict.number_correct is not None:
            self.number_total += 1
            self.number_correct += verdict.number_correct
        self.list_matched += verdict.list_matched
        self.list_predicted += verdict.list_predicted
        self.list_gold += verdict.list_gold
        if verdict.citations_total is not None:
            self.citations_total += verdict.citations_total
            self.citations_correct += verdict.citations_correct
            self.citation_questions += 1
            self.citation_questions_clean += verdict.citations_correct == verdict.citations_total
        self.refused += verdict.refused
        self.should_refuse += verdict.should_refuse
        self.latency_ms.append(verdict.latency_ms)
        self.tokens_in += verdict.tokens_in
        self.tokens_out += verdict.tokens_out
        if verdict.cost is not None:
            self.cost += verdict.cost
            self.cost_known += 1
        self.routes_correct += verdict.route_correct
        if verdict.provenance is not None:
            self.provenance_total += 1
            self.provenance_correct += verdict.provenance == PROVENANCE_CORRECT
            self.number_right_provenance_wrong += bool(verdict.number_correct) and verdict.provenance != PROVENANCE_CORRECT

    @property
    def number_accuracy(self) -> float | None:
        return self.number_correct / self.number_total if self.number_total else None

    @property
    def list_precision(self) -> float | None:
        return self.list_matched / self.list_predicted if self.list_predicted else None

    @property
    def list_recall(self) -> float | None:
        return self.list_matched / self.list_gold if self.list_gold else None

    @property
    def list_f1(self) -> float | None:
        p, r = self.list_precision, self.list_recall
        if p is None or r is None or p + r == 0:
            return None
        return 2 * p * r / (p + r)

    @property
    def citations_per_citation(self) -> float | None:
        return self.citations_correct / self.citations_total if self.citations_total else None

    @property
    def citations_per_question(self) -> float | None:
        return self.citation_questions_clean / self.citation_questions if self.citation_questions else None

    @property
    def route_accuracy(self) -> float | None:
        return self.routes_correct / self.count if self.count else None

    @property
    def provenance_accuracy(self) -> float | None:
        return self.provenance_correct / self.provenance_total if self.provenance_total else None

    @property
    def latency_mean(self) -> float | None:
        return sum(self.latency_ms) / len(self.latency_ms) if self.latency_ms else None

    @property
    def latency_p95(self) -> int | None:
        ordered = sorted(self.latency_ms)
        if not ordered:
            return None
        index = min(len(ordered) - 1, math.ceil(P95 * len(ordered)) - 1)
        return ordered[index]


def compare_reports(reports: dict[str, Report]) -> dict:
    """Side-by-side metric rows for named variants (verifier off, single agent…).

    Every variant reports the same keys, so a consumer prints the dict as a
    table without knowing the variant names. Each row also carries the line of
    run metadata behind it, so a table never leaves the reader guessing which
    model or switches produced a column.
    """
    rows = {}
    for name, report in reports.items():
        overall = report.overall
        rows[name] = {
            "count": overall.count,
            "number_accuracy": overall.number_accuracy,
            "list_f1": overall.list_f1,
            "citations_per_question": overall.citations_per_question,
            "route_accuracy": overall.route_accuracy,
            "provenance_accuracy": overall.provenance_accuracy,
            "refusal": refusal_pr(report.questions),
            "latency_ms_mean": overall.latency_mean,
            "latency_ms_p95": overall.latency_p95,
            "tokens_input": overall.tokens_in,
            "tokens_output": overall.tokens_out,
            "cost": overall.cost if overall.cost_known else None,
            "unmatched_gold": len(report.unmatched_gold),
            "unmatched_answers": len(report.unmatched_answers),
            "run": run_line(report.run),
        }
    return rows


def run_line(run: dict | None) -> dict | None:
    """What a comparison shows of a run: which models, which switches, which code."""
    if not run:
        return None
    variants = run.get("variants", {})
    return {
        "profile": run.get("profile"),
        "model": (run.get("chat") or {}).get("model"),
        "routing": run.get("routing"),
        "verifier": variants.get("verifier"),
        "single_agent": variants.get("single_agent"),
        "retrieval": variants.get("retrieval"),
        "commit": (run.get("code") or {}).get("commit"),
        "dirty": (run.get("code") or {}).get("dirty"),
    }


# (key, column title, decimals): rates to three places, milliseconds whole, money to four.
_METRIC_COLUMNS = (
    ("count", "questions", None),
    ("number_accuracy", "number accuracy", 3),
    ("list_f1", "list F1", 3),
    ("citations_per_question", "citation correctness", 3),
    ("route_accuracy", "route accuracy", 3),
    ("provenance_accuracy", "SQL provenance", 3),
    ("refusal", "refusal P/R", 3),
    ("latency_ms_mean", "latency mean (ms)", 0),
    ("latency_ms_p95", "latency p95 (ms)", None),
    ("tokens_input", "tokens in", None),
    ("tokens_output", "tokens out", None),
    ("cost", "cost", 4),
)
_RUN_COLUMNS = (
    ("profile", "profile", None),
    ("model", "model", None),
    ("routing", "routing", None),
    ("verifier", "verifier", None),
    ("single_agent", "single agent", None),
    ("retrieval", "retrieval", None),
    ("commit", "commit", None),
)


def format_comparison(rows: dict) -> str:
    """The comparison rows as two Markdown tables: the metrics, then the runs behind them.

    A missing value prints as ``–`` rather than a zero that would read as a
    measured one; a refusal pair prints as ``P … / R …``.
    """
    metrics = _table(
        ["variant", *[title for _, title, _ in _METRIC_COLUMNS]],
        [_cells(name, row, _METRIC_COLUMNS) for name, row in rows.items()],
    )
    runs = _table(
        ["variant", *[title for _, title, _ in _RUN_COLUMNS]],
        [_cells(name, row.get("run") or {}, _RUN_COLUMNS) for name, row in rows.items()],
    )
    return f"{metrics}\n\n{runs}\n"


def _cells(name: str, values: dict, columns) -> list[str]:
    return [name, *[_cell(values.get(key), digits) for key, _, digits in columns]]


def _table(header: list[str], body: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines.extend("| " + " | ".join(cells) + " |" for cells in body)
    return "\n".join(lines)


def _cell(value, digits: int = 3) -> str:
    if value is None:
        return "–"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, dict):
        precision, recall = (_cell(value.get(name), digits) for name in ("precision", "recall"))
        return f"P {precision} / R {recall}"
    if isinstance(value, float) and digits is not None:
        return f"{value:.{digits}f}"
    return str(value)


def refusal_pr(questions: list[QuestionVerdict], subset: str | None = None) -> dict:
    """Refusal precision and recall, overall or within one subset.

    Gold categories refusal and undisclosed are the should-refuse class: a
    refusal on an answerable question is a false positive, an answer on a
    should-refuse question is a miss.
    """
    pool = [v for v in questions if subset is None or v.subset == subset]
    true_positive = sum(v.refused and v.should_refuse for v in pool)
    false_positive = sum(v.refused and not v.should_refuse for v in pool)
    false_negative = sum(should and not v.refused for v, should in ((v, v.should_refuse) for v in pool))
    precision = true_positive / (true_positive + false_positive) if true_positive + false_positive else None
    recall = true_positive / (true_positive + false_negative) if true_positive + false_negative else None
    return {"precision": precision, "recall": recall}


@dataclass
class Report:
    questions: list[QuestionVerdict]
    slices: dict[tuple[str, str], SliceMetrics]
    overall: SliceMetrics
    by_route: dict[tuple[str, str], SliceMetrics]
    """Per (subset, route) and per ("all", route): the route dimension of the same metrics."""
    unmatched_gold: list[str]
    unmatched_answers: list[str]
    run: dict | None = None
    """The run metadata found next to the answers (``answers.run.json``); None without one."""
    evaluation: dict | None = None
    """How, against which gold and with which code this report was computed."""

    def as_dict(self) -> dict:
        def line(metrics: SliceMetrics) -> dict:
            return {
                "count": metrics.count,
                "number_accuracy": metrics.number_accuracy,
                "list": {
                    "precision": metrics.list_precision,
                    "recall": metrics.list_recall,
                    "f1": metrics.list_f1,
                },
                "citations": {
                    "per_citation": metrics.citations_per_citation,
                    "per_question": metrics.citations_per_question,
                },
                "route_accuracy": metrics.route_accuracy,
                "provenance": {
                    "total": metrics.provenance_total,
                    "correct": metrics.provenance_correct,
                    "accuracy": metrics.provenance_accuracy,
                    "number_right_provenance_wrong": metrics.number_right_provenance_wrong,
                },
                "refused_ratio": metrics.refused / metrics.count if metrics.count else None,
                "latency_ms": {"mean": metrics.latency_mean, "p95": metrics.latency_p95},
                "tokens": {"input": metrics.tokens_in, "output": metrics.tokens_out},
                "cost": metrics.cost if metrics.cost_known else None,
            }

        return {
            "overall": line(self.overall),
            "refusal": {
                "overall": refusal_pr(self.questions),
                **{
                    subset: refusal_pr(self.questions, subset)
                    for subset in sorted({v.subset for v in self.questions})
                },
            },
            "slices": {
                f"{subset}/{category}": line(metrics) for (subset, category), metrics in self.slices.items()
            },
            "by_route": {
                f"{subset}/{route}": line(metrics) for (subset, route), metrics in self.by_route.items()
            },
            "unmatched_gold": self.unmatched_gold,
            "unmatched_answers": self.unmatched_answers,
            "run": self.run,
            "evaluation": self.evaluation,
        }


def _price_table(path: Path) -> dict:
    if not Path(path).exists():
        return {}
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return raw.get("prices", {})


def question_cost(answer: Answer, prices: dict, model: str | None) -> float | None:
    """The question's cost, or None when the model has no price row — the
    token numbers are always reported, the cost is not invented."""
    if model is None or model not in prices:
        return None
    row = prices[model]
    return (answer.tokens.input / 1_000_000) * row.get("input", 0.0) + (answer.tokens.output / 1_000_000) * row.get(
        "output", 0.0
    )


def evaluate(
    answers: list[Answer],
    gold: list[GoldItem],
    kb: KnowledgeBase | None = None,
    prices: dict | Path | None = None,
    model: str | None = None,
    dataset_db: Path | None = None,
) -> Report:
    """Score the answers against the gold, grouped by subset, category and route.

    Gold lines without an answer and answers without a gold line are reported
    back by id instead of silently dropped — a pairing bug must be visible.
    ``dataset_db`` is the dataset database, opened read-only for the SQL
    provenance replay; without it the provenance of database questions is not
    judged, and the report's totals say so by staying empty.
    """
    if isinstance(prices, (str, Path)):
        prices = _price_table(Path(prices))
    prices = prices or {}
    by_id = {item.question_id: item for item in gold}
    slices: dict[tuple[str, str], SliceMetrics] = {}
    by_route: dict[tuple[str, str], SliceMetrics] = {}
    overall = SliceMetrics()
    questions: list[QuestionVerdict] = []
    used: set[str] = set()
    needs_db = any(
        item.route in DATABASE_ROUTES or answer.route in DATABASE_ROUTES
        for answer in answers for item in [by_id.get(answer.question_id)] if item is not None
    )
    connection = connect_dataset(Path(dataset_db)) if needs_db and dataset_db else None
    try:
        for answer in answers:
            item = by_id.get(answer.question_id)
            if item is None:
                continue
            used.add(answer.question_id)
            verdict = _verdict(item, answer, kb, prices, model, connection)
            questions.append(verdict)
            slices.setdefault((item.subset, item.category), SliceMetrics()).add(verdict)
            by_route.setdefault((item.subset, item.route), SliceMetrics()).add(verdict)
            by_route.setdefault(("all", item.route), SliceMetrics()).add(verdict)
            overall.add(verdict)
    finally:
        if connection is not None:
            connection.close()
    return Report(
        questions=questions,
        slices=slices,
        by_route=by_route,
        overall=overall,
        unmatched_gold=[item.question_id for item in gold if item.question_id not in used],
        unmatched_answers=[answer.question_id for answer in answers if answer.question_id not in by_id],
    )


def _verdict(
    item: GoldItem, answer: Answer, kb, prices: dict, model: str | None, connection=None
) -> QuestionVerdict:
    verdict = QuestionVerdict(
        question_id=item.question_id,
        subset=item.subset,
        category=item.category,
        answer_type=answer.answer_type,
        refused=answer.answer_type == "refusal",
        should_refuse=item.category in REFUSAL_CATEGORIES,
        latency_ms=answer.latency_ms,
        tokens_in=answer.tokens.input,
        tokens_out=answer.tokens.output,
        cost=question_cost(answer, prices, model),
        route_expected=item.route,
        route_correct=answer.route == item.route,
    )
    if item.route in DATABASE_ROUTES or answer.route in DATABASE_ROUTES:
        verdict.provenance = (
            sql_provenance(connection, answer.sql, item, answer) if connection is not None else None
        )
    if verdict.should_refuse:
        return verdict
    if item.category == "number":
        verdict.number_correct = number_correct(item, answer)
    elif item.category == "list":
        matched, predicted, gold_total = list_counts(item, answer)
        verdict.list_matched, verdict.list_predicted, verdict.list_gold = matched, predicted, gold_total
        verdict.list_precision, verdict.list_recall, verdict.list_f1 = _prf(matched, predicted, gold_total)
    if answer.citations and kb is not None:
        verdict.citations_correct = sum(
            citation_correct(kb, citation.model_dump(), item.citation_pages)
            for citation in answer.citations
        )
        verdict.citations_total = len(answer.citations)
    return verdict

"""The metrics against hand-built predictions and gold (P0 task 7.2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from prospectus_qa.agent.schema import Answer, AnswerValue
from prospectus_qa.eval.gold import GoldItem
from prospectus_qa.eval.metrics import (
    citation_correct,
    evaluate,
    list_counts,
    number_correct,
    refusal_pr,
)

GOLD_BASE = {"reviewed": True, "subset": "official"}


def gold(**overrides) -> GoldItem:
    fields = {
        "question_id": "q3",
        "question": "募集资金合计多少？",
        "category": "number",
        "value": 1000.0,
        "unit": "元",
        **GOLD_BASE,
    }
    fields.update(overrides)
    return GoldItem(**fields)


def answer(**overrides) -> Answer:
    fields = {
        "question_id": "q3",
        "answer": "1000 元。",
        "answer_type": "number",
        "value": AnswerValue(number=1000.0, unit="元"),
        "latency_ms": 100,
        "tokens": {"input": 10, "output": 1},
    }
    fields.update(overrides)
    return Answer(**fields)


class TestNumberMetric:
    def test_within_half_percent_is_correct(self) -> None:
        assert number_correct(gold(), answer(value=AnswerValue(number=1004.0, unit="元")))
        assert not number_correct(gold(), answer(value=AnswerValue(number=1006.0, unit="元")))

    def test_money_units_unify_to_yuan(self) -> None:
        item = gold(value=93869.10, unit="万元")
        assert number_correct(item, answer(value=AnswerValue(number=938691000.0, unit="元")))
        assert not number_correct(item, answer(value=AnswerValue(number=938691.0, unit="元")))

    def test_unitless_counts_compare_as_is(self) -> None:
        item = gold(value=243.0, unit=None)
        assert number_correct(item, answer(value=AnswerValue(number=243.0)))

    def test_missing_number_is_wrong(self) -> None:
        assert not number_correct(gold(), answer(answer_type="text", value=AnswerValue()))

    def test_zero_gold_needs_exact_zero(self) -> None:
        assert number_correct(gold(value=0.0), answer(value=AnswerValue(number=0.0)))
        assert not number_correct(gold(value=0.0), answer(value=AnswerValue(number=1.0)))


class TestListMetric:
    def test_counts_of_a_partial_match(self) -> None:
        item = gold(category="list", answer="", items=["甲", "乙", "丙"])
        predicted = answer(answer_type="list", items=["甲", "乙", "丁"], value=AnswerValue())
        assert list_counts(item, predicted) == (2, 3, 3)

    def test_aliases_match(self) -> None:
        item = gold(category="list", answer="", items=["技术风险"], aliases={"技术风险": ["技术或产品风险"]})
        predicted = answer(answer_type="list", items=["技术或产品风险"], value=AnswerValue())
        assert list_counts(item, predicted) == (1, 1, 1)

    def test_duplicates_do_not_inflate_recall(self) -> None:
        item = gold(category="list", answer="", items=["甲", "乙"])
        predicted = answer(answer_type="list", items=["甲", "甲", "甲"], value=AnswerValue())
        assert list_counts(item, predicted) == (1, 3, 2)


class TestCitationMetric:
    def test_verbatim_and_allowed_page_is_correct(self, sample_kb) -> None:
        row = sample_kb.connection.execute(
            "SELECT page_no, text FROM pages WHERE doc_id='d' AND page_no=1"
        ).fetchone()
        quote = row[1][:20]
        citation = {"doc_id": "d", "pdf_page": row[0], "printed_page": "1-1-1", "quote": quote}
        assert citation_correct(sample_kb, citation, [])
        assert citation_correct(sample_kb, citation, [row[0]])
        assert not citation_correct(sample_kb, citation, [99])

    def test_a_rewritten_quote_is_wrong(self, sample_kb) -> None:
        citation = {"doc_id": "d", "pdf_page": 1, "printed_page": "1-1-1", "quote": "这句原页上没有"}
        assert not citation_correct(sample_kb, citation, [])


class TestRefusalPR:
    def test_precision_and_recall_over_a_mixed_set(self) -> None:
        verdicts = [
            # should refuse, refused: true positive
            _verdict("q1", "refusal", refused=True, should_refuse=True),
            # should refuse, answered: false negative
            _verdict("q2", "refusal", refused=False, should_refuse=True),
            # answerable, refused: false positive
            _verdict("q3", "number", refused=True, should_refuse=False),
            # answerable, answered: true negative
            _verdict("q4", "number", refused=False, should_refuse=False),
        ]
        scores = refusal_pr(verdicts)
        assert scores == {"precision": 0.5, "recall": 0.5}

    def test_no_predictions_gives_none_not_zero(self) -> None:
        assert refusal_pr([_verdict("q1", "number", refused=False, should_refuse=False)]) == {
            "precision": None,
            "recall": None,
        }


def _verdict(qid: str, category: str, *, refused: bool, should_refuse: bool):
    from prospectus_qa.eval.metrics import QuestionVerdict

    return QuestionVerdict(
        question_id=qid,
        subset="official",
        category=category,
        answer_type="refusal" if refused else "number",
        refused=refused,
        should_refuse=should_refuse,
        latency_ms=0,
        tokens_in=0,
        tokens_out=0,
    )


class TestEvaluate:
    def test_slices_overall_and_unmatched(self, tmp_path: Path) -> None:
        golds = [
            gold(value=1000.0, unit="元"),
            gold(question_id="q6", category="list", answer="", items=["甲", "乙"]),
            gold(question_id="q8", category="refusal", answer="未收录。"),
            gold(question_id="s9", question="补充题", category="number", value=50.0, unit="%",
                 subset="supplementary"),
        ]
        answers = [
            answer(value=AnswerValue(number=1002.0, unit="元")),
            answer(question_id="q6", answer_type="list", items=["甲", "乙", "丙"], value=AnswerValue()),
            answer(question_id="q8", answer_type="refusal", answer="知识库未收录该公司。", value=AnswerValue(),
                   citations=[]),
            answer(question_id="s9", value=AnswerValue(number=50.0, unit="%")),
            answer(question_id="zz", answer="没有 gold 的题", value=AnswerValue()),
        ]
        report = evaluate(answers, golds)
        assert report.unmatched_gold == []
        assert report.unmatched_answers == ["zz"]
        assert report.overall.count == 4
        assert ("official", "number") in report.slices and ("supplementary", "number") in report.slices
        number_slice = report.slices[("official", "number")]
        assert number_slice.number_accuracy == 1.0
        list_slice = report.slices[("official", "list")]
        assert list_slice.list_precision == pytest.approx(2 / 3)
        assert list_slice.list_recall == 1.0
        refusal = report.as_dict()["refusal"]["overall"]
        assert refusal == {"precision": 1.0, "recall": 1.0}

    def test_cost_uses_the_price_table_and_marks_the_unknown(self) -> None:
        prices = {"qwen4-35b-a3b": {"input": 2.0, "output": 8.0}}
        golds = [gold(), gold(question_id="q9", question="另一题", category="number", value=1.0, unit="元")]
        answers = [answer(), answer(question_id="q9", value=AnswerValue(number=1.0, unit="元"))]
        report = evaluate(answers, golds, prices=prices, model="qwen4-35b-a3b")
        per_question = (10 / 1e6) * 2.0 + (1 / 1e6) * 8.0
        assert report.overall.cost == pytest.approx(per_question * 2)  # both questions cost the same
        assert report.overall.cost_known == 2
        no_cost = evaluate(answers, golds, prices=prices, model="unknown-model")
        assert no_cost.overall.cost == 0.0 and no_cost.overall.cost_known == 0


# --- P0 task 7.6: the side-by-side table and the metadata a report carries ---

from prospectus_qa.eval.metrics import Report, compare_reports, format_comparison


def test_the_comparison_table_prints_missing_values_as_dashes() -> None:
    rows = {
        "default": {
            "count": 38,
            "number_accuracy": 0.9166667,
            "list_f1": None,
            "citations_per_question": 1.0,
            "refusal": {"precision": 1.0, "recall": 0.75},
            "latency_ms_mean": 12345.6,
            "latency_ms_p95": 40000,
            "tokens_input": 100000,
            "tokens_output": 5000,
            "cost": 0.1234,
            "run": {
                "profile": "stub",
                "model": "stub-model",
                "routing": "auto",
                "verifier": True,
                "single_agent": False,
                "commit": "c70aceb",
            },
        },
        "no_verifier": {
            "count": 38,
            "number_accuracy": None,
            "list_f1": 0.9,
            "citations_per_question": None,
            "refusal": {"precision": None, "recall": None},
            "latency_ms_mean": None,
            "latency_ms_p95": None,
            "tokens_input": 0,
            "tokens_output": 0,
            "cost": None,
            "run": None,
        },
    }
    table = format_comparison(rows)
    first, second = table.split("\n\n")
    assert "| default | 38 | 0.917 | – | 1.000 | P 1.000 / R 0.750 | 12346 | 40000 | 100000 | 5000 | 0.1234 |" in first
    assert "| no_verifier | 38 | – | 0.900 | – | P – / R – | – | – | 0 | 0 | – |" in first
    assert "| default | stub | stub-model | auto | on | off | – | c70aceb |" in second
    assert "| no_verifier | – | – | – | – | – | – | – |" in second


def test_a_report_states_its_run_and_how_it_was_scored() -> None:
    answers = [answer()]
    report = evaluate(answers, [gold()])
    assert report.as_dict()["run"] is None and report.as_dict()["evaluation"] is None
    report.run = {"profile": "stub"}
    report.evaluation = {"gold": []}
    payload = report.as_dict()
    assert payload["run"] == {"profile": "stub"} and payload["evaluation"] == {"gold": []}
    assert compare_reports({"a": report})["a"]["run"]["profile"] == "stub"
    assert isinstance(report, Report)

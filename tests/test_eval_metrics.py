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

GOLD_BASE = {"reviewed": True, "subset": "official", "route": "doc"}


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
    assert (
        "| default | 38 | 0.917 | – | 1.000 | – | – | P 1.000 / R 0.750 | 12346 | 40000 | 100000 | 5000 | 0.1234 |"
        in first
    )
    assert "| no_verifier | 38 | – | 0.900 | – | – | – | P – / R – | – | – | 0 | 0 | – |" in first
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


# --- P1 tasks 6.2 / 6.3: SQL provenance by read-only replay, the route dimension ---

import sqlite3

from prospectus_qa.eval.metrics import (
    PROVENANCE_CORRECT,
    PROVENANCE_FAILED,
    PROVENANCE_MISMATCH,
    PROVENANCE_MISSING,
    sql_provenance,
)

HOLDINGS = '"基金股票持仓明细"'
COUNT_OF_PINGAN = f"SELECT count(*) AS n FROM {HOLDINGS} WHERE \"股票名称\" = '平安银行'"


@pytest.fixture
def holdings_db(tmp_path):
    """The linking tests' miniature dataset database: 平安银行 ×3, 平安银行A ×1 under 000001."""
    from test_agent_linking import _write_dataset_db

    path = tmp_path / "数据.db"
    _write_dataset_db(path)
    return path


def db_gold(**overrides) -> GoldItem:
    fields = {
        **GOLD_BASE,
        "question_id": "s31",
        "question": "平安银行有几条持仓记录？",
        "category": "number",
        "answer": "3 条",
        "value": 3.0,
        "unit": None,
        "route": "sql",
        "check_sql": COUNT_OF_PINGAN,
    }
    fields.update(overrides)
    return GoldItem(**fields)


def db_answer(value: float = 3.0, sql: str | None = COUNT_OF_PINGAN, route: str = "sql") -> Answer:
    return Answer(
        question_id="s31",
        answer=f"{value:g} 条。",
        answer_type="number",
        value=AnswerValue(number=value),
        sql=sql,
        route=route,
        latency_ms=100,
        tokens={"input": 10, "output": 1},
    )


class TestSqlProvenance:
    def test_a_query_reading_the_gold_numbers_is_correct(self, holdings_db) -> None:
        # another alias, so no column is shared: the number it read is the gold query's number
        query = f"SELECT count(*) AS cnt FROM {HOLDINGS} WHERE \"股票名称\" = '平安银行'"
        assert sql_provenance(sqlite3.connect(holdings_db), query, db_gold(), db_answer(sql=query)) == PROVENANCE_CORRECT

    def test_a_query_reading_other_numbers_is_a_mismatch(self, holdings_db) -> None:
        query = f"SELECT count(*) AS n FROM {HOLDINGS} WHERE \"股票代码\" = '000001'"  # 4: counts 平安银行A too
        connection = sqlite3.connect(holdings_db)
        assert sql_provenance(connection, query, db_gold(), db_answer(value=4, sql=query)) == PROVENANCE_MISMATCH
        # a shared column is compared row for row, as a multiset
        grouped = f'SELECT "股票名称", count(*) AS n FROM {HOLDINGS} GROUP BY "股票名称"'
        assert sql_provenance(connection, grouped, db_gold(), db_answer(sql=grouped)) == PROVENANCE_MISMATCH

    def test_a_query_that_breaks_the_rules_or_is_absent(self, holdings_db) -> None:
        connection = sqlite3.connect(holdings_db)
        write = f'UPDATE {HOLDINGS} SET "市值" = 0'
        assert sql_provenance(connection, write, db_gold(), db_answer(sql=write)) == PROVENANCE_FAILED
        assert sql_provenance(connection, "   ", db_gold(), db_answer(sql="   ")) == PROVENANCE_MISSING
        assert sql_provenance(connection, None, db_gold(), db_answer(sql=None)) == PROVENANCE_MISSING

    def test_without_a_check_sql_the_result_must_hold_the_gold(self, holdings_db) -> None:
        connection = sqlite3.connect(holdings_db)
        per_name = f'SELECT "股票名称", count(*) AS n FROM {HOLDINGS} WHERE \"股票代码\" = \'000001\' GROUP BY "股票名称"'
        item = db_gold(check_sql=None)
        assert sql_provenance(connection, per_name, item, db_answer(sql=per_name)) == PROVENANCE_CORRECT
        # a money gold is sought under every money unit: 1 元 is 0.0001 万元
        small = db_gold(check_sql=None, value=0.0001, unit="万元")
        biggest = f'SELECT min("市值") FROM {HOLDINGS} WHERE "股票名称" = \'平安银行\''
        assert sql_provenance(connection, biggest, small, db_answer(value=0.0001, sql=biggest)) == PROVENANCE_CORRECT
        # a list gold needs each item among the cells
        listing = db_gold(check_sql=None, category="list", value=None, items=["平安银行", "平安银行A"], answer="")
        names = f'SELECT DISTINCT "股票名称" FROM {HOLDINGS} WHERE "股票代码\" = \'000001\''
        assert sql_provenance(connection, names, listing, db_answer(sql=names)) == PROVENANCE_CORRECT

    def test_an_empty_database_is_judged_like_any_other_result(self, holdings_db) -> None:
        connection = sqlite3.connect(holdings_db)
        nobody = f"SELECT count(*) AS n FROM {HOLDINGS} WHERE \"股票名称\" = \'不存在的银行\'"
        refusal = db_gold(category="refusal", value=None, answer="数据库中无该记录。", check_sql=nobody)
        assert sql_provenance(connection, nobody, refusal, db_answer(sql=nobody)) == PROVENANCE_CORRECT
        assert sql_provenance(connection, COUNT_OF_PINGAN, refusal, db_answer(sql=COUNT_OF_PINGAN)) == PROVENANCE_MISMATCH

    def test_a_right_number_with_an_unrelated_query_is_reported_as_such(self, holdings_db) -> None:
        wrong_query = f'SELECT max("市值") FROM {HOLDINGS}'
        report = evaluate([db_answer(sql=wrong_query)], [db_gold()], dataset_db=holdings_db)
        verdict = report.questions[0]
        assert verdict.number_correct is True and verdict.route_correct is True
        assert verdict.provenance == PROVENANCE_MISMATCH
        assert report.overall.number_accuracy == 1.0
        assert report.overall.number_right_provenance_wrong == 1
        block = report.as_dict()["overall"]["provenance"]
        assert block == {"total": 1, "correct": 0, "accuracy": 0.0, "number_right_provenance_wrong": 1}

    def test_without_a_database_the_provenance_is_not_judged(self) -> None:
        report = evaluate([db_answer()], [db_gold()])
        assert report.questions[0].provenance is None
        assert report.as_dict()["overall"]["provenance"] == {
            "total": 0, "correct": 0, "accuracy": None, "number_right_provenance_wrong": 0
        }


class TestRouteDimension:
    def test_the_report_groups_by_route_and_scores_the_route_taken(self, holdings_db) -> None:
        golds = [gold(question_id="q3", route="doc"), db_gold(), db_gold(question_id="s33")]
        answers = [
            answer(question_id="q3", route="doc"),  # the document question, on the doc route as the gold says
            db_answer(),  # s31 on sql, its query proves the number
            Answer(  # s33 answered from the document instead of the database: another route, no query
                question_id="s33",
                answer="3 条。",
                answer_type="number",
                value=AnswerValue(number=3.0),
                route="doc",
                citations=[{"doc_id": "d", "pdf_page": 1, "printed_page": "1", "quote": "三"}],
            ),
        ]
        report = evaluate(answers, golds, dataset_db=holdings_db)

        assert set(report.by_route) == {("official", "doc"), ("official", "sql"), ("all", "doc"), ("all", "sql")}
        payload = report.as_dict()
        assert set(payload["by_route"]) == {"official/doc", "official/sql", "all/doc", "all/sql"}
        assert payload["by_route"]["official/sql"]["count"] == 2
        assert payload["overall"]["route_accuracy"] == 2 / 3
        # both sql golds are judged for provenance (also the one answered elsewhere); one is proven
        assert report.overall.provenance_total == 2 and report.overall.provenance_correct == 1
        assert report.questions[0].provenance is None  # a document question has no query to replay
        assert compare_reports({"a": report})["a"]["route_accuracy"] == 2 / 3

    def test_citations_of_a_hybrid_answer_are_still_document_citations(self) -> None:
        # without a knowledge base nothing is checked; with one, a hybrid answer's
        # citations go through the same page test as a doc answer's
        hybrid = db_gold(route="hybrid", check_sql=None)
        cited = db_answer(
            sql=f'SELECT count(*) AS n FROM {HOLDINGS} WHERE \"股票名称\" = \'平安银行\'', route="hybrid"
        )
        cited.citations = [{"doc_id": "d", "pdf_page": 1, "printed_page": "1", "quote": "三"}]
        report = evaluate([cited], [hybrid])
        verdict = report.questions[0]
        assert verdict.citations_total is None  # no knowledge base: the citation check is skipped
        assert verdict.provenance is None and verdict.route_correct is True

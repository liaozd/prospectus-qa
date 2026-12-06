"""The gold set loader (P0 task 7.1)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from prospectus_qa.eval.gold import GoldError, GoldItem, load_gold

FULL = {
    "question_id": "q3",
    "question": "苏州东微半导体本次募集资金投资项目拟投入募集资金合计多少？",
    "category": "number",
    "value": 93869.10,
    "unit": "万元",
    "citation_pages": [309],
    "reviewed": True,
    "route": "doc",
}
LIST_GOLD = {
    "question_id": "q6",
    "question": "列出苏州东微半导体招股意向书披露的全部风险因素（按类别）。",
    "category": "list",
    "answer": "共七大类。",
    "items": ["技术风险", "经营风险", "政策风险"],
    "aliases": {"技术风险": ["技术或产品风险"]},
    "citation_pages": [16, 17],
    "reviewed": True,
    "route": "doc",
}
SQL_GOLD = {
    "question_id": "s31",
    "question": "股票300672在20211231的收盘价是多少？",
    "category": "number",
    "answer": "185.50 元",
    "value": 185.50,
    "unit": "元",
    "reviewed": True,
    "route": "sql",
    "check_sql": (
        'SELECT "收盘价(元)" FROM "A股票日行情表" '
        'WHERE "股票代码" = \'300672\' AND "交易日" = \'20211231\''
    ),
}


def _write(tmp_path: Path, records: list[dict], name: str = "official.jsonl") -> Path:
    path = tmp_path / name
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n", encoding="utf-8"
    )
    return path


class TestLoading:
    def test_full_load_stamps_the_subset(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [FULL, LIST_GOLD])
        items = load_gold(path)
        assert [item.question_id for item in items] == ["q3", "q6"]
        assert all(item.subset == "official" for item in items)
        number = items[0]
        assert (number.value, number.unit, number.citation_pages, number.reviewed) == (
            93869.10, "万元", [309], True
        )
        listing = items[1]
        assert listing.aliases == {"技术风险": ["技术或产品风险"]}
        assert [item.route for item in items] == ["doc", "doc"]
        assert items[0].check_sql is None

    def test_subset_parameter_overrides_the_stem(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [FULL], name="extra.jsonl")
        assert all(item.subset == "supplementary" for item in load_gold(path, subset="supplementary"))

    def test_blank_lines_are_skipped(self, tmp_path: Path) -> None:
        path = tmp_path / "official.jsonl"
        path.write_text(
            "\n" + json.dumps(FULL, ensure_ascii=False) + "\n\n", encoding="utf-8"
        )
        assert len(load_gold(path)) == 1


class TestShapeErrors:
    def test_missing_required_field_reports_the_line(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [FULL, {"question_id": "q9", "question": "无类别的问题"}])
        with pytest.raises(GoldError, match=r"official\.jsonl:2"):
            load_gold(path)

    def test_broken_json_reports_the_line(self, tmp_path: Path) -> None:
        path = tmp_path / "official.jsonl"
        path.write_text("{not json}\n", encoding="utf-8")
        with pytest.raises(GoldError, match=r"official\.jsonl:1"):
            load_gold(path)

    def test_non_object_line_reports_the_line(self, tmp_path: Path) -> None:
        path = tmp_path / "official.jsonl"
        path.write_text('[1, 2, 3]\n', encoding="utf-8")
        with pytest.raises(GoldError, match=r"official\.jsonl:1"):
            load_gold(path)

    def test_unknown_category_reports_the_line(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [dict(FULL, question_id="q9", category="quiz")])
        with pytest.raises(GoldError, match=r"official\.jsonl:1"):
            load_gold(path)

    def test_extra_fields_are_rejected(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [dict(FULL, grader="someone")])
        with pytest.raises(GoldError, match=r"official\.jsonl:1"):
            load_gold(path)


class TestCategoryContracts:
    def test_number_gold_needs_value(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [dict(FULL, value=None)])
        with pytest.raises(GoldError, match=r":1: a number gold needs value"):
            load_gold(path)

    def test_number_gold_may_be_unitless(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [dict(FULL, unit=None)])  # a count has no unit to give
        item = load_gold(path)[0]
        assert item.value == 93869.10 and item.unit is None

    def test_list_gold_needs_items(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [dict(LIST_GOLD, items=[])])
        with pytest.raises(GoldError, match=r":1: a list gold needs items"):
            load_gold(path)

    def test_refusal_gold_needs_wording_and_no_values(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [{
            "question_id": "q8",
            "question": "湖南长远锂业股份有限公司本次发行股数是多少？",
            "category": "refusal",
            "route": "none",
        }])
        with pytest.raises(GoldError, match=r"needs the refusal wording"):
            load_gold(path)
        path = _write(tmp_path, [{
            "question_id": "q8",
            "question": "湖南长远锂业股份有限公司本次发行股数是多少？",
            "category": "refusal",
            "answer": "知识库未收录该公司。",
            "value": 5.0,
            "route": "none",
        }])
        with pytest.raises(GoldError, match=r"carries no value"):
            load_gold(path)

    def test_undisclosed_counts_as_a_refusal_shape(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [{
            "question_id": "q5",
            "question": "苏州东微半导体本次每股发行价格是多少？",
            "category": "undisclosed",
            "answer": "招股意向书未披露发行价格。",
            "route": "doc",
            "citation_pages": [30],
            "reviewed": True,
        }])
        item = load_gold(path)[0]
        assert isinstance(item, GoldItem) and item.category == "undisclosed"


class TestRouteContracts:
    def test_a_missing_route_reports_the_line(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [FULL, {key: value for key, value in FULL.items() if key != "route"}])
        with pytest.raises(GoldError, match=r"official\.jsonl:2"):
            load_gold(path)

    def test_an_unknown_route_is_rejected(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [dict(FULL, route="google")])
        with pytest.raises(GoldError, match=r"official\.jsonl:1"):
            load_gold(path)

    def test_none_is_for_refusals_only(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [dict(FULL, route="none")])
        with pytest.raises(GoldError, match=r":1: a none-route gold is a refusal"):
            load_gold(path)

    def test_an_answerable_refusal_takes_the_route_that_refuses(self, tmp_path: Path) -> None:
        # an empty database is a sql-route refusal: the query proves the emptiness
        path = _write(tmp_path, [dict(SQL_GOLD, category="refusal", value=None, unit=None,
                                      answer="数据库中无该记录。")])
        assert load_gold(path)[0].route == "sql"

    def test_check_sql_belongs_to_database_golds(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [dict(FULL, check_sql="SELECT 1")])
        with pytest.raises(GoldError, match=r":1: check_sql belongs to a sql or hybrid gold"):
            load_gold(path)
        path = _write(tmp_path, [dict(SQL_GOLD, check_sql="  ")])
        with pytest.raises(GoldError, match=r":1: check_sql must not be empty"):
            load_gold(path)

    def test_a_database_gold_loads_with_its_check_sql(self, tmp_path: Path) -> None:
        item = load_gold(_write(tmp_path, [SQL_GOLD]))[0]
        assert item.route == "sql" and item.value == 185.50 and item.unit == "元"
        assert item.check_sql.startswith('SELECT "收盘价(元)" FROM "A股票日行情表"')
        assert load_gold(_write(tmp_path, [dict(SQL_GOLD, route="hybrid", check_sql=None)]))[0].check_sql is None


class TestAltValues:
    def test_alt_values_belong_to_number_golds_only(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [dict(FULL, alt_values=[5463.69])])
        assert load_gold(path)[0].alt_values == [5463.69]
        path = _write(tmp_path, [dict(LIST_GOLD, alt_values=[1.0])])
        with pytest.raises(GoldError, match=r":1: alt_values belongs to a number gold"):
            load_gold(path)

    def test_a_contradictory_prospectus_accepts_either_figure(self, tmp_path: Path) -> None:
        from prospectus_qa.agent.schema import Answer, AnswerValue
        from prospectus_qa.eval.metrics import number_correct

        item = load_gold(_write(tmp_path, [dict(FULL, value=5363.69, alt_values=[5463.69])]))[0]
        from_table = Answer(
            question_id="q3",
            answer="按报表相减 5,463.69 万元。",
            answer_type="number",
            value=AnswerValue(number=5463.69, unit="万元"),
        )
        assert number_correct(item, from_table)
        assert number_correct(item, Answer(question_id="q3", answer="x", answer_type="number",
                                           value=AnswerValue(number=5363.69, unit="万元")))
        assert not number_correct(item, Answer(question_id="q3", answer="x", answer_type="number",
                                               value=AnswerValue(number=5400.0, unit="万元")))

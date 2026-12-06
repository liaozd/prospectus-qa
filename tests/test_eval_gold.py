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
        }])
        with pytest.raises(GoldError, match=r"needs the refusal wording"):
            load_gold(path)
        path = _write(tmp_path, [{
            "question_id": "q8",
            "question": "湖南长远锂业股份有限公司本次发行股数是多少？",
            "category": "refusal",
            "answer": "知识库未收录该公司。",
            "value": 5.0,
        }])
        with pytest.raises(GoldError, match=r"carries no value"):
            load_gold(path)

    def test_undisclosed_counts_as_a_refusal_shape(self, tmp_path: Path) -> None:
        path = _write(tmp_path, [{
            "question_id": "q5",
            "question": "苏州东微半导体本次每股发行价格是多少？",
            "category": "undisclosed",
            "answer": "招股意向书未披露发行价格。",
            "citation_pages": [30],
            "reviewed": True,
        }])
        item = load_gold(path)[0]
        assert isinstance(item, GoldItem) and item.category == "undisclosed"

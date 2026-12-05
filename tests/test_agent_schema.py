"""The output contract: the assignment's JSON schema, discipline gates, JSONL."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from prospectus_qa.agent import (
    Answer,
    AnswerError,
    AnswerValue,
    Citation,
    check_discipline,
    read_questions,
    write_answers,
)


def make_answer(**overrides) -> Answer:
    fields = {
        "question_id": "q1",
        "answer": "本次公开发行股数为 16,844,092 股，占发行后总股本的 25.00%。",
        "answer_type": "number",
        # The assignment's unit vocabulary has 股 but no 万股, so the value is
        # stated in 股 even when the prospectus prints 万股.
        "value": AnswerValue(number=16844092.0, unit="股"),
        "citations": [Citation(doc_id="f587", pdf_page=3, printed_page="1-1-2", quote="发行股数 1,684.4092 万股")],
        "route": "doc",
    }
    fields.update(overrides)
    return Answer(**fields)


def test_the_assignment_example_shape_round_trips() -> None:
    answer = make_answer()

    assert answer.model_dump() == {
        "question_id": "q1",
        "answer": answer.answer,
        "answer_type": "number",
        "value": {"number": 16844092.0, "unit": "股"},
        "items": [],
        "citations": [answer.citations[0].model_dump()],
        "sql": None,
        "route": "doc",
        "confidence": 0.0,
        "latency_ms": 0,
        "tokens": {"input": 0, "output": 0},
    }


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        make_answer(answerer="someone")


def test_discipline_gates_per_answer_type() -> None:
    check_discipline(make_answer())

    with pytest.raises(AnswerError, match="must carry value.number"):
        check_discipline(make_answer(value=AnswerValue()))
    with pytest.raises(AnswerError, match="must carry items"):
        check_discipline(make_answer(answer_type="list", items=[], value=AnswerValue()))
    with pytest.raises(AnswerError, match="must not carry a number"):
        check_discipline(make_answer(answer_type="refusal", value=AnswerValue(number=5), citations=[]))
    with pytest.raises(AnswerError, match="must cite at least one span"):
        check_discipline(make_answer(citations=[]))


def test_a_refusal_without_a_document_carries_no_citations() -> None:
    refusal = make_answer(answer_type="refusal", answer="知识库中未收录该公司。", value=AnswerValue(), citations=[], route="none")

    check_discipline(refusal)
    assert refusal.citations == []


def test_jsonl_round_trip_keeps_the_order(tmp_path: Path) -> None:
    questions = tmp_path / "questions.jsonl"
    questions.write_text(
        "\n".join(json.dumps({"question_id": f"q{i}", "question": f"问题{i}"}) for i in range(8)) + "\n",
        encoding="utf-8",
    )

    pairs = read_questions(questions)

    assert [(qid, text) for qid, text in pairs] == [(f"q{i}", f"问题{i}") for i in range(8)]

    answers = [make_answer(question_id=qid) for qid, _ in pairs]
    out = tmp_path / "answers.jsonl"
    write_answers(out, answers)

    lines = out.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 8
    assert [json.loads(line)["question_id"] for line in lines] == [f"q{i}" for i in range(8)]
    assert Answer(**json.loads(lines[3])).question_id == "q3"


def test_a_question_line_missing_fields_is_reported_with_its_line(tmp_path: Path) -> None:
    bad = tmp_path / "questions.jsonl"
    bad.write_text('{"question_id": "q1", "question": "问题"}\n{"question_id": "q2"}\n', encoding="utf-8")

    with pytest.raises(ValueError, match=r"questions.jsonl:2"):
        read_questions(bad)


def test_discipline_gates_per_route() -> None:
    # doc: citations yes, sql no
    check_discipline(make_answer())
    with pytest.raises(AnswerError, match="must not carry sql"):
        check_discipline(make_answer(sql="SELECT 1"))

    # sql: provenance is the query, never a document citation
    sql_answer = make_answer(
        answer="该股票当日收盘价为 185.50 元。",
        value=AnswerValue(number=185.5, unit="元"),
        citations=[],
        sql="SELECT \"收盘价(元)\" FROM A股票日行情表 WHERE 股票代码='300672'",
        route="sql",
    )
    check_discipline(sql_answer)
    with pytest.raises(AnswerError, match="must carry its query"):
        check_discipline(make_answer(value=AnswerValue(number=185.5, unit="元"), citations=[], route="sql"))
    with pytest.raises(AnswerError, match="must not carry document citations"):
        check_discipline(make_answer(sql="SELECT 1", route="sql"))

    # hybrid: both sources, both provenances
    hybrid = make_answer(
        sql="SELECT 1",
        citations=[Citation(doc_id="f587", pdf_page=3, printed_page="1-1-2", quote="发行股数 1,684.4092 万股")],
        route="hybrid",
    )
    check_discipline(hybrid)
    with pytest.raises(AnswerError, match="must carry its query"):
        check_discipline(make_answer(route="hybrid"))
    with pytest.raises(AnswerError, match="must cite at least one span"):
        check_discipline(make_answer(citations=[], sql="SELECT 1", route="hybrid"))

    # refusals on the sql and hybrid routes may keep the query as provenance
    sql_refusal = make_answer(
        answer_type="refusal",
        answer="数据库无该记录。",
        value=AnswerValue(),
        citations=[],
        sql="SELECT * FROM A股票日行情表 WHERE 交易日='20220104'",
        route="sql",
    )
    check_discipline(sql_refusal)
    hybrid_refusal = make_answer(
        answer_type="refusal", answer="未能确认。", value=AnswerValue(), citations=[], sql="SELECT 1", route="hybrid"
    )
    check_discipline(hybrid_refusal)

    # none-route answers stay plain
    with pytest.raises(AnswerError, match="must not carry sql"):
        check_discipline(
            make_answer(answer_type="refusal", answer="未收录。", value=AnswerValue(), citations=[], sql="SELECT 1", route="none")
        )

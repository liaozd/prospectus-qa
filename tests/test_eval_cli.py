"""The evaluation commands: what a report carries, the side-by-side table, one-line errors (P0 7.6)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_runinfo import metadata

from prospectus_qa import cli
from prospectus_qa.agent.schema import Answer, AnswerError, AnswerValue, read_answers, write_answers
from prospectus_qa.runinfo import file_digest, run_metadata_path, write_run_metadata


def _gold_line(qid: str, reviewed: bool = True) -> str:
    record = {
        "question_id": qid,
        "question": f"{qid} 募集资金多少？",
        "category": "number",
        "answer": "100 元",
        "value": 100.0,
        "unit": "元",
        "citation_pages": [],
        "reviewed": reviewed,
        "route": "doc",
    }
    return json.dumps(record, ensure_ascii=False) + "\n"


def _answer(qid: str = "q1") -> Answer:
    return Answer(
        question_id=qid,
        answer="100 元。",
        answer_type="number",
        value=AnswerValue(number=100.0, unit="元"),
        latency_ms=100,
        tokens={"input": 10, "output": 1},
    )


def _gold_dir(tmp_path: Path, lines: str) -> Path:
    gold = tmp_path / "gold"
    gold.mkdir()
    (gold / "official.jsonl").write_text(lines, encoding="utf-8")
    return gold


def _evaluate(tmp_path: Path, answers: Path, gold: Path, *extra: str) -> tuple[int, dict, str]:
    report_path = tmp_path / "report.json"
    code = cli.manage_main([
        "evaluate", "--config-dir", str(tmp_path / "config"), "--kb", str(tmp_path / "absent.sqlite"),
        "--answers", str(answers), "--gold-dir", str(gold), "-o", str(report_path), *extra,
    ])
    return code, json.loads(report_path.read_text(encoding="utf-8")), ""


def test_the_report_carries_the_run_metadata_and_the_gold_digests(tmp_path, capsys) -> None:
    gold = _gold_dir(tmp_path, _gold_line("q1") + _gold_line("q2", reviewed=False))
    answers = tmp_path / "run" / "answers.jsonl"
    write_answers(answers, [_answer("q1")])
    write_run_metadata(run_metadata_path(answers), metadata(question_count=1))

    # --kb points away from the repository's own knowledge base
    assert (
        cli.manage_main([
            "evaluate", "--config-dir", str(tmp_path / "config"), "--kb", str(tmp_path / "absent.sqlite"),
            "--answers", str(answers), "--gold-dir", str(gold), "-o", str(tmp_path / "report.json"),
        ])
        == 0
    )
    captured = capsys.readouterr()
    payload = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert json.loads(captured.out) == payload  # stdout and --output agree
    assert "1 question(s) scored" in captured.err
    assert "no knowledge base" in captured.err

    assert payload["run"]["profile"] == "stub"
    assert payload["run"]["chat"]["model"] == "stub-model"
    assert payload["run"]["variants"]["verifier"] is True
    gold_file = payload["evaluation"]["gold"]
    assert len(gold_file) == 1
    assert gold_file[0]["items"] == 2 and gold_file[0]["reviewed"] == 1  # the report says what is verified
    assert gold_file[0]["sha256"] == file_digest(gold / "official.jsonl")
    assert payload["evaluation"]["knowledge_base"] is None
    assert payload["evaluation"]["priced_model"] is None
    assert payload["overall"]["number_accuracy"] == 1.0
    assert payload["unmatched_gold"] == ["q2"]


def test_without_a_sidecar_the_report_says_what_it_cannot_know(tmp_path, capsys) -> None:
    gold = _gold_dir(tmp_path, _gold_line("q1"))
    answers = tmp_path / "answers.jsonl"
    write_answers(answers, [_answer()])

    assert cli.manage_main([
        "evaluate", "--config-dir", str(tmp_path / "config"), "--kb", str(tmp_path / "absent.sqlite"),
        "--answers", str(answers), "--gold-dir", str(gold),
    ]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["run"] is None
    assert "no run metadata" in captured.err and "cannot say which profile" in captured.err


def test_the_cost_is_billed_at_the_chat_model_the_run_names(tmp_path) -> None:
    gold = _gold_dir(tmp_path, _gold_line("q1"))
    prices = tmp_path / "prices.yaml"
    prices.write_text("prices:\n  stub-model:\n    input: 2.0\n    output: 0.0\n", encoding="utf-8")
    with_run = tmp_path / "with" / "answers.jsonl"
    write_answers(with_run, [_answer()])
    write_run_metadata(run_metadata_path(with_run), metadata())
    without_run = tmp_path / "without" / "answers.jsonl"
    write_answers(without_run, [_answer()])

    # 10 input tokens at 2.0 per million
    cost = _evaluate(tmp_path, with_run, gold, "--prices", str(prices))[1]["overall"]["cost"]
    assert cost == pytest.approx(2e-5)
    # no run metadata and no --model: the tokens are reported, the cost is not invented
    assert _evaluate(tmp_path, without_run, gold, "--prices", str(prices))[1]["overall"]["cost"] is None
    # a named model bills even without metadata
    billed = _evaluate(tmp_path, without_run, gold, "--prices", str(prices), "--model", "stub-model")[1]
    assert billed["overall"]["cost"] == pytest.approx(2e-5)
    assert billed["evaluation"]["priced_model"] == "stub-model"


def test_compare_prints_the_variants_side_by_side(tmp_path, capsys) -> None:
    gold = _gold_dir(tmp_path, _gold_line("q1") + _gold_line("q2"))
    default = tmp_path / "default" / "answers.jsonl"
    write_answers(default, [_answer()])
    write_run_metadata(run_metadata_path(default), metadata(profile="stub"))
    no_verifier = tmp_path / "no_verifier" / "answers.jsonl"
    write_answers(no_verifier, [_answer()])

    output = tmp_path / "compare.json"
    assert cli.manage_main([
        "compare", "--config-dir", str(tmp_path / "config"), "--kb", str(tmp_path / "absent.sqlite"),
        "--variant", f"default={default}", "--variant", f"no_verifier={no_verifier}",
        "--gold-dir", str(gold), "-o", str(output),
    ]) == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[0].startswith("| variant | questions | number accuracy |")
    assert "| default | 1 | 1.000 |" in lines[2]
    assert "| no_verifier | 1 | 1.000 |" in lines[3]
    # the second table names the run behind each column; an unknown one prints as a dash
    assert "| default | stub | stub-model | auto | on | off | lexical | – |" in captured.out
    assert "| no_verifier | – | – | – | – | – | – | – |" in captured.out
    assert "variant default: 1 gold question(s) unanswered" in captured.err  # q2 was never answered
    assert "compared 2 variant(s) against 2 gold question(s)" in captured.err

    comparison = json.loads(output.read_text(encoding="utf-8"))
    assert set(comparison["variants"]) == {"default", "no_verifier"}
    assert comparison["variants"]["default"]["run"]["profile"] == "stub"
    assert comparison["variants"]["no_verifier"]["run"] is None
    assert comparison["evaluation"]["gold"][0]["items"] == 2
    # the .md beside the JSON is the table that was printed, ready for the README
    assert output.with_suffix(".md").read_text(encoding="utf-8") == captured.out


def test_compare_refuses_a_single_variant_and_a_doubled_name(tmp_path, capsys) -> None:
    gold = _gold_dir(tmp_path, _gold_line("q1"))
    answers = tmp_path / "answers.jsonl"
    write_answers(answers, [_answer()])
    base = [
        "compare", "--config-dir", str(tmp_path / "config"), "--kb", str(tmp_path / "absent.sqlite"),
        "--gold-dir", str(gold),
    ]

    assert cli.manage_main([*base, "--variant", f"only={answers}"]) == 1
    assert "at least two --variant" in capsys.readouterr().err
    assert cli.manage_main([*base, "--variant", f"twice={answers}", "--variant", f"twice={answers}"]) == 1
    assert "named twice: twice" in capsys.readouterr().err
    assert cli.manage_main([*base, "--variant", f"a={answers}", "--variant", "b=absent.jsonl"]) == 1
    assert "no answers file at absent.jsonl" in capsys.readouterr().err


def test_a_broken_input_is_one_error_line_not_a_traceback(tmp_path, capsys) -> None:
    gold = _gold_dir(tmp_path, _gold_line("q1"))
    answers = tmp_path / "answers.jsonl"
    evaluate = [
        "evaluate", "--config-dir", str(tmp_path / "config"), "--kb", str(tmp_path / "absent.sqlite"),
        "--gold-dir", str(gold),
    ]

    answers.write_text(
        json.dumps(_answer().model_dump(), ensure_ascii=False) + "\n" + '{"question_id": "q2"}\n', encoding="utf-8"
    )
    assert cli.manage_main([*evaluate, "--answers", str(answers)]) == 1
    err = capsys.readouterr().err
    assert "answers.jsonl:2: not a valid answer" in err and "Traceback" not in err

    answers.write_text("{not json\n", encoding="utf-8")
    assert cli.manage_main([*evaluate, "--answers", str(answers)]) == 1
    assert "answers.jsonl:1: not a valid answer" in capsys.readouterr().err

    (gold / "official.jsonl").write_text(
        '{"question_id": "q1", "question": "题", "category": "number", "route": "doc"}\n', encoding="utf-8"
    )
    assert cli.manage_main([*evaluate, "--answers", str(tmp_path / "a.jsonl")]) == 1
    assert "official.jsonl:1: a number gold needs value" in capsys.readouterr().err

    write_answers(answers, [_answer()])
    (gold / "official.jsonl").write_text(_gold_line("q1"), encoding="utf-8")
    run_metadata_path(answers).write_text("{broken", encoding="utf-8")
    assert cli.manage_main([*evaluate, "--answers", str(answers)]) == 1
    assert "answers.run.json: not valid run metadata" in capsys.readouterr().err


def test_read_answers_names_the_broken_line(tmp_path) -> None:
    path = tmp_path / "answers.jsonl"
    write_answers(path, [_answer()])
    assert read_answers(path) == [_answer()]
    path.write_text("\n" + _answer().model_dump_json() + "\n\n", encoding="utf-8")
    assert read_answers(path) == [_answer()]  # blank lines are skipped
    path.write_text(_answer().model_dump_json() + "\n" + '{"question_id": "q9"}\n', encoding="utf-8")
    with pytest.raises(AnswerError, match=r"answers.jsonl:2: not a valid answer"):
        read_answers(path)

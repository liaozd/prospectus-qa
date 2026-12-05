"""The question pipeline against scripted stub models: refusals, gate, verifier.

The stubs are FunctionModel agents that return exactly the JSON each role would;
everything else — routing, the evidence book, the citation gate, the schema — is
the real code.
"""

from __future__ import annotations

import asyncio
from dataclasses import field
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.output import DEFAULT_OUTPUT_TOOL_NAME

from prospectus_qa.agent import Roles
from prospectus_qa.agent.gate import apply_gate
from prospectus_qa.agent.pipeline import QuestionTrace, answer_batch, answer_question
from prospectus_qa.agent.roles import (
    CitedSpan,
    Draft,
    EvidenceEntry,
    SpecialistDeps,
    SpecialistReport,
    Verification,
    build_answerer,
    build_verifier,
    register_specialist_tools,
)
from prospectus_qa.ingest import Registry, RegistryEntry
from prospectus_qa.text import is_verbatim

DOCS = "d"
BODY_SPAN = "d:2:2"  # the body-text chunk of the sample document's second page


def _respond(entry: Any) -> ModelResponse:
    if isinstance(entry, dict) and "__tool__" in entry:
        name, args = entry["__tool__"]
        return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
    if isinstance(entry, Exception):
        raise entry
    payload = {k: v for k, v in entry.items() if k != "__tool__"}
    return ModelResponse(parts=[ToolCallPart(tool_name=DEFAULT_OUTPUT_TOOL_NAME, args=payload)])


def scripted_specialist(script: list[Any]) -> Agent:
    calls = {"n": 0}

    def model_fn(messages, agent_info=None):
        entry = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        return _respond(entry)

    agent = Agent(FunctionModel(model_fn), output_type=SpecialistReport, deps_type=SpecialistDeps, retries=1)
    return register_specialist_tools(agent)


def scripted_other(output_type: type, script: list[Any]) -> Agent:
    calls = {"n": 0}

    def model_fn(messages, agent_info=None):
        entry = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        return _respond(entry)

    return Agent(FunctionModel(model_fn), output_type=output_type, retries=1)


def raise_specialist() -> Agent:
    def boom(messages, agent_info=None):
        raise AssertionError("no model call was expected")

    agent = Agent(FunctionModel(boom), output_type=SpecialistReport, deps_type=SpecialistDeps)
    return register_specialist_tools(agent)


def roles_of(specialist: list[Any], answerer: list[Any] | None = None, verifier: list[Any] | None = None) -> Roles:
    return Roles(
        specialist=scripted_specialist(specialist),
        answerer=scripted_other(Draft, answerer or []),
        verifier=scripted_other(Verification, verifier or []),
        settings=None,
    )


def never_clients():
    def boom(messages, agent_info=None):
        raise AssertionError("no model call was expected")

    class Clients:
        chat = FunctionModel(boom)
        settings: dict = field(default_factory=dict)

    return Clients()


def raise_roles() -> Roles:
    return Roles(
        specialist=raise_specialist(),
        answerer=build_answerer(never_clients()),
        verifier=build_verifier(never_clients()),
        settings=None,
    )


@pytest.fixture
def kb(sample_kb):
    return sample_kb


@pytest.fixture
def registry() -> Registry:
    return Registry(
        [
            RegistryEntry(
                doc_id=DOCS,
                source_file="d.PDF",
                issuer_full="苏州东微半导体股份有限公司",
                issuer_short="东微半导体",
                doc_type="招股意向书",
            )
        ]
    )


def run(kb, registry, roles, question, qid="q1", trace=None) -> Any:
    return asyncio.run(answer_question(qid, question, kb, registry, roles, trace))


MATCHING = ["募集资金", "招股意向书", "金额"]
NOT_MATCHING = ["甲乙丙丁", "戊己庚辛", "壬癸子丑"]


def specialist_script(queries: list[str], found: bool, key_spans: list[str]) -> list[Any]:
    """Search with each phrase in turn, then report."""
    script: list[Any] = [{"__tool__": ("search_doc_tool", {"query": query})} for query in queries]
    script.append({"found": found, "notes": "要点", "key_spans": key_spans})
    return script


def draft_spec(
    answer_text: str = "答案是 16,844,092 股。",
    answer_type: str = "number",
    number: float | None = 16_844_092.0,
    unit: str | None = "股",
    spans: list[str] | None = None,
    quotes: dict[str, str] | None = None,
) -> dict:
    cited = [{"span": span, "quote": (quotes or {}).get(span)} for span in (spans or [BODY_SPAN])]
    return {
        "answer": answer_text,
        "answer_type": answer_type,
        "number": number,
        "unit": unit,
        "items": [],
        "cited_spans": cited,
        "confidence": 0.8,
    }


def test_a_company_outside_the_registry_refuses_before_any_model_call(kb, registry) -> None:
    answer = run(kb, registry, raise_roles(), "湖南长远锂业股份有限公司本次发行股数是多少？")

    assert answer.answer_type == "refusal"
    assert answer.route == "none"
    assert answer.citations == []
    assert "未收录" in answer.answer


def test_found_evidence_flows_to_a_supported_answer(kb, registry) -> None:
    roles = roles_of(
        specialist_script(MATCHING[:2], True, [BODY_SPAN]),
        [draft_spec()],
        [{"supported": True, "reason": "引用支持"}],
    )

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？")

    assert answer.answer_type == "number"
    assert answer.value.number == 16_844_092.0
    assert answer.citations[0].doc_id == DOCS
    assert answer.citations[0].pdf_page == 2
    assert answer.citations[0].printed_page == "1-1-2"
    assert is_verbatim(answer.citations[0].quote, kb_page_text(kb, DOCS, 2))


def kb_page_text(kb, doc_id, page_no) -> str:
    return kb.connection.execute(
        "SELECT text FROM pages WHERE doc_id = ? AND page_no = ?", (doc_id, page_no)
    ).fetchone()[0]


def test_fewer_than_three_searches_cannot_conclude_no_evidence(kb, registry) -> None:
    roles = roles_of(specialist_script(NOT_MATCHING[:1], False, []))
    trace = QuestionTrace(question_id="q1")

    answer = run(kb, registry, roles, "苏州东微半导体本次每股发行价格是多少？", trace=trace)

    assert answer.answer_type == "refusal"
    assert "证据不足" in answer.answer
    assert trace.specialist.get("min_effort_enforced") is True


def test_three_searches_without_evidence_and_a_hint_is_not_disclosed(kb, registry) -> None:
    roles = roles_of(specialist_script(NOT_MATCHING, False, []))

    answer = run(kb, registry, roles, "苏州东微半导体本次每股发行价格是多少？")

    assert answer.answer_type == "refusal"
    assert "未披露" in answer.answer


def test_three_searches_without_evidence_and_no_hint_is_unconfirmed(kb, registry) -> None:
    roles = roles_of(specialist_script(NOT_MATCHING, False, []))

    answer = run(kb, registry, roles, "苏州东微半导体本次募集资金投资项目拟投入募集资金合计多少？")

    assert answer.answer_type == "refusal"
    assert "未能从该文档中找到足够证据" in answer.answer


def test_a_rewritten_quote_is_replaced_by_the_page_fragment(kb, registry) -> None:
    # One character too many: not verbatim, but 27/28 similar to the page's text.
    rewritten = draft_spec(
        answer_text="见招股意向书封面。",
        answer_type="text",
        number=None,
        unit=None,
        quotes={BODY_SPAN: "募集资金投向超级结与屏蔽栅功率器件产品升级及产业化项目呀"},
    )
    roles = roles_of(
        specialist_script(MATCHING[:2], True, [BODY_SPAN]),
        [rewritten],
        [{"supported": True, "reason": "替换后的引用支持"}],
    )

    answer = run(kb, registry, roles, "苏州东微半导体股份有限公司招股意向书的封面标题是什么？")

    assert answer.answer_type == "text"
    assert len(answer.citations) == 1
    replaced = answer.citations[0].quote
    assert replaced != "募集资金投向超级结与屏蔽栅功率器件产品升级及产业化项目呀"  # the model's rewrite is gone
    assert "募集资金投向超级结" in replaced
    assert is_verbatim(replaced, kb_page_text(kb, DOCS, 2))


def test_an_unverifiable_quote_is_dropped_and_all_dropped_is_a_refusal(kb, registry) -> None:
    roles = roles_of(
        specialist_script(MATCHING[:2], True, [BODY_SPAN]),
        [
            draft_spec(
                answer_text="不知所云。",
                answer_type="text",
                number=None,
                unit=None,
                quotes={BODY_SPAN: "这一句在任何页面上都不存在，完全没有来源。"},
            )
        ],
        [{"supported": True, "reason": ""}],
    )

    answer = run(kb, registry, roles, "苏州东微半导体股份有限公司招股意向书的封面标题是什么？")

    assert answer.answer_type == "refusal"
    assert "全部被剔除" in answer.answer


def test_the_verifier_sends_the_draft_back_once_then_accepts(kb, registry) -> None:
    roles = roles_of(
        specialist_script(MATCHING[:2], True, [BODY_SPAN]),
        [draft_spec()],
        [{"supported": False, "reason": "股数与引用不一致"}, {"supported": True, "reason": "已修正"}],
    )

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？")

    assert answer.answer_type == "number"
    assert answer.confidence > 0


def test_two_unsupported_verifications_become_a_refusal(kb, registry) -> None:
    roles = roles_of(
        specialist_script(MATCHING[:2], True, [BODY_SPAN]),
        [draft_spec()],
        [{"supported": False, "reason": "数值不一致"}, {"supported": False, "reason": "仍不一致"}],
    )

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？")

    assert answer.answer_type == "refusal"
    assert "两次校验" in answer.answer


def test_a_transient_specialist_error_is_retried_after_backoff(kb, registry, monkeypatch) -> None:
    calls = {"n": 0}

    def model_fn(messages, agent_info=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bad parameter or other API misuse")
        if len(messages) == 1:
            return _respond({"__tool__": ("search_doc_tool", {"query": "募集资金"})})
        return _respond({"found": True, "notes": "要点", "key_spans": [BODY_SPAN]})

    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("prospectus_qa.agent.pipeline.asyncio.sleep", fake_sleep)
    roles = Roles(
        specialist=register_specialist_tools(
            Agent(FunctionModel(model_fn), output_type=SpecialistReport, deps_type=SpecialistDeps, retries=1)
        ),
        answerer=scripted_other(Draft, [draft_spec()]),
        verifier=scripted_other(Verification, [{"supported": True, "reason": ""}]),
        settings=None,
    )

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？")

    assert answer.answer_type == "number"  # the retry rode out the endpoint's rate limit
    assert slept == [15]


def test_the_step_limit_keeps_the_evidence_instead_of_refusing(kb, registry) -> None:
    # More scripted searches than the specialist's request budget: the loop stops
    # mid-read, and what the tools did read must still reach the answerer.
    script = [{"__tool__": ("search_doc_tool", {"query": "募集资金"})} for _ in range(12)]
    roles = roles_of(
        script,
        [draft_spec()],
        [{"supported": True, "reason": ""}],
    )
    trace = QuestionTrace(question_id="q1")

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？", trace=trace)

    assert answer.answer_type == "number"
    assert "step limit" in trace.specialist.get("stopped", "")


def test_a_text_answer_that_says_not_disclosed_becomes_a_refusal(kb, registry) -> None:
    roles = Roles(
        specialist=scripted_specialist(specialist_script(MATCHING[:2], True, [BODY_SPAN])),
        answerer=scripted_other(
            Draft,
            [draft_spec(answer_text="该金额未在文中披露，证据未给出数字。", answer_type="text", number=None, unit=None)],
        ),
        verifier=build_verifier(never_clients()),  # reached only if the coercion fails
        settings=None,
    )
    trace = QuestionTrace(question_id="q1")

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？", trace=trace)

    assert answer.answer_type == "refusal"
    assert "未在文中披露" in answer.answer
    assert answer.citations == []
    assert trace.draft.get("coerced_to_refusal")


def test_a_batch_survives_a_broken_question_and_writes_traces(tmp_path: Path, kb, registry, monkeypatch) -> None:
    # The specialist's first call anywhere raises; the pipeline must answer that
    # question with a refusal and carry on with the scripted ones.
    calls = {"n": 0}

    def specialist_fn(messages, agent_info=None):
        # The first question's every attempt fails: a permanent failure, which
        # the batch must survive. The backoff sleeps are patched out below.
        calls["n"] += 1
        if calls["n"] <= 3:
            raise RuntimeError("boom")
        if len(messages) == 1:
            return _respond({"__tool__": ("search_doc_tool", {"query": "募集资金"})})
        return _respond({"found": True, "notes": "要点", "key_spans": [BODY_SPAN]})

    roles = Roles(
        specialist=register_specialist_tools(
            Agent(FunctionModel(specialist_fn), output_type=SpecialistReport, deps_type=SpecialistDeps, retries=1)
        ),
        answerer=scripted_other(Draft, [draft_spec()]),
        verifier=scripted_other(Verification, [{"supported": True, "reason": ""}]),
        settings=None,
    )
    questions = [(f"q{i}", "苏州东微半导体本次公开发行股数是多少？") for i in range(3)]
    async def instant_sleep(_seconds):
        return None

    monkeypatch.setattr("prospectus_qa.agent.pipeline.asyncio.sleep", instant_sleep)

    answers = asyncio.run(answer_batch(kb, registry, roles, questions, traces_dir=tmp_path))

    assert [a.question_id for a in answers] == ["q0", "q1", "q2"]
    assert answers[0].answer_type == "refusal"
    assert answers[1].answer_type == "number"
    assert answers[2].answer_type == "number"
    assert sorted(path.name for path in tmp_path.glob("*.json")) == ["q0.json", "q1.json", "q2.json"]


def test_route_decides_before_the_pipeline(kb, registry) -> None:
    from prospectus_qa.agent import resolve_company

    assert resolve_company(registry, "苏州东微半导体本次公开发行股数是多少？") is not None
    assert resolve_company(registry, "湖南长远锂业股份有限公司本次发行股数是多少？") is None


def test_search_evidence_records_the_whole_block_not_the_snippet(kb) -> None:
    deps = SpecialistDeps(kb=kb, doc_id=DOCS)

    result = deps.search_hits("募集资金")

    span = result["hits"][0]["span"]
    assert span.count(":") == 2  # doc:page:block — the form the prompts teach, not a tuple
    stored = kb.connection.execute(
        "SELECT kind, text FROM blocks WHERE doc_id = ? AND page_no = ? AND block_no = ?",
        (DOCS, int(span.split(":")[1]), int(span.split(":")[2])),
    ).fetchone()
    # The snippet is the model's reading budget; the evidence book keeps what the
    # KB can prove — the block's full canonical text, with the block's own kind.
    assert deps.evidence[span].text == stored[1]
    assert deps.evidence[span].kind == stored[0]


def test_a_table_citation_without_a_quote_cites_the_whole_table_block(kb, registry) -> None:
    # A table block's first line is its header; quoting only that supports nothing.
    entry = EvidenceEntry(
        span="d:2:1",
        kind="table",
        page_no=2,
        text="项目 金额\r\n募集资金投向超级结与屏蔽栅功率器件产品升级及产业化项目。",
        rows="募集资金,93,869.10",
    )

    outcome = apply_gate(kb, {"d:2:1": entry}, [CitedSpan(span="d:2:1", quote=None)])

    assert len(outcome.citations) == 1
    assert "募集资金投向超级结" in outcome.citations[0]["quote"]  # not the header line alone
    assert is_verbatim(outcome.citations[0]["quote"], kb_page_text(kb, DOCS, 2))


def test_table_evidence_carries_page_text_and_parsed_rows(kb) -> None:
    deps = SpecialistDeps(kb=kb, doc_id=DOCS)

    deps.table(1, keyword=None)  # the sample corpus's one cross-page logical table

    head = deps.evidence["d:1:3"]
    assert head.kind == "table"
    assert head.text == "项目 金额"  # the canonical page text, the quotable part
    assert "93,869.10" in head.rows  # the parsed rows the model actually saw
    assert "10,000.00" in head.rows  # rows continued across the page boundary arrive too

    deps.read(2, 0)  # re-reading a page must not overwrite the rows away
    assert "93,869.10" in deps.evidence["d:1:3"].rows
    assert deps.evidence["d:2:1"].text == "项目 金额"

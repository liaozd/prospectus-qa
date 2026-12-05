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
from pydantic_ai.usage import RunUsage

from prospectus_qa.agent import Roles
from prospectus_qa.agent.gate import apply_gate, find_similar_fragment
from prospectus_qa.agent.pipeline import (
    QuestionTrace,
    _answerer_prompt,
    _evidence_for,
    answer_batch,
    answer_question,
)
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
STUB_USAGE = {"input_tokens": 100, "output_tokens": 10}
"""What one stubbed model request reports, so a question's token bill can be checked."""


def _respond(entry: Any) -> ModelResponse:
    if isinstance(entry, dict) and "__tool__" in entry:
        name, args = entry["__tool__"]
        return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)], usage=RunUsage(**STUB_USAGE))
    if isinstance(entry, Exception):
        raise entry
    payload = {k: v for k, v in entry.items() if k != "__tool__"}
    return ModelResponse(
        parts=[ToolCallPart(tool_name=DEFAULT_OUTPUT_TOOL_NAME, args=payload)], usage=RunUsage(**STUB_USAGE)
    )


def scripted_specialist(script: list[Any]) -> Agent:
    calls = {"n": 0}

    def model_fn(messages, agent_info=None):
        entry = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        return _respond(entry)

    agent = Agent(FunctionModel(model_fn), output_type=SpecialistReport, deps_type=SpecialistDeps, retries=1)
    return register_specialist_tools(agent)


def scripted_model(script: list[Any]):
    """A FunctionModel callback that answers with the script, repeating its last entry."""
    calls = {"n": 0}

    def model_fn(messages, agent_info=None):
        entry = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        return _respond(entry)

    return model_fn


def scripted_other(output_type: type, script: list[Any]) -> Agent:
    return Agent(FunctionModel(scripted_model(script)), output_type=output_type, retries=1)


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
    items: list[str] | None = None,
) -> dict:
    cited = [{"span": span, "quote": (quotes or {}).get(span)} for span in (spans or [BODY_SPAN])]
    return {
        "answer": answer_text,
        "answer_type": answer_type,
        "number": number,
        "unit": unit,
        "items": items or [],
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


def test_fewer_than_three_locating_attempts_cannot_conclude_no_evidence(kb, registry) -> None:
    roles = roles_of(specialist_script(NOT_MATCHING[:1], False, []))
    trace = QuestionTrace(question_id="q1")

    # A question the document-type hint says nothing about.
    answer = run(kb, registry, roles, "苏州东微半导体本次募集资金投资项目拟投入募集资金合计多少？", trace=trace)

    assert answer.answer_type == "refusal"
    assert "证据不足" in answer.answer
    assert trace.specialist.get("min_effort_enforced") is True


def test_a_hinted_question_is_not_disclosed_however_early_the_specialist_stopped(kb, registry) -> None:
    # What an 招股意向书 does not carry is a fact about the document type; it
    # holds even when the specialist stopped at the first placeholder it saw.
    roles = roles_of(specialist_script(NOT_MATCHING[:1], False, []))
    trace = QuestionTrace(question_id="q1")

    answer = run(kb, registry, roles, "苏州东微半导体本次每股发行价格是多少？", trace=trace)

    assert answer.answer_type == "refusal"
    assert "未披露" in answer.answer
    assert "min_effort_enforced" not in trace.specialist


def test_section_lookups_count_as_locating_attempts(outline_kb, registry) -> None:
    # Two searches and a section lookup are three distinct attempts to locate
    # something: enough for a "nothing here" verdict to count.
    roles = roles_of([
        {"__tool__": ("search_doc_tool", {"query": "甲乙丙丁"})},
        {"__tool__": ("search_doc_tool", {"query": "戊己庚辛"})},
        {"__tool__": ("find_section_tool", {"title": "营业收入"})},
        {"found": False, "notes": "没有找到"},
    ])
    trace = QuestionTrace(question_id="q1")

    answer = run(outline_kb, registry, roles, "苏州东微半导体上年度的营业收入是多少？", trace=trace)

    assert answer.answer_type == "refusal"
    assert "未能从该文档中找到足够证据" in answer.answer
    assert "min_effort_enforced" not in trace.specialist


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

    assert answer.answer_type == "number"  # the retry rode out the endpoint's hiccup
    assert slept == [5]


def test_the_step_limit_keeps_the_evidence_and_the_token_bill(kb, registry) -> None:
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
    # A run stopped by its own limit raises before a result exists to read the
    # usage from. Its ten completed requests, the draft and the verification are
    # still the question's bill: twelve stubbed requests in all.
    assert answer.tokens.input == 12 * STUB_USAGE["input_tokens"]
    assert answer.tokens.output == 12 * STUB_USAGE["output_tokens"]
    # The stop also leaves a trace of every tool call with a digest of its return.
    returns = [event for event in trace.log if event["event"] == "tool_return" and event["tool"] == "search_doc_tool"]
    assert len(returns) == 10 and "hits" in returns[0]["content"]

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


def test_evidence_carries_the_headings_above_its_page(outline_kb) -> None:
    # The income statement on page 3 is the parent company's; only the headings
    # of pages 1-2 say so, so every block read on page 3 carries them along.
    deps = SpecialistDeps(kb=outline_kb, doc_id=DOCS)
    deps.read(3, 0)

    above = "（一）合并财务报表 › 合并利润表 › （二）母公司财务报表 › 资产负债表"
    assert deps.evidence[f"{DOCS}:3:0"].section == above
    prompt = _answerer_prompt("问题", _evidence_for(SpecialistReport(found=True, key_spans=[]), deps))
    assert f"- span: 3:0｜所在章节：{above}" in prompt  # page:block, and nothing after it but a separator


def test_a_cited_span_survives_what_the_model_wrote_around_it(kb, registry) -> None:
    # A fifth smoke run lost a correct draft to the span "309:7（第 309 页）":
    # the model copied the annotation that followed the span on its line.
    sentence = "募集资金投向超级结与屏蔽栅功率器件产品升级及产业化项目。"
    for written in (f"2:2（第 {2} 页）", "span: 2:2", "[2:2]", "2:2｜所在章节：第九节 募集资金运用"):
        roles = roles_of(
            specialist_script(MATCHING[:2], True, [BODY_SPAN]),
            [draft_spec(spans=[written], quotes={written: sentence})],
            [{"supported": True, "reason": ""}],
        )

        answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？")

        assert answer.answer_type == "number", written
        assert answer.citations[0].pdf_page == 2 and answer.citations[0].quote == sentence


def test_a_text_draft_that_carries_a_number_is_a_number_answer(kb, registry) -> None:
    # The model filled in the value and still filed the draft under text. Its
    # own structured value says what kind of answer this is.
    roles = roles_of(
        specialist_script(MATCHING[:2], True, [BODY_SPAN]),
        [draft_spec(answer_text="答案是 16,844,092 股。", answer_type="text", number=16_844_092.0, unit="股")],
        [{"supported": True, "reason": ""}],
    )
    trace = QuestionTrace(question_id="q1")

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？", trace=trace)

    assert answer.answer_type == "number"
    assert answer.value.number == 16_844_092.0 and answer.value.unit == "股"
    assert trace.draft["type_from_value"] is True


def test_a_citation_may_name_its_span_by_page_and_block(kb, registry) -> None:
    # The evidence pack shows spans shortened to page:block; the gate maps them back.
    sentence = "募集资金投向超级结与屏蔽栅功率器件产品升级及产业化项目。"
    roles = roles_of(
        specialist_script(MATCHING[:2], True, [BODY_SPAN]),
        [draft_spec(spans=["2:2"], quotes={"2:2": sentence})],
        [{"supported": True, "reason": ""}],
    )

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？")

    assert answer.answer_type == "number"
    assert answer.citations[0].pdf_page == 2 and answer.citations[0].quote == sentence


def test_the_pack_skips_headers_and_does_not_repeat_a_section(outline_kb) -> None:
    deps = SpecialistDeps(kb=outline_kb, doc_id=DOCS)
    deps.read(1, 0)
    deps.read(2, 0)
    deps.record(EvidenceEntry(span=f"{DOCS}:9:0", kind="header", page_no=9, text="苏州东微半导体股份有限公司 招股意向书"))

    pack = _evidence_for(SpecialistReport(found=True), deps)
    lines = [line for line in _answerer_prompt("问题", pack).splitlines() if line.startswith("- span:")]

    assert not [entry for entry in pack if entry["kind"] in ("header", "page_number")]
    # Five entries of page 1 share one heading chain and three of page 2 another:
    # each chain is written once, and every entry after the first says 同上.
    assert [line.split("｜")[1].split("：")[0] for line in lines] == [
        "所在章节", "章节", "章节", "章节", "章节", "所在章节", "章节", "章节",
    ]


def test_a_list_of_headings_is_an_answer_with_citations(outline_kb, registry) -> None:
    # list_section hands back every heading of a section with the block it was
    # cut from, so "what are the risk categories" is answered by citing headings.
    consolidated, parent = "一、发行人最近三年主要财务报表", "（二）母公司财务报表"
    roles = Roles(
        specialist=scripted_specialist([
            {"__tool__": ("find_section_tool", {"title": "财务会计信息"})},
            {"__tool__": ("list_section_tool", {"section_no": 1})},
            {"found": True, "notes": "标题清单", "key_spans": [f"{DOCS}:1:1", f"{DOCS}:2:0"]},
        ]),
        answerer=scripted_other(
            Draft,
            [draft_spec(answer_text="财务报表分两种。", answer_type="list", number=None, unit=None,
                        spans=[f"{DOCS}:1:1", f"{DOCS}:2:0"], quotes={f"{DOCS}:1:1": consolidated, f"{DOCS}:2:0": parent},
                        items=[consolidated, parent])],
        ),
        verifier=scripted_other(Verification, [{"supported": True, "reason": ""}]),
        settings=None,
    )

    answer = run(outline_kb, registry, roles, "列出苏州东微半导体财务报表的类别。")

    assert answer.answer_type == "list"
    assert answer.items == [consolidated, parent]
    assert [citation.quote for citation in answer.citations] == [consolidated, parent]
    assert all(is_verbatim(citation.quote, kb_page_text(outline_kb, DOCS, citation.pdf_page)) for citation in answer.citations)


def test_section_headings_carry_their_own_place_in_the_tree(outline_kb) -> None:
    deps = SpecialistDeps(kb=outline_kb, doc_id=DOCS)

    listing = deps.section(1)

    assert [item["span"] for item in listing["items"]][:4] == [f"{DOCS}:1:{block}" for block in range(4)]
    assert deps.evidence[f"{DOCS}:1:1"].section == "第九节 财务会计信息"
    assert deps.evidence[f"{DOCS}:2:0"].section == "第九节 财务会计信息 › 一、发行人最近三年主要财务报表"
    assert deps.evidence[f"{DOCS}:1:0"].section == ""  # the root has nothing above it
    assert deps.find_section("利润表")["matches"] == [{"section_no": 4, "title": "合并利润表", "level": 3, "page_no": 1}]


def test_similarity_survives_a_small_edit_in_the_middle_of_a_quote() -> None:
    # Two quote marks differ from the page in the middle of a passage: a test on
    # the longest common run would split the claim there and reject it.
    head, tail = "本次发行的战略配售由保荐机构相关子公司跟投。", "本次发行初始战略配售发行数量为2,526,613股。"
    page = f"{head}以下简称“中金丰众40号资管计划”。{tail}"
    claim = page.replace("“", '"').replace("”", '"')

    assert not is_verbatim(claim, page)
    assert find_similar_fragment(page, claim, 0.95) == page  # the page's own text, never the model's
    assert find_similar_fragment(page, "与页面没有任何关系的一句话，完全找不到出处。", 0.95) is None


def test_a_span_copied_with_its_brackets_is_still_the_evidence_span(kb, registry) -> None:
    sentence = "募集资金投向超级结与屏蔽栅功率器件产品升级及产业化项目。"
    roles = roles_of(
        specialist_script(MATCHING[:2], True, [BODY_SPAN]),
        [draft_spec(spans=[f"[{BODY_SPAN}]"], quotes={f"[{BODY_SPAN}]": sentence})],
        [{"supported": True, "reason": ""}],
    )

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？")

    assert answer.answer_type == "number"
    assert answer.citations[0].quote == sentence


def test_the_evidence_budget_keeps_the_named_spans_and_cuts_the_rest(monkeypatch) -> None:
    deps = SpecialistDeps(kb=None, doc_id=DOCS)  # a pure packing test: no page is read
    for block in range(30):
        deps.record(EvidenceEntry(span=f"{DOCS}:9:{block}", kind="text", page_no=9, text="字" * 700))
    budget, one_entry = 5 * 750, 750
    monkeypatch.setattr("prospectus_qa.agent.pipeline.EVIDENCE_REST_CHARS", budget)
    monkeypatch.setattr("prospectus_qa.agent.pipeline.EVIDENCE_CHARS", budget)
    named = [f"{DOCS}:9:29", f"{DOCS}:9:28"]

    def carried(pack: list[dict]) -> int:
        """What the answerer reads for a pack: the prompt it sits in, less the fixed part."""
        return len(_answerer_prompt("问", pack)) - len(_answerer_prompt("问", []))

    # With a verdict: the named spans always come, in the specialist's order,
    # then a margin of the rest in reading order — filled up to the budget.
    pack = _evidence_for(SpecialistReport(found=True, key_spans=named), deps)
    assert [entry["span"] for entry in pack][:3] == [*named, f"{DOCS}:9:0"]
    assert budget - one_entry <= carried(pack) - carried(pack[:2]) < budget + one_entry

    # Without one — a run stopped by its budget: reading order, up to the whole budget.
    pack = _evidence_for(SpecialistReport(found=True), deps)
    assert pack[0]["span"] == f"{DOCS}:9:0"
    assert budget - one_entry <= carried(pack) < budget + one_entry


def test_a_specialist_that_reads_past_its_token_budget_is_stopped(kb, registry, monkeypatch) -> None:
    # Requests alone do not bound the cost: each one re-sends what was read
    # before. The run stops at the token cap and keeps the evidence it has.
    monkeypatch.setattr("prospectus_qa.agent.pipeline.SPECIALIST_INPUT_TOKEN_LIMIT", 3 * STUB_USAGE["input_tokens"])
    script = [{"__tool__": ("search_doc_tool", {"query": "募集资金"})} for _ in range(12)]
    roles = roles_of(script, [draft_spec()], [{"supported": True, "reason": ""}])
    trace = QuestionTrace(question_id="q1")

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？", trace=trace)

    assert answer.answer_type == "number"  # drafted from what the first four requests had read
    assert "step limit" in trace.specialist.get("stopped", "")
    assert answer.tokens.input == (4 + 2) * STUB_USAGE["input_tokens"]


def test_an_answerer_that_never_converges_is_stopped(kb, registry) -> None:
    # A draft that loops on calc may not spend the whole endpoint looking for a
    # number the evidence does not carry.
    class LoopingClients:
        chat = FunctionModel(scripted_model([{"__tool__": ("calc_tool", {"expression": "1+1"})}]))

    roles = Roles(
        specialist=scripted_specialist(specialist_script(MATCHING[:2], True, [BODY_SPAN])),
        answerer=build_answerer(LoopingClients()),  # the real answerer, with its calc tool
        verifier=build_verifier(never_clients()),  # reached only if the stop fails
        settings=None,
    )

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？")

    assert answer.answer_type == "refusal"
    assert "超出请求预算" in answer.answer
    assert answer.tokens.input == (3 + 6) * STUB_USAGE["input_tokens"]  # three specialist requests, six draft requests


def test_a_model_that_misbehaves_is_not_retried(kb, registry, monkeypatch) -> None:
    # The SDK has already retried a model that keeps misbehaving; a backoff and
    # a rerun would only repeat it, so the question is refused at once.
    calls = {"n": 0}

    def specialist_fn(messages, agent_info=None):
        calls["n"] += 1
        return _respond({"__tool__": ("no_such_tool", {"query": "募集资金"})})

    async def no_sleep(_seconds):
        raise AssertionError("a misbehaving model must not be waited for")

    monkeypatch.setattr("prospectus_qa.agent.pipeline.asyncio.sleep", no_sleep)
    roles = Roles(
        specialist=register_specialist_tools(
            Agent(FunctionModel(specialist_fn), output_type=SpecialistReport, deps_type=SpecialistDeps, retries=1)
        ),
        answerer=build_answerer(never_clients()),
        verifier=build_verifier(never_clients()),
        settings=None,
    )

    answer = run(kb, registry, roles, "苏州东微半导体本次公开发行股数是多少？")

    assert answer.answer_type == "refusal"
    assert calls["n"] == 2  # the SDK's own retry, and nothing more
    assert answer.tokens.input == 2 * STUB_USAGE["input_tokens"]  # both requests were still billed

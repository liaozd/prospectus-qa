"""Unit and contract tests for the intent router (task 3.2)."""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.output import DEFAULT_OUTPUT_TOOL_NAME
from pydantic_ai.usage import RunUsage

from prospectus_qa.agent.linking import (
    EntityLink,
    EntityLinks,
    EntityResolver,
    FundEntry,
    GroundTables,
    StockEntry,
    load_entity_links,
    save_entity_links,
)
from prospectus_qa.agent.router import (
    RouteVerdict,
    decide_route,
    router_prompt,
)
from prospectus_qa.ingest import Registry, RegistryEntry

USAGE = {"input_tokens": 50, "output_tokens": 5}


def _respond(entry) -> ModelResponse:
    if isinstance(entry, dict) and "__tool__" in entry:
        name, args = entry["__tool__"]
        return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)], usage=RunUsage(**USAGE))
    payload = {k: v for k, v in entry.items() if k != "__tool__"}
    return ModelResponse(
        parts=[ToolCallPart(tool_name=DEFAULT_OUTPUT_TOOL_NAME, args=payload)], usage=RunUsage(**USAGE)
    )


def _registry(*entries: dict) -> Registry:
    return Registry(
        [
            RegistryEntry(doc_id=item["doc_id"], source_file=f"{item['doc_id']}.PDF", **{k: v for k, v in item.items() if k != "doc_id"})
            for item in entries
        ]
    )


CORPUS = _registry(
    {"doc_id": "dongwei", "issuer_full": "苏州东微半导体股份有限公司"},
    {"doc_id": "guoke", "issuer_full": "湖南国科微电子股份有限公司"},
)
NO_LINKS = EntityLinks([])
WATSON = StockEntry(code="300142", canonical="沃森生物", names=[("沃森生物", 603)])
LIDAO = StockEntry(code="603937", canonical="丽岛新材", names=[("丽岛新材", 17)])
GUOKE = StockEntry(code="300672", canonical="国科微", names=[("国科微", 75)])
BINHAI = StockEntry(code="002244", canonical="滨江集团", names=[("滨江集团", 5)])
FUND = FundEntry(code="F001", full="第一基金管理公司第一基金", short="第一基金A")


def _resolver(stocks=(), links=NO_LINKS, funds=()) -> EntityResolver:
    return EntityResolver(GroundTables(stocks=list(stocks), funds=list(funds)), links)


def _route(question: str, resolver: EntityResolver, registry: Registry = CORPUS):
    return decide_route(question, registry, resolver)


class TestDecisionTable:
    def test_no_record_anywhere_is_none_without_a_model_call(self) -> None:
        decision = _route("湖南长远锂业股份有限公司本次发行股数是多少", _resolver())
        assert decision.route == "none"
        assert decision.needs_model is False
        assert decision.decided_by == "确定性门"

    def test_corpus_issuer_without_reviewed_link_is_doc(self) -> None:
        decision = _route("苏州东微半导体股份有限公司本次募集资金合计多少", _resolver([GUOKE]))
        assert decision.route == "doc"
        assert decision.needs_model is False

    def test_bare_code_without_corpus_hit_is_sql(self) -> None:
        decision = _route("股票002244在20191220日期中的收盘价是多少", _resolver([BINHAI]))
        assert decision.route == "sql"
        assert decision.needs_model is False

    def test_fund_name_hit_without_corpus_hit_is_sql(self) -> None:
        decision = _route("第一基金A在20210419的资产净值是多少", _resolver(funds=[FUND]))
        assert decision.route == "sql"
        assert decision.needs_model is False

    def test_non_corpus_company_in_database_goes_to_the_model(self) -> None:
        # 丽岛新材料: containment hit in the ground tables, no corpus document,
        # and the question asks about an IPO — the model must decide.
        decision = _route("丽岛新材料本次IPO预计募集资金总额是多少", _resolver([LIDAO]))
        assert decision.needs_model is True
        assert decision.route == ""

    def test_corpus_issuer_with_reviewed_link_goes_to_the_model(self) -> None:
        links = EntityLinks(
            [EntityLink(doc_id="guoke", issuer_full="湖南国科微电子股份有限公司", stock_code="300672", reviewed=True)]
        )
        decision = _route("湖南国科微电子股份有限公司 2016 年营业收入是多少", _resolver([GUOKE], links))
        assert decision.needs_model is True

    def test_corpus_issuer_plus_bare_code_goes_to_the_model(self) -> None:
        decision = _route("苏州东微半导体002244的收盘价是多少", _resolver([BINHAI]))
        assert decision.needs_model is True

    def test_fund_manager_question_goes_to_the_model(self) -> None:
        decision = _route("南方基金管理股份有限公司2019年成立了多少基金", _resolver())
        assert decision.needs_model is True

    def test_aggregate_question_without_any_name_goes_to_the_model(self) -> None:
        decision = _route("2021年三季度有多少家基金发生了净赎回", _resolver())
        assert decision.needs_model is True

    def test_fund_manager_shape_beats_company_shape_on_the_none_gate(self) -> None:
        # a fund manager names a company but is never a prospectus issuer:
        # it must not be refused by the deterministic none gate
        decision = _route("嘉实基金管理有限公司2019年成立了多少基金", _resolver())
        assert decision.route == "" and decision.needs_model is True


class TestRoutingModel:
    def test_verdict_round_trip(self) -> None:
        agent: Agent = Agent(FunctionModel(lambda m, i=None: _respond({"route": "sql", "reason": "行情"})), output_type=RouteVerdict, retries=1)
        result = asyncio.run(agent.run("问题：测试"))
        assert result.output.route == "sql"

    def test_invalid_route_enum_is_rejected(self) -> None:
        from pydantic_ai.exceptions import UnexpectedModelBehavior

        agent: Agent = Agent(FunctionModel(lambda m, i=None: _respond({"route": "docc"})), output_type=RouteVerdict, retries=1)
        # pydantic-ai retries once with the validation error fed back, then gives up
        with pytest.raises(UnexpectedModelBehavior):
            asyncio.run(agent.run("问题：测试"))

    def test_model_failure_propagates(self) -> None:
        def boom(messages, agent_info=None):
            raise RuntimeError("endpoint down")

        agent: Agent = Agent(FunctionModel(boom), output_type=RouteVerdict, retries=1)
        with pytest.raises(RuntimeError):
            asyncio.run(agent.run("问题：测试"))

    def test_prompt_carries_both_sides(self) -> None:
        links = EntityLinks(
            [EntityLink(doc_id="guoke", issuer_full="湖南国科微电子股份有限公司", stock_code="300672", reviewed=True)]
        )
        decision = _route("湖南国科微电子股份有限公司 2016 年营业收入是多少", _resolver([GUOKE], links))
        prompt = router_prompt("湖南国科微电子股份有限公司 2016 年营业收入是多少", decision)
        assert "湖南国科微电子股份有限公司" in prompt
        assert "300672" in prompt
        assert "已审链接" in prompt

    def test_db_summary_lists_ambiguous_names(self) -> None:
        a = StockEntry(code="600996", canonical="国电电力", names=[("国电电力", 3)])
        b = StockEntry(code="000001", canonical="国电电力", names=[("国电电力", 1)])
        decision = _route("国电电力2021年的收盘价", _resolver([a, b]))
        assert "命中多个代码" in decision.db_summary()


class TestEntityLinksPersistence:
    def test_save_and_load_round_trip(self, tmp_path) -> None:
        path = tmp_path / "links.yaml"
        save_entity_links([EntityLink(doc_id="a", issuer_full="甲乙股份有限公司", stock_code="000001", reviewed=True)], path)
        loaded = load_entity_links(path)
        assert loaded.lookup("a") is not None
        assert loaded.lookup("a").stock_code == "000001"

"""The routing-aware pipeline against scripted stub models (tasks 4.1-4.3).

Same discipline as test_agent_pipeline.py: the stubs say exactly what each role
would, and everything else — the routing gates, the SQL leg, the refusals, the
discipline — is the real code.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.output import DEFAULT_OUTPUT_TOOL_NAME
from pydantic_ai.usage import RunUsage
from test_agent_sql import _write_db  # the tiny two-table dataset stand-in

from prospectus_qa.agent.linking import (
    EntityLinks,
    EntityResolver,
    FundEntry,
    GroundTables,
    StockEntry,
)
from prospectus_qa.agent.pipeline import QuestionTrace, answer_question
from prospectus_qa.agent.roles import Draft, Roles, SpecialistReport, Verification
from prospectus_qa.agent.router import RouteVerdict
from prospectus_qa.agent.schema import check_discipline
from prospectus_qa.agent.sql import SqlDeps, SqlSpecialistReport, register_sql_tools
from prospectus_qa.ingest import Registry, RegistryEntry

USAGE = {"input_tokens": 100, "output_tokens": 10}


def _respond(entry: Any) -> ModelResponse:
    if isinstance(entry, dict) and "__tool__" in entry:
        name, args = entry["__tool__"]
        return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)], usage=RunUsage(**USAGE))
    if isinstance(entry, Exception):
        raise entry
    payload = {k: v for k, v in entry.items() if k != "__tool__"}
    return ModelResponse(
        parts=[ToolCallPart(tool_name=DEFAULT_OUTPUT_TOOL_NAME, args=payload)], usage=RunUsage(**USAGE)
    )


def _scripted(script: list[Any], output_type: type, retries: int = 1) -> Agent:
    calls = {"n": 0}

    def model_fn(messages, agent_info=None):
        entry = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        return _respond(entry)

    return Agent(FunctionModel(model_fn), output_type=output_type, retries=retries)


def _never(output_type: type) -> Agent:
    def boom(messages, agent_info=None):
        raise AssertionError("no model call was expected")

    return Agent(FunctionModel(boom), output_type=output_type, retries=1)


BINHAI = StockEntry(code="002244", canonical="滨江集团", names=[("滨江集团", 5)])
FUND = FundEntry(code="F001", full="第一基金管理公司第一基金", short="第一基金A")
DRAFT = {
    "answer": "该股票当日收盘价为 10.00 元。",
    "answer_type": "number",
    "number": 10.0,
    "unit": "元",
    "items": [],
    "cited_spans": [],
    "confidence": 0.8,
}
SUPPORTED = {"supported": True, "reason": ""}
UNSUPPORTED = {"supported": False, "reason": "结果里没有这个数"}


@pytest.fixture()
def dataset_db(tmp_path: Path) -> Path:
    path = tmp_path / "dataset" / "博金杯比赛数据.db"
    path.parent.mkdir(parents=True)
    _write_db(path)
    return path


@pytest.fixture()
def registry() -> Registry:
    return Registry(
        [RegistryEntry(doc_id="d", source_file="d.PDF", issuer_full="苏州东微半导体股份有限公司", doc_type="招股意向书")]
    )


def _roles(
    *,
    sql_script: list[Any] | None = None,
    answerer_script: list[Any] | None = None,
    verifier_script: list[Any] | None = None,
    router_script: list[Any] | None = None,
    specialist_script: list[Any] | None = None,
    routing: str = "auto",
) -> Roles:
    sql_agent = _scripted(sql_script, SqlSpecialistReport)
    return Roles(
        specialist=(
            register_specialist(_scripted(specialist_script, SpecialistReport)) if specialist_script else _never(SpecialistReport)
        ),
        answerer=_scripted(answerer_script or [DRAFT], Draft),
        verifier=_scripted(verifier_script or [SUPPORTED], Verification),
        settings=None,
        router=_scripted(router_script, RouteVerdict) if router_script is not None else _never(RouteVerdict),
        sql_specialist=register_sql_tools(sql_agent) if sql_script is not None else _never(SqlSpecialistReport),
        routing=routing,
    )


def register_specialist(agent: Agent) -> Agent:
    from prospectus_qa.agent.roles import register_specialist_tools

    return register_specialist_tools(agent)


def _resolver(stocks=(), funds=(), links: EntityLinks | None = None) -> EntityResolver:
    return EntityResolver(GroundTables(stocks=list(stocks), funds=list(funds)), links or EntityLinks([]))


async def _ask(
    question: str,
    roles: Roles,
    registry: Registry,
    dataset_db: Path,
    resolver: EntityResolver,
    trace: QuestionTrace | None = None,
    kb=None,
) -> Any:
    return await answer_question(
        "q1", question, kb, registry, roles, trace, resolver=resolver, dataset_db=dataset_db
    )


class TestSqlRoute:
    def test_deterministic_sql_gate_runs_the_whole_database_path(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": 'SELECT "收盘价(元)" FROM 基金股票持仓明细 LIMIT 1'})},
                {"found": True, "sql": 'SELECT "市值" FROM "基金股票持仓明细" WHERE "股票代码"=\'600000\'', "notes": "市值 0.0"},
            ],
            answerer_script=[DRAFT],
            verifier_script=[SUPPORTED],
        )
        answer = asyncio.run(
            _ask("股票002244在20191220日期中的收盘价是多少", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        assert answer.route == "sql"
        assert answer.answer_type == "number"
        assert answer.citations == []
        assert answer.sql is not None and "基金股票持仓明细" in answer.sql
        check_discipline(answer)

    def test_empty_result_refuses_with_the_query_as_provenance(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        empty_query = 'SELECT * FROM "基金股票持仓明细" WHERE "股票代码"=\'999999\''
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": empty_query})},
                {"found": False, "sql": empty_query, "notes": "无记录"},
            ],
        )
        answer = asyncio.run(
            _ask("股票002244在20191220日期中的收盘价是多少", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        assert answer.answer_type == "refusal"
        assert answer.route == "sql"
        assert "数据库中无该记录" in answer.answer
        assert answer.sql == empty_query

    def test_budget_stop_refuses_with_the_last_query(self, dataset_db: Path, registry: Registry) -> None:
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": "SELECT 1"})},
                UsageLimitExceeded("budget"),
            ],
        )
        answer = asyncio.run(
            _ask("股票002244在20191220日期中的收盘价是多少", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        assert answer.answer_type == "refusal"
        assert "超出请求预算" in answer.answer
        assert answer.sql == "SELECT 1"

    def test_unsupported_draft_refuses_keeping_the_query(self, dataset_db: Path, registry: Registry) -> None:
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": "SELECT 1 AS 市值"})},
                {"found": True, "sql": "SELECT 1 AS 市值", "notes": ""},
            ],
            answerer_script=[DRAFT],
            verifier_script=[UNSUPPORTED, UNSUPPORTED],  # both rounds fail
        )
        answer = asyncio.run(
            _ask("股票002244在20191220日期中的收盘价是多少", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        assert answer.answer_type == "refusal"
        assert answer.route == "sql"
        assert "不被支持" in answer.answer
        assert answer.sql == "SELECT 1 AS 市值"

    def test_trace_records_the_sql_leg(self, dataset_db: Path, registry: Registry) -> None:
        trace = QuestionTrace(question_id="q1")
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": "SELECT count(*) FROM 基金股票持仓明细"})},
                {"found": True, "sql": "SELECT count(*) FROM 基金股票持仓明细", "notes": "3"},
            ],
            answerer_script=[DRAFT],
            verifier_script=[SUPPORTED],
        )
        asyncio.run(_ask("股票002244在20191220日期中的收盘价是多少", roles, registry, dataset_db, _resolver([BINHAI]), trace))
        assert trace.route["route"] == "sql"
        assert trace.route["decided_by"] == "确定性门"
        assert trace.sql["queries"] == 1
        assert trace.sql["rows"] == 1

    def test_fund_name_routes_to_sql_without_a_model_call(self, dataset_db: Path, registry: Registry) -> None:
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": 'SELECT "资产净值" FROM 基金日行情表 LIMIT 1'})},
                {"found": True, "sql": 'SELECT "资产净值" FROM 基金日行情表 LIMIT 1', "notes": ""},
            ],
            answerer_script=[DRAFT],
            verifier_script=[SUPPORTED],
        )
        answer = asyncio.run(
            _ask("第一基金A在20210419的资产净值是多少", roles, registry, dataset_db, _resolver(funds=[FUND]))
        )
        assert answer.route == "sql"
        check_discipline(answer)


class TestDocOnlyVariant:
    def test_doc_only_keeps_p0_zero_call_refusal_for_bare_codes(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        roles = _roles(routing="doc_only")
        answer = asyncio.run(
            _ask("股票002244在20191220日期中的收盘价是多少", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        # P0 behavior: not a registry issuer, so it refuses before any model call —
        # and the wording does not claim the corpus alone lacks it
        assert answer.answer_type == "refusal"
        assert answer.route == "none"
        assert "未启用数据库路径" in answer.answer

    def test_doc_only_answers_the_corpus_question_through_the_document(
        self, dataset_db: Path, registry: Registry, sample_kb
    ) -> None:
        roles = _roles(
            specialist_script=[
                {"__tool__": ("search_doc_tool", {"query": "募集资金"})},
                {"found": True, "notes": "要点", "key_spans": ["d:2:2"]},
            ],
            answerer_script=[
                {
                    "answer": "答案是 16,844,092 股。",
                    "answer_type": "number",
                    "number": 16_844_092.0,
                    "unit": "股",
                    "items": [],
                    "cited_spans": [],
                    "confidence": 0.8,
                }
            ],
            verifier_script=[SUPPORTED],
            routing="doc_only",
        )
        answer = asyncio.run(
            _ask(
                "苏州东微半导体股份有限公司本次发行股数是多少",
                roles,
                registry,
                dataset_db,
                _resolver([BINHAI]),
                kb=sample_kb,
            )
        )
        # the doc pipeline ran (its citations gate yields empty here, so it
        # refuses), but the point is the sql specialist was never involved
        assert answer.route == "doc"


class TestModelRouting:
    def test_router_model_sends_a_non_corpus_containment_to_none(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        # 丽岛-style: the name hits the database, the corpus has no document,
        # and the routing model says the question needs the prospectus → refusal
        roles = _roles(router_script=[{"route": "none", "reason": "问的是招股书内容"}])
        answer = asyncio.run(
            _ask("丽岛新材本次IPO预计募集资金总额是多少", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        assert answer.answer_type == "refusal"
        assert answer.route == "none"
        assert "知识库中未收录该公司" in answer.answer

    def test_router_model_failure_falls_back_to_the_document_side(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        trace = QuestionTrace(question_id="q1")
        roles = _roles(router_script=[UnexpectedModelBehavior("bad output")])
        answer = asyncio.run(
            _ask(
                "苏州东微半导体002244的收盘价是多少",
                roles,
                registry,
                dataset_db,
                _resolver([BINHAI]),
                trace,
            )
        )
        # fallback doc: the corpus issuer is resolved, then its specialist (a
        # never-agent) raises and the question refuses instead of crashing
        assert answer.answer_type == "refusal"
        assert trace.route["model_fallback"] == "doc"

    def test_router_verdict_none_with_a_corpus_hit_refuses_with_both_sides_named(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        roles = _roles(router_script=[{"route": "none", "reason": "两边都答不了"}])
        answer = asyncio.run(
            _ask("苏州东微半导体002244的收盘价是多少", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        assert answer.answer_type == "refusal"
        assert answer.route == "none"
        assert "数据库中亦无对应数据" in answer.answer


class TestHybridRoute:
    def test_hybrid_merges_the_document_and_database_legs(
        self, dataset_db: Path, registry: Registry, sample_kb
    ) -> None:
        row = sample_kb.connection.execute(
            "SELECT text FROM blocks WHERE doc_id = 'd' AND page_no = 2 AND block_no = 2"
        ).fetchone()
        quote = row[0][:60]
        hybrid_draft = {
            "answer": "招股书披露发行 16,844,092 股；该股票当日收盘价 10.00 元。",
            "answer_type": "number",
            "number": 16_844_092.0,
            "unit": "股",
            "items": [],
            "cited_spans": [{"span": "2:2", "quote": quote}],
            "confidence": 0.8,
        }
        roles = _roles(
            specialist_script=[
                {"__tool__": ("search_doc_tool", {"query": "募集资金"})},
                {"found": True, "notes": "要点", "key_spans": ["d:2:2"]},
            ],
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": "SELECT 10.0 AS 收盘价"})},
                {"found": True, "sql": "SELECT 10.0 AS 收盘价", "notes": "10 元"},
            ],
            answerer_script=[hybrid_draft],
            verifier_script=[SUPPORTED],
            router_script=[{"route": "hybrid", "reason": "两者都要"}],
        )
        answer = asyncio.run(
            _ask(
                "苏州东微半导体002244的收盘价是多少",
                roles,
                registry,
                dataset_db,
                _resolver([BINHAI]),
                kb=sample_kb,
            )
        )
        assert answer.route == "hybrid"
        assert len(answer.citations) == 1
        assert answer.sql == "SELECT 10.0 AS 收盘价"
        check_discipline(answer)


class TestMultiBasisPrompts:
    def test_specialist_prompt_carries_the_two_standard_rule(self) -> None:
        from prospectus_qa.agent.pipeline import _sql_specialist_prompt
        from prospectus_qa.agent.sql import QUERY_FACTS

        assert "两种都要查" in QUERY_FACTS
        assert "最近的一期" in QUERY_FACTS
        prompt = _sql_specialist_prompt("某股票的一级行业是什么", "")
        assert "中信行业分类" in prompt and "申万行业分类" in prompt

    def test_sql_verifier_prompt_demands_both_bases(self) -> None:
        from prospectus_qa.agent.pipeline import _sql_verifier_prompt

        deps = SqlDeps(db_path=Path("x.db"), sql="SELECT 1")
        prompt = _sql_verifier_prompt("某股票的一级行业是什么", Draft(answer="电子", answer_type="number"), deps)
        assert "两种口径" in prompt and "不支持" in prompt

    def test_a_two_standard_answer_is_reworked_until_both_bases_show(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        zhongxin_only = {
            "answer": "该股票归入中信行业分类下的电子行业。",
            "answer_type": "text",
            "number": None,
            "unit": None,
            "items": [],
            "cited_spans": [],
            "confidence": 0.8,
        }
        both = {
            "answer": "中信行业分类下为电子行业，申万行业分类下亦为电子行业。",
            "answer_type": "text",
            "number": None,
            "unit": None,
            "items": [],
            "cited_spans": [],
            "confidence": 0.8,
        }
        roles = _roles(
            sql_script=[
                {
                    "__tool__": (
                        "run_sql_tool",
                        {
                            "query": "SELECT '中信行业分类' AS 行业划分标准, '电子' AS 一级行业名称 "
                            "UNION ALL SELECT '申万行业分类', '电子'"
                        },
                    )
                },
                {
                    "found": True,
                    "sql": "SELECT 行业划分标准, 一级行业名称 FROM A股公司行业划分表",
                    "notes": "两种标准各一行",
                },
            ],
            answerer_script=[zhongxin_only, both],
            verifier_script=[UNSUPPORTED, SUPPORTED],
        )
        answer = asyncio.run(
            _ask("股票002244的一级行业是什么", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        assert answer.route == "sql"
        assert answer.answer_type == "text"
        assert "申万行业分类" in answer.answer
        assert answer.sql is not None
        check_discipline(answer)


class TestRealDatabase:
    """Task 7.3: a whole QA round on the real dataset never writes to it."""

    REAL_DB = Path("bs_challenge_financial_14b_dataset/dataset/博金杯比赛数据.db")

    def test_a_whole_round_leaves_the_source_database_untouched(
        self, tmp_path: Path, registry: Registry
    ) -> None:
        if not self.REAL_DB.exists():
            pytest.skip("the real dataset is not present")
        import hashlib

        def digest() -> str:
            return hashlib.sha256(self.REAL_DB.read_bytes()).hexdigest()

        before = digest()
        from prospectus_qa.agent.linking import derive_ground_tables

        # the real derivation over 956k holdings rows, as a run would do it
        resolver = EntityResolver(derive_ground_tables(self.REAL_DB))
        roles = _roles(
            sql_script=[
                {
                    "__tool__": (
                        "run_sql_tool",
                        {"query": 'SELECT 行业划分标准, 一级行业名称 FROM A股公司行业划分表 WHERE 股票代码=\'300672\' AND 交易日期=\'20211231\''},
                    )
                },
                {"found": True, "sql": "SELECT 行业划分标准, 一级行业名称 FROM A股公司行业划分表 WHERE 股票代码='300672'", "notes": "两种标准各一行"},
            ],
            answerer_script=[{
                "answer": "中信行业分类下为电力及公用事业，申万行业分类下为公用事业。",
                "answer_type": "text",
                "number": None,
                "unit": None,
                "items": [],
                "cited_spans": [],
                "confidence": 0.8,
            }],
            verifier_script=[SUPPORTED],
        )
        question = "股票300672在20211231属于哪些一级行业？"
        answer = asyncio.run(_ask(question, roles, registry, self.REAL_DB, resolver))
        assert answer.route == "sql"
        assert answer.answer_type == "text"
        check_discipline(answer)
        assert digest() == before


class TestDraftDiscipline:
    def test_an_empty_unit_folds_to_none_instead_of_crashing(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": 'SELECT count(*) AS 交易日数 FROM "基金股票持仓明细"'})},
                {"found": True, "sql": 'SELECT count(*) AS 交易日数 FROM "基金股票持仓明细"', "notes": "3"},
            ],
            answerer_script=[{
                "answer": "2021年共有 243 个交易日。",
                "answer_type": "number",
                "number": 243.0,
                "unit": "",  # the model filed an empty string: fold, never crash
                "items": [],
                "cited_spans": [],
                "confidence": 0.8,
            }],
            verifier_script=[SUPPORTED],
        )
        answer = asyncio.run(
            _ask("股票002244在2021年全年总共有多少个交易日", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        assert answer.answer_type == "number"
        assert answer.value.number == 243.0
        assert answer.value.unit is None
        check_discipline(answer)

    def test_a_list_draft_without_items_is_reworked_to_fill_them(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        broken = {
            "answer": '["中信行业分类：公用事业", "申万行业分类：公用事业"]',
            "answer_type": "list",
            "number": None,
            "unit": None,
            "items": [],  # the list lives in the answer text: the check demands the field
            "cited_spans": [],
            "confidence": 0.8,
        }
        # the reworked items are the query's own values, verbatim — no prefixes
        fixed = dict(broken, answer="中信行业分类下为公用事业；申万行业分类下亦为公用事业。",
                     items=["公用事业", "公用事业"])
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": "SELECT '公用事业' AS 一级行业名称 UNION ALL SELECT '公用事业'"})},
                {"found": True, "sql": "SELECT 一级行业名称 FROM 行业划分表", "notes": ""},
            ],
            answerer_script=[broken, fixed],
            verifier_script=[SUPPORTED],
        )
        trace = QuestionTrace(question_id="q1")
        answer = asyncio.run(
            _ask("股票002244属于哪些一级行业", roles, registry, dataset_db, _resolver([BINHAI]), trace)
        )
        assert answer.answer_type == "list"
        assert len(answer.items) == 2
        assert trace.checks and trace.checks[0]["action"] == "rework"
        assert "items" in trace.checks[0]["detail"]

    def test_a_rework_that_still_breaks_the_discipline_refuses(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        broken = {
            "answer": '["甲", "乙"]',
            "answer_type": "list",
            "number": None,
            "unit": None,
            "items": [],
            "cited_spans": [],
            "confidence": 0.8,
        }
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": "SELECT 1"})},
                {"found": True, "sql": "SELECT 1", "notes": ""},
            ],
            answerer_script=[broken, broken],
            verifier_script=[SUPPORTED],
        )
        answer = asyncio.run(
            _ask("股票002244属于哪些一级行业", roles, registry, dataset_db, _resolver([BINHAI]))
        )
        assert answer.answer_type == "refusal"
        assert "仍未满足输出纪律" in answer.answer


class TestHybridBothSides:
    """6.5 复盘：hybrid 草稿不得只答文档一半，sql 列表条目须原样取值。"""

    def test_a_hybrid_draft_that_ignores_the_query_is_reworked_to_use_it(
        self, dataset_db: Path, registry: Registry, sample_kb
    ) -> None:
        row = sample_kb.connection.execute(
            "SELECT text FROM blocks WHERE doc_id = 'd' AND page_no = 2 AND block_no = 2"
        ).fetchone()
        quote = row[0][:60]
        # the s37 shape: the draft covers the document and calls the database side missing
        half = {
            "answer": "招股书披露发行 16,844,092 股；收盘价所提供的证据中未包含该信息。",
            "answer_type": "number",
            "number": 16_844_092.0,
            "unit": "股",
            "items": [],
            "cited_spans": [{"span": "2:2", "quote": quote}],
            "confidence": 0.8,
        }
        whole = dict(half, answer="招股书披露发行 16,844,092 股；该股票当日收盘价 10.00 元。")
        roles = _roles(
            specialist_script=[
                {"__tool__": ("search_doc_tool", {"query": "募集资金"})},
                {"found": True, "notes": "要点", "key_spans": ["d:2:2"]},
            ],
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": "SELECT 10.0 AS 收盘价"})},
                {"found": True, "sql": "SELECT 10.0 AS 收盘价", "notes": "10 元"},
            ],
            answerer_script=[half, whole],
            verifier_script=[SUPPORTED],
            router_script=[{"route": "hybrid", "reason": "两者都要"}],
        )
        trace = QuestionTrace(question_id="q1")
        answer = asyncio.run(
            _ask(
                "苏州东微半导体002244的收盘价是多少",
                roles,
                registry,
                dataset_db,
                _resolver([BINHAI]),
                trace=trace,
                kb=sample_kb,
            )
        )
        assert answer.route == "hybrid"
        assert "10.00 元" in answer.answer
        assert trace.checks and trace.checks[0]["action"] == "rework"
        assert "查询结果给出的数值未写进答案" in trace.checks[0]["detail"]

    def test_a_prefixed_sql_list_is_reworked_to_verbatim_values(
        self, dataset_db: Path, registry: Registry
    ) -> None:
        prefixed = {
            "answer": "该股票属于中信行业分类 - 公用事业。",
            "answer_type": "list",
            "number": None,
            "unit": None,
            "items": ["中信行业分类 - 公用事业", "申万行业分类 - 公用事业"],
            "cited_spans": [],
            "confidence": 0.8,
        }
        verbatim = dict(
            prefixed,
            answer="中信行业分类下为公用事业，申万行业分类下亦为公用事业。",
            items=["公用事业", "公用事业"],
        )
        roles = _roles(
            sql_script=[
                {"__tool__": ("run_sql_tool", {"query": "SELECT '公用事业' AS 一级行业名称 UNION ALL SELECT '公用事业'"})},
                {"found": True, "sql": "SELECT 一级行业名称 FROM 行业划分表", "notes": ""},
            ],
            answerer_script=[prefixed, verbatim],
            verifier_script=[SUPPORTED],
        )
        trace = QuestionTrace(question_id="q1")
        answer = asyncio.run(_ask("股票002244属于哪些一级行业", roles, registry, dataset_db, _resolver([BINHAI]), trace))
        assert answer.answer_type == "list"
        assert answer.items == ["公用事业", "公用事业"]
        assert trace.checks and "列表条目未直接取自查询结果" in trace.checks[0]["detail"]

    def test_hybrid_verifier_prompt_carries_both_sides(self) -> None:
        from prospectus_qa.agent.pipeline import _hybrid_verifier_prompt

        deps = SqlDeps(db_path=Path("x.db"), sql="SELECT 8.33")
        citations = [{"pdf_page": 11, "printed_page": "1-1-10", "quote": "发行数量：不超过2,000万股"}]
        prompt = _hybrid_verifier_prompt("发行上限与收盘价", Draft(answer="2,000 万股", answer_type="number"), citations, deps)
        assert "文档侧引用原文" in prompt and "不超过2,000万股" in prompt
        assert "SELECT 8.33" in prompt and "缺这半边即视为不支持" in prompt

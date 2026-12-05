"""Unit tests for the read-only SQL layer (tasks 2.1 and 2.2)."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from prospectus_qa.agent.sql import (
    DATASET_TABLES,
    ROW_LIMIT,
    SqlValidationError,
    connect_dataset,
    execute_validated,
    validate_statement,
)

FIXTURE_DDL = [
    'CREATE TABLE "基金基本信息" ("基金代码" TEXT, "基金全称" TEXT, "基金简称" TEXT)',
    'CREATE TABLE "基金股票持仓明细" ("股票代码" TEXT, "股票名称" TEXT, "市值" REAL)',
]


def _write_db(path: Path, *, stock_rows: int = 3) -> None:
    connection = sqlite3.connect(path)
    try:
        for ddl in FIXTURE_DDL:
            connection.execute(ddl)
        connection.execute('CREATE TABLE "辅助表" ("a" TEXT)')  # exists but outside the whitelist
        connection.executemany(
            'INSERT INTO "基金基本信息" VALUES (?, ?, ?)',
            [("F001", "第一基金", "一基A"), ("F002", "第二基金", "二基B"), ("F003", "第三基金", "三基C")],
        )
        connection.executemany(
            'INSERT INTO "基金股票持仓明细" VALUES (?, ?, ?)',
            ((f"{600000 + i % 10}", f"股票{i % 10}", float(i)) for i in range(stock_rows)),
        )
        connection.commit()
    finally:
        connection.close()


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "dataset.db"
    _write_db(path)
    return path


@pytest.fixture()
def connection(db_path: Path) -> sqlite3.Connection:
    connection = connect_dataset(db_path)
    yield connection
    connection.close()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestReadOnlyConnection:
    def test_select_works(self, connection: sqlite3.Connection) -> None:
        rows = connection.execute('SELECT "基金代码" FROM "基金基本信息" ORDER BY "基金代码"').fetchall()
        assert rows == [("F001",), ("F002",), ("F003",)]

    @pytest.mark.parametrize(
        "sql, match",
        [
            ('INSERT INTO "基金基本信息" VALUES (?, ?, ?)', "not authorized"),
            ('UPDATE "基金基本信息" SET "基金简称" = ?', "not authorized"),
            ('DELETE FROM "基金基本信息"', "not authorized"),
            ('CREATE TABLE "新表" ("a" TEXT)', "not authorized"),
            ('DROP TABLE "基金基本信息"', "not authorized"),
            ("PRAGMA journal_mode = DELETE", "not authorized"),
            ('ATTACH DATABASE "other.db" AS other', "not authorized"),
            ('SELECT * FROM "sqlite_master"', "prohibited"),
            ('SELECT * FROM "辅助表"', "prohibited"),
        ],
    )
    def test_everything_but_reads_is_denied(
        self, connection: sqlite3.Connection, sql: str, match: str
    ) -> None:
        with pytest.raises(sqlite3.DatabaseError, match=match):
            if "?" in sql:
                connection.execute(sql, ("x", "y", "z"))
            else:
                connection.execute(sql)

    def test_functions_and_aggregates_work(self, connection: sqlite3.Connection) -> None:
        row = connection.execute('SELECT count(*), upper("基金代码") FROM "基金基本信息"').fetchone()
        assert row == (3, "F001")

    def test_source_file_untouched_after_all_attempts(self, db_path: Path) -> None:
        before = _digest(db_path)
        connection = connect_dataset(db_path)
        try:
            for sql in (
                'INSERT INTO "基金基本信息" VALUES (?, ?, ?)',
                "PRAGMA journal_mode = DELETE",
                'DROP TABLE "基金基本信息"',
                'ATTACH DATABASE "x.db" AS x',
            ):
                with pytest.raises(sqlite3.DatabaseError):
                    connection.execute(sql, ("x", "y", "z") if "?" in sql else ())
        finally:
            connection.close()
        assert _digest(db_path) == before


class TestStatementValidation:
    def test_single_select_passes(self) -> None:
        validate_statement('SELECT "基金代码" FROM "基金基本信息" WHERE "基金代码" = ?')
        validate_statement("SELECT 1;")

    def test_cte_leading_to_select_passes(self) -> None:
        validate_statement('WITH t AS (SELECT "基金代码" FROM "基金基本信息") SELECT * FROM t')

    @pytest.mark.parametrize(
        "sql, reason",
        [
            ("", "语句为空"),
            ("   ", "语句为空"),
            ("SELECT 1; DROP TABLE x", "单条语句"),
            ("UPDATE 基金基本信息 SET 基金简称 = 'x'", "只读"),
            ("DELETE FROM 基金基本信息", "只读"),
            ("PRAGMA table_info(基金基本信息)", "只读"),
            ("ATTACH DATABASE 'x.db' AS x", "只读"),
            ("INSERT INTO 基金基本信息 VALUES (1, 2, 3)", "只读"),
            ('SELECT * FROM sqlite_master', "白名单"),
            ('SELECT * FROM 基金基本信息 JOIN 看不见的表 ON 1 = 1', "白名单"),
        ],
    )
    def test_rejections_carry_reasons(self, sql: str, reason: str) -> None:
        with pytest.raises(SqlValidationError, match=reason):
            validate_statement(sql)

    def test_cte_table_is_not_whitelisted_but_allowed(self) -> None:
        # the CTE alias t is a defined name, not a real table
        validate_statement("WITH t AS (SELECT 1 AS a) SELECT a FROM t")

    def test_validated_execution_rejects_before_touching_the_connection(
        self, connection: sqlite3.Connection
    ) -> None:
        with pytest.raises(SqlValidationError):
            execute_validated(connection, "SELECT * FROM sqlite_master")


class TestExecutionEnvelope:
    def test_result_shape(self, connection: sqlite3.Connection) -> None:
        result = execute_validated(connection, 'SELECT "基金代码", "基金简称" FROM "基金基本信息" ORDER BY "基金代码"')
        assert result.columns == ["基金代码", "基金简称"]
        assert result.rows == [("F001", "一基A"), ("F002", "二基B"), ("F003", "三基C")]
        assert result.truncated is False
        assert result.elapsed_s >= 0.0

    def test_rows_are_capped_and_truncation_marked(self, tmp_path: Path) -> None:
        path = tmp_path / "wide.db"
        _write_db(path, stock_rows=ROW_LIMIT + 50)
        connection = connect_dataset(path)
        try:
            result = execute_validated(connection, 'SELECT "股票名称" FROM "基金股票持仓明细"')
        finally:
            connection.close()
        assert len(result.rows) == ROW_LIMIT
        assert result.truncated is True

    def test_timeout_aborts_a_heavy_query(self, tmp_path: Path) -> None:
        path = tmp_path / "heavy.db"
        _write_db(path, stock_rows=250)
        connection = connect_dataset(path)
        try:
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                execute_validated(
                    connection,
                    'SELECT count(*) FROM "基金股票持仓明细" a, "基金股票持仓明细" b, "基金股票持仓明细" c',
                    timeout_s=0.0001,
                )
        finally:
            connection.close()

    def test_handler_is_cleared_after_a_timeout(self, tmp_path: Path) -> None:
        path = tmp_path / "heavy.db"
        _write_db(path, stock_rows=250)
        connection = connect_dataset(path)
        try:
            with pytest.raises(sqlite3.OperationalError):
                execute_validated(
                    connection,
                    'SELECT count(*) FROM "基金股票持仓明细" a, "基金股票持仓明细" b',
                    timeout_s=0.0001,
                )
            # a normal query still works afterwards
            result = execute_validated(connection, "SELECT 1")
            assert result.rows == [(1,)]
        finally:
            connection.close()

    def test_whitelist_covers_the_ten_dataset_tables(self) -> None:
        assert len(DATASET_TABLES) == 10


# --- the SQL specialist (task 3.1) ----------------------------------------

import asyncio

from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.output import DEFAULT_OUTPUT_TOOL_NAME
from pydantic_ai.usage import RunUsage, UsageLimits

from prospectus_qa.agent.sql import (
    QUERY_FACTS,
    SCHEMA_DIGEST,
    SqlDeps,
    SqlSpecialistReport,
    register_sql_tools,
)

SQL_USAGE = {"input_tokens": 100, "output_tokens": 10}


def _respond(entry) -> ModelResponse:
    if isinstance(entry, dict) and "__tool__" in entry:
        name, args = entry["__tool__"]
        return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)], usage=RunUsage(**SQL_USAGE))
    payload = {k: v for k, v in entry.items() if k != "__tool__"}
    return ModelResponse(
        parts=[ToolCallPart(tool_name=DEFAULT_OUTPUT_TOOL_NAME, args=payload)], usage=RunUsage(**SQL_USAGE)
    )


def scripted_sql_specialist(script: list) -> Agent:
    calls = {"n": 0}

    def model_fn(messages, agent_info=None):
        entry = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        return _respond(entry)

    agent: Agent = Agent(FunctionModel(model_fn), output_type=SqlSpecialistReport, deps_type=SqlDeps, retries=1)
    return register_sql_tools(agent)


def _run_specialist(agent: Agent, db: Path, script_hint: str = ""):
    deps = SqlDeps(db_path=db, hint=script_hint)
    result = asyncio.run(agent.run("问题：测试", deps=deps))
    return result, deps


class TestSqlSpecialist:
    def test_schema_digest_covers_all_ten_tables(self) -> None:
        for table in DATASET_TABLES:
            assert table in SCHEMA_DIGEST
        assert "收盘价(元)" in SCHEMA_DIGEST
        assert "YYYYMMDD" in QUERY_FACTS and "中信行业分类" in QUERY_FACTS

    def test_tool_loop_captures_result_and_final_sql(self, db_path: Path) -> None:
        query = 'SELECT "基金代码" FROM "基金基本信息" ORDER BY "基金代码"'
        agent = scripted_sql_specialist(
            [
                {"__tool__": ("run_sql_tool", {"query": query})},
                {"found": True, "sql": query, "notes": "3 funds"},
            ]
        )
        result, deps = _run_specialist(agent, db_path)
        assert result.output.found is True
        assert result.output.sql == query
        assert deps.sql == query
        assert deps.result is not None and deps.result.rows == [("F001",), ("F002",), ("F003",)]
        assert len(deps.log) == 1 and deps.log[0]["ok"] is True

    def test_validation_failure_is_fed_back_then_retried(self, db_path: Path) -> None:
        bad = "UPDATE 基金基本信息 SET 基金简称 = 'x'"
        good = "SELECT count(*) FROM 基金基本信息"
        agent = scripted_sql_specialist(
            [
                {"__tool__": ("run_sql_tool", {"query": bad})},
                {"__tool__": ("run_sql_tool", {"query": good})},
                {"found": True, "sql": good, "notes": "one row"},
            ]
        )
        result, deps = _run_specialist(agent, db_path)
        assert result.output.found is True
        assert [entry["ok"] for entry in deps.log] == [False, True]
        assert "只读" in deps.log[0]["result"]  # the model saw the reason
        assert deps.result.rows == [(3,)]

    def test_execution_error_is_fed_back(self, db_path: Path) -> None:
        bad = "SELECT 基金代码 FROM 不存在的表"  # bare identifier: no double-quote fallback
        good = "SELECT 1 AS one"
        agent = scripted_sql_specialist(
            [
                {"__tool__": ("run_sql_tool", {"query": bad})},
                {"__tool__": ("run_sql_tool", {"query": good})},
                {"found": True, "sql": good, "notes": ""},
            ]
        )
        _result, deps = _run_specialist(agent, db_path)
        assert deps.log[0]["ok"] is False and "不存在" in deps.log[0]["result"]
        assert deps.sql == good

    def test_request_budget_stops_the_loop(self, db_path: Path) -> None:
        from pydantic_ai.exceptions import UsageLimitExceeded

        agent = scripted_sql_specialist(
            [
                {"__tool__": ("run_sql_tool", {"query": "SELECT 1"})},
                {"__tool__": ("run_sql_tool", {"query": "SELECT 2"})},
            ]
        )
        deps = SqlDeps(db_path=db_path)
        with pytest.raises(UsageLimitExceeded):
            asyncio.run(
                agent.run("问题：测试", deps=deps, usage_limits=UsageLimits(request_limit=1))
            )
        # one tool call did land before the budget stopped the loop
        assert len(deps.log) == 1
        deps.close()

    def test_thread_parallel_tool_calls_are_safe(self, db_path: Path) -> None:
        """Parallel run_sql calls each get their own connection and handler."""
        import concurrent.futures

        deps = SqlDeps(db_path=db_path)
        query = 'SELECT count(*) FROM "基金股票持仓明细"'
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            payloads = list(pool.map(lambda _: deps.run(query), range(24)))
        assert all(payload["rows"] == [[3]] for payload in payloads)
        assert len(deps.log) == 24
        deps.close()

    def test_close_shuts_every_thread_connection(self, db_path: Path) -> None:
        deps = SqlDeps(db_path=db_path)
        deps.run("SELECT 1")
        deps.close()
        # run() turns the closed-connection error into a payload, the way it
        # treats every execution failure
        payload = deps.run("SELECT 1")
        assert "error" in payload
        assert "closed" in payload["error"]

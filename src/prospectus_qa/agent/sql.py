"""Read-only SQL access to the dataset database, safe by construction.

Three independent layers stand between a model-written query and the source
file: a model-written query must never reach the source as a write, and the
dataset is treated as immutable input.

1. The connection: opened ``mode=ro``, self-set ``PRAGMA query_only`` and a
   connection-level authorizer that allows only SELECT/READ/FUNCTION and only
   on the dataset's own tables.
2. The statement check before execution: one statement, whose root is a
   (possibly CTE-introduced) SELECT. Table names seen in ``FROM``/``JOIN``
   must be whitelisted or defined by a ``WITH`` — what this cheap check cannot
   prove passes through, and the authorizer remains the exact gate at prepare
   time.
3. The execution envelope: a progress-handler deadline and a row limit, so a
   wrong join cannot run forever and no query floods a prompt.

Everything that refuses a query does so with a reason a specialist can act on.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel
from pydantic_ai import Agent, RunContext

from ..llm.client import ModelClients

DATASET_DB_RELATIVE = Path("dataset") / "博金杯比赛数据.db"
DATASET_TABLES = frozenset(
    {
        "基金基本信息",
        "基金股票持仓明细",
        "基金债券持仓明细",
        "基金可转债持仓明细",
        "基金日行情表",
        "A股票日行情表",
        "港股票日行情表",
        "A股公司行业划分表",
        "基金规模变动表",
        "基金份额持有人结构",
    }
)
STATEMENT_TIMEOUT_S = 10.0
ROW_LIMIT = 200
_ALLOWED_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION})

_TABLE_REFERENCE = re.compile(r"\b(?:FROM|JOIN)\s+(\"?[A-Za-z_\u4e00-\u9fff][\w\u4e00-\u9fff]*\"?)")
_CTE_NAME = re.compile(r"\bWITH(?:\s+RECURSIVE)?\s+(\"?[A-Za-z_\u4e00-\u9fff][\w\u4e00-\u9fff]*\"?)\s+AS\s*\(")


class SqlValidationError(ValueError):
    """A query is refused before execution; the message is the reason."""


@dataclass(frozen=True)
class SqlResult:
    """One validated query's outcome, with the truncation marked."""

    columns: list[str]
    rows: list[tuple]
    truncated: bool
    elapsed_s: float


def connect_dataset(db_path: Path) -> sqlite3.Connection:
    """A read-only connection to the dataset database; the source is never written.

    ``check_same_thread=False`` mirrors the knowledge base: a model's parallel
    tool calls run in worker threads, and the per-question deps closes every
    connection it opened when the question is done.
    """
    resolved = Path(db_path).resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"dataset database not found: {db_path}")
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, check_same_thread=False)
    # query_only first: the authorizer installed below would refuse the PRAGMA itself.
    connection.execute("PRAGMA query_only = ON")
    connection.set_authorizer(_authorize)
    return connection


def _authorize(action: int, arg1: str | None, arg2: str | None, db_name: str | None, trigger: str | None) -> int:
    """Allow reading the dataset's own tables; deny everything else."""
    if action not in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_READ and arg1 is not None and arg1 not in DATASET_TABLES:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def validate_statement(sql: str) -> None:
    """The cheap pre-execution check; raises :class:`SqlValidationError` with a reason."""
    statement = sql.strip()
    if not statement:
        raise SqlValidationError("语句为空")
    body = statement[:-1].rstrip() if statement.endswith(";") else statement
    if ";" in body:
        raise SqlValidationError("仅允许单条语句：请去掉多余的分号与附加语句")
    root = body.split(None, 1)[0].upper()
    if root == "WITH":
        pass  # a CTE leading into a SELECT is still read-only
    elif root != "SELECT":
        raise SqlValidationError(f"仅允许只读查询：根语句是 {root} 而不是 SELECT")
    _check_tables(body)


def _check_tables(body: str) -> None:
    """Every table named after FROM or JOIN must be whitelisted or a CTE name.

    The extraction is deliberately conservative: a name it cannot confidently
    place is left to the authorizer, which is exact at prepare time. What this
    check buys is a fast, readable rejection for the obvious cases.
    """
    cte_names = {name.strip("\"'`[]") for name in _CTE_NAME.findall(body)}
    for match in _TABLE_REFERENCE.finditer(body):
        table = match.group(1).strip("\"'`[]")
        if table not in DATASET_TABLES and table not in cte_names:
            raise SqlValidationError(
                f"表 {table} 不在数据集白名单内；可用的表：{', '.join(sorted(DATASET_TABLES))}"
            )


def execute_validated(
    connection: sqlite3.Connection,
    sql: str,
    *,
    timeout_s: float = STATEMENT_TIMEOUT_S,
    row_limit: int = ROW_LIMIT,
) -> SqlResult:
    """Validate, then run one read-only query under a deadline and a row limit."""
    validate_statement(sql)
    deadline = time.monotonic() + timeout_s

    def abort_past_deadline() -> int:
        return time.monotonic() > deadline

    connection.set_progress_handler(abort_past_deadline, 1000)
    started = time.monotonic()
    try:
        cursor = connection.execute(sql)
        rows = cursor.fetchmany(row_limit + 1)
    finally:
        connection.set_progress_handler(None, 0)
    truncated = len(rows) > row_limit
    if truncated:
        rows = rows[:row_limit]
    columns = [description[0] for description in cursor.description or []]
    return SqlResult(columns=columns, rows=rows, truncated=truncated, elapsed_s=time.monotonic() - started)

# --- the SQL specialist -------------------------------------------------

SQL_LOG_LIMIT = 400
"""How much of one tool return the specialist's log keeps."""

SCHEMA_DIGEST = """\
基金基本信息：基金代码, 基金全称, 基金简称, 管理人, 托管人, 基金类型, 成立日期, 到期日期, 管理费率, 托管费率
基金股票持仓明细：基金代码, 基金简称, 持仓日期, 股票代码, 股票名称, 数量, 市值, 市值占基金资产净值比, 第N大重仓股, 所在证券市场, 所属国家(地区), 报告类型
基金债券持仓明细：基金代码, 基金简称, 持仓日期, 债券类型, 债券名称, 持债数量, 持债市值, 持债市值占基金资产净值比, 第N大重仓股, 所在证券市场, 所属国家(地区), 报告类型
基金可转债持仓明细：基金代码, 基金简称, 持仓日期, 对应股票代码, 债券名称, 数量, 市值, 市值占基金资产净值比, 第N大重仓股, 所在证券市场, 所属国家(地区), 报告类型
基金日行情表：基金代码, 交易日期, 单位净值, 复权单位净值, 累计单位净值, 资产净值
A股票日行情表：股票代码, 交易日, 昨收盘(元), 今开盘(元), 最高价(元), 最低价(元), 收盘价(元), 成交量(股), 成交金额(元)
港股票日行情表：股票代码, 交易日, 昨收盘(元), 今开盘(元), 最高价(元), 最低价(元), 收盘价(元), 成交量(股), 成交金额(元)
A股公司行业划分表：股票代码, 交易日期, 行业划分标准, 一级行业名称, 二级行业名称
基金规模变动表：基金代码, 基金简称, 公告日期, 截止日期, 报告期期初基金总份额, 报告期基金总申购份额, 报告期基金总赎回份额, 报告期期末基金总份额, 定期报告所属年度, 报告类型
基金份额持有人结构：基金代码, 基金简称, 公告日期, 截止日期, 机构投资者持有的基金份额, 机构投资者持有的基金份额占总份额比例, 个人投资者持有的基金份额, 个人投资者持有的基金份额占总份额比例, 定期报告所属年度, 报告类型"""

QUERY_FACTS = (
    "- 日期列（交易日/交易日期/持仓日期/成立日期）是 YYYYMMDD 八位文本，数据范围 20190102 至 20211231；"
    "只有基金规模变动表与基金份额持有人结构的 公告日期/截止日期 是 'YYYY-MM-DD HH:MM:SS' 文本；\n"
    '- 含括号的列名必须用双引号，如 "收盘价(元)"、"昨收盘(元)"；中文表名也建议加双引号；\n'
    "- A股公司行业划分表 的 行业划分标准 恰有两个取值：中信行业分类 与 申万行业分类；"
    "问题未指明标准时两种都要查、分别给出——一个查询里带上 行业划分标准 列即可同时返回两种口径；\n"
    "- 基金定期数据（规模变动表、持有人结构）按 截止日期 选报告期；问题未指明报告期时取数据中最近的一期，"
    "并在 notes 里注明所用报告期；\n"
    "- 每张表的 报告类型 只有一个取值（持仓表全为 季报），按 持仓日期 落在哪一季度即该季持仓；\n"
    "- A股票日行情表 在 交易日 与 股票代码 上有索引，优先用它们过滤；其余表没有索引，只做必要的查询；\n"
    '- 涨跌幅 = ("收盘价(元)" - "昨收盘(元)") / "昨收盘(元)"；计数、求和、平均直接在 SQL 里做；\n'
    "- 数据库只读：UPDATE/DELETE/PRAGMA/ATTACH 与多语句都会被拒绝并返回原因；每次最多返回 200 行，"
    "超出会标记 truncated，需要更多就换更聚合的写法；\n"
    "- 查询结果为空时，先复查日期区间与列名再下结论，不要立即放弃。"
)


class SqlSpecialistReport(BaseModel):
    """The SQL specialist's verdict: the query to stand behind, or why none."""

    found: bool
    sql: str = ""
    """The final adopted query, verbatim — the answer's provenance. Empty when
    nothing usable was obtained."""
    notes: str = ""


@dataclass
class SqlDeps:
    """Per-question state of the SQL specialist: where to run, and what ran.

    A model's batch of parallel tool calls runs in several threads, and each
    execution installs its own progress handler on the connection — so like the
    knowledge base, this deps gives every thread its own connection.
    """

    db_path: Path
    hint: str = ""
    """Facts the router already established, such as the resolved stock code."""
    sql: str = ""
    """The query behind the current :attr:`result`; the empty-result proof."""
    result: SqlResult | None = None
    log: list[dict] = field(default_factory=list)
    _local: threading.local = field(default_factory=threading.local, repr=False, compare=False)
    _open: list[sqlite3.Connection] = field(default_factory=list, repr=False, compare=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def connection(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = connect_dataset(self.db_path)
            with self._lock:
                self._open.append(connection)
            self._local.connection = connection
        return connection

    def close(self) -> None:
        with self._lock:
            for connection in self._open:
                connection.close()
            self._open.clear()

    def run(self, query: str) -> dict:
        """Validate and run one query; every failure returns a readable reason."""
        try:
            result = execute_validated(self.connection, query)
        except SqlValidationError as exc:
            return self._checked(query, {"sql": query, "error": str(exc)}, ok=False)
        except sqlite3.Error as exc:
            return self._checked(query, {"sql": query, "error": str(exc)}, ok=False)
        payload = {
            "sql": query,
            "columns": result.columns,
            "rows": [list(row) for row in result.rows],
            "row_count": len(result.rows),
            "truncated": result.truncated,
            "elapsed_ms": int(result.elapsed_s * 1000),
        }
        self.sql = query
        self.result = result
        return self._checked(query, payload, ok=True)

    def _checked(self, query: str, payload: dict, *, ok: bool) -> dict:
        self.log.append(
            {"tool": "run_sql_tool", "sql": query, "ok": ok, "result": _digest_payload(payload)}
        )
        return payload


def _digest_payload(payload: dict, limit: int = SQL_LOG_LIMIT) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)[:limit]


def register_sql_tools(agent: Agent[SqlDeps, SqlSpecialistReport]) -> Agent[SqlDeps, SqlSpecialistReport]:
    """Bind the one tool the SQL specialist gets."""

    @agent.tool
    def run_sql_tool(ctx: RunContext[SqlDeps], query: str) -> dict:
        """Run one read-only SELECT against the dataset database and return its columns, rows (at most 200) and truncation flag; errors and refused statements come back as an error message to fix."""
        return ctx.deps.run(query)

    return agent


def build_sql_specialist(clients: ModelClients) -> Agent[SqlDeps, SqlSpecialistReport]:
    """The SQL specialist: up to the caller how many steps it may spend."""
    agent: Agent[SqlDeps, SqlSpecialistReport] = Agent(
        clients.chat,
        output_type=SqlSpecialistReport,
        deps_type=SqlDeps,
        retries=1,
    )
    return register_sql_tools(agent)

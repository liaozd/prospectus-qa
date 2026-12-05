"""Compare candidate hosted models on ten small tool-calling tasks.

Usage::

    uv run python scripts/spike_model_selection.py MODEL [MODEL ...]

Each task gives the model a miniature knowledge base through the kinds of tools
the pipeline will use (search, read, calc) and asks for a structured answer. A
task counts as solved only if the answer passes its checker. The script reports
solve rate, latency and token usage per model. Models whose quota is exhausted
are reported and skipped, so the comparison can be rerun once quota is restored.
"""

from __future__ import annotations

import ast
import asyncio
import operator
import os
import re
import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_ai import Agent, UsageLimitExceeded
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
# Deterministic decoding, thinking off: what the pipeline will use.
SETTINGS = ModelSettings(temperature=0.0, seed=42, extra_body={"enable_thinking": False})

# A miniature "prospectus": the answer to every task is either in here or is
# deliberately absent.
SNIPPETS = {
    "s1": "本次公开发行股票1,000.00万股，占发行后总股本的25.00%。",
    "s2": "发行后总股本为4,000.00万股。",
    "s3": "2016年度公司营业收入为58,921.35万元，2015年度为42,093.00万元。",
    "s4": "募集资金投资项目及拟投入金额如下：项目A 12,000.00万元；项目B 8,500.00万元；补充流动资金 4,500.00万元。",
    "s5": "第四节 风险因素：（一）市场竞争加剧风险；（二）技术升级风险；（三）原材料价格波动风险；（四）规模扩张带来的管理风险。",
    "s6": "公司本次发行的保荐机构为某某证券股份有限公司。",
}

SYSTEM_PROMPT = """你是招股说明书问答助手，只能依据工具返回的内容作答。
- 先用 search 检索，再用 read 读取相关片段。
- 涉及任何计算（加、减、比例、增长率、单位换算）必须调用 calc，不要心算。
- 原文没有披露所问信息时，把 refusal 设为 true，并在 answer 中说明"未披露"。
- 回答所依据的片段编号填入 snippet_id。列表类问题把每一项填入 items。"""

BINARY_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def safe_calc(expression: str) -> float:
    """Evaluate an arithmetic expression with numbers and + - * / ( ) only."""

    def walk(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in BINARY_OPS:
            return BINARY_OPS[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -walk(node.operand)
        raise ValueError(f"unsupported expression: {expression!r}")

    return walk(ast.parse(expression, mode="eval"))


def bigrams(text: str) -> set[str]:
    compact = re.sub(r"[\s，。；、：（）%]", "", text)
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


class TaskAnswer(BaseModel):
    answer: str
    value: float | None = None
    unit: str | None = None
    items: list[str] = []
    refusal: bool = False
    snippet_id: str | None = None


@dataclass
class Task:
    question: str
    check: Callable[[TaskAnswer], bool]
    kind: str


@dataclass
class TaskResult:
    task: Task
    solved: bool
    seconds: float
    input_tokens: int
    output_tokens: int
    tool_calls: int
    answer: TaskAnswer | None
    error: str | None = None


@dataclass
class ModelResult:
    model: str
    results: list[TaskResult] = field(default_factory=list)
    error: str | None = None  # set when the model itself is unusable (e.g. no quota)

    @property
    def solved(self) -> int:
        return sum(r.solved for r in self.results)

    @property
    def seconds(self) -> list[float]:
        return [r.seconds for r in self.results]

    @property
    def tokens(self) -> tuple[int, int]:
        return sum(r.input_tokens for r in self.results), sum(r.output_tokens for r in self.results)


def close(value: float | None, expected: float, rel: float = 0.005) -> bool:
    return value is not None and abs(value - expected) <= abs(expected) * rel + 1e-9


def unit_is(unit: str | None, *accepted: str) -> bool:
    return unit is not None and unit.strip() in accepted


RISK_KEYWORDS = ["竞争", "技术", "原材料", "管理"]


def risk_items_ok(answer: TaskAnswer) -> bool:
    return len(answer.items) == 4 and all(
        any(keyword in item for item in answer.items) for keyword in RISK_KEYWORDS
    )


TASKS = [
    Task("公司本次公开发行多少万股？", lambda a: close(a.value, 1000.0) and unit_is(a.unit, "万股", "万股"), "事实"),
    Task("公司本次发行的股数折合多少股？", lambda a: close(a.value, 10_000_000.0) and unit_is(a.unit, "股"), "换算"),
    Task("本次发行股数占发行后总股本的百分之几？", lambda a: close(a.value, 25.0) and unit_is(a.unit, "%", "%", "％"), "比例"),
    Task("公司2016年营业收入比2015年增长了百分之几？保留两位小数。", lambda a: close(a.value, 39.9856, rel=0.003) and unit_is(a.unit, "%", "%", "％"), "增长率"),
    Task("三个募集资金投资项目合计拟投入多少万元？", lambda a: close(a.value, 25_000.0) and unit_is(a.unit, "万元", "万元"), "求和"),
    Task("公司本次每股发行价格是多少元？", lambda a: a.refusal and "未披露" in a.answer, "拒答"),
    Task("列出招股书披露的全部风险因素。", risk_items_ok, "列表"),
    Task("募集资金项目中拟投入金额最大的是哪个项目？", lambda a: "项目A" in a.answer, "最值"),
    Task("募集资金总额2.5亿元是多少万元？", lambda a: close(a.value, 25_000.0), "纯计算"),
    Task("公司本次发行的保荐机构是哪家？并给出依据所在的片段编号。", lambda a: "证券" in a.answer and a.snippet_id == "s6", "引用"),
]


def build_agent(model_name: str) -> Agent[None, TaskAnswer]:
    model = OpenAIChatModel(
        model_name, provider=OpenAIProvider(base_url=BASE_URL, api_key=os.environ["DASHSCOPE_API_KEY"])
    )
    agent = Agent(model, output_type=TaskAnswer, system_prompt=SYSTEM_PROMPT)

    @agent.tool_plain
    def search(query: str) -> list[dict[str, str]]:
        """按关键词检索招股书片段，返回最相关的至多 3 个片段（编号与全文）。"""
        query_grams = bigrams(query)
        scored = sorted(
            ((len(query_grams & bigrams(text)), sid) for sid, text in SNIPPETS.items()),
            reverse=True,
        )
        return [{"snippet_id": sid, "text": SNIPPETS[sid]} for score, sid in scored[:3] if score > 0]

    @agent.tool_plain
    def read(snippet_id: str) -> str:
        """按编号读取一个片段的全文。"""
        return SNIPPETS.get(snippet_id.strip(), "未找到该片段")

    @agent.tool_plain
    def calc(expression: str) -> float:
        """计算一个算术表达式，例如 (58921.35 - 42093.00) / 42093.00 * 100。只支持数字与 + - * / ( )。"""
        return safe_calc(expression)

    return agent


async def run_task(agent: Agent[None, TaskAnswer], task: Task) -> TaskResult:
    started = time.perf_counter()
    try:
        result = await agent.run(
            task.question,
            model_settings=SETTINGS,
            retries=2,
            usage_limits=UsageLimits(request_limit=10),
        )
    except (UnexpectedModelBehavior, UsageLimitExceeded) as exc:
        return TaskResult(task, False, time.perf_counter() - started, 0, 0, 0, None, f"{type(exc).__name__}: {exc}")
    usage = result.usage
    answer = result.output
    return TaskResult(
        task,
        task.check(answer),
        time.perf_counter() - started,
        usage.input_tokens,
        usage.output_tokens,
        usage.tool_calls,
        answer,
    )


async def evaluate(model_name: str) -> ModelResult:
    outcome = ModelResult(model_name)
    try:
        agent = build_agent(model_name)
        # One cheap request first: a model without quota fails here and is skipped.
        # The cap must leave room for models that think before answering even with
        # the thinking switch set (the probe carries the same extra_body).
        probe = ModelSettings(max_tokens=1024, **({"extra_body": SETTINGS["extra_body"]} if "extra_body" in SETTINGS else {}))
        await agent.run("回复：好", model_settings=probe, retries=0)
    except Exception as exc:  # noqa: BLE001 - any failure means the model cannot be compared
        outcome.error = str(exc).split("\n")[0][:160]
        return outcome
    for task in TASKS:
        outcome.results.append(await run_task(agent, task))
    return outcome


def print_report(outcome: ModelResult) -> None:
    if outcome.error:
        print(f"{outcome.model}: UNAVAILABLE - {outcome.error}")
        return
    seconds = outcome.seconds
    input_tokens, output_tokens = outcome.tokens
    print(
        f"{outcome.model}: solved {outcome.solved}/{len(TASKS)} | "
        f"latency median {statistics.median(seconds):.1f}s max {max(seconds):.1f}s | "
        f"tokens in/out {input_tokens}/{output_tokens} | "
        f"tool calls {sum(r.tool_calls for r in outcome.results)}"
    )
    for r in outcome.results:
        if not r.solved:
            shown = r.answer.model_dump() if r.answer else None
            print(f"    MISS [{r.task.kind}] {r.task.question} -> {shown or r.error}")


async def main(models: list[str]) -> None:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    if not os.environ.get("DASHSCOPE_API_KEY"):
        raise SystemExit("DASHSCOPE_API_KEY is not set")
    for model_name in models:
        print_report(await evaluate(model_name))


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    asyncio.run(main(sys.argv[1:]))

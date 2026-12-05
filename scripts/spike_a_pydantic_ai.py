"""Spike A: can pydantic-ai serve as the SDK layer against an OpenAI-compatible service?

Three gates, each checked with a real call to the configured chat endpoint:

1. Usage   - token counts returned by the service are readable from the run result
             and agree with what the raw API reports for the same prompt.
2. Tools   - the model calls a tool, the framework returns the result, and the
             final answer uses it.
3. Bounded - structured output that keeps failing validation stops after the
             configured number of retries, not looping forever.

pydantic-ai passed these gates and is a project dependency, so the script runs
in the normal environment::

    uv run python scripts/spike_a_pydantic_ai.py            # default model qwen3.6-27b
    SPIKE_MODEL=qwen4-35b-a3b uv run python scripts/spike_a_pydantic_ai.py

Credentials come from DASHSCOPE_API_KEY (the gitignored .env is loaded).
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv
from openai import AsyncOpenAI, OpenAI
from pydantic import BaseModel, field_validator
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import BaseToolCallPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
MODEL = os.environ.get("SPIKE_MODEL", "qwen3.6-27b")
# Thinking mode off, no sampling, fixed seed: the settings the pipeline will use.
SETTINGS = ModelSettings(temperature=0.0, seed=42, extra_body={"enable_thinking": False})

MINI_KB = {"东微本次发行股数": "1000.00 万股", "东微发行后总股本": "4000.00 万股"}


class Answer(BaseModel):
    value: float
    unit: str


class Impossible(BaseModel):
    """No output can ever satisfy this model; used to exercise the retry bound."""

    x: int

    @field_validator("x")
    @classmethod
    def _always_reject(cls, value: int) -> int:
        raise ValueError("this output is always rejected (spike gate 3)")


class RequestCounter:
    def __init__(self) -> None:
        self.count = 0

    async def hook(self, response: httpx.Response) -> None:
        self.count += 1


def make_model(counter: RequestCounter) -> OpenAIChatModel:
    client = AsyncOpenAI(
        base_url=BASE_URL,
        api_key=os.environ["DASHSCOPE_API_KEY"],
        http_client=httpx.AsyncClient(event_hooks={"response": [counter.hook]}),
    )
    return OpenAIChatModel(MODEL, provider=OpenAIProvider(openai_client=client))


async def gate_1_usage() -> bool:
    prompt = "用一句话说明什么是招股说明书。"
    raw = OpenAI(base_url=BASE_URL, api_key=os.environ["DASHSCOPE_API_KEY"]).chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.0,
        seed=42,
        extra_body={"enable_thinking": False},
    )
    counter = RequestCounter()
    result = await Agent(make_model(counter)).run(prompt, model_settings=SETTINGS)
    usage = result.usage
    print(f"  raw API usage      : input={raw.usage.prompt_tokens} output={raw.usage.completion_tokens}")
    print(f"  pydantic-ai usage  : input={usage.input_tokens} output={usage.output_tokens} "
          f"requests={usage.requests} tool_calls={usage.tool_calls} http_calls={counter.count}")
    ok = usage.input_tokens == raw.usage.prompt_tokens and usage.output_tokens > 0 and counter.count == 1
    print(f"  gate 1 (usage readable and consistent): {'PASS' if ok else 'FAIL'}")
    return ok


async def gate_2_tools() -> bool:
    counter = RequestCounter()
    agent = Agent(make_model(counter), output_type=str)

    @agent.tool
    def lookup(ctx: RunContext[dict[str, str]], key: str) -> str:
        """Look up a value in the mini knowledge base by its exact key."""
        return ctx.deps.get(key, "未找到")

    @agent.tool
    def to_shares(ctx: RunContext[dict[str, str]], value_wan: float) -> float:
        """Convert an amount given in 万股 to 股."""
        return value_wan * 10000

    question = "知识库里东微本次发行股数是多少股？请只回答数字。"
    result = await agent.run(question, deps=MINI_KB, model_settings=SETTINGS)
    messages = result.all_messages()
    part_kinds = [type(part).__name__ for message in messages for part in message.parts]
    calls = [part.tool_name for message in messages for part in message.parts if isinstance(part, BaseToolCallPart)]
    usage = result.usage
    print(f"  tool calls: {calls} | usage.tool_calls={usage.tool_calls} | http_calls={counter.count}")
    print(f"  message part kinds: {part_kinds}")
    print(f"  answer: {result.output!r}")
    expected = 1000.0 * 10000
    digits = "".join(ch for ch in result.output if ch.isdigit() or ch == ".")
    ok = "lookup" in calls and usage.tool_calls >= 1 and float(digits) == expected
    print(f"  gate 2 (tool calling works): {'PASS' if ok else 'FAIL'}")
    return ok


async def gate_3_bounded() -> bool:
    counter = RequestCounter()
    agent = Agent(make_model(counter), output_type=Impossible)
    retries = 2
    started = time.perf_counter()
    try:
        await agent.run("随便给出一个整数。", retries=retries, model_settings=SETTINGS)
    except UnexpectedModelBehavior:
        elapsed = time.perf_counter() - started
        # one initial attempt plus `retries` further attempts
        ok = counter.count == retries + 1
        print(f"  stopped after {counter.count} requests (retries={retries}) in {elapsed:.1f}s")
        print(f"  gate 3 (structured-output retries are bounded): {'PASS' if ok else 'FAIL'}")
        return ok
    print("  gate 3 (structured-output retries are bounded): FAIL (no exception raised)")
    return False


async def gate_3b_structured_output_works() -> bool:
    counter = RequestCounter()
    agent = Agent(make_model(counter), output_type=Answer)
    result = await agent.run(
        "东微本次发行股数为 1000.00 万股。请抽取数值和单位。",
        model_settings=SETTINGS,
        retries=2,
    )
    print(f"  structured output: {result.output!r} (requests={result.usage.requests})")
    ok = result.output.value == 1000.0 and result.output.unit in {"万股", "股"}
    print(f"  gate 3b (structured output on the happy path): {'PASS' if ok else 'FAIL'}")
    return ok


async def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    if not os.environ.get("DASHSCOPE_API_KEY"):
        raise SystemExit("DASHSCOPE_API_KEY is not set")
    print(f"Spike A against {MODEL} at {BASE_URL}")
    results = {
        "usage": await gate_1_usage(),
        "tools": await gate_2_tools(),
        "bounded": await gate_3_bounded(),
        "structured": await gate_3b_structured_output_works(),
    }
    print(f"verdict: {'ADOPT pydantic-ai' if all(results.values()) else 'FALL BACK to a thin loop'}")


if __name__ == "__main__":
    asyncio.run(main())

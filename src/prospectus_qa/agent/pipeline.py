"""The question pipeline: route, read, answer, verify — with refusals as first-class outcomes.

D7's state machine, as code. A question either names an issuer of the registry
and runs the model pipeline, or it refuses before any model call (未收录). The
specialist's "no evidence" verdict only counts after three distinct searches
(D9's minimum effort); combined with the document-type hints it separates 未披露
from 未能确认. The answerer drafts against the recorded evidence, the citation
gate rebuilds its citations from the knowledge base, and the verifier — which
sees only the question, the draft and the quotes — can send it back once.
Everything else is an 未能确认 refusal.

Every prompt, tool call and tool return of every role is appended to the
question's trace log, so a failure can be diagnosed from the log alone.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from pydantic_ai import UsageLimitExceeded, UsageLimits
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import (
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RunUsage

from ..ingest import Registry
from ..text import normalize_for_match
from .gate import GateOutcome, apply_gate
from .linking import EntityLinks, EntityResolver, derive_ground_tables
from .roles import (
    Draft,
    EvidenceEntry,
    Roles,
    SpecialistDeps,
    SpecialistReport,
    Verification,
    variant_flag,
)
from .router import RouterDecision, RouteVerdict, decide_route, router_prompt
from .routing import resolve_company
from .schema import Answer, AnswerValue, Citation, TokenUsage
from .sql import QUERY_FACTS, SCHEMA_DIGEST, SqlDeps, SqlSpecialistReport

MIN_SEARCH_EFFORT = 3
SPECIALIST_STEP_LIMIT = 10
"""Model requests one specialist run may spend; a model that batches several
tool calls into a request gets that many more tool calls for the same budget."""
SPECIALIST_INPUT_TOKEN_LIMIT = 50_000
"""Input tokens one specialist run may spend on top of its requests. Each
request re-sends what the tools have read, so ten requests that each read a
page come to about 80K; a question answered with the headings alone needs a
quarter of the cap."""
ANSWERER_STEP_LIMIT = 6
"""Requests one draft may spend: room for a few calc calls, not for an
open-ended hunt for a number the evidence does not carry."""
ANSWERER_INPUT_TOKEN_LIMIT = 40_000
ENDPOINT_ATTEMPTS = 3
ENDPOINT_BACKOFF_S = (5, 20)
"""Waits before the second and third attempt at a role call that failed on the
endpoint's side (a timeout, a 5xx). Reads are idempotent, so repeating one
costs time and nothing else."""
EVIDENCE_CHARS = 14000
"""The answerer's evidence budget, as the characters of prompt it reads, when
the specialist named no spans: the whole budget is spent in reading order."""
EVIDENCE_REST_CHARS = 6000
"""How much of the rest of what was read follows the specialist's named spans
into the evidence pack. The named spans are its verdict; the rest is a margin."""
EVIDENCE_TEXT_CHARS = 800
TABLE_TEXT_CHARS = 2400
"""A table block is quoted whole more often than a paragraph is, and its rows
can sit deep inside the block."""
TABLE_ROWS_CHARS = 800
PROMPT_LOG_LIMIT = 8000
TOOL_LOG_LIMIT = 600
TOOL_RETURN_LOG_LIMIT = 400
NOT_DISCLOSED_HINTS = ("发行价格", "市盈率", "发行费用", "募集资金到位")
"""Information an 招股意向书 does not carry: it is fixed only at pricing time."""
NOT_DISCLOSED_MARKERS = ("未在文中披露", "文中未披露", "未予披露", "没有披露", "未披露")
"""An answer whose own text says the document does not carry the fact is a
refusal, whatever answer_type the model picked for it."""


@dataclass(kw_only=True)
class _UsageMeter(UsageLimits):
    """A request limit that also keeps the running token count.

    A run that stops without a result — its own limit, or a model that kept
    misbehaving — raises before there is a usage to read, and its tokens would
    go unreported. The SDK shows the accumulated usage to ``check_tokens`` after
    every response and to ``check_before_request`` at the start of every step,
    so the meter holds the true bill at the moment of the stop.
    """

    meter: dict[str, int]

    def _record(self, usage: RunUsage) -> None:
        self.meter["input"], self.meter["output"] = usage.input_tokens, usage.output_tokens

    def check_before_request(self, usage: RunUsage) -> None:
        self._record(usage)
        super().check_before_request(usage)

    def check_tokens(self, usage: RunUsage) -> None:
        self._record(usage)
        super().check_tokens(usage)


def _book(usage: dict, tokens_in: int, tokens_out: int) -> None:
    usage["input"] += tokens_in
    usage["output"] += tokens_out


def _specialist_limits(meter: dict[str, int]) -> _UsageMeter:
    """The specialist's budget: so many model requests, and so many input tokens."""
    return _UsageMeter(
        request_limit=SPECIALIST_STEP_LIMIT, input_tokens_limit=SPECIALIST_INPUT_TOKEN_LIMIT, meter=meter
    )


async def _call(
    question_id: str, label: str, make_call: Callable[[dict[str, int]], Awaitable], usage: dict
):
    """Run one role call, retrying an endpoint-side failure a few times.

    ``make_call`` takes the run's meter and returns a fresh coroutine for every
    attempt. A failed attempt books what its meter had already spent. Two kinds
    of failure pass straight through — a budget stop is a decision, and a model
    that misbehaved even after the SDK's own retries will do so again — so
    neither waits on a backoff.
    """
    failure: Exception = RuntimeError(f"{label} never ran")
    for attempt in range(ENDPOINT_ATTEMPTS):
        meter = {"input": 0, "output": 0}
        if attempt:
            pause = ENDPOINT_BACKOFF_S[attempt - 1]
            print(f"[{question_id}] {label} retry {attempt + 1}/{ENDPOINT_ATTEMPTS} in {pause}s", flush=True)
            await asyncio.sleep(pause)
        try:
            return await make_call(meter)
        except Exception as exc:  # booked, then retried with backoff or refused by the caller
            _book(usage, meter["input"], meter["output"])
            if isinstance(exc, UsageLimitExceeded | UnexpectedModelBehavior):
                raise
            failure = exc
            print(f"[{question_id}] {label} attempt {attempt + 1}/{ENDPOINT_ATTEMPTS} failed: {str(exc)[:160]}", flush=True)
    raise failure


@dataclass
class QuestionTrace:
    """What happened to one question, written next to the answers."""

    question_id: str
    route: dict = field(default_factory=dict)
    specialist: dict = field(default_factory=dict)
    sql: dict = field(default_factory=dict)
    """The database leg (P1): the specialist's steps, the final query, emptiness."""
    checks: list[dict] = field(default_factory=list)
    """The deterministic discipline checks (multi-basis, list completeness):
    what they demanded and whether the rework satisfied them."""
    evidence_spans: list[str] = field(default_factory=list)
    draft: dict = field(default_factory=dict)
    gate: dict = field(default_factory=dict)
    verification: list[dict] = field(default_factory=list)
    latency_ms: int = 0
    usage: dict = field(default_factory=dict)
    log: list[dict] = field(default_factory=list)
    """Every prompt, tool call, tool return and model text, per role, in order."""
    error: str = ""

    def save(self, directory: Path) -> Path:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in self.question_id) or "question"
        path = directory / f"{safe}.json"
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def to_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items() if value != {} or key == "usage"}


DOC_ONLY_REFUSAL = "招股书语料未收录问题所指的公司或内容（本次运行未启用数据库路径），无法回答。"
"""The doc_only run's refusal: the database side was never consulted, so the
wording must not claim the company is absent from the corpus alone."""


def _refusal(question_id: str, text: str, route: str = "none", sql: str | None = None) -> Answer:
    return Answer(
        question_id=question_id,
        answer=text,
        answer_type="refusal",
        value=AnswerValue(),
        citations=[],
        sql=sql,
        route=route,
        confidence=0.0,
    )


def _no_evidence_answer(
    question_id: str, question: str, doc_type: str, notes: str, tool_log: list[dict]
) -> tuple[Answer, bool]:
    """The refusal for a specialist that looked and found nothing.

    What an 招股意向书 does not carry is a fact about the document type, not
    about this run's effort, so the document-type hint decides first. Otherwise
    a "nothing here" verdict only counts after ``MIN_SEARCH_EFFORT`` locating
    attempts of any kind, searches and section lookups alike. The second value
    says whether the minimum-effort rule was what refused the question.
    """
    normalized = normalize_for_match(question)
    if any(normalize_for_match(hint) in normalized for hint in NOT_DISCLOSED_HINTS) and "招股" in doc_type:
        return _refusal(
            question_id,
            "该信息属于发行定价时才确定的内容，招股意向书（封卷前）通常不载，文中未披露。",
            route="doc",
        ), False
    attempts = {
        item.get("query") or item.get("title")
        for item in tool_log
        if item.get("tool") in ("search_doc_tool", "find_section_tool")
    }
    attempts.discard(None)
    if len(attempts) < MIN_SEARCH_EFFORT:
        return _refusal(
            question_id,
            f"仅完成 {len(attempts)} 次检索即放弃，证据不足，未能确认答案。",
            route="doc",
        ), True
    return _refusal(
        question_id,
        f"已检索 {len(attempts)} 种表述，未能从该文档中找到足够证据。{notes}".strip(),
        route="doc",
    ), False


def _short(value: object, limit: int) -> str:
    """A loggable string of any tool arguments or return value."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text[:limit]


def _message_events(role: str, messages) -> list[dict]:
    """One log entry per prompt, tool call, tool return and model text of a role run."""
    events: list[dict] = []
    for message in messages:
        if isinstance(message, ModelResponse):
            for part in message.parts:
                if isinstance(part, ToolCallPart):
                    events.append(
                        {"role": role, "event": "tool_call", "tool": part.tool_name, "args": _short(part.args, TOOL_LOG_LIMIT)}
                    )
                elif isinstance(part, TextPart):
                    events.append({"role": role, "event": "text", "content": part.content[:200]})
        else:
            for part in message.parts:
                if isinstance(part, (UserPromptPart, SystemPromptPart)):
                    events.append({"role": role, "event": "prompt", "content": str(part.content)[:PROMPT_LOG_LIMIT]})
                elif isinstance(part, ToolReturnPart):
                    events.append(
                        {
                            "role": role,
                            "event": "tool_return",
                            "tool": part.tool_name,
                            "content": _short(part.content, TOOL_RETURN_LOG_LIMIT),
                        }
                    )
    return events


def _tool_log_events(deps: SpecialistDeps) -> list[dict]:
    """The specialist's tool calls and a digest of each return, for a run that
    stopped before a message history existed to read them from."""
    events: list[dict] = []
    for item in deps.log:
        args = _short({key: value for key, value in item.items() if key not in ("tool", "result")}, TOOL_LOG_LIMIT)
        events.append({"role": "specialist", "event": "tool_call", "tool": item["tool"], "args": args})
        if "result" in item:
            events.append({"role": "specialist", "event": "tool_return", "tool": item["tool"], "content": item["result"]})
    return events


async def answer_question(
    question_id: str,
    question: str,
    kb,
    registry: Registry,
    roles: Roles,
    trace: QuestionTrace | None = None,
    *,
    resolver: EntityResolver | None = None,
    dataset_db=None,
) -> Answer:
    """Answer one question, refusing whenever the discipline requires it.

    With a resolver and the dataset database in hand, the P1 router decides the
    source first (deterministic gates, then one routing-model call); without
    them the pipeline runs exactly as P0 did — resolve the company, or refuse
    before any model call.
    """
    started = time.perf_counter()
    trace = trace or QuestionTrace(question_id=question_id)
    usage = {"input": 0, "output": 0}

    def _stamp(answer: Answer) -> Answer:
        """Every answer leaves with its real latency and token bill."""
        answer.latency_ms = int((time.perf_counter() - started) * 1000)
        answer.tokens = TokenUsage(input=usage["input"], output=usage["output"])
        return answer

    def _close() -> None:
        trace.latency_ms = int((time.perf_counter() - started) * 1000)
        trace.usage = usage

    model_settings = roles.settings.get("model_settings") if roles.settings else None

    # ---- routing ----
    hybrid = False
    if resolver is not None and dataset_db is not None and roles.routing != "doc_only":
        router_decision = decide_route(question, registry, resolver)
        trace.route = _route_trace(router_decision, None)
        if router_decision.route == "none":
            _close()
            return _stamp(_refusal(question_id, "知识库中未收录该公司，无法回答。", route="none"))
        if router_decision.route == "sql":
            answer = await _database_answer(
                question_id, question, roles, dataset_db, router_decision, trace, usage, model_settings, started
            )
            _close()
            return _stamp(answer)
        if router_decision.route == "doc":
            decision = router_decision.doc
        else:
            verdict = await _route_by_model(question_id, question, router_decision, roles, usage, trace, model_settings)
            trace.route.update(_route_trace(router_decision, verdict))
            if verdict.route == "none":
                _close()
                if router_decision.doc is not None:
                    text = "知识库未收录该公司的招股书，数据库中亦无对应数据，无法回答。"
                else:
                    text = "知识库中未收录该公司，无法回答。"
                return _stamp(_refusal(question_id, text, route="none"))
            if verdict.route == "sql":
                answer = await _database_answer(
                    question_id, question, roles, dataset_db, router_decision, trace, usage, model_settings, started
                )
                _close()
                return _stamp(answer)
            decision = router_decision.doc
            if verdict.route == "hybrid" and decision is not None:
                hybrid = True
            elif decision is None:
                # a verdict pointing at a document the corpus does not have:
                # answer from the database alone
                answer = await _database_answer(
                    question_id, question, roles, dataset_db, router_decision, trace, usage, model_settings, started
                )
                _close()
                return _stamp(answer)
    else:
        decision = resolve_company(registry, question)
        trace.route = {
            "route": "doc" if decision else "none",
            "doc_id": decision.doc_id if decision else None,
            "issuer": decision.issuer_full if decision else None,
        }
        if decision is None:
            _close()
            return _stamp(_refusal(question_id, DOC_ONLY_REFUSAL, route="none"))

    entry = registry.lookup(decision.doc_id)

    if variant_flag(roles, "single_agent"):
        # the ablation: one agent reads and drafts in the same loop; the sql
        # leg (when hybrid) still runs through the SQL specialist
        deps = SpecialistDeps(kb=kb, doc_id=decision.doc_id)
        prompt = _single_agent_prompt(question, decision.issuer_full, hybrid=hybrid)

        async def single_call(text: str, meter: dict[str, int]):
            return await roles.single_agent.run(
                text, deps=deps, usage_limits=_specialist_limits(meter), **(roles.settings or {})
            )

        try:
            single_result = await _call(question_id, "single_agent", partial(single_call, prompt), usage)
            _book(usage, single_result.usage.input_tokens, single_result.usage.output_tokens)
            trace.log.extend(_message_events("single_agent", single_result.all_messages()))
            preset: Draft = single_result.output
        except UsageLimitExceeded:
            trace.log.extend(_tool_log_events(deps))
            trace.specialist = {"variant": "single_agent", "stopped": "step limit"}
            _close()
            return _stamp(_refusal(question_id, "作答阶段超出请求预算，未能完成回答。", route="doc"))
        except Exception as exc:  # noqa: BLE001 - one refusal, not a crashed batch
            trace.log.extend(_tool_log_events(deps))
            trace.specialist = {"variant": "single_agent", "error": str(exc)[:200]}
            _close()
            return _stamp(_refusal(question_id, "检索阶段内部错误，未能完成回答。", route="doc"))
        sql_deps: SqlDeps | None = None
        if hybrid:
            sql_deps, refusal = await _run_sql_leg(
                question_id, question, roles, dataset_db, router_decision, trace, usage, model_settings
            )
            if refusal is not None:
                trace.sql["hybrid_fallback"] = "数据库一侧无可用结果，仅按招股书作答"
                trace.route["route"] = "doc"
        trace.specialist["variant"] = "single_agent"
        answer = await _draft_answer(
            question_id,
            question,
            kb,
            roles,
            usage,
            trace,
            model_settings,
            evidence_pack=[],
            deps=deps,
            sql_deps=sql_deps,
            route="hybrid" if sql_deps is not None else "doc",
            preset_draft=preset,
        )
        _close()
        return _stamp(answer)

    prompt = _specialist_prompt(question, decision.issuer_full, hybrid=hybrid)
    held: dict[str, SpecialistDeps] = {}

    async def specialist_call(text: str, meter: dict[str, int]):
        held["deps"] = deps = SpecialistDeps(kb=kb, doc_id=decision.doc_id)  # a fresh book per attempt
        return await roles.specialist.run(text, deps=deps, usage_limits=_specialist_limits(meter), **(roles.settings or {}))

    specialist_error: Exception | None = None
    step_limit: UsageLimitExceeded | None = None
    report: SpecialistReport | None = None
    try:
        specialist_result = await _call(question_id, "specialist", partial(specialist_call, prompt), usage)
        _book(usage, specialist_result.usage.input_tokens, specialist_result.usage.output_tokens)
        trace.log.extend(_message_events("specialist", specialist_result.all_messages()))
        report = specialist_result.output
    except UsageLimitExceeded as exc:
        # The step budget ran out mid-read; what the tools did read is still evidence.
        step_limit = exc
        trace.log.extend(_tool_log_events(held["deps"]))
    except Exception as exc:  # noqa: BLE001 - retried with backoff, then one refusal, not a crashed batch
        specialist_error = exc
        trace.log.extend(_tool_log_events(held["deps"]))
    deps = held["deps"]

    if report is not None and report.found and not deps.log and specialist_error is None:
        # A model that concludes without a single tool call is answering from
        # imagination; say so and ask once more, with the tools mandatory.
        mandatory = prompt + "\n\n注意：你必须先调用检索工具，再依据工具返回的内容作答；不得凭已有知识回答。"

        async def specialist_rerun(meter: dict[str, int]):
            return await roles.specialist.run(
                mandatory, deps=deps, usage_limits=_specialist_limits(meter), **(roles.settings or {})
            )

        try:
            specialist_result = await _call(question_id, "specialist", specialist_rerun, usage)
            _book(usage, specialist_result.usage.input_tokens, specialist_result.usage.output_tokens)
            trace.log.extend(_message_events("specialist", specialist_result.all_messages()))
            report = specialist_result.output
            if not deps.log:
                report = SpecialistReport(found=False, notes="specialist concluded without any tool call")
                trace.specialist = {"hallucination_guard": "concluded without tools; treated as not found"}
        except UsageLimitExceeded as exc:
            step_limit = exc
            trace.log.extend(_tool_log_events(deps))
        except Exception as exc:  # noqa: BLE001 - booked and printed by the call; one refusal
            specialist_error = exc
            trace.log.extend(_tool_log_events(deps))

    if specialist_error is not None:
        trace.specialist = {"error": str(specialist_error)[:200]}
        _close()
        return _stamp(_refusal(question_id, "检索阶段内部错误，未能完成回答。", route="doc"))

    if report is None:
        # Out of steps with evidence in hand: the reading already happened, so
        # the draft may still proceed — the verifier judges it. Nobody named the
        # key spans, so the evidence pack follows the reading order.
        report = SpecialistReport(
            found=bool(deps.evidence),
            notes=f"step limit reached: {str(step_limit).splitlines()[0]}",
        )
        trace.specialist = {"stopped": f"step limit after {len(deps.log)} tool steps"}

    searches = {item.get("query") for item in deps.log if item.get("tool") == "search_doc_tool"}
    searches.discard(None)
    trace.specialist.update(
        {"found": report.found, "notes": report.notes[:200], "searches": len(searches), "steps": len(deps.log)}
    )
    trace.evidence_spans = sorted(deps.evidence)

    if not report.found:
        answer, min_effort_enforced = _no_evidence_answer(
            question_id, question, entry.doc_type if entry else "", report.notes, deps.log
        )
        if min_effort_enforced:
            trace.specialist["min_effort_enforced"] = True
        _close()
        return _stamp(answer)

    evidence_pack = _evidence_for(report, deps)
    sql_deps: SqlDeps | None = None
    if hybrid:
        sql_deps, refusal = await _run_sql_leg(
            question_id, question, roles, dataset_db, router_decision, trace, usage, model_settings
        )
        if refusal is not None:
            # the database leg has nothing to add: answer from the document alone
            trace.sql["hybrid_fallback"] = "数据库一侧无可用结果，仅按招股书作答"
            trace.route["route"] = "doc"
    answer = await _draft_answer(
        question_id,
        question,
        kb,
        roles,
        usage,
        trace,
        model_settings,
        evidence_pack=evidence_pack,
        deps=deps,
        sql_deps=sql_deps,
        route="hybrid" if sql_deps is not None else "doc",
    )
    _close()
    return _stamp(answer)


async def _database_answer(
    question_id,
    question,
    roles,
    dataset_db,
    router_decision: RouterDecision,
    trace: QuestionTrace,
    usage: dict,
    model_settings,
    started: float,
) -> Answer:
    """The sql route: one specialist loop over the database, then the draft."""
    sql_deps, refusal = await _run_sql_leg(
        question_id, question, roles, dataset_db, router_decision, trace, usage, model_settings
    )
    if refusal is not None:
        return refusal
    return await _draft_answer(
        question_id,
        question,
        None,
        roles,
        usage,
        trace,
        model_settings,
        evidence_pack=[],
        deps=None,
        sql_deps=sql_deps,
        route="sql",
    )


async def _run_sql_leg(
    question_id,
    question,
    roles,
    dataset_db,
    router_decision: RouterDecision,
    trace: QuestionTrace,
    usage: dict,
    model_settings,
) -> tuple[SqlDeps | None, Answer | None]:
    """The SQL specialist's tool loop.

    Returns the deps with the adopted query, or a refusal Answer when the
    database side has nothing to stand on (empty result, budget, error). The
    refusal carries the query as its provenance; a hybrid caller treats it as
    "answer from the document alone".
    """
    hint = "；".join(f"{entity.kind} {entity.code}（{entity.matched_name}）" for entity in router_decision.entities.entities)
    deps = SqlDeps(db_path=dataset_db, hint=hint)
    prompt = _sql_specialist_prompt(question, hint)

    async def sql_call(text: str, meter: dict[str, int]):
        return await roles.sql_specialist.run(text, deps=deps, usage_limits=_specialist_limits(meter), model_settings=model_settings)

    try:
        result = await _call(question_id, "sql_specialist", partial(sql_call, prompt), usage)
        _book(usage, result.usage.input_tokens, result.usage.output_tokens)
        trace.log.extend(_message_events("sql_specialist", result.all_messages()))
        report: SqlSpecialistReport = result.output
    except UsageLimitExceeded:
        trace.log.extend(_sql_log_events(deps))
        trace.sql = {"stopped": f"step limit after {len(deps.log)} queries", "sql": deps.sql or None}
        return None, _refusal(question_id, "数据库查询超出请求预算，未能完成回答。", route="sql", sql=deps.sql or None)
    except Exception as exc:  # noqa: BLE001 - retried with backoff, then one refusal, not a crashed batch
        trace.log.extend(_sql_log_events(deps))
        trace.sql = {"error": str(exc)[:200]}
        return None, _refusal(question_id, "数据库查询阶段内部错误，未能完成回答。", route="sql", sql=deps.sql or None)

    trace.sql = {
        "found": report.found,
        "notes": report.notes[:200],
        "queries": len(deps.log),
        "sql": deps.sql or None,
        "rows": len(deps.result.rows) if deps.result is not None else 0,
    }
    if not deps.sql:
        notes = f"：{report.notes[:100]}" if report.notes else ""
        return None, _refusal(question_id, f"数据库查询未得到可用结果{notes}。", route="sql", sql=deps.sql or None)
    if deps.result is None or not deps.result.rows:
        # the specialist ran its queries and they proved emptiness: the record
        # is not there, and the query is the proof
        trace.sql["empty"] = True
        return None, _refusal(question_id, "数据库中无该记录。", route="sql", sql=deps.sql)
    if not report.found:
        notes = f"：{report.notes[:100]}" if report.notes else ""
        return None, _refusal(question_id, f"数据库查询未得到可用结果{notes}。", route="sql", sql=deps.sql)
    return deps, None


async def _route_by_model(
    question_id,
    question,
    router_decision: RouterDecision,
    roles,
    usage: dict,
    trace: QuestionTrace,
    model_settings,
) -> RouteVerdict:
    """The one routing-model call; a broken router falls back, never crashes."""
    prompt = router_prompt(question, router_decision)

    async def router_call(text: str, meter: dict[str, int]):
        return await roles.router.run(text, usage_limits=_UsageMeter(meter=meter), model_settings=model_settings)

    try:
        result = await _call(question_id, "router", partial(router_call, prompt), usage)
        _book(usage, result.usage.input_tokens, result.usage.output_tokens)
        trace.log.extend(_message_events("router", result.all_messages()))
        return result.output
    except Exception as exc:  # noqa: BLE001 - the deterministic side still answers
        fallback = "doc" if router_decision.doc is not None else "none"
        trace.route["model_error"] = str(exc)[:200]
        trace.route["model_fallback"] = fallback
        print(f"[{question_id}] router failed ({str(exc)[:80]}); falling back to {fallback}", flush=True)
        return RouteVerdict(route=fallback, reason="路由模型调用失败，按确定性解析回退")


async def _draft_answer(
    question_id,
    question,
    kb,
    roles,
    usage: dict,
    trace: QuestionTrace,
    model_settings,
    *,
    evidence_pack: list[dict],
    deps: SpecialistDeps | None,
    sql_deps: SqlDeps | None,
    route: str,
    preset_draft: Draft | None = None,
) -> Answer:
    """The shared draft loop: answer from the evidence (and any SQL result),
    gate the document citations, and let the verifier send it back once.

    A sql route has no document evidence to gate: its provenance is the query,
    and the verifier judges the draft against the query's rows. ``preset_draft``
    feeds a draft from outside (the single-agent variant) through the same
    checks; the ``verifier`` switch off means the loop's verdict is the gate
    and the deterministic checks alone.
    """
    doc_mode = deps is not None
    verify_enabled = bool(variant_flag(roles, "verifier"))
    prompt = _answerer_prompt(question, evidence_pack, sql_deps)
    verifier_reason = ""
    rework_note = ""
    """A deterministic check's complaint, carried into the rework prompt."""
    deterministic_failure = ""
    """The same complaint after the rework failed it again: the draft gives up."""
    gate_outcome: GateOutcome | None = None
    draft: Draft | None = None
    draft_notes: dict = {}
    """What the pipeline changed about the draft, kept for the trace."""
    verification_log: list[dict] = []
    draft_stopped = False

    async def answerer_call(text: str, meter: dict[str, int]):
        return await roles.answerer.run(
            text,
            usage_limits=_UsageMeter(
                request_limit=ANSWERER_STEP_LIMIT, input_tokens_limit=ANSWERER_INPUT_TOKEN_LIMIT, meter=meter
            ),
            model_settings=model_settings,
        )

    async def verifier_call(text: str, meter: dict[str, int]):
        return await roles.verifier.run(text, usage_limits=_UsageMeter(meter=meter), model_settings=model_settings)

    for _attempt in range(2):
        if preset_draft is not None:
            draft = preset_draft  # the single-agent variant drafted while reading
        else:
            notes = "；".join(note for note in (verifier_reason, rework_note) if note)
            suffix = f"\n\n上一稿被驳回：{notes}\n{_REDRAFT_RULES}" if notes else ""
            try:
                draft_result = await _call(question_id, "answerer", partial(answerer_call, prompt + suffix), usage)
            except UsageLimitExceeded:
                draft_stopped = True  # the draft looped past its budget; nothing it wrote is a draft
                break
            _book(usage, draft_result.usage.input_tokens, draft_result.usage.output_tokens)
            trace.log.extend(_message_events("answerer", draft_result.all_messages()))
            draft: Draft = draft_result.output

        if draft.answer_type == "text" and draft.number is not None:
            # The model filled in the number and its unit and still filed the
            # draft under text: its own value says what kind of answer this is.
            draft.answer_type = "number"
            draft_notes["type_from_value"] = True

        if (
            draft.answer_type != "refusal"
            and not draft.number
            and not draft.items
            and any(marker in draft.answer for marker in NOT_DISCLOSED_MARKERS)
        ):
            # An answer whose own text says the fact is not in the document is
            # a refusal, whatever type the model filed it under.
            trace.draft = draft.model_dump() | {"coerced_to_refusal": "the draft itself says the fact is not disclosed"}
            return _refusal(question_id, draft.answer, route=route)

        if not doc_mode and draft.answer_type == "refusal":
            break  # the sql route's own refusal stands; the query is its proof

        failure = _draft_discipline_failure(draft)
        if failure is None and sql_deps is not None:
            failure = _sql_side_used_failure(draft, sql_deps, hybrid=doc_mode)
        if failure is None and doc_mode:
            gate_outcome = apply_gate(kb, deps.evidence, draft.cited_spans)
            trace.gate = {
                "kept": gate_outcome.kept,
                "replaced": gate_outcome.replaced,
                "dropped": gate_outcome.dropped,
            }
            if gate_outcome.empty:
                break  # nothing survives the gate; no point asking the verifier
            failure = _multi_basis_failure(question, deps.evidence, gate_outcome) or _list_completeness_failure(
                draft, deps.evidence, gate_outcome
            )
        if failure is not None:
            if rework_note:
                # the rework already had its one shot at this: give up honestly
                deterministic_failure = failure
                trace.checks.append({"check": "deterministic", "action": "refuse", "detail": failure[:200]})
                break
            rework_note = failure
            trace.checks.append({"check": "deterministic", "action": "rework", "detail": failure[:200]})
            continue  # straight back to the answerer; no verifier round needed

        if not verify_enabled:
            # the ablation: the gate and the deterministic checks are the whole net
            break

        if sql_deps is None:
            verifier_prompt = _verifier_prompt(question, draft, gate_outcome.citations)
        elif doc_mode:
            verifier_prompt = _hybrid_verifier_prompt(question, draft, gate_outcome.citations, sql_deps)
        else:
            verifier_prompt = _sql_verifier_prompt(question, draft, sql_deps)
        verification = await _call(question_id, "verifier", partial(verifier_call, verifier_prompt), usage)
        _book(usage, verification.usage.input_tokens, verification.usage.output_tokens)
        trace.log.extend(_message_events("verifier", verification.all_messages()))
        verdict: Verification = verification.output
        verification_log.append({"supported": verdict.supported, "reason": verdict.reason[:200]})
        if verdict.supported:
            break
        verifier_reason = verdict.reason

    trace.verification = verification_log
    if draft_stopped:
        trace.draft = {"stopped": f"the answerer exceeded its {ANSWERER_STEP_LIMIT} requests"}
        return _refusal(question_id, "作答阶段超出请求预算，未能完成回答。", route=route)
    answer = _finalize(
        question_id,
        draft,
        gate_outcome,
        verification_log,
        usage,
        route=route,
        sql_deps=sql_deps,
        deterministic_failure=deterministic_failure,
    )
    trace.draft = (draft.model_dump() | draft_notes) if draft else {}
    return answer


def _single_agent_prompt(question: str, issuer: str, hybrid: bool = False) -> str:
    """The one-agent variant's prompt: read like the specialist, answer like
    the answerer — the handoff the variant removes is the only difference."""
    return (
        _specialist_prompt(question, issuer, hybrid=hybrid)
        + "\n\n读完证据后不要输出检索结论，直接作答。输出 JSON 字段：\n"
        "answer 直接回答所问；answer_type 用 number/text/list/refusal——答案是数值就用 number 并把数值与单位填进 number/unit"
        "（单位仅限 元/万元/亿元/%/股，万股换算为股），即使题目问了两个数值也用 number，最主要的一个进 number/unit；\n"
        "answer 与 items 里写到的每个数字、每个事实都必须有引用支撑：cited_spans 引用工具结果里的 span（原样复制），"
        "每个 span 配 quote，从页面原文逐字复制包含所用事实的完整句子，可以超过一行；\n"
        "列表题把每项放进 items（直接取原文条目，不改写），不要为此调用计算器；"
        "需要算术时调用计算器工具，不要心算；\n"
        "财务数据分合并与母公司两种口径时分别给出数值与引用；"
        "证据显示所问信息是占位符（如【】）或文中未披露时用 refusal 并说明。"
    )


def _route_trace(decision: RouterDecision, verdict: RouteVerdict | None) -> dict:
    """The routing decision and its evidence, as the trace shows it."""
    route = verdict.route if verdict is not None else decision.route
    payload = {
        "route": route or None,
        "decided_by": decision.decided_by,
        "reason": (verdict.reason if verdict is not None else decision.reason)[:200],
        "doc_id": decision.doc.doc_id if decision.doc else None,
        "issuer": decision.doc.issuer_full if decision.doc else None,
        "entities": [
            {"kind": entity.kind, "code": entity.code, "matched_name": entity.matched_name, "basis": entity.basis}
            for entity in decision.entities.entities
        ],
        "ambiguous_names": list(decision.entities.ambiguous_names),
    }
    if verdict is not None:
        payload["model_verdict"] = {"route": verdict.route, "reason": verdict.reason[:200]}
    return payload


def _sql_log_events(deps: SqlDeps) -> list[dict]:
    """The SQL specialist's queries and result digests for a stopped run."""
    events: list[dict] = []
    for item in deps.log:
        events.append(
            {"role": "sql_specialist", "event": "tool_call", "tool": item["tool"], "args": _short({"sql": item["sql"]}, TOOL_LOG_LIMIT)}
        )
        if "result" in item:
            events.append({"role": "sql_specialist", "event": "tool_return", "tool": item["tool"], "content": item["result"]})
    return events


def _finalize(
    question_id: str,
    draft: Draft | None,
    gate: GateOutcome | None,
    verification_log: list[dict],
    usage: dict,
    route: str = "doc",
    sql_deps: SqlDeps | None = None,
    deterministic_failure: str = "",
) -> Answer:
    """The answer as it leaves the pipeline, route and provenance attached.

    On the sql route the query is the provenance: the draft's refusal stands
    with the query as its proof, and an unsupported draft refuses with the
    query still attached. On the hybrid route a refusal keeps the query too —
    the database side remains true even when the document side failed the gate.
    """
    sql_text = sql_deps.sql if sql_deps is not None else None
    last = verification_log[-1] if verification_log else {"supported": False, "reason": "not verified"}
    if route == "sql":
        if draft is not None and draft.answer_type == "refusal":
            return _refusal(question_id, draft.answer, route="sql", sql=sql_text)
        if deterministic_failure:
            return _refusal(
                question_id,
                f"答案经返工仍未满足输出纪律（{deterministic_failure[:100]}），为避免误导拒绝作答。",
                route="sql",
                sql=sql_text,
            )
        if verification_log and not last["supported"]:
            return _refusal(
                question_id,
                f"作答与查询结果经两次校验仍不被支持（{last['reason'][:60]}），为避免误导拒绝作答。",
                route="sql",
                sql=sql_text,
            )
        confidence = draft.confidence if last.get("supported") else min(0.4, draft.confidence)
        return Answer(
            question_id=question_id,
            answer=draft.answer,
            answer_type=draft.answer_type,
            value=AnswerValue(number=draft.number, unit=_schema_unit(draft.unit)),
            items=draft.items,
            citations=[],
            sql=sql_text,
            route="sql",
            confidence=confidence,
            tokens={"input": usage.get("input", 0), "output": usage.get("output", 0)},
        )
    hybrid_sql = sql_text if route == "hybrid" else None
    if deterministic_failure:
        return _refusal(
            question_id,
            f"答案经返工仍未满足输出纪律（{deterministic_failure[:100]}），为避免误导拒绝作答。",
            route=route,
            sql=hybrid_sql,
        )
    if gate is None or gate.empty:
        return _refusal(question_id, "证据在引用校验后全部被剔除，无法给出可溯源的回答。", route=route, sql=hybrid_sql)
    if verification_log and not last["supported"]:
        return _refusal(
            question_id,
            f"作答与引用经两次校验仍不被支持（{last['reason'][:60]}），为避免误导拒绝作答。",
            route=route,
            sql=hybrid_sql,
        )
    answer_text = draft.answer
    if draft.answer_type == "list":
        answer_text = f"共 {len(draft.items)} 项。{answer_text}" if not answer_text.startswith("共") else answer_text
    confidence = draft.confidence if last.get("supported") else min(0.4, draft.confidence)
    return Answer(
        question_id=question_id,
        answer=answer_text,
        answer_type=draft.answer_type,
        value=AnswerValue(number=draft.number, unit=_schema_unit(draft.unit)),
        items=draft.items,
        citations=[Citation(**c) for c in gate.citations],
        sql=hybrid_sql,
        route=route,
        confidence=confidence,
        tokens={"input": usage.get("input", 0), "output": usage.get("output", 0)},
    )


_SCHEMA_UNITS = ("元", "万元", "亿元", "%", "股")


def _schema_unit(unit: str | None) -> str | None:
    """Fold units the output schema does not know into ones it does — or to
    none: a count has no unit, and an empty string is not one either."""
    if unit == "万股":
        return "股"
    if unit not in _SCHEMA_UNITS:
        return None
    return unit


UNPACKED_KINDS = frozenset({"header", "page_number"})
"""Blocks that never carry an answer: page headers and page numbers are read
along with their page but do not go into the evidence pack."""

_MULTI_BASIS_METRICS = (
    "营业收入",
    "净利润",
    "总资产",
    "资产总计",
    "股东权益",
    "所有者权益",
    "利润总额",
    "归属于母公司",
)
"""Report subjects a prospectus discloses under both bases — the questions
where a single-basis answer hides half the picture (P1's 多口径)."""
_STATEMENT_MARKS = ("利润表", "资产负债表", "现金流量表", "财务报表")
_HEADING_KIND = "title"


def _evidence_for(report: SpecialistReport, deps: SpecialistDeps) -> list[dict]:
    """The evidence for the answerer.

    The specialist's named spans come first, in the order it named them, and are
    always included: they are its verdict on what the answer rests on. What else
    was read follows in reading order, as a margin of ``EVIDENCE_REST_CHARS`` —
    or, when the run stopped before naming anything, up to the whole
    ``EVIDENCE_CHARS`` budget. The budget is counted as the answerer will read
    it: most of a pack of short headings is the line around each one, not the
    heading.
    """
    key_spans = list(dict.fromkeys(span for span in report.key_spans if span in deps.evidence))
    ordered = [deps.evidence[span] for span in key_spans]
    ordered += [entry for entry in deps.evidence.values() if entry.span not in set(key_spans)]
    rest_budget = EVIDENCE_REST_CHARS if key_spans else EVIDENCE_CHARS
    packed: list[dict] = []
    rest_size = 0
    previous_section: str | None = None
    for position, entry in enumerate(ordered):
        rest = position >= len(key_spans)
        if rest and entry.kind in UNPACKED_KINDS:
            continue
        item = _pack_entry(entry)
        size = _pack_chars(item, previous_section)
        if rest and rest_size >= rest_budget:
            break
        packed.append(item)
        previous_section = item["section"] or None
        if rest:
            rest_size += size
    return packed


def _pack_entry(entry: EvidenceEntry) -> dict:
    """One evidence entry as the answerer sees it, within its per-entry limits."""
    text_chars = TABLE_TEXT_CHARS if entry.kind == "table" else EVIDENCE_TEXT_CHARS
    return entry.__dict__ | {
        "text": entry.text[:text_chars],
        "rows": entry.rows[:TABLE_ROWS_CHARS] if entry.rows else None,
    }


def _short_span(span: str) -> str:
    """A span as the answerer sees it: ``page:block``.

    One document is in play, so repeating its 40-character id on every line of
    a fifty-entry pack is pure cost; the citation gate maps ``page:block`` back.
    """
    page_no, block_no = span.rsplit(":", 2)[1:]
    return f"{page_no}:{block_no}"


def _draft_discipline_failure(draft: Draft) -> str | None:
    """The structured-field discipline the draft itself breaks, if any.

    The schema's per-type rules, told to the answerer as a rework demand: a
    list lives in ``items``, never in the answer text; a number lives in
    ``number``. Reading them out of the answer prose would be pattern-matching
    the model's output — asking for the structured field is not.
    """
    if draft.answer_type == "number" and draft.number is None:
        return "answer_type 是 number 却没有填 number 字段——把数值填进 number 与 unit（单位取 元/万元/亿元/%/股，无合适单位留空），或改用别的 answer_type。"
    if draft.answer_type == "list" and not draft.items:
        return (
            "answer_type 是 list 却没有填 items 字段——把每个条目放进 items（每项一个字符串，不要写成 answer 文本里的列表），"
            "或改用 text。"
        )
    if draft.answer_type == "refusal" and draft.number is not None:
        return "refusal 不能带 number 字段。"
    return None


def _multi_basis_failure(
    question: str, evidence: dict[str, EvidenceEntry], gate: GateOutcome
) -> str | None:
    """The basis a report-metric answer's citations miss, or None.

    Fires only when the question asks a both-bases report subject AND the
    evidence actually carries both bases (each in its own section headings):
    with one basis read, a single-value answer is allowed — that is a fact
    about what the document offered, not a defect. The comparison is over the
    citations' section chains, never over the answer text.
    """
    normalized = normalize_for_match(question)
    if not any(metric in normalized for metric in _MULTI_BASIS_METRICS):
        return None

    def is_parent(entry: EvidenceEntry) -> bool:
        return "母公司" in (entry.section or "")

    def is_consolidated(entry: EvidenceEntry) -> bool:
        section = entry.section or ""
        return "母公司" not in section and any(mark in section for mark in _STATEMENT_MARKS)

    parent = [entry for entry in evidence.values() if is_parent(entry)]
    consolidated = [entry for entry in evidence.values() if is_consolidated(entry)]
    if not parent or not consolidated:
        return None
    cited = [evidence[span] for span in gate.kept if span in evidence]
    missing: list[str] = []
    if consolidated and not any(is_consolidated(entry) for entry in cited):
        missing.append("合并口径")
    if parent and not any(is_parent(entry) for entry in cited):
        missing.append("母公司口径")
    if not missing:
        return None
    return (
        f"答案的引用只覆盖{'与'.join(missing)}，而证据中合并与母公司两种口径都有——"
        "请分别给出两种口径的数值，各配各自口径的引用（合并口径作为 number）。"
    )


def _list_completeness_failure(
    draft: Draft, evidence: dict[str, EvidenceEntry], gate: GateOutcome
) -> str | None:
    """The sibling headings a list answer left out, or None.

    Fires when the draft is a pure enumeration: every item is the verbatim
    text of a cited heading, and headings cited from one level (the same
    section chain) are compared against every heading the evidence holds at
    that level. A deeper or shallower level is a different chain, so asking
    for second-level categories is never penalized over third-level titles.
    """
    if draft.answer_type != "list" or not draft.items:
        return None
    cited = [evidence[span] for span in gate.kept if span in evidence]
    if not cited or any(entry.kind != _HEADING_KIND for entry in cited):
        return None
    normalized_items = [normalize_for_match(item) for item in draft.items]
    items = set(normalized_items)
    if any(normalize_for_match(entry.text) not in items for entry in cited):
        # Not an item-per-heading list. When one item swallows several cited
        # headings, the headings were merged into groups (a category with all
        # its titles in one string) and the list is no longer the enumeration
        # the evidence shows; one heading plus a note of its own is fine.
        merged = [
            item for item in normalized_items
            if sum(normalize_for_match(entry.text) in item for entry in cited) > 1
        ]
        if not merged:
            return None  # not an enumeration of this tree
        example = next(
            entry.text for entry in cited
            if any(normalize_for_match(entry.text) in item for item in merged)
        )
        return (
            f"列表把多个条目合并成了一项——有 {len(merged)} 个 item 各含不止一个被引用的标题（如「{example}」与其他标题写在了一起）。"
            "请每个被引用的标题各成一项、逐字照抄，不合并、不加类别前缀；answer 只写一句中文概括。"
        )
    pool: dict[str, dict[str, EvidenceEntry]] = {}
    for entry in evidence.values():
        if entry.kind == _HEADING_KIND:
            pool.setdefault(entry.section or "", {})[entry.span] = entry
    complaints: list[str] = []
    for section, headings in pool.items():
        cited_here = [entry for entry in cited if (entry.section or "") == section]
        if not cited_here or len(cited_here) >= len(headings):
            continue  # untouched or complete at this level
        missing = [
            entry.text
            for entry in headings.values()
            if normalize_for_match(entry.text) not in items
        ]
        if missing:
            label = section.split("›")[-1].strip() if section else "该章节"
            complaints.append(
                f"「{label}」下共 {len(headings)} 条，草稿列出 {len(cited_here)} 条，缺：{'、'.join(missing[:4])}"
            )
    if not complaints:
        return None
    return "列表可能不完整——" + "；".join(complaints) + "。请补全该层级的全部条目并各配引用；证据确实不足时改用 refusal。"


def _entry_lines(entry: dict, previous_section: str | None) -> list[str]:
    """One packed entry as the answerer reads it.

    Nothing follows the span on its line but a separator: an annotation written
    right after it — ``309:7（第 309 页）`` — came back as part of the cited
    span. The page is in the span already. Consecutive entries from the same
    place in the document say so with ``同上`` instead of repeating a heading
    chain that can run to a hundred characters.
    """
    head = f"- span: {_short_span(entry['span'])}"
    if entry.get("section"):
        head += "｜章节：同上" if entry["section"] == previous_section else f"｜所在章节：{entry['section']}"
    lines = [head + f"\n  页面原文（引用只能从这里逐字复制）：{entry['text']}"]
    if entry.get("rows"):
        lines.append(f"  表格行（帮助理解数字，不能引用）：{entry['rows']}")
    return lines


def _pack_chars(entry: dict, previous_section: str | None) -> int:
    """How many characters one packed entry adds to the answerer's prompt."""
    return sum(len(line) + 1 for line in _entry_lines(entry, previous_section))


def _specialist_prompt(question: str, issuer: str, hybrid: bool = False) -> str:
    scope = (
        "\n本题是文档与数据库的混合题：市场数据（收盘价、行情、持仓等）由数据库一侧的专员负责，"
        "你只在招股书内检索披露内容，不要在文档里找行情数字。"
        if hybrid
        else ""
    )
    return (
        f"问题：{question}\n\n发行人：{issuer}（本文档）。{scope}\n"
        "请用工具在本文档中查找回答该问题所需的内容。模型请求预算共 10 次，每次请求可以并行发起多个互不依赖的工具调用：\n"
        "1. 定位：章节级的内容（如 发行概况、风险因素、利润表）先用 find_section 按标题找到 section_no 和页码；"
        "具体事实用 search_doc 检索正文，检索词是 3-6 个字的关键词（如 募集资金、主营业务），不要用整句，不要重复同一关键词；\n"
        "2. 精读：用 read_page 读目标页（可按 next_block 续读），页面带有「所在章节」；"
        "表格块带有 table_no，用 read_table 读取表格行（keyword 可筛行）；用 list_section 查看某章节下的全部小标题；\n"
        "3. 适可而止：list_section 返回的标题本身就可引用（带 span），标题已足以回答时不必再逐页精读；"
        "检索不到就换同义词或改用 find_section，不要从第一页开始逐页翻读；"
        "文档对所问内容给出的是占位符（如【】）或写明尚未确定的，不要再换词继续找，立即停止，在 notes 里写明原话并把 found 设为 false；\n"
        "4. 财务数据分合并与母公司两种口径：以合并口径为主，同一报表若另有母公司口径（章节标题含“母公司”），一并读取并列入 key_spans；\n"
        "5. 读完立即给结论，不得跳过工具直接作答，不得使用工具结果以外的知识。"
        "完成后输出 JSON：found（是否找到足够证据）、notes（要点，含关键数字与页码）、"
        "key_spans（证据的 span 列表，原样复制工具结果里的 span）。"
    )


def _answerer_prompt(question: str, evidence: list[dict], sql_deps: SqlDeps | None = None) -> str:
    sql_section = _sql_rules(sql_deps) if sql_deps is not None else ""
    if not evidence and sql_deps is not None:
        # the sql route: the query result is the only evidence
        return (
            f"问题：{question}\n请依据以下数据库查询结果作答。要求：\n"
            "1. answer_type：答案是数值就用 number 并填 number 与 unit（单位仅限 元/万元/亿元/%/股）；"
            "答案是条目枚举用 list；查询结果不支持作答时用 refusal；\n"
            "2. answer 直接回答所问，写明数值的口径（如交易日、报告期）；列表题的 items 直接取查询结果中的取值原样"
            "（如「公用事业」），不加口径或列名前缀，口径写进 answer；"
            "cited_spans 留空——数据库侧以 sql 字段溯源；\n"
            "3. 不要调用 calc——计数与聚合已在 SQL 里完成，也不要把单一数值发给计算器；结果确实为空或不含所问信息时如实拒答。\n"
            "输出 JSON。\n\n" + _sql_block_text(sql_deps)
        )
    lines: list[str] = []
    previous_section: str | None = None
    for entry in evidence:
        lines.extend(_entry_lines(entry, previous_section))
        previous_section = entry.get("section") or None
    return (
        f"问题：{question}\n\n证据（每条以 span: 开头）：\n" + "\n".join(lines)
        + "\n\n请基于以上证据作答。要求：\n"
        "1. answer_type 的取法：答案是数值（包括要计算或换算的）就用 number，并把数值填进 number 与 unit"
        "（单位仅限 元/万元/亿元/%/股，万股请换算为股）——即使题目问了两个数值、answer 里还写了说明，也用 number；"
        "问题若问多个数值，把最主要的写入 number/unit，其余写进 answer；"
        "答案是若干条目的枚举用 list；答案是一段说明而不是数值时才用 text；证据不支持作答时用 refusal。"
        "answer 用中文直接回答所问，不要展开与问题无关的细节；"
        "财务数据若证据里同时有合并与母公司两种口径（看「所在章节」），在 answer 中分别写明两种口径的数值，以合并口径作为 number/unit；"
        "证据里只有一种口径时，answer 中注明该口径（如「合并口径」）；\n"
        "2. 列表题把每项放入 items，每项直接取证据中的原文条目（如章节标题），不改写、不补充描述；条目数由代码统计，不要为此调用 calc；\n"
        "3. 引用必须覆盖答案：answer 和 items 里出现的每个数字、每个事实，都要能在某条引用原文里找到。"
        "cited_spans 只能引用上面列出的 span，原样填写，不加括号或引号；每个 span 都必须给 quote，"
        "从该条目的「页面原文」逐字复制：正文抄包含所用事实的完整句子，表格抄从第一个所用行到最后一个所用行的连续原文，"
        "可以超过一行，不改写，不用逗号连接单元格；\n"
        "4. 只有当答案所需的数值无法从证据直接得到、必须计算时才调用 calc 工具：不要心算，"
        "不要为验证证据里已有的结果而调用，也不要把单一数值或常量表达式（如「243」「1+1」）发给计算器；\n"
        "5. 若证据显示所问的数值是占位符（如【】）、写明尚未确定，或确实没有所问信息，answer_type 用 refusal，"
        "并在 answer 中说明文中未披露（可写明占位符与预计确定的时间）；\n"
        "6. 证据不足也要给出当前最优草稿，后续会有校验。\n"
        "输出 JSON。"
    ) + sql_section


def _sql_rules(sql_deps: SqlDeps) -> str:
    """The database side's rules for a hybrid draft.

    The document rules above demand that every number sit inside a citation;
    without the explicit waiver the answerer drops the query's value to obey
    them and the hybrid answer covers only the document side.
    """
    return (
        "\n\n数据库查询（本题数据库侧的证据）：\n"
        + _sql_block_text(sql_deps)
        + "\n本题需要文档与数据库两侧，answer 必须把查询结果给出的数值（注明口径，如交易日、报告期）"
        "与文档证据给出的结论都写明，缺一不可；\n"
        "数据库侧数值不受引用覆盖约束——它以 sql 字段溯源（由代码填写），不需要出现在任何引用原文里，"
        "即使没有引用支撑也要写进 answer；文档侧的数字与事实照旧必须有引用；\n"
        "列表题的 items 直接取查询结果中的取值原样（如「电力及公用事业」），不加口径或列名前缀，口径写进 answer；"
        "查询结果含多种口径（如 中信行业分类 与 申万行业分类 两行）时，answer 必须分别写出两种口径。"
    )


def _sql_block_text(sql_deps: SqlDeps, row_limit: int = 40, char_limit: int = 2400) -> str:
    """The adopted query and its rows, as the answerer and verifier read them."""
    lines = [f"最终 SQL：{sql_deps.sql}"]
    result = sql_deps.result
    if result is not None:
        tail = "，超出 200 行上限已截断" if result.truncated else ""
        lines.append(f"查询结果（共 {len(result.rows)} 行{tail}）：")
        lines.append("列：" + " | ".join(result.columns))
        lines.extend("  " + " | ".join(str(value) for value in row) for row in result.rows[:row_limit])
        if len(result.rows) > row_limit:
            lines.append(f"  ……其余 {len(result.rows) - row_limit} 行从略")
    return "\n".join(lines)[:char_limit]


def _sql_verifier_prompt(question: str, draft: Draft, sql_deps: SqlDeps) -> str:
    return (
        f"问题：{question}\n\n草稿：{draft.answer}\n"
        f"（number={draft.number}，unit={draft.unit}，items={draft.items}）\n\n"
        "数据库查询与结果：\n" + _sql_block_text(sql_deps) + "\n\n"
        "仅依据以上信息判断草稿是否被查询结果支持、数值与单位是否一致。"
        "草稿中的数值若能由查询结果中的数字直接推算（四则运算，或增长率=（本期-上期）/上期），且推算正确，视为支持。"
        "查询结果含多种口径（如 中信行业分类 与 申万行业分类 两行）时，草稿必须分别给出两种口径的数值，"
        "只给其中一种即视为不支持；查询结果不含所问信息时也视为不支持。"
        "输出 JSON：supported（true/false）与 reason。不要使用其他知识。"
    )


def _hybrid_verifier_prompt(question: str, draft: Draft, citations: list[dict], sql_deps: SqlDeps) -> str:
    """The hybrid verifier reads both sides: the gate's citations and the query."""
    quoted = "\n".join(f"- [p{c['pdf_page']}|{c['printed_page']}] {c['quote']}" for c in citations) or "（无）"
    return (
        f"问题：{question}\n\n草稿：{draft.answer}\n"
        f"（number={draft.number}，unit={draft.unit}，items={draft.items}）\n\n"
        "本题需要文档与数据库两侧，两侧都支持才算支持。\n"
        f"文档侧引用原文：\n{quoted}\n\n"
        "数据库查询与结果：\n" + _sql_block_text(sql_deps) + "\n\n"
        "草稿写到的文档侧数字与事实须能在引用原文中找到（推算同前：四则运算或增长率，推算须正确）；"
        "查询结果给出的数值与口径须写进草稿——数据库侧数值不需要出现在引用里，缺这半边即视为不支持。"
        "查询结果含多种口径（如 中信行业分类 与 申万行业分类 两行）时，草稿必须分别写出两种口径。"
        "输出 JSON：supported（true/false）与 reason。不要使用其他知识。"
    )


def _sql_side_used_failure(draft: Draft, sql_deps: SqlDeps, *, hybrid: bool) -> str | None:
    """The database side a draft ignored, or None.

    On the hybrid route the query proves half the question: a draft that says
    "the evidence does not contain it" while the result rows hold the number
    answered only the document half — one rework demands both sides. On both
    database routes a list answer's items are the query's values verbatim, not
    a value with a column name or a classification prefix glued on. Structured
    checks on the draft's own fields and the stored result; the answer prose is
    only ever read for the presence of a value, never rewritten.
    """
    result = sql_deps.result
    if result is None or not result.rows or draft.answer_type == "refusal":
        return None
    cells = [str(value) for row in result.rows for value in row]
    if draft.answer_type == "list":
        # verbatim means the item sits inside a result cell, not merely around one
        missing = [item for item in draft.items if not any(_cell_in(cell, item) for cell in cells)]
        if missing:
            return (
                "列表条目未直接取自查询结果：" + "、".join(item[:24] for item in missing[:3]) + "。"
                "items 直接取查询结果中的取值原样，不加口径或列名前缀；口径写进 answer。"
            )
        return None
    if not hybrid:
        return None  # the sql route's number is checked by its verifier and the provenance replay
    numbers = [cell for cell in cells if any(character.isdigit() for character in cell)]
    if numbers and not any(
        _cell_in(draft.answer, cell) or _equals_number(draft.number, cell) for cell in numbers
    ):
        return (
            f"查询结果给出的数值未写进答案（如 {numbers[0]}）。本题需要两侧："
            "answer 必须写明查询结果的数值并注明口径——数据库侧数值不需要引用支撑。"
        )
    return None


def _cell_in(text: str, cell: str) -> bool:
    """A normalized containment that survives spacing and 2050 vs 2050.0."""
    cell = cell.strip()
    if not cell:
        return False
    normalized_text = normalize_for_match(text)
    variants = {cell}
    try:
        value = float(cell.replace(",", ""))
        variants.add(f"{value:g}")
    except ValueError:
        pass
    return any(normalize_for_match(variant) in normalized_text for variant in variants)


def _equals_number(number: float | None, cell: str) -> bool:
    """The draft's own value restates the cell, possibly scaled by its unit."""
    if number is None:
        return False
    try:
        value = float(cell.replace(",", ""))
    except ValueError:
        return False
    return abs(value - number) <= abs(number) * 0.0005 + 1e-9


def _sql_specialist_prompt(question: str, hint: str) -> str:
    hint_line = f"\n路由已解析的数据库标识：{hint}\n" if hint else ""
    return (
        f"问题：{question}\n{hint_line}\n"
        "你只能通过 run_sql 工具查询数据库（只读，SELECT）。数据库共十张表，字段如下：\n"
        f"{SCHEMA_DIGEST}\n\n查询须知：\n{QUERY_FACTS}\n\n"
        "模型请求预算共 10 次，每次请求可以并行发起多个互不依赖的查询：\n"
        "1. 写完整的 SELECT 一次执行；被拒绝或报错时，按返回的原因修改后重试；\n"
        "2. 计数、求和、平均、涨幅直接在 SQL 里完成；\n"
        "3. 得到可用结果后立即结束：sql 字段原样填写最终采用的查询，notes 写明关键数字；不要为验证而重复查询；\n"
        "4. 问题未指明口径（行业分类标准、报告类型）而口径影响结果时，两种口径分别查询、分别报告；\n"
        "5. 空结果先复查日期区间与列名再换写法；确实无记录时 found=false，notes 说明查过的条件。\n"
        "完成后输出 JSON：found（是否得到可用结果）、sql（最终采用的查询原文）、notes。"
    )


_REDRAFT_RULES = (
    "请重新作答：answer 和 items 里的每个数字、每个事实，都必须能在某条引用原文里找到——"
    "要么扩大 quote（表格可以整块照抄页面原文），要么删去引用之外的内容；数值以引用原文为准；"
    "证据确实不支持原答案时改用 refusal 并说明原因。"
)


def _verifier_prompt(question: str, draft: Draft, citations: list[dict]) -> str:
    quoted = "\n".join(f"- [p{c['pdf_page']}|{c['printed_page']}] {c['quote']}" for c in citations)
    return (
        f"问题：{question}\n\n草稿：{draft.answer}\n\n引用原文：\n{quoted}\n\n"
        "仅依据以上信息判断草稿是否被引用原文支持、数值与单位是否一致。"
        "草稿中的数值若能由引用原文中的数字直接推算（四则运算，或增长率=（本期-上期）/上期），且推算正确，视为支持。"
        "草稿分别给出两种口径的数值时，逐一与引用原文核对。"
        "列表题：每个条目都能在引用原文中找到，即视为支持。"
        "输出 JSON：supported（true/false）与 reason。不要使用其他知识。"
    )


async def answer_batch(
    kb,
    registry: Registry,
    roles: Roles,
    questions: list[tuple[str, str]],
    traces_dir: Path | None = None,
    *,
    dataset_db=None,
    links: EntityLinks | None = None,
) -> list[Answer]:
    """Answer a list of questions; one broken question never breaks the batch.

    Every question's outcome is printed as it completes, so a log alone shows
    which questions succeeded, which refused and why — with each role's tool
    steps on the lines below. With the dataset database available (and routing
    not switched off), the entity resolver is built once here and handed to
    every question; a missing database degrades to doc-only routing, loudly.
    """
    resolver: EntityResolver | None = None
    if dataset_db is not None and roles.routing != "doc_only":
        if Path(dataset_db).exists():
            resolver = EntityResolver(derive_ground_tables(Path(dataset_db)), links or EntityLinks([]))
        else:
            print(
                f"warning: dataset database not found at {dataset_db}; routing falls back to doc_only",
                flush=True,
            )
    if variant_flag(roles, "retrieval") != "lexical":
        raise ValueError(
            f"retrieval={variant_flag(roles, 'retrieval')} needs the vector index (task 4.11, deferred); "
            "only lexical retrieval exists today"
        )
    answers: list[Answer] = []
    for question_id, question in questions:
        trace = QuestionTrace(question_id=question_id)
        try:
            answer = await answer_question(
                question_id, question, kb, registry, roles, trace, resolver=resolver, dataset_db=dataset_db
            )
            trace.error = ""
        except Exception as exc:  # noqa: BLE001 - the batch survives anything single question throws
            trace.error = f"{type(exc).__name__}: {str(exc)[:200]}"
            answer = _refusal(question_id, "回答过程中出现内部错误，未能完成。", route="doc")
        if traces_dir is not None:
            trace.save(Path(traces_dir))
        answers.append(answer)
        spec = trace.specialist or {}
        summary = [
            f"[{question_id}] {answer.answer_type}",
            f"route={answer.route}",
            f"citations={len(answer.citations)}",
            f"{answer.latency_ms} ms",
            f"tokens {answer.tokens.input}/{answer.tokens.output}",
        ]
        if "error" in spec:
            summary.append(f"specialist ERROR {spec['error']}")
        else:
            summary.append(f"steps={spec.get('steps')} searches={spec.get('searches')}")
            if spec.get("stopped"):
                summary.append("STEP LIMIT")
        if trace.sql:
            sql_info = trace.sql
            summary.append(f"sql_queries={sql_info.get('queries')}" + (" EMPTY" if sql_info.get("empty") else ""))
            if sql_info.get("stopped"):
                summary.append("SQL STEP LIMIT")
        summary.append(f"ERROR {trace.error}" if trace.error else answer.answer[:60])
        print(" | ".join(summary), flush=True)
        # The tool calls of the run, in order, one line per role: what the
        # specialist read, what the SQL specialist queried, and how much the
        # answerer calculated.
        for role in ("specialist", "sql_specialist", "answerer"):
            calls = [
                event
                for event in trace.log
                if event.get("role") == role
                and event.get("event") == "tool_call"
                and event.get("tool") not in ("final_result",)
            ]
            if calls:
                digest = "; ".join(f"{call['tool']}({_short(call['args'], 60)})" for call in calls)
                print(f"    {role}: {digest[:600]}", flush=True)
        if trace.route.get("model_verdict") or trace.route.get("model_fallback"):
            print(f"    router: {_short(trace.route, 300)}", flush=True)
    return answers

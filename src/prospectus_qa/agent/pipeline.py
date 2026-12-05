"""The question pipeline: route, read, answer, verify — with refusals as first-class outcomes.

D7's state machine, as code. A question either names an issuer of the registry
and runs the model pipeline, or it refuses before any model call (未收录). The
specialist's "no evidence" verdict only counts after three distinct searches
(D9's minimum effort); combined with the document-type hints it separates 未披露
from 未能确认. The answerer drafts against the recorded evidence, the citation
gate rebuilds its citations from the knowledge base, and the verifier — which
sees only the question, the draft and the quotes — can send it back once.
Everything else is an 未能确认 refusal.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from pydantic_ai import UsageLimitExceeded, UsageLimits

from ..ingest import Registry
from ..text import normalize_for_match
from .gate import GateOutcome, apply_gate
from .roles import Draft, Roles, SpecialistDeps, SpecialistReport, Verification
from .routing import resolve_company
from .schema import Answer, AnswerValue, Citation

MIN_SEARCH_EFFORT = 3
SPECIALIST_STEP_LIMIT = 10
NOT_DISCLOSED_HINTS = ("发行价格", "市盈率", "发行费用", "募集资金到位")
"""Information an 招股意向书 does not carry: it is fixed only at pricing time."""


@dataclass
class QuestionTrace:
    """What happened to one question, written next to the answers."""

    question_id: str
    route: dict = field(default_factory=dict)
    specialist: dict = field(default_factory=dict)
    evidence_spans: list[str] = field(default_factory=list)
    draft: dict = field(default_factory=dict)
    gate: dict = field(default_factory=dict)
    verification: list[dict] = field(default_factory=list)
    latency_ms: int = 0
    usage: dict = field(default_factory=dict)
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


def _refusal(question_id: str, text: str, route: str = "none", reason_tag: str = "") -> Answer:
    return Answer(
        question_id=question_id,
        answer=text,
        answer_type="refusal",
        value=AnswerValue(),
        citations=[],
        route=route,
        confidence=0.0,
    )


def _not_disclosed_or_unconfirmed(question_id: str, question: str, doc_type: str, notes: str, searches: int) -> Answer:
    normalized = normalize_for_match(question)
    hinted = any(normalize_for_match(hint) in normalized for hint in NOT_DISCLOSED_HINTS)
    if hinted and "招股" in doc_type:
        return _refusal(
            question_id,
            "该信息属于发行定价时才确定的内容，招股意向书（封卷前）通常不载，文中未披露。",
            route="doc",
        )
    return _refusal(
        question_id,
        f"已检索 {searches} 种表述，未能从该文档中找到足够证据。{notes}".strip(),
        route="doc",
    )


async def answer_question(
    question_id: str,
    question: str,
    kb,
    registry: Registry,
    roles: Roles,
    trace: QuestionTrace | None = None,
) -> Answer:
    """Answer one question, refusing whenever the discipline requires it."""
    started = time.perf_counter()
    trace = trace or QuestionTrace(question_id=question_id)
    usage = {"input": 0, "output": 0}

    decision = resolve_company(registry, question)
    trace.route = {"doc_id": decision.doc_id if decision else None, "issuer": decision.issuer_full if decision else None}
    if decision is None:
        trace.latency_ms = int((time.perf_counter() - started) * 1000)
        trace.usage = usage
        return _refusal(question_id, "知识库中未收录该公司，无法回答。", route="none")

    entry = registry.lookup(decision.doc_id)
    deps = SpecialistDeps(kb=kb, doc_id=decision.doc_id)

    specialist_error: Exception | None = None
    for specialist_attempt in range(3):  # reads only; the backoff rides out endpoint cold starts
        if specialist_attempt:
            await asyncio.sleep(5 * 4 ** (specialist_attempt - 1))  # 5s, then 20s
        deps = SpecialistDeps(kb=kb, doc_id=decision.doc_id)
        try:
            specialist_result = await roles.specialist.run(
                _specialist_prompt(question, decision.issuer_full),
                deps=deps,
                usage_limits=UsageLimits(request_limit=SPECIALIST_STEP_LIMIT),
                **(roles.settings or {}),
            )
            usage["input"] += specialist_result.usage.input_tokens
            usage["output"] += specialist_result.usage.output_tokens
            report: SpecialistReport = specialist_result.output
            specialist_error = None
            break
        except Exception as exc:  # noqa: BLE001 - retried with backoff, then refused
            specialist_error = exc

    try:
        if specialist_error is not None:
            raise specialist_error
        if report.found and not deps.log:
            # A model that concludes without a single tool call is answering from
            # imagination; say so and ask once more, with the tools mandatory.
            specialist_result = await roles.specialist.run(
                _specialist_prompt(question, decision.issuer_full)
                + "\n\n注意：你必须先调用检索工具，再依据工具返回的内容作答；不得凭已有知识回答。",
                deps=deps,
                usage_limits=UsageLimits(request_limit=SPECIALIST_STEP_LIMIT),
                **(roles.settings or {}),
            )
            usage["input"] += specialist_result.usage.input_tokens
            usage["output"] += specialist_result.usage.output_tokens
            report = specialist_result.output
            if not deps.log:
                report = SpecialistReport(found=False, notes="specialist concluded without any tool call")
                trace.specialist = {"hallucination_guard": "concluded without tools; treated as not found"}
    except UsageLimitExceeded as exc:
        # Out of steps with evidence in hand: the reading already happened, so
        # the draft may still proceed — the verifier judges it.
        report = SpecialistReport(
            found=bool(deps.evidence),
            notes=f"step limit reached: {str(exc).splitlines()[0]}",
            key_spans=sorted(deps.evidence),
        )
        trace.specialist = {"stopped": f"step limit after {len(deps.log)} tool steps"}
    except Exception as exc:  # noqa: BLE001 - a broken specialist is one refusal, not a crashed batch
        trace.specialist = {"error": str(exc)[:200]}
        trace.latency_ms = int((time.perf_counter() - started) * 1000)
        trace.usage = usage
        return _refusal(question_id, "检索阶段内部错误，未能完成回答。", route="doc")

    searches = {item.get("query") for item in deps.log if item.get("tool") == "search_doc"}
    searches.discard(None)
    trace.specialist = {"found": report.found, "notes": report.notes[:200], "searches": len(searches), "steps": len(deps.log)}
    trace.evidence_spans = sorted(deps.evidence)

    if not report.found:
        if len(searches) < MIN_SEARCH_EFFORT:
            trace.specialist["min_effort_enforced"] = True
            answer = _refusal(
                question_id,
                f"仅完成 {len(searches)} 次检索即放弃，证据不足，未能确认答案。",
                route="doc",
            )
        else:
            answer = _not_disclosed_or_unconfirmed(question_id, question, entry.doc_type if entry else "", report.notes, len(searches))
        trace.latency_ms = int((time.perf_counter() - started) * 1000)
        trace.usage = usage
        return answer

    evidence_pack = _evidence_for(report, deps)
    prompt = _answerer_prompt(question, evidence_pack)
    verifier_reason = ""
    gate_outcome = None
    draft = None
    verification_log: list[dict] = []

    for attempt in range(2):
        suffix = f"\n\n上一稿被质疑：{verifier_reason}\n请修正后重新作答。" if verifier_reason else ""
        draft_result = await roles.answerer.run(
            prompt + suffix,
            model_settings=roles.settings.get("model_settings") if roles.settings else None,
        )
        usage["input"] += draft_result.usage.input_tokens
        usage["output"] += draft_result.usage.output_tokens
        draft: Draft = draft_result.output

        gate_outcome = apply_gate(kb, deps.evidence, draft.cited_spans)
        trace.gate = {
            "kept": gate_outcome.kept,
            "replaced": gate_outcome.replaced,
            "dropped": gate_outcome.dropped,
        }
        if gate_outcome.empty:
            break  # nothing survives the gate; no point asking the verifier

        verification = await roles.verifier.run(
            _verifier_prompt(question, draft, gate_outcome.citations),
            model_settings=roles.settings.get("model_settings") if roles.settings else None,
        )
        usage["input"] += verification.usage.input_tokens
        usage["output"] += verification.usage.output_tokens
        verdict: Verification = verification.output
        verification_log.append({"supported": verdict.supported, "reason": verdict.reason[:200]})
        if verdict.supported:
            break
        verifier_reason = verdict.reason

    trace.verification = verification_log
    answer = _finalize(question_id, draft, gate_outcome, verification_log, usage)
    trace.draft = draft.model_dump() if draft else {}
    trace.latency_ms = int((time.perf_counter() - started) * 1000)
    trace.usage = usage
    return answer


def _finalize(
    question_id: str,
    draft: Draft | None,
    gate: GateOutcome | None,
    verification_log: list[dict],
    usage: dict,
) -> Answer:
    if gate is None or gate.empty:
        return _refusal(question_id, "证据在引用校验后全部被剔除，无法给出可溯源的回答。", route="doc")
    last = verification_log[-1] if verification_log else {"supported": False, "reason": "not verified"}
    if verification_log and not last["supported"]:
        return _refusal(
            question_id,
            f"作答与引用经两次校验仍不被支持（{last['reason'][:60]}），为避免误导拒绝作答。",
            route="doc",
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
        route="doc",
        confidence=confidence,
        tokens={"input": usage.get("input", 0), "output": usage.get("output", 0)},
    )


def _schema_unit(unit: str | None) -> str | None:
    """Fold units the output schema does not know into ones it does."""
    if unit == "万股":
        return "股"
    return unit


def _evidence_for(report: SpecialistReport, deps: SpecialistDeps) -> list[dict]:
    """The evidence for the answerer: the specialist's named spans first, then the rest."""
    named = [deps.evidence[span] for span in report.key_spans if span in deps.evidence]
    rest = [entry for span, entry in deps.evidence.items() if span not in set(report.key_spans)]
    chosen = (named + rest)[:12]
    return [entry.__dict__ | {"text": entry.text[:700]} for entry in chosen]


def _specialist_prompt(question: str, issuer: str) -> str:
    return (
        f"问题：{question}\n\n"
        f"发行人：{issuer}（本文档）。\n"
        "请用工具在本文档中查找回答该问题所需的内容。请求预算共 10 次，省着用：\n"
        "1. 先用 2-3 次 search_doc，检索词是 2-6 个字的关键词（如 募集资金、发行概况、主要客户），不要用整句，不要重复同一关键词；\n"
        "2. 对命中的页用 read_page 精读，表格数字用 read_table；\n"
        "3. 读完立即给结论，不得跳过工具直接作答，不得使用工具结果以外的知识。"
        "完成后输出 JSON：found（是否找到足够证据）、notes（要点，含关键数字与页码）、"
        "key_spans（证据的 span 列表，形如 doc:page:block，取自工具结果里的 span）。"
    )


def _answerer_prompt(question: str, evidence: list[dict]) -> str:
    lines = [f"- [{entry['span']}]（p{entry['page_no']}）{entry['text'][:400]}" for entry in evidence]
    return (
        f"问题：{question}\n\n已核实的证据（span 可引用）：\n" + "\n".join(lines)
        + "\n\n请基于以上证据作答。要求：\n"
        "1. answer 用中文完整表述；数值题给出 number 与 unit（单位仅限 元/万元/亿元/%/股，万股请换算为股）；\n"
        "2. 列表题把每项放入 items；\n"
        "3. cited_spans 只能引用上面列出的 span；需要算术时调用 calc 工具，不要心算；\n"
        "4. 若证据中确实没有所问信息，answer_type 用 refusal 并在 answer 中说明未披露；\n"
        "5. 证据不足也要给出当前最优草稿，后续会有校验。\n"
        "输出 JSON。"
    )


def _verifier_prompt(question: str, draft: Draft, citations: list[dict]) -> str:
    quoted = "\n".join(f"- [p{c['pdf_page']}|{c['printed_page']}] {c['quote']}" for c in citations)
    return (
        f"问题：{question}\n\n草稿：{draft.answer}\n\n引用原文：\n{quoted}\n\n"
        "仅依据以上信息判断草稿是否被引用原文支持、数值与单位是否一致。"
        "输出 JSON：supported（true/false）与 reason。不要使用其他知识。"
    )


async def answer_batch(
    kb,
    registry: Registry,
    roles: Roles,
    questions: list[tuple[str, str]],
    traces_dir: Path | None = None,
) -> list[Answer]:
    """Answer a list of questions; one broken question never breaks the batch.

    Every question's outcome is printed as it completes, so a log alone shows
    which questions succeeded, which refused and why.
    """
    answers: list[Answer] = []
    for question_id, question in questions:
        trace = QuestionTrace(question_id=question_id)
        try:
            answer = await answer_question(question_id, question, kb, registry, roles, trace)
            trace.error = ""
        except Exception as exc:  # noqa: BLE001 - the batch survives anything single question throws
            trace.error = f"{type(exc).__name__}: {str(exc)[:200]}"
            answer = _refusal(question_id, "回答过程中出现内部错误，未能完成。", route="doc")
        if traces_dir is not None:
            trace.save(Path(traces_dir))
        answers.append(answer)
        print(
            f"[{question_id}] {answer.answer_type}"
            f" | citations={len(answer.citations)}"
            f" | {answer.latency_ms} ms"
            f" | tokens {answer.tokens.input}/{answer.tokens.output}"
            + (f" | steps={trace.specialist.get('steps')}" if trace.specialist else "")
            + (f" | searches={trace.specialist.get('searches')}" if trace.specialist else "")
            + (f" | ERROR {trace.error}" if trace.error else f" | {answer.answer[:60]}"),
            flush=True,
        )
    return answers

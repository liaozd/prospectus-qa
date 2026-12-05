"""The intent router: document, database, both, or refusal.

Four outcomes, decided in three tiers. The deterministic gates only assert
what structure makes impossible — a company both sides have no record of
cannot be answered at all, an issuer with no reviewed database link cannot be
a database question — and every semantic judgement (the question names a
company the database knows only as a holding, a question both sources could
serve) costs one routing-model call with the resolution facts in the prompt.
A wrong model call wastes a small request but cannot produce a wrong answer:
each specialist honestly reports what its source does and does not have.

The decision and its evidence land in the per-question trace either way.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel
from pydantic_ai import Agent

from ..ingest.registry import Registry
from ..llm.client import ModelClients
from ..text import normalize_for_match
from .linking import BARE_CODE_BASIS, COMPANY_SUFFIXES, EntityResolver, Resolution
from .routing import RouteDecision, resolve_company

ROUTE_VALUES = ("doc", "sql", "hybrid", "none")


class RouteVerdict(BaseModel):
    """The routing model's answer for the cases structure cannot decide."""

    route: Literal["doc", "sql", "hybrid", "none"]
    reason: str = ""


@dataclass(frozen=True)
class RouterDecision:
    """What the router concluded and how; the trace shows both."""

    route: str
    """One of doc/sql/hybrid/none, or empty when the model must decide."""
    needs_model: bool
    decided_by: str
    """``确定性门`` or ``路由模型`` — how the route was reached."""
    reason: str
    doc: RouteDecision | None
    entities: Resolution

    def db_summary(self) -> str:
        """The database-side facts, for the routing prompt and the trace."""
        if not self.entities.entities and not self.entities.ambiguous_names:
            return "无"
        lines = [
            f"- {entity.kind} {entity.code}（{entity.matched_name}，{entity.basis}）"
            for entity in self.entities.entities
        ]
        for name in self.entities.ambiguous_names:
            lines.append(f"- {name}：命中多个代码，未解析")
        return "\n".join(lines)


def _company_shaped(normalized: str) -> bool:
    return any(suffix in normalized for suffix in COMPANY_SUFFIXES)


def _fund_manager_shaped(normalized: str) -> bool:
    """A fund-management company is never a prospectus issuer."""
    return "基金管理" in normalized


def decide_route(question: str, registry: Registry, resolver: EntityResolver) -> RouterDecision:
    """The deterministic gates; ``needs_model`` means the model decides the rest."""
    normalized = normalize_for_match(question)
    doc = resolve_company(registry, question)
    entities = resolver.resolve(question, registry)
    reviewed = resolver.reviewed_code_for(doc.doc_id) if doc is not None else ""
    company_shaped = _company_shaped(normalized)
    manager_shaped = _fund_manager_shaped(normalized)

    def decided(route: str, reason: str) -> RouterDecision:
        return RouterDecision(
            route=route, needs_model=False, decided_by="确定性门", reason=reason, doc=doc, entities=entities
        )

    if doc is not None and reviewed == "" and not entities.entities:
        return decided(
            "doc", f"语料发行人「{doc.issuer_full}」，数据库无已审链接，问题也未命中数据库标识"
        )
    if doc is None and entities.entities and all(
        entity.basis == BARE_CODE_BASIS or entity.kind == "fund" for entity in entities.entities
    ):
        return decided("sql", "问题不含语料公司指名，数据库标识（裸代码或基金名）可直接使用")
    if doc is None and company_shaped and not manager_shaped and not entities.entities:
        return decided("none", "所指公司在招股书注册表与数据库中都无记录")
    return RouterDecision(
        route="", needs_model=True, decided_by="路由模型", reason="确定性门无法判定语义归属", doc=doc, entities=entities
    )


def router_prompt(question: str, decision: RouterDecision) -> str:
    """The one routing-model call's prompt, with the facts the gates gathered."""
    doc_side = (
        f"语料命中：「{decision.doc.issuer_full}」（招股书 {decision.doc.doc_id}）" if decision.doc else "语料命中：无（该公司招股书不在知识库中）"
    )
    return (
        f"问题：{question}\n\n"
        f"{doc_side}\n"
        f"数据库解析：\n{decision.db_summary()}\n\n"
        "请判断回答该问题需要哪个来源：\n"
        "- doc：招股书内容（披露的事实、募集、风险、财务报表等）；\n"
        "- sql：数据库内容（股票行情、基金净值、基金持仓、行业分类等 2019–2021 年数据）；\n"
        "- hybrid：两者都要；\n"
        "- none：两个来源都无法回答。\n"
        "注意：语料中的公司与数据库中的同名股票是两个独立来源——问披露内容用 doc，问行情用 sql；"
        "公司招股书不在知识库但其股票行情在数据库中时，行情问题仍可答（sql），披露问题应拒答（doc 或 none）；"
        "基金公司（基金管理人）的问题走 sql。只依据以上事实判断，不要使用其他知识。\n"
        "输出 JSON：route（doc/sql/hybrid/none）与 reason（一句话依据）。"
    )


def build_router(clients: ModelClients) -> Agent[None, RouteVerdict]:
    """The routing role: no tools, one structured verdict."""
    return Agent(clients.chat, output_type=RouteVerdict, retries=1)

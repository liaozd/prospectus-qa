"""Routing: the question names exactly one issuer, or it refuses."""

from __future__ import annotations

import pytest

from prospectus_qa.agent import resolve_company
from prospectus_qa.ingest import Registry, RegistryEntry


def registry_of(*specs: tuple[str, str, str]) -> Registry:
    entries = [
        RegistryEntry(doc_id=doc_id, source_file=f"{doc_id}.PDF", issuer_full=full, issuer_short=short)
        for doc_id, full, short in specs
    ]
    return Registry(entries)


REGISTRY = registry_of(
    ("f587", "苏州东微半导体股份有限公司", "东微半导体"),
    ("d336", "湖南国科微电子股份有限公司", ""),
    ("07d2", "青岛银行股份有限公司", "青岛银行"),
)


@pytest.mark.parametrize(
    ("question", "doc_id"),
    [
        # The three self-test routes: two full names, one short name with a space in the question.
        ("苏州东微半导体股份有限公司本次募集资金投资项目拟投入募集资金合计多少？", "f587"),
        ("苏州东微半导体本次公开发行股数是多少？占发行后总股本的比例是多少？", "f587"),
        ("湖南国科微电子股份有限公司 2016 年营业收入是多少？较 2015 年增长多少？", "d336"),
        ("青岛银行股份有限公司2018年末的不良贷款率是多少？", "07d2"),
    ],
)
def test_questions_that_name_their_issuer_route_to_it(question: str, doc_id: str) -> None:
    decision = resolve_company(REGISTRY, question)

    assert decision is not None
    assert decision.doc_id == doc_id


@pytest.mark.parametrize(
    "question",
    [
        "丽岛新材料本次 IPO 预计募集资金总额是多少？",
        "列出丽岛新材料招股书中披露的全部风险因素。",
        "湖南长远锂业股份有限公司本次发行股数是多少？",
    ],
)
def test_companies_outside_the_registry_do_not_route(question: str) -> None:
    # 丽岛新材料 appears inside other prospectuses' text, but routing reads the
    # registry alone — that is the 未收录 refusal.
    assert resolve_company(REGISTRY, question) is None


def test_the_longest_occurrence_wins_over_a_short_name() -> None:
    decision = resolve_company(REGISTRY, "苏州东微半导体股份有限公司与东微半导体的区别是什么？")

    assert decision is not None
    assert decision.doc_id == "f587"
    assert decision.matched_name == "苏州东微半导体股份有限公司"


def test_two_issuers_named_equally_prominently_do_not_route() -> None:
    two = registry_of(("aaa", "甲乙科技股份有限公司", ""), ("bbb", "甲乙科技集团有限公司", ""))

    assert resolve_company(two, "甲乙科技股份有限公司和甲乙科技集团有限公司谁的研发投入更高？") is None


def test_a_derived_short_name_routes_without_the_legal_suffix() -> None:
    # The registry draft often has no short name at all; the question says
    # 苏州东微半导体 while the registry only knows the full legal name.
    no_short = registry_of(("f587", "苏州东微半导体股份有限公司", ""))

    decision = resolve_company(no_short, "苏州东微半导体本次公开发行股数是多少？")

    assert decision is not None
    assert decision.doc_id == "f587"
    assert decision.matched_name == "苏州东微半导体"


def test_a_derived_name_that_is_too_generic_does_not_match() -> None:
    # 国电电力发展股份有限公司 strips to 国电电力发展 — a question about 国电
    # alone must not match it.
    entry = registry_of(("gd", "国电电力发展股份有限公司", ""))

    assert resolve_company(entry, "国电的控股股东是谁？") is None


def test_matching_ignores_width_and_spacing() -> None:
    decision = resolve_company(REGISTRY, "青岛银行（ 601227 ）2018 年不良贷款率？")

    assert decision is not None
    assert decision.doc_id == "07d2"

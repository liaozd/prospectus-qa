"""Company resolution and routing: which document may answer this question.

P0 questions are single-document questions, so routing is the gate before any
model call: the question must name exactly one issuer of the registry. Matching
runs on the normalized question (the one rule of ``normalize_for_match``), so
spacing differences do not matter, and both the full name and the reviewer-
confirmed short name count. The longest name that occurs in the question wins;
a tie between two different issuers is not resolvable and refuses. A company
that only appears inside other prospectuses' text is not in the registry and
correctly misses — that is the 未收录 refusal.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..ingest.registry import Registry, RegistryEntry
from ..text import normalize_for_match


@dataclass(frozen=True)
class RouteDecision:
    doc_id: str
    issuer_full: str
    matched_name: str
    """The registry name that occurred in the question (full or short)."""


_SUFFIXES = ("股份有限公司", "有限责任公司", "集团有限公司")
"""Stripped from the full name to form a derived short name (东微半导体 from
苏州东微半导体股份有限公司), so a question that omits the legal suffix still
routes. Derived names shorter than this are too generic to match on."""
DERIVED_MIN_CHARS = 4


def _name_candidates(entry: RegistryEntry) -> set[str]:
    names = {normalize_for_match(entry.issuer_full), normalize_for_match(entry.issuer_short)} - {""}
    for name in list(names):
        for suffix in _SUFFIXES:
            if name.endswith(suffix) and len(name) - len(suffix) >= DERIVED_MIN_CHARS:
                names.add(name[: -len(suffix)])
    return names


def resolve_company(registry: Registry, question: str) -> RouteDecision | None:
    """The one issuer whose name the question names, or ``None``."""
    normalized = normalize_for_match(question)
    candidates: list[tuple[RegistryEntry, str, int]] = []
    for entry in registry.entries:
        names = _name_candidates(entry)
        best = max((len(name) for name in names if name in normalized), default=0)
        if best:
            winning = next(name for name in names if len(name) == best and name in normalized)
            candidates.append((entry, winning, best))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[2], reverse=True)
    top, runner_up = candidates[0], candidates[1] if len(candidates) > 1 else None
    if runner_up is not None and runner_up[2] == top[2] and runner_up[0].doc_id != top[0].doc_id:
        return None  # two issuers named equally prominently: not a single-document question
    entry, matched, _ = top
    return RouteDecision(doc_id=entry.doc_id, issuer_full=entry.issuer_full, matched_name=matched)

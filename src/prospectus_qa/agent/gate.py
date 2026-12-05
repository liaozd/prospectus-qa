"""The citation gate: a citation is only ever text the knowledge base can prove.

D8's mechanism, as code. The model cites spans, never quotes; the gate builds
each citation by copying the quote out of the stored block, and when the model
volunteers a quote anyway the gate verifies it against the page — a rewritten
quote is replaced by the most similar fragment of the page (at least 0.95
similar), an unverifiable one is dropped. A draft whose citations all dropped
turns into a refusal: an answer that cannot point at its source is not an
answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher

from ..storage.kb import KnowledgeBase
from ..text import is_verbatim, normalize_for_match
from .roles import CitedSpan, EvidenceEntry

SIMILARITY_THRESHOLD = 0.95


@dataclass(frozen=True)
class GateOutcome:
    citations: list[dict]
    """Assignment-shaped citation objects."""
    kept: list[str]
    replaced: list[str]
    dropped: list[str]

    @property
    def empty(self) -> bool:
        return not self.citations


SENTENCE_LIMIT = 120
TABLE_QUOTE_LIMIT = 1200
"""A table citation quotes the whole block when the model did not: the first
line of a table block is its header, which supports nothing."""


def _sentence_of(text: str, limit: int = SENTENCE_LIMIT) -> str:
    """The first sentence of a block, or its leading characters."""
    head = text[:limit]
    for mark in ("。", "；", "！", "？", "\n"):
        cut = head.find(mark)
        if cut > 0:
            return head[: cut + 1]
    return head


def _fallback_quote(entry: EvidenceEntry) -> str:
    """The quote copied for a span the model cited without volunteering one."""
    if entry.kind == "table":
        return entry.text[:TABLE_QUOTE_LIMIT]
    return _sentence_of(entry.text)


def build_citation(kb: KnowledgeBase, entry: EvidenceEntry, claimed_quote: str | None) -> tuple[dict | None, str]:
    """One citation from one evidence entry, plus the action taken for the trace."""
    doc_id, page_no_text = entry.span.rsplit(":", 2)[0], entry.span.rsplit(":", 2)[1]
    page = kb.connection.execute(
        "SELECT text, printed_label FROM pages WHERE doc_id = ? AND page_no = ?",
        (doc_id, int(page_no_text)),
    ).fetchone()
    if page is None:
        return None, "dropped: page missing"
    page_text, printed = page
    if claimed_quote:
        if is_verbatim(claimed_quote, page_text):
            quote, action = claimed_quote, "kept as written"
        else:
            replacement = find_similar_fragment(page_text, claimed_quote, SIMILARITY_THRESHOLD)
            if replacement is None:
                return None, f"dropped: quote not on the page and no similar fragment: {claimed_quote[:40]!r}"
            quote, action = replacement, "replaced by the page's own fragment"
    else:
        quote, action = _fallback_quote(entry), "copied from the stored block"
    if not is_verbatim(quote, page_text):
        return None, "dropped: copied quote fails the verbatim check"
    return (
        {"doc_id": doc_id, "pdf_page": int(page_no_text), "printed_page": printed, "quote": quote},
        action,
    )


def apply_gate(
    kb: KnowledgeBase, evidence: dict[str, EvidenceEntry], cited: list[CitedSpan]
) -> GateOutcome:
    outcome = GateOutcome(citations=[], kept=[], replaced=[], dropped=[])
    seen: set[str] = set()
    for citation in cited:
        if citation.span in seen:
            continue
        seen.add(citation.span)
        entry = evidence.get(citation.span)
        if entry is None:
            outcome.dropped.append(f"{citation.span}: not among the evidence read")
            continue
        built, action = build_citation(kb, entry, citation.quote)
        if built is None:
            outcome.dropped.append(f"{citation.span}: {action}")
        elif action == "kept as written":
            outcome.citations.append(built)
            outcome.kept.append(citation.span)
        elif action == "replaced by the page's own fragment":
            outcome.citations.append(built)
            outcome.replaced.append(citation.span)
        else:
            outcome.citations.append(built)
            outcome.kept.append(citation.span)
    return outcome


def find_similar_fragment(page_text: str, fragment: str, threshold: float) -> str | None:
    """The page's own text that best matches ``fragment``, if close enough.

    Both sides are compared in normalized form, and the winner is mapped back to
    the raw page text, so the returned quote is verbatim on the page.
    """
    page_norm, index_of = _normalized(page_text)
    fragment_norm = normalize_for_match(fragment)
    if not fragment_norm or len(page_norm) < len(fragment_norm):
        return None
    matcher = SequenceMatcher(None, fragment_norm, page_norm, autojunk=False)
    match = matcher.find_longest_match(0, len(fragment_norm), 0, len(page_norm))
    if match.size == 0 or match.size / max(1, len(fragment_norm)) < threshold:
        return None
    start_raw = index_of[match.b]
    end_raw = index_of[match.b + match.size - 1] + 1
    return page_text[start_raw:end_raw]


def _normalized(text: str) -> tuple[str, list[int]]:
    """The normalized text and, per normalized character, its raw index."""
    normalized: list[str] = []
    index_of: list[int] = []
    for index, char in enumerate(text):
        folded = normalize_for_match(char)
        if folded:
            normalized.append(folded)
            index_of.append(index)
    return "".join(normalized), index_of

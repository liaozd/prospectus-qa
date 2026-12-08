"""The citation gate: a citation is only ever text the knowledge base can prove.

D8's mechanism, as code. The model cites spans, never quotes; the gate builds
each citation by copying the quote out of the stored block, and when the model
volunteers a quote anyway the gate verifies it against the page — a rewritten
quote is replaced by the page's own text it points at (at least 0.95 of it
found there, in order), an unverifiable one is dropped. A draft whose citations
all dropped turns into a refusal: an answer that cannot point at its source is
not an answer.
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
    """Citation dicts shaped like the answer schema's citations."""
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


SPAN_LABEL = "span:"
SPAN_ENDS = "（(｜|，, \t\r\n"
"""Where a cited span ends when a model wrote something after it: a parenthetical
note, the next field of the line it copied from, a space."""


def _resolve_span(span: str, evidence: dict[str, EvidenceEntry]) -> str | None:
    """The evidence key a cited span names, or None when it names none.

    The evidence pack shows spans shortened to ``page:block`` (one document is
    in play), so a citation is matched as given and then by its page and block.
    What a model writes around an identifier is ignored: its ``span:`` label,
    brackets or quotes, and anything from a parenthesis or separator on — a
    span is ``int:int`` and never contains any of these.
    """
    bare = span.strip()
    if bare.lower().startswith(SPAN_LABEL):
        bare = bare[len(SPAN_LABEL) :].strip()
    bare = bare.strip("[]()`<>\"'“”")
    ends = [position for mark in SPAN_ENDS if (position := bare.find(mark)) != -1]
    if ends:
        bare = bare[: min(ends)]
    if bare in evidence:
        return bare
    matches = [key for key in evidence if key.endswith(f":{bare}")]
    return matches[0] if len(matches) == 1 else None


def apply_gate(
    kb: KnowledgeBase, evidence: dict[str, EvidenceEntry], cited: list[CitedSpan]
) -> GateOutcome:
    outcome = GateOutcome(citations=[], kept=[], replaced=[], dropped=[])
    seen: set[str] = set()
    for citation in cited:
        span = _resolve_span(citation.span, evidence)
        if span is None:
            outcome.dropped.append(f"{citation.span}: not among the evidence read")
            continue
        if span in seen:
            continue
        seen.add(span)
        entry = evidence[span]
        built, action = build_citation(kb, entry, citation.quote)
        if built is None:
            outcome.dropped.append(f"{span}: {action}")
        elif action == "kept as written":
            outcome.citations.append(built)
            outcome.kept.append(span)
        elif action == "replaced by the page's own fragment":
            outcome.citations.append(built)
            outcome.replaced.append(span)
        else:
            outcome.citations.append(built)
            outcome.kept.append(span)
    return outcome


def find_similar_fragment(page_text: str, fragment: str, threshold: float) -> str | None:
    """The page's own text that ``fragment`` points at, if close enough.

    The claim is anchored on the page by its longest common run, and the page
    window around that anchor is then compared with it in order: the claim is
    found when at least ``threshold`` of its characters reappear there in
    sequence. A longest-run test alone would fail a 340-character quote over one
    changed punctuation mark in the middle, which cuts its longest run in half.

    Both sides are compared in normalized form, and the result is mapped back to
    the raw page text — from the first to the last matched character — so the
    returned quote is always verbatim on the page, whatever the model wrote.
    """
    page_norm, index_of = _normalized(page_text)
    fragment_norm = normalize_for_match(fragment)
    if not fragment_norm or len(page_norm) < len(fragment_norm):
        return None
    anchor = SequenceMatcher(None, fragment_norm, page_norm, autojunk=False).find_longest_match(
        0, len(fragment_norm), 0, len(page_norm)
    )
    if anchor.size == 0:
        return None
    low = max(0, anchor.b - len(fragment_norm))
    high = min(len(page_norm), anchor.b + anchor.size + len(fragment_norm))
    runs = SequenceMatcher(None, fragment_norm, page_norm[low:high], autojunk=False).get_matching_blocks()
    matched = [run for run in runs if run.size]
    if sum(run.size for run in matched) / len(fragment_norm) < threshold:
        return None
    first = min(run.b for run in matched)
    last = max(run.b + run.size for run in matched)
    return page_text[index_of[low + first] : index_of[low + last - 1] + 1]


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

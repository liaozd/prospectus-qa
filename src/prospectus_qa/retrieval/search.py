"""Document-scoped lexical retrieval over the knowledge base.

A search is always scoped to one document: routing has already decided which
prospectus answers the question, and a document-wide search would drag citations
from unrelated issuers into the evidence pack. Hits come from the FTS5 index
(BM25 ranking) and carry a span ``(doc_id, page_no, block_no)``; the snippet is
a hard-trimmed prefix of the block's verbatim text, so it stays a substring of
the page and a citation can be copied from it.

Vector retrieval and its fusion into this ranking (reciprocal-rank fusion)
arrive with the local embedding service; until then the lexical channel alone
is the search.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..storage.kb import KnowledgeBase

MAX_SNIPPET_CHARS = 150
"""D6's return discipline: a search snippet never carries more text than this."""
DEFAULT_LIMIT = 5


@dataclass(frozen=True)
class SearchHit:
    """One search result: where the text is, and up to 150 characters of it."""

    doc_id: str
    page_no: int
    block_no: int
    text: str

    @property
    def span(self) -> tuple[str, int, int]:
        return self.doc_id, self.page_no, self.block_no


def search_document(
    kb: KnowledgeBase, doc_id: str, query: str, *, limit: int = DEFAULT_LIMIT
) -> list[SearchHit]:
    """The best `limit` blocks of ``doc_id`` matching ``query`` as a substring."""
    hits = kb.search_chunks(query, limit=max(1, limit), doc_id=doc_id)
    return [
        SearchHit(doc_id=row[0], page_no=row[1], block_no=row[2], text=row[3][:MAX_SNIPPET_CHARS])
        for row in hits
        if row[3]  # defensive: a torn database copy can carry null-text rows
    ]

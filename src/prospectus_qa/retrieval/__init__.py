"""Document-scoped retrieval over the knowledge base."""

from __future__ import annotations

from .search import DEFAULT_LIMIT, MAX_SNIPPET_CHARS, SearchHit, search_document

__all__ = ["DEFAULT_LIMIT", "MAX_SNIPPET_CHARS", "SearchHit", "search_document"]

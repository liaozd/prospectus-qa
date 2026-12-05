"""The three model roles of the pipeline and their tools.

One agent per role, built once per profile and reused for every question; the
per-question state (which document, what the tools saw) travels in the deps.
All three roles run with ``output_mode="prompt"`` — the model answers with a
JSON object that pydantic-ai parses into the structured output — because that
mode works the same on a small hosted model and on vLLM.

The specialist carries the four reading tools; every result the tools return is
also recorded verbatim into the deps' evidence book, so the pipeline can build
the evidence pack from what was actually read rather than from the model's
summary of it. The answerer carries ``calc`` only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext

from ..llm.client import ModelClients
from ..storage.kb import KnowledgeBase
from .tools import list_section, read_page, read_table, search_doc


class SpecialistReport(BaseModel):
    """The specialist's verdict after its tool loop."""

    found: bool
    notes: str = ""
    key_spans: list[str] = Field(default_factory=list)
    """The spans the answer should be based on, as ``doc:page:block``."""


class CitedSpan(BaseModel):
    span: str
    quote: str | None = None
    """Optional: the text the model believes sits at the span; the gate verifies it."""


class Draft(BaseModel):
    """The answerer's draft, citing evidence spans rather than quoting text."""

    answer: str
    answer_type: Literal["number", "text", "list", "refusal"]
    number: float | None = None
    unit: str | None = None
    items: list[str] = Field(default_factory=list)
    cited_spans: list[CitedSpan] = Field(default_factory=list)
    confidence: float = Field(default=0.5, ge=0, le=1)


class Verification(BaseModel):
    supported: bool
    reason: str = ""


@dataclass
class EvidenceEntry:
    span: str
    kind: str
    page_no: int
    text: str
    """The canonical page text of the block — the only text a citation may quote."""
    rows: str | None = None
    """Parsed table rows as the tool showed them; context for the answerer, never quotable."""


@dataclass
class SpecialistDeps:
    """Per-question state of the specialist: where to read, and what was read."""

    kb: KnowledgeBase
    doc_id: str
    evidence: dict[str, EvidenceEntry] = field(default_factory=dict)
    log: list[dict] = field(default_factory=list)

    def record(self, entry: EvidenceEntry) -> None:
        current = self.evidence.get(entry.span)
        # A table entry carrying parsed rows is the richest form of the same
        # span; anything else records only the first time it is read.
        if current is None or (entry.rows and not current.rows):
            self.evidence[entry.span] = entry

    def tool_hit(self, tool: str, **fields) -> None:
        self.log.append({"tool": tool, **fields})

    def _block_entry(self, page_no: int, block_no: int) -> EvidenceEntry | None:
        """The full canonical text of one block, or None when it carries none."""
        row = self.kb.connection.execute(
            "SELECT kind, text FROM blocks WHERE doc_id = ? AND page_no = ? AND block_no = ?",
            (self.doc_id, page_no, block_no),
        ).fetchone()
        if row is None or not (row[1] or "").strip():
            return None
        return EvidenceEntry(span=f"{self.doc_id}:{page_no}:{block_no}", kind=row[0], page_no=page_no, text=row[1])

    def search_hits(self, query: str) -> dict:
        hits = search_doc(self.kb, self.doc_id, query)
        self.tool_hit("search_doc", query=query, hits=len(hits))
        for hit in hits:
            # The snippet is the model's reading budget; the evidence book records
            # the whole block, so a citation and the answerer see the full text.
            self.record(
                self._block_entry(hit.page_no, hit.block_no)
                or EvidenceEntry(
                    span=f"{hit.doc_id}:{hit.page_no}:{hit.block_no}",
                    kind="text",
                    page_no=hit.page_no,
                    text=hit.text,
                )
            )
        return {
            "hits": [
                {"span": f"{hit.doc_id}:{hit.page_no}:{hit.block_no}", "text": hit.text}
                for hit in hits
            ]
        }

    def read(self, page_no: int, start_block: int) -> dict:
        slice_ = read_page(self.kb, self.doc_id, page_no, start_block=start_block)
        self.tool_hit("read_page", page_no=page_no, start_block=start_block, blocks=len(slice_.blocks))
        for block in slice_.blocks:
            span = block["span"]
            self.record(
                EvidenceEntry(
                    span=f"{span['doc_id']}:{span['page_no']}:{span['block_no']}",
                    kind=block["kind"],
                    page_no=page_no,
                    text=block["text"],
                )
            )
        return {
            "page_no": slice_.page_no,
            "printed_page": slice_.printed_label,
            "blocks": slice_.blocks,
            "next_block": slice_.next_block,
        }

    def table(self, table_no: int, keyword: str | None) -> dict:
        rows = read_table(self.kb, self.doc_id, table_no, keyword=keyword)
        self.tool_hit("read_table", table_no=table_no, keyword=keyword, rows=len(rows.rows))
        row_text = "\n".join(",".join(row["cells"]) for row in rows.rows)[:800]
        # The KB links a logical table to its head block only; the head span is
        # what a citation of this table points at.
        head = self.kb.connection.execute(
            "SELECT page_no, block_no, text FROM blocks WHERE doc_id = ? AND table_no = ? LIMIT 1",
            (self.doc_id, table_no),
        ).fetchone()
        head_span = None
        if head is not None:
            head_span = f"{self.doc_id}:{head[0]}:{head[1]}"
            self.record(
                EvidenceEntry(
                    span=head_span,
                    kind="table",
                    page_no=head[0],
                    text=head[2] or "",
                    rows=row_text,
                )
            )
        return {
            "span_of_table_head": head_span,
            "pages": rows.pages,
            "header": rows.header,
            "rows": rows.rows,
            "total_rows": rows.total_rows,
            "truncated": rows.truncated,
        }

    def section(self, section_no: int) -> dict:
        listing = list_section(self.kb, self.doc_id, section_no)
        self.tool_hit("list_section", section_no=section_no, items=len(listing.items))
        return {
            "items": [
                {"section_no": item.section_no, "title": item.title, "level": item.level, "page_no": item.page_no}
                for item in listing.items
            ],
            "truncated": listing.truncated,
        }


def register_specialist_tools(agent: Agent[SpecialistDeps, SpecialistReport]) -> Agent[SpecialistDeps, SpecialistReport]:
    """Bind the four reading tools of the KB to an agent with SpecialistDeps."""

    @agent.tool
    def search_doc_tool(ctx: RunContext[SpecialistDeps], query: str) -> dict:
        """Search the current prospectus for passages matching the query."""
        return ctx.deps.search_hits(query)

    @agent.tool
    def read_page_tool(ctx: RunContext[SpecialistDeps], page_no: int, start_block: int = 0) -> dict:
        """Read one PDF page's text blocks, in reading order, from start_block on."""
        return ctx.deps.read(page_no, start_block)

    @agent.tool
    def read_table_tool(ctx: RunContext[SpecialistDeps], table_no: int, keyword: str = "") -> dict:
        """Read a table's rows; keyword filters rows containing it."""
        return ctx.deps.table(table_no, keyword or None)

    @agent.tool
    def list_section_tool(ctx: RunContext[SpecialistDeps], section_no: int) -> dict:
        """List a section's own heading and its sub-headings with their pages."""
        return ctx.deps.section(section_no)

    return agent


def build_specialist(clients: ModelClients) -> Agent[SpecialistDeps, SpecialistReport]:
    """The specialist: up to the caller how many steps it may spend."""

    agent: Agent[SpecialistDeps, SpecialistReport] = Agent(
        clients.chat,
        output_type=SpecialistReport,
        deps_type=SpecialistDeps,
        retries=1,
    )
    return register_specialist_tools(agent)


def build_answerer(clients: ModelClients) -> Agent[None, Draft]:
    """The answerer: drafts from the evidence pack and may call calc."""

    agent: Agent[None, Draft] = Agent(clients.chat, output_type=Draft, retries=1)

    @agent.tool_plain
    def calc_tool(expression: str) -> str:
        """Evaluate an arithmetic expression exactly; supports 元/万元/亿元/股/% and growth(cur, base)."""
        from .calc import CalcError
        from .calc import calc as evaluate

        try:
            return evaluate(expression).display
        except CalcError as exc:
            return f"calc error: {exc}"

    return agent


def build_verifier(clients: ModelClients) -> Agent[None, Verification]:
    return Agent(clients.chat, output_type=Verification, retries=1)


@dataclass(frozen=True)
class Roles:
    specialist: Agent[SpecialistDeps, SpecialistReport]
    answerer: Agent[None, Draft]
    verifier: Agent[None, Verification]
    settings: Any = None


def build_roles(clients: ModelClients) -> Roles:
    """The three agents of one profile, built once and reused per question."""
    return Roles(
        specialist=build_specialist(clients),
        answerer=build_answerer(clients),
        verifier=build_verifier(clients),
        settings={"model_settings": clients.settings},
    )

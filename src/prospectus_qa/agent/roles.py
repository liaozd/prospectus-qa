"""The three model roles of the pipeline and their tools.

One agent per role, built once per profile and reused for every question; the
per-question state (which document, what the tools saw) travels in the deps.
All three roles use tool output mode: the model returns its structured result
through pydantic-ai's output tool. (Prompted JSON is not an option on
flash-class models, which answer a tool-bearing prompt without ever calling a
tool.)

The specialist carries the five reading tools; every result the tools return is
also recorded verbatim into the deps' evidence book, so the pipeline can build
the evidence pack from what was actually read rather than from the model's
summary of it. The answerer carries ``calc`` only.

A model's batch of parallel tool calls runs in several threads at once, so the
deps is written to be safe under that: the knowledge base gives every thread
its own connection, and the bookkeeping here is dict assignment and
``list.append``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext

from ..llm.client import ModelClients
from ..storage.kb import KnowledgeBase
from .router import build_router
from .sql import build_sql_specialist
from .tools import find_sections, list_section, page_headings, read_page, read_table, search_doc

RESULT_LOG_LIMIT = 400
"""How much of a tool's return the specialist's log keeps, per call."""
TABLE_ROWS_CHARS = 800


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
    section: str = ""
    """The headings above the block's page, nearest last: what the block is part of."""
    rows: str | None = None
    """Parsed table rows as the tool showed them; context for the answerer, never quotable."""


def _digest(value: object, limit: int = RESULT_LOG_LIMIT) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text[:limit]


def _context(headings: list[dict]) -> str:
    return " › ".join(heading["title"] for heading in headings)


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

    def tool_hit(self, tool: str, result: object = None, **fields) -> None:
        """Log one tool call; ``result`` is kept as a digest for the trace."""
        entry: dict = {"tool": tool, **fields}
        if result is not None:
            entry["result"] = _digest(result)
        self.log.append(entry)

    def _block_entry(self, page_no: int, block_no: int, *, section: str = "") -> EvidenceEntry | None:
        """The full canonical text of one block, or None when it carries none."""
        row = self.kb.connection.execute(
            "SELECT kind, text FROM blocks WHERE doc_id = ? AND page_no = ? AND block_no = ?",
            (self.doc_id, page_no, block_no),
        ).fetchone()
        if row is None or not (row[1] or "").strip():
            return None
        return EvidenceEntry(
            span=f"{self.doc_id}:{page_no}:{block_no}", kind=row[0], page_no=page_no, text=row[1], section=section
        )

    def search_hits(self, query: str) -> dict:
        hits = search_doc(self.kb, self.doc_id, query)
        contexts: dict[int, str] = {}
        for hit in hits:
            if hit.page_no not in contexts:
                contexts[hit.page_no] = _context(page_headings(self.kb, self.doc_id, hit.page_no))
            # The snippet is the model's reading budget; the evidence book records
            # the whole block, so a citation and the answerer see the full text.
            entry = self._block_entry(hit.page_no, hit.block_no, section=contexts[hit.page_no])
            self.record(
                entry
                or EvidenceEntry(
                    span=f"{hit.doc_id}:{hit.page_no}:{hit.block_no}", kind="text", page_no=hit.page_no,
                    text=hit.text, section=contexts[hit.page_no],
                )
            )
        payload = {"hits": [{"span": f"{hit.doc_id}:{hit.page_no}:{hit.block_no}", "text": hit.text} for hit in hits]}
        self.tool_hit("search_doc_tool", payload, query=query, hits=len(hits))
        return payload

    def find_section(self, title: str) -> dict:
        matches = find_sections(self.kb, self.doc_id, title)
        payload = {
            "matches": [
                {"section_no": item.section_no, "title": item.title, "level": item.level, "page_no": item.page_no}
                for item in matches
            ]
        }
        self.tool_hit("find_section_tool", payload, title=title, matches=len(matches))
        return payload

    def read(self, page_no: int, start_block: int) -> dict:
        slice_ = read_page(self.kb, self.doc_id, page_no, start_block=start_block)
        context = _context(slice_.context)
        for block in slice_.blocks:
            self.record(
                EvidenceEntry(span=block["span"], kind=block["kind"], page_no=page_no, text=block["text"], section=context)
            )
        payload = {
            "page_no": slice_.page_no,
            "printed_page": slice_.printed_label,
            "context": slice_.context,
            "blocks": slice_.blocks,
            "next_block": slice_.next_block,
        }
        self.tool_hit("read_page_tool", payload, page_no=page_no, start_block=start_block, blocks=len(slice_.blocks))
        return payload

    def table(self, table_no: int, keyword: str | None) -> dict:
        rows = read_table(self.kb, self.doc_id, table_no, keyword=keyword)
        row_text = "\n".join(" | ".join(row["cells"]) for row in rows.rows)[:TABLE_ROWS_CHARS]
        # The KB links a logical table to its head block only; the head span is
        # what a citation of this table points at.
        head = self.kb.connection.execute(
            "SELECT page_no, block_no, text FROM blocks WHERE doc_id = ? AND table_no = ? LIMIT 1",
            (self.doc_id, table_no),
        ).fetchone()
        head_span, context = None, []
        if head is not None:
            head_span = f"{self.doc_id}:{head[0]}:{head[1]}"
            context = page_headings(self.kb, self.doc_id, head[0])
            self.record(
                EvidenceEntry(
                    span=head_span, kind="table", page_no=head[0], text=head[2] or "",
                    rows=row_text, section=_context(context),
                )
            )
        payload = {
            "span_of_table_head": head_span,
            "context": context,
            "pages": rows.pages,
            "header": rows.header,
            "rows": rows.rows,
            "total_rows": rows.total_rows,
            "truncated": rows.truncated,
        }
        self.tool_hit("read_table_tool", payload, table_no=table_no, keyword=keyword, rows=len(rows.rows))
        return payload

    def section(self, section_no: int) -> dict:
        listing = list_section(self.kb, self.doc_id, section_no)
        titles = {item.section_no: item.title for item in listing.items}
        parents = {item.section_no: item.parent for item in listing.items}
        items = []
        for item in listing.items:
            span = None
            if item.block_no is not None:
                span = item.span
                # A heading is quotable evidence in its own right: a list of
                # risk categories is a list of section titles.
                entry = self._block_entry(item.page_no, item.block_no, section=_above(item.section_no, titles, parents))
                if entry is not None:
                    self.record(entry)
            items.append(
                {"section_no": item.section_no, "title": item.title, "level": item.level, "page_no": item.page_no, "span": span}
            )
        payload = {"items": items, "truncated": listing.truncated}
        self.tool_hit("list_section_tool", payload, section_no=section_no, items=len(items))
        return payload


def _above(section_no: int, titles: dict[int, str], parents: dict[int, int | None]) -> str:
    """The titles of a listed section's ancestors, from the top down to its parent."""
    names: list[str] = []
    parent = parents.get(section_no)
    while parent is not None and parent in titles:
        names.append(titles[parent])
        parent = parents.get(parent)
    return " › ".join(reversed(names))


def register_specialist_tools(agent: Agent[SpecialistDeps, SpecialistReport]) -> Agent[SpecialistDeps, SpecialistReport]:
    """Bind the five reading tools of the KB to an agent with SpecialistDeps."""

    @agent.tool
    def search_doc_tool(ctx: RunContext[SpecialistDeps], query: str) -> dict:
        """Search the prospectus's body text for a keyword of 3-6 characters; returns up to 5 passages with their spans. Headings and tables are not searched: find_section locates a chapter, read_page shows a page's tables."""
        return ctx.deps.search_hits(query)

    @agent.tool
    def find_section_tool(ctx: RunContext[SpecialistDeps], title: str) -> dict:
        """Find sections whose title contains the keyword (such as 风险因素, 发行概况, 利润表); returns each match's section_no, title and page."""
        return ctx.deps.find_section(title)

    @agent.tool
    def list_section_tool(ctx: RunContext[SpecialistDeps], section_no: int) -> dict:
        """List a section and all its sub-headings with their pages and spans; section_no comes from find_section."""
        return ctx.deps.section(section_no)

    @agent.tool
    def read_page_tool(ctx: RunContext[SpecialistDeps], page_no: int, start_block: int = 0) -> dict:
        """Read one PDF page's blocks in reading order from start_block on, with the headings above the page; table blocks carry the table_no that read_table needs."""
        return ctx.deps.read(page_no, start_block)

    @agent.tool
    def read_table_tool(ctx: RunContext[SpecialistDeps], table_no: int, keyword: str = "") -> dict:
        """Read a table's rows by table_no; keyword keeps only the rows containing it."""
        return ctx.deps.table(table_no, keyword or None)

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
    register_calc_tool(agent)
    return agent


def build_verifier(clients: ModelClients) -> Agent[None, Verification]:
    return Agent(clients.chat, output_type=Verification, retries=1)


@dataclass(frozen=True)
class Roles:
    specialist: Agent[SpecialistDeps, SpecialistReport]
    answerer: Agent[None, Draft]
    verifier: Agent[None, Verification]
    settings: Any = None
    router: Any = None
    """The intent-routing agent (P1); None keeps the pipeline on P0's doc-only path."""
    sql_specialist: Any = None
    """The database specialist (P1); None keeps the pipeline on P0's doc-only path."""
    routing: str = "auto"
    """``auto`` routes between document and database; ``doc_only`` restores P0."""
    variants: Any = None
    """Ablation switches, defaults per ``DEFAULT_VARIANTS``: ``verifier`` off
    lets an ungated-by-verifier draft through, ``single_agent`` collapses the
    read and draft steps into one agent, ``retrieval`` picks the search channel
    (``hybrid`` needs the deferred vector index and refuses until then)."""
    single_agent: Any = None
    """The one-agent ablation agent (reads and drafts in the same loop); built
    always, used only when the ``single_agent`` variant is on."""


DEFAULT_VARIANTS = {"verifier": True, "single_agent": False, "retrieval": "lexical"}

VARIANT_NAMES = tuple(DEFAULT_VARIANTS)
"""The switches ``run.py --variant`` accepts."""

BOOLEAN_VARIANTS = ("verifier", "single_agent")
"""Switches that are on or off; ``retrieval`` takes the name of a search channel."""

RETRIEVAL_MODES = ("lexical",)
"""Search channels that exist today; ``hybrid`` arrives with the vector index (task 4.11)."""


def effective_variants(roles: Roles) -> dict:
    """Every switch with the value in effect: the defaults under the run's own choices."""
    variants = dict(DEFAULT_VARIANTS)
    if roles.variants:
        variants.update(roles.variants)
    return variants


def variant_flag(roles: Roles, name: str):
    return effective_variants(roles)[name]


def build_single_agent(clients: ModelClients) -> Agent[SpecialistDeps, Draft]:
    """The ablation variant: one agent that reads and drafts in the same loop.

    Same five reading tools as the specialist, but it owes the pipeline a Draft
    instead of a report, so the read-then-answer handoff disappears. Kept for
    the ablation comparison against the split roles, not as the default.
    """
    agent: Agent[SpecialistDeps, Draft] = Agent(
        clients.chat,
        output_type=Draft,
        deps_type=SpecialistDeps,
        retries=1,
    )
    register_specialist_tools(agent)
    register_calc_tool(agent)
    return agent


def register_calc_tool(agent: Agent) -> None:
    @agent.tool_plain
    def calc_tool(expression: str) -> str:
        """Evaluate an arithmetic expression exactly; supports 元/万元/亿元/股/% and growth(cur, base)."""
        from .calc import CalcError, is_bare_literal
        from .calc import calc as evaluate

        if is_bare_literal(expression):
            # a value straight off the page: computing it adds a request, not a digit
            return f"无需计算——这是单一数值，直接使用：{expression.strip()}"
        try:
            return evaluate(expression).display
        except CalcError as exc:
            return f"calc error: {exc}"


def build_roles(clients: ModelClients, routing: str = "auto", variants: dict | None = None) -> Roles:
    """The agents of one profile, built once and reused per question."""
    return Roles(
        specialist=build_specialist(clients),
        answerer=build_answerer(clients),
        verifier=build_verifier(clients),
        settings={"model_settings": clients.settings},
        router=build_router(clients),
        sql_specialist=build_sql_specialist(clients),
        routing=routing,
        variants=variants,
        single_agent=build_single_agent(clients),
    )

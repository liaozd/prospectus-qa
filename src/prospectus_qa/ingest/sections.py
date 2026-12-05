"""The section tree: which title sits under which, on what page.

MinerU's ``basic`` tier gives every title the same level, so the hierarchy comes
from the numbering, which these documents use consistently: ``第四节`` (13 and 17
titles in the two parsed documents), ``一、`` (102 and 101), ``（一）`` (212 and
298), ``1、`` (259 and 285), and ``（1）`` deeper still. A title with no number
takes the level of the title before it — that is right for front matter such as
``重大事项提示`` and wrong only for odd cases, which the audit report lists.

The tree is built from the canonical page text, so a section title can be
quoted from it like any other text. TOC entries and cover titles are not
sections and are left out; so are titles whose text never made it into the text
layer, such as those on scanned pages.
"""

from __future__ import annotations

import re

from pydantic import BaseModel

from .contract import BlockKind, ParsedDocument, ParsedPage
from .page_text import CanonicalBlock, CanonicalDocument, CanonicalPage

_LEVELS: tuple[tuple[str, int], ...] = (
    (r"^第[一二三四五六七八九十百]+节", 1),
    (r"^[一二三四五六七八九十百]+、", 2),
    (r"^[（(][一二三四五六七八九十百]+[)）]", 3),
    (r"^\d{1,3}[、.]", 4),
    (r"^[（(]\d{1,3}[)）]|\d{1,3}[)）]", 5),
)
_HEADING = re.compile("|".join(rf"(?P<l{index}>{pattern})" for index, (pattern, _) in enumerate(_LEVELS)))


class Section(BaseModel):
    section_no: int
    """Position of the section in the document's reading order, from 1."""

    title: str
    """The section's heading, verbatim from the page text."""

    level: int
    """1 for a ``第X节``, 2 for ``一、``, and so on down to 5."""

    level_inferred: bool = False
    """True when the title carries no number and took the level of the title before it."""

    page_no: int
    parent: int | None = None


class SectionTree(BaseModel):
    sections: list[Section]
    inherited: list[int] = []
    """Section numbers whose level was inferred rather than read off a number."""

    def children(self, section_no: int) -> list[Section]:
        return [s for s in self.sections if s.parent == section_no]

    def roots(self) -> list[Section]:
        return [s for s in self.sections if s.parent is None]

    def path(self, section_no: int) -> list[Section]:
        """The section and its ancestors, nearest first."""
        by_no = {s.section_no: s for s in self.sections}
        path: list[Section] = []
        current: Section | None = by_no.get(section_no)
        while current is not None:
            path.append(current)
            current = by_no.get(current.parent) if current.parent is not None else None
        return path

    def find(self, text: str) -> list[Section]:
        """Sections whose title contains ``text``."""
        return [s for s in self.sections if text in s.title]


def level_of(title: str) -> int | None:
    """The level a numbered title carries, or ``None`` when it has no number."""
    first_line = title.strip().splitlines()[0].strip()
    match = _HEADING.match(first_line)
    if match is None:
        return None
    return dict(enumerate(level for _, level in _LEVELS))[int(match.lastgroup[1:])]


def build_sections(parsed: ParsedDocument, canonical: CanonicalDocument) -> SectionTree:
    """The section tree of one document, from its canonical page text."""
    sections: list[Section] = []
    inherited: list[int] = []
    stack: list[Section] = []
    for page, layout in zip(canonical.pages, parsed.pages, strict=True):
        for block in _titles_of(page, layout):
            title = block.text
            level = level_of(title)
            inferred = level is None
            if inferred:
                level = stack[-1].level if stack else 1
            while stack and stack[-1].level >= level:
                stack.pop()
            section = Section(
                section_no=len(sections) + 1,
                title=" ".join(title.split()),
                level=level,
                level_inferred=inferred,
                page_no=page.page_no,
                parent=stack[-1].section_no if stack else None,
            )
            sections.append(section)
            if inferred:
                inherited.append(section.section_no)
            stack.append(section)
    return SectionTree(sections=sections, inherited=inherited)


def _titles_of(page: CanonicalPage, layout: ParsedPage) -> list[CanonicalBlock]:
    """The page's title blocks that carry text and are not the document's cover title."""
    titles: list[CanonicalBlock] = []
    for block in page.blocks:
        if block.kind is not BlockKind.TITLE or block.source is None or not block.ranges:
            continue
        if layout.blocks[block.source].source_type == "doc_title":
            continue
        titles.append(block)
    return titles

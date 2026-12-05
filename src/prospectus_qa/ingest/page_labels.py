"""Printed page labels: the number printed on a page, as the reader sees it.

Every citation carries the label next to the PDF page number, and prospectuses
do not number pages one way. Across the 80 documents the lowest text line of a
page is a label on 97% of pages, in these shapes: ``1-1-35`` (21k pages), plain
numbers such as ``35`` or ``1100`` (7k), four parts such as ``1-1-1-1`` (1.6k),
two parts such as ``1-12`` (630), roman numerals on the front-matter pages of one
document, and separators written as ``-`` (almost all), ``—`` (320 pages) or a
full-width hyphen (74 pages).

A label is taken from the text layer, never from the parser's own text when the
text layer has it: on a rotated page MinerU reads ``1-1-113`` as ``1 - 1 - 1 1
3``. Candidates come from the page-number block first, then from the top and
bottom margins of the page. Whatever is found must be confirmed by a neighbour:
the same numbering series, one page on. That is what tells a page number from a
year printed in a footer.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from pydantic import BaseModel

from .contract import BBox, BlockKind, ParsedDocument, ParsedPage
from .page_text import CanonicalDocument, CanonicalPage

TOP_MARGIN = 0.08
"""The band at the top of the page, as a fraction of its height, where a page number may sit."""
BOTTOM_MARGIN = 0.10
"""The same at the foot. Body text starts at about 9% on these pages, so the band above is narrower."""
NEIGHBOUR_PAGES = 4
"""A label must be confirmed by a candidate at most this many pages away."""

_SEPARATORS = "-—–"
_COMPOUND = re.compile(rf"^\d{{1,4}}(?:[{_SEPARATORS}]\d{{1,4}}){{1,3}}$")
_ARABIC = re.compile(r"^\d{1,4}$")
_ROMAN = re.compile(r"^M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$")
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
_TOKEN = re.compile(r"\S+")

LabelSource = Literal["page_number_block", "margin_text", "parser_text", "none"]


@dataclass(frozen=True)
class LabelCandidate:
    """A piece of text that might be a page label, with where it came from."""

    text: str
    source: LabelSource


@dataclass(frozen=True)
class ParsedLabel:
    label: str
    series: str
    """The numbering series: every part of a compound label but the last, ``"roman"`` or ``""``."""

    value: int


class PageLabel(BaseModel):
    page_no: int
    label: str = ""
    """As printed; empty when the page carries no label."""

    source: LabelSource = "none"


def label_pages(parsed: ParsedDocument, canonical: CanonicalDocument) -> list[PageLabel]:
    """The printed label of every page of one document, in page order."""
    if len(parsed.pages) != len(canonical.pages):
        raise ValueError(f"{len(parsed.pages)} layout pages but {len(canonical.pages)} text pages")
    found: list[tuple[ParsedLabel, LabelCandidate] | None] = [
        first_label(candidates_of(layout, page))
        for layout, page in zip(parsed.pages, canonical.pages, strict=True)
    ]
    labels: list[PageLabel] = []
    for index, item in enumerate(found):
        if item is not None and _confirmed(found, index):
            parsed_label, candidate = item
            labels.append(PageLabel(page_no=index + 1, label=parsed_label.label, source=candidate.source))
        else:
            labels.append(PageLabel(page_no=index + 1))
    return labels


def candidates_of(layout: ParsedPage, page: CanonicalPage) -> list[LabelCandidate]:
    """What might be the label of ``page``, most trustworthy first."""
    candidates: list[LabelCandidate] = []
    numbered: set[int] = set()
    for block in page.blocks:
        if (
            block.source is not None
            and block.ranges
            and layout.blocks[block.source].kind is BlockKind.PAGE_NUMBER
        ):
            numbered.add(block.source)
            candidates.append(LabelCandidate(block.text, "page_number_block"))
    for block in page.blocks:
        if block.ranges and block.bbox is not None and _in_a_margin(block.bbox):
            candidates.append(LabelCandidate(block.text, "margin_text"))
    # Last, when the text layer holds nothing (a page that is one image): the
    # parser's own reading, which may be OCR.
    for index, block in enumerate(layout.blocks):
        if index not in numbered and block.kind is BlockKind.PAGE_NUMBER and block.text.strip():
            candidates.append(LabelCandidate(block.text, "parser_text"))
    return candidates


def first_label(candidates: Iterable[LabelCandidate]) -> tuple[ParsedLabel, LabelCandidate] | None:
    """The first candidate that reads as a page label."""
    for candidate in candidates:
        parsed = parse_label(candidate.text)
        if parsed is not None:
            return parsed, candidate
    return None


def parse_label(text: str) -> ParsedLabel | None:
    """Read ``text`` as a page label, or return ``None``.

    A candidate may hold several lines; the last line that reads as a label wins.
    """
    for line in reversed(text.splitlines()):
        tokens = [token for token in (_clean(token) for token in line.split()) if token]
        if not tokens:
            continue
        if all(token == tokens[0] for token in tokens):
            tokens = tokens[:1]  # the page prints its number twice
        if len(tokens) == 1:
            parsed = _read(tokens[0])
            if parsed is not None:
                return parsed
    return None


def _clean(token: str) -> str:
    token = unicodedata.normalize("NFKC", token).replace("\\-", "-").replace("\\—", "—")
    return token.strip(_SEPARATORS)


def _read(label: str) -> ParsedLabel | None:
    if _COMPOUND.match(label):
        parts = re.split(f"[{_SEPARATORS}]", label)
        return ParsedLabel(label, "-".join(parts[:-1]) + "-", int(parts[-1]))
    if _ARABIC.match(label):
        return ParsedLabel(label, "", int(label))
    if _ROMAN.match(label):
        value = _ROMAN_VALUES[label[-1]]
        for letter, next_letter in pairwise(label):
            this, following = _ROMAN_VALUES[letter], _ROMAN_VALUES[next_letter]
            value += -this if this < following else this
        return ParsedLabel(label, "roman", value)
    return None


def _in_a_margin(bbox: BBox) -> bool:
    """Whether a block lies wholly in the top or the bottom band of the page."""
    return bbox.bottom <= TOP_MARGIN or bbox.top >= 1 - BOTTOM_MARGIN


def _confirmed(found: Sequence[tuple[ParsedLabel, LabelCandidate] | None], index: int) -> bool:
    """Whether a candidate a few pages away carries the same series, the right number of pages on.

    Every candidate in the window is examined, not only the nearest one: a
    rejected label that sits between two good ones must not cut the series.
    """
    parsed = found[index]
    assert parsed is not None
    low, high = max(0, index - NEIGHBOUR_PAGES), min(len(found), index + NEIGHBOUR_PAGES + 1)
    for other_index in range(low, high):
        other = found[other_index]
        if other_index == index or other is None:
            continue
        same_series = other[0].series == parsed[0].series
        one_page_on = parsed[0].value - other[0].value == index - other_index
        if same_series and one_page_on:
            return True
    return False

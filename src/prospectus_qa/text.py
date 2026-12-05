"""Text normalization shared by ingestion, citation checks and evaluation."""

from __future__ import annotations

import unicodedata

# Code points that are never text: C0 and C1 control characters, the private-use
# area, where fonts park glyph codes for bullets and ×, and the noncharacters,
# which pdfium returns for glyphs without a Unicode mapping. The text layers of
# the 80 prospectuses carry about 730 of them (in 48 PDFs) where the page shows
# an ordinary symbol, so they must not decide whether a quote matches.
_NON_TEXT = (
    dict.fromkeys(range(0x20))
    | dict.fromkeys(range(0x7F, 0xA0))
    | dict.fromkeys(range(0xE000, 0xF900))
    | dict.fromkeys(range(0xFDD0, 0xFDF0))
    | {code_point: None for code_point in range(0x110000) if code_point & 0xFFFE == 0xFFFE}
)


def normalize_for_match(text: str) -> str:
    """Return ``text`` normalized for verbatim matching.

    Applies Unicode NFKC, which folds full-width forms (letters, digits,
    punctuation, the ideographic space) to their canonical counterparts, then
    drops code points that are not text (control characters, private-use glyph
    codes, noncharacters) and every whitespace character, newlines and tabs
    included. Everything else is left untouched.
    """
    folded = unicodedata.normalize("NFKC", text).translate(_NON_TEXT)
    return "".join(ch for ch in folded if not ch.isspace())


def is_verbatim(fragment: str, page_text: str) -> bool:
    """Whether ``fragment`` occurs in ``page_text`` character for character.

    Whitespace, character width and non-text code points do not count; every
    other character must match, punctuation included. Ingestion, the citation
    gate and evaluation all call this one function, so a citation accepted in
    one is accepted in all. An empty fragment is not a quotation of anything.
    """
    needle = normalize_for_match(fragment)
    return bool(needle) and needle in normalize_for_match(page_text)

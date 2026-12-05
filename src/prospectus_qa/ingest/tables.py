"""Turn the text a parser gives for a table into cells.

MinerU renders a table either as a markdown pipe table or as an HTML table, and
one document mixes the two (Spike B: 196 and 157 in the 东微 document). Both are
converted to a rectangular grid of cell strings. Inline formatting tags are
dropped and their text kept: MinerU marks footnote reference digits and the 2 in
m² with ``<sup>``, and the PDF text layer writes those digits as ordinary text.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

from .contract import ParsedTable

_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")
_SEPARATOR_CELL = re.compile(r":?-{3,}:?")
_LINE_BREAK_TAG = re.compile(r"<br\s*/?>", re.IGNORECASE)
_INLINE_TAG = re.compile(r"</?(?:b|strong|i|em|u|s|span|a|font|sup|sub|small)\b[^>]*>", re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")


def _cell(text: str) -> str:
    return _WHITESPACE.sub(" ", _INLINE_TAG.sub("", _LINE_BREAK_TAG.sub(" ", text))).strip()


def _padded(rows: list[list[str]]) -> list[list[str]]:
    width = max((len(row) for row in rows), default=0)
    return [row + [""] * (width - len(row)) for row in rows]


def cells_from_markdown(content: str) -> list[list[str]]:
    """Rows of a pipe table. The separator row is dropped; short rows are padded.

    Only the second line can be the separator: a data row of ``-`` placeholders
    must survive.
    """
    rows: list[list[str]] = []
    for line in content.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [_cell(cell).replace("\\|", "|") for cell in _UNESCAPED_PIPE.split(line.strip("|"))]
        if len(rows) == 1 and cells and all(_SEPARATOR_CELL.fullmatch(cell) for cell in cells):
            continue
        rows.append(cells)
    return _padded(rows)


def _spans(attrs: list[tuple[str, str | None]]) -> tuple[int, int]:
    values = {name.lower(): (value or "").strip() for name, value in attrs}

    def span(name: str) -> int:
        try:
            return max(1, int(values.get(name, "1")))
        except ValueError:
            return 1

    return span("rowspan"), span("colspan")


class _Grid(HTMLParser):
    """Collects the cells of ``<table>`` content into a grid, honouring spans.

    A merged cell keeps its text in the top-left cell of its area; the cells it
    covers stay empty.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cells: dict[tuple[int, int], str] = {}
        self.has_merged_cells = False
        self._taken: set[tuple[int, int]] = set()
        self._rows_seen = 0
        self._row = 0
        self._col = 0
        self._row_open = False
        self._anchor: tuple[int, int] = (0, 0)
        self._buffer: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._start_row()
        elif tag in ("td", "th"):
            if self._row_open:
                self._close_cell()
            else:
                self._start_row()
            rowspan, colspan = _spans(attrs)
            self.has_merged_cells = self.has_merged_cells or rowspan > 1 or colspan > 1
            self._anchor = self._reserve(rowspan, colspan)
            self._buffer = []
        elif tag == "br" and self._buffer is not None:
            self._buffer.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th"):
            self._close_cell()
        elif tag == "tr":
            self._close_cell()
            self._row += 1
            self._row_open = False

    def handle_data(self, data: str) -> None:
        if self._buffer is not None:
            self._buffer.append(data)

    def finish(self) -> list[list[str]]:
        """Close a last cell left open by a missing ``</td>`` and return the grid."""
        self._close_cell()
        col_count = max((col for _, col in self.cells), default=-1) + 1
        return [
            [self.cells.get((row, col), "") for col in range(col_count)] for row in range(self._rows_seen)
        ]

    def _start_row(self) -> None:
        self._close_cell()
        if self._row_open:  # the previous <tr> was never closed
            self._row += 1
        self._row_open = True
        self._rows_seen += 1
        self._col = 0

    def _close_cell(self) -> None:
        if self._buffer is not None:
            self.cells[self._anchor] = _cell("".join(self._buffer))
            self._buffer = None

    def _reserve(self, rowspan: int, colspan: int) -> tuple[int, int]:
        col = self._col
        while self._overlaps(self._row, col, rowspan, colspan):
            col += 1
        for row in range(self._row, self._row + rowspan):
            for column in range(col, col + colspan):
                self._taken.add((row, column))
                self.cells.setdefault((row, column), "")
        self._col = col + colspan
        return self._row, col

    def _overlaps(self, row: int, col: int, rowspan: int, colspan: int) -> bool:
        return any(
            (r, c) in self._taken for r in range(row, row + rowspan) for c in range(col, col + colspan)
        )


def cells_from_html(content: str) -> tuple[list[list[str]], bool]:
    """Rows of an HTML table and whether it has merged cells."""
    grid = _Grid()
    grid.feed(content)
    grid.close()
    return grid.finish(), grid.has_merged_cells


def parse_table(content: str) -> ParsedTable:
    """Cells of a table block's parser text, in whichever of the two formats it came."""
    if "<table" in content.lower():
        rows, has_merged_cells = cells_from_html(content)
        return ParsedTable(format="html", rows=rows, has_merged_cells=has_merged_cells)
    return ParsedTable(format="markdown", rows=cells_from_markdown(content))

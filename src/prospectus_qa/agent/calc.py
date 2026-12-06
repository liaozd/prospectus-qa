"""The deterministic calculator behind the ``calc`` tool.

Answers that involve arithmetic must not depend on the model's mental math
(D10), so ``calc`` evaluates a small whitelist expression language exactly:

- numbers with thousand separators (``1,684.4092``), and the accounting
  negative written in parentheses (``(1,234.56)``);
- a bare ``-`` — the placeholder tables use for "not applicable" — reads as
  zero;
- units on numbers (``元``, ``万元``, ``亿元``, ``股``, ``%``). Money units
  convert into 元 (``2.5亿元 + 500万元``); two values of one family divide into
  a plain ratio; mixing families is an error;
- ``+ - * /`` with parentheses, and one named function ``growth(cur, base)``
  for a growth rate in percent.

The grammar is parsed, never ``eval``-ed: anything outside the whitelist —
unknown names, dangling operators, unbalanced parentheses — is rejected with
``CalcError``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

_ZERO = Decimal(0)
_HUNDRED = Decimal(100)

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<number>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)
      | (?P<unit>万元|亿元|亿股|万股|元|股|%)
      | (?P<name>[A-Za-z_]\w*)
      | (?P<lparen>\()
      | (?P<rparen>\))
      | (?P<comma>,)
      | (?P<op>[-+*/])
    )""",
    re.VERBOSE,
)

# Family of a unit: money converts into 元, the others stand alone.
FAMILY_OF = {
    "元": "money",
    "万元": "money",
    "亿元": "money",
    "股": "shares",
    "万股": "shares",
    "亿股": "shares",
    "%": "percent",
}
SCALE_TO_BASE = {
    "元": Decimal(1),
    "万元": Decimal(10_000),
    "亿元": Decimal(100_000_000),
    "股": Decimal(1),
    "万股": Decimal(10_000),
    "亿股": Decimal(100_000_000),
    "%": Decimal(1),
}


class CalcError(ValueError):
    """The expression is not in the whitelist, or cannot be evaluated."""


@dataclass(frozen=True)
class CalcResult:
    value: Decimal
    unit: str
    display: str


@dataclass(frozen=True)
class Amount:
    """A number with a unit; ``None`` is the plain, unitless number."""

    amount: Decimal
    unit: str | None

    @property
    def family(self) -> str | None:
        return FAMILY_OF.get(self.unit) if self.unit else None

    def into_base(self) -> Amount:
        """Convert into the family's base unit (money becomes 元)."""
        if self.unit is None:
            return self
        return Amount(self.amount * SCALE_TO_BASE[self.unit], unit_base(self.unit))


def unit_base(unit: str) -> str:
    """The display unit of a family's base: money is held in 元."""
    return {"money": "元", "shares": "股", "percent": "%"}[FAMILY_OF[unit]]


def format_amount(amount: Amount) -> str:
    value = amount.amount
    if amount.unit in ("元", "股", "%"):
        text = f"{value:,.2f}"
    else:
        text = format_plain(value)
    return f"{text} {amount.unit}" if amount.unit else text


def format_plain(value: Decimal) -> str:
    """A plain number without a unit, thousands grouped, trailing zeros trimmed."""
    text = f"{value:,f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def calc(expression: str) -> CalcResult:
    """Evaluate one whitelist expression and return the exact value and its display."""
    if expression.strip() == "-":
        return CalcResult(_ZERO, "", "0")  # the table placeholder for "not applicable"
    tokens = _tokenize(expression)
    amount, end = _parse_expression(tokens, 0)
    if end != len(tokens):
        raise CalcError(f"unexpected trailing input: {' '.join(token.text for token in tokens[end:])}")
    return CalcResult(amount.amount, amount.unit or "", format_amount(amount))


_BARE_LITERAL = re.compile(
    r"""^\s*
        -?\(?\s*\d{1,3}(?:,\d{3})+(?:\.\d+)?\s*\)?     # 1,234 or the accounting (1,234)
        | -?\(?\s*\d+(?:\.\d+)?\s*\)?                  # 12 or 12.5 or (12)
        \s*(?:万元|亿元|亿股|万股|元|股|%)?              # an optional unit
        \s*$""",
    re.VERBOSE,
)


def is_bare_literal(expression: str) -> bool:
    """True when the expression is a single number, at most with a unit.

    ``243``, ``70.45%``, ``(1,234.56)`` — nothing to compute, the value is
    already on the page. ``2600 万股 * 10000`` is real conversion work and
    stays; ``2600 万股`` alone is a bare literal wearing a unit.
    """
    return bool(expression.strip()) and _BARE_LITERAL.match(expression.strip()) is not None


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str


def _tokenize(expression: str) -> list[_Token]:
    tokens: list[_Token] = []
    position = 0
    while position < len(expression):
        match = _TOKEN.match(expression, position)
        if match is None or match.end() == position:
            remainder = expression[position:].strip()
            raise CalcError(f"character outside the whitelist near {remainder[:20]!r}")
        kind = match.lastgroup or ""
        tokens.append(_Token(kind, match.group(kind)))
        position = match.end()
    if not tokens:
        raise CalcError("empty expression")
    return tokens


def _number(text: str) -> Decimal:
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation as exc:  # pragma: no cover - the token regex prevalidates
        raise CalcError(f"not a number: {text!r}") from exc


def _parse_expression(tokens: list[_Token], position: int) -> tuple[Amount, int]:
    left, position = _parse_term(tokens, position)
    while position < len(tokens) and tokens[position].kind == "op" and tokens[position].text in "+-":
        op = tokens[position].text
        right, position = _parse_term(tokens, position + 1)
        left = _add(left, right, op)
    return left, position


def _parse_term(tokens: list[_Token], position: int) -> tuple[Amount, int]:
    left, position = _parse_factor(tokens, position)
    while position < len(tokens) and tokens[position].kind == "op" and tokens[position].text in "*/":
        op = tokens[position].text
        right, position = _parse_factor(tokens, position + 1)
        left = _multiply(left, right, op)
    return left, position


def _parse_factor(tokens: list[_Token], position: int) -> tuple[Amount, int]:
    if position >= len(tokens):
        raise CalcError("unexpected end of expression")
    token = tokens[position]
    if token.kind == "op" and token.text == "-":
        value, position = _parse_factor(tokens, position + 1)
        return Amount(-value.amount, value.unit), position
    if token.kind == "number":
        unit = None
        position += 1
        if position < len(tokens) and tokens[position].kind == "unit":
            unit = tokens[position].text
            position += 1
        return Amount(_number(token.text), unit), position
    if token.kind == "lparen":
        # A parenthesized single number is the accounting negative: (1,234.56).
        if position + 2 < len(tokens) and tokens[position + 1].kind == "number" and tokens[position + 2].kind == "rparen":
            return Amount(-_number(tokens[position + 1].text), None), position + 3
        value, position = _parse_expression(tokens, position + 1)
        if position >= len(tokens) or tokens[position].kind != "rparen":
            raise CalcError("unbalanced parentheses")
        return value, position + 1
    if token.kind == "name":
        if token.text != "growth":
            raise CalcError(f"unknown function {token.text!r}; the whitelist has growth(cur, base)")
        return _parse_growth(tokens, position)
    raise CalcError(f"unexpected {token.text!r}")


def _parse_growth(tokens: list[_Token], position: int) -> tuple[Amount, int]:
    position += 1
    if position >= len(tokens) or tokens[position].kind != "lparen":
        raise CalcError("growth needs parentheses: growth(cur, base)")
    current, position = _parse_expression(tokens, position + 1)
    if position >= len(tokens) or tokens[position].kind != "comma":
        raise CalcError("growth needs two arguments: growth(cur, base)")
    base, position = _parse_expression(tokens, position + 1)
    if position >= len(tokens) or tokens[position].kind != "rparen":
        raise CalcError("unbalanced parentheses in growth")
    a, b = current.into_base(), base.into_base()
    if a.family is not None and b.family is not None and a.family != b.family:
        raise CalcError(f"growth cannot mix {a.unit} and {b.unit}")
    if b.amount == _ZERO:
        raise CalcError("growth from a base of zero is undefined")
    rate = (a.amount - b.amount) / b.amount * _HUNDRED
    return Amount(rate, "%"), position + 1


def _add(left: Amount, right: Amount, op: str) -> Amount:
    a, b = left.into_base(), right.into_base()
    if a.family != b.family and a.unit is not None and b.unit is not None:
        raise CalcError(f"cannot mix {a.unit} and {b.unit}")
    amount = a.amount + b.amount if op == "+" else a.amount - b.amount
    unit = a.unit if a.unit is not None else b.unit
    return Amount(amount, unit)


def _multiply(left: Amount, right: Amount, op: str) -> Amount:
    a, b = left.into_base(), right.into_base()
    if op == "*":
        if a.unit is not None and b.unit is not None:
            raise CalcError(f"cannot multiply {a.unit} and {b.unit}")
        return Amount(a.amount * b.amount, a.unit or b.unit)
    if b.amount == _ZERO:
        raise CalcError("division by zero")
    if a.family is not None and a.family == b.family:
        return Amount(a.amount / b.amount, None)  # a ratio of two amounts of one family
    if b.unit is not None:
        raise CalcError(f"cannot divide {a.unit or 'a number'} by {b.unit}")
    return Amount(a.amount / b.amount, a.unit)

"""The calculator: exact arithmetic with units, and everything else rejected."""

from __future__ import annotations

from decimal import Decimal

import pytest

from prospectus_qa.agent import CalcError, calc


def test_thousand_separated_decimals_stay_exact() -> None:
    result = calc("1,684.4092 + 2")

    assert result.value == Decimal("1686.4092")
    assert result.display == "1,686.4092"


def test_money_units_convert_into_yuan() -> None:
    result = calc("2.5亿元 + 500万元")

    assert result.value == Decimal(255000000)
    assert result.display == "255,000,000.00 元"


def test_an_accounting_negative_in_parentheses() -> None:
    result = calc("(1,234.56) + 2,000")

    assert result.value == Decimal("765.44")
    assert result.display == "765.44"


def test_a_dash_placeholder_reads_as_zero() -> None:
    assert calc("-").display == "0"
    assert calc(" - ").value == Decimal(0)


def test_growth_of_two_amounts_in_percent() -> None:
    result = calc("growth(50,991.19, 43,764.02)")

    assert result.value == pytest.approx(Decimal("16.5141"), rel=Decimal("0.001"))
    assert result.unit == "%"
    assert result.display.endswith("%")


def test_precedence_and_parentheses() -> None:
    assert calc("2 + 3 * 4").value == Decimal(14)
    assert calc("(2 + 3) * 4").value == Decimal(20)
    assert calc("-5 + 3").value == Decimal(-2)


def test_dividing_two_amounts_of_one_family_gives_a_ratio() -> None:
    result = calc("93,869.10万元 / 93,869.10万元")

    assert result.value == Decimal(1)
    assert result.unit == ""


def test_dividing_by_a_plain_number_keeps_the_unit() -> None:
    result = calc("93,869.10万元 / 2")

    assert result.value == Decimal(469345500)
    assert result.display == "469,345,500.00 元"


def test_shares_keep_their_unit() -> None:
    result = calc("16,844.092万股 * 100")

    assert result.display == "16,844,092,000.00 股"


@pytest.mark.parametrize(
    "expression",
    [
        "1 +",
        "(1 + 2",
        "drop table",
        "eval(1)",
        "1..2",
        "1 2",
        "",
        "   ",
        "100元 + 50股",
        "sum(1, 2)",
        "5 / 0",
        "10万元 * 2亿元",
        "1 + 2 3",
    ],
)
def test_anything_outside_the_whitelist_is_rejected(expression: str) -> None:
    with pytest.raises(CalcError):
        calc(expression)


def test_an_empty_query_reports_rather_than_raises_a_type_error() -> None:
    with pytest.raises(CalcError, match="empty expression"):
        calc("")


# --- bare literals: a value straight off the page needs no computation (6.5 复盘) ---

from prospectus_qa.agent.calc import is_bare_literal


def test_bare_numbers_and_percentages_are_literals() -> None:
    assert is_bare_literal("243")
    assert is_bare_literal("70.45%")
    assert is_bare_literal("(1,234.56)")
    assert is_bare_literal("2600 万股")


def test_real_arithmetic_is_not_a_literal() -> None:
    assert not is_bare_literal("2600*10000")
    assert not is_bare_literal("1+1")
    assert not is_bare_literal("growth(48902.67, 36708.74)")
    assert not is_bare_literal("")
    assert not is_bare_literal("20414.58 + 10770.32")

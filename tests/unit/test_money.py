from decimal import Decimal

import pytest

from finance_platform.domain.money import (
    CurrencyMismatch,
    Money,
    as_decimal,
    is_balanced,
    quantize,
)


def test_float_is_rejected():
    with pytest.raises(TypeError):
        Money(0.1, "USD")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        as_decimal(1.5)


def test_amounts_quantize_per_currency():
    assert Money(Decimal("10.005"), "USD").amount == Decimal("10.01")
    assert Money(Decimal("10.5"), "JPY").amount == Decimal("11")


def test_currency_is_normalised():
    assert Money(Decimal("1"), "usd").currency == "USD"


def test_adding_different_currencies_is_refused():
    with pytest.raises(CurrencyMismatch):
        Money(Decimal("1"), "USD") + Money(Decimal("1"), "EUR")


def test_sum_requires_one_currency():
    total = Money.sum([Money(Decimal("1.10"), "USD"), Money(Decimal("2.20"), "USD")])
    assert total == Money(Decimal("3.30"), "USD")


def test_empty_sum_needs_a_currency():
    with pytest.raises(ValueError):
        Money.sum([])
    assert Money.sum([], "EUR").amount == Decimal("0.00")


def test_quantize_uses_half_up():
    assert quantize(Decimal("2.345"), "USD") == Decimal("2.35")


def test_balance_check():
    assert is_balanced(
        [Money(Decimal("100.00"), "USD")], [Money(Decimal("100.00"), "USD")], "USD"
    )
    assert not is_balanced(
        [Money(Decimal("100.00"), "USD")], [Money(Decimal("99.99"), "USD")], "USD"
    )

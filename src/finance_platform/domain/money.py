"""Decimal money.

Floats are rejected at the boundary: binary floating point cannot represent money exactly, and a
silent conversion is how rounding errors reach a ledger.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable

#: ISO 4217 exponents that are not 2. Everything else defaults to 2.
CURRENCY_EXPONENTS: dict[str, int] = {
    "BHD": 3,
    "CLP": 0,
    "EGP": 2,
    "ISK": 0,
    "JOD": 3,
    "JPY": 0,
    "KWD": 3,
    "OMR": 3,
    "TND": 3,
    "VND": 0,
}


class CurrencyMismatch(ValueError):
    """Raised when two amounts of different currencies are combined."""


def currency_exponent(currency: str) -> int:
    return CURRENCY_EXPONENTS.get(currency.upper(), 2)


def as_decimal(value: Decimal | int | str, *, field: str = "amount") -> Decimal:
    """Coerce to Decimal, rejecting float and bool."""
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(
            f"{field} must be Decimal, int or str; float is not allowed for money"
        )
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError(f"{field} is not a valid decimal: {value!r}") from exc


def quantize(amount: Decimal, currency: str) -> Decimal:
    exponent = currency_exponent(currency)
    return amount.quantize(Decimal(1).scaleb(-exponent), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Money:
    """An amount with an explicit currency, quantized to that currency's exponent."""

    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount", as_decimal(self.amount))
        currency = self.currency.strip().upper()
        if len(currency) != 3 or not currency.isalpha():
            raise ValueError(f"currency must be a 3-letter code, got {self.currency!r}")
        object.__setattr__(self, "currency", currency)
        object.__setattr__(self, "amount", quantize(self.amount, currency))

    @classmethod
    def zero(cls, currency: str) -> "Money":
        return cls(Decimal("0"), currency)

    def _check(self, other: "Money") -> None:
        if self.currency != other.currency:
            raise CurrencyMismatch(
                f"cannot combine {self.currency} with {other.currency}"
            )

    def __add__(self, other: "Money") -> "Money":
        self._check(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._check(other)
        return Money(self.amount - other.amount, self.currency)

    def __mul__(self, factor: Decimal | int) -> "Money":
        return Money(self.amount * as_decimal(factor, field="factor"), self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.amount, self.currency)

    def __str__(self) -> str:
        return f"{self.amount} {self.currency}"

    @classmethod
    def sum(cls, items: Iterable["Money"], currency: str | None = None) -> "Money":
        values = list(items)
        if not values:
            if currency is None:
                raise ValueError("currency is required to sum an empty sequence")
            return cls.zero(currency)
        total = values[0]
        if currency is not None and total.currency != currency:
            raise CurrencyMismatch(f"expected {currency}, got {total.currency}")
        for item in values[1:]:
            total = total + item
        return total


def is_balanced(debits: Iterable[Money], credits: Iterable[Money], currency: str) -> bool:
    """Double-entry balance check used by posting verification."""
    debit_total = Money.sum(debits, currency)
    credit_total = Money.sum(credits, currency)
    return debit_total.amount == credit_total.amount

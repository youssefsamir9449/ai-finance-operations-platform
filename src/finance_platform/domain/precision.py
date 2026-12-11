"""Monetary precision, resolved from the accounting system rather than assumed.

An amount is only comparable at the precision the ledger actually stores it at. Assuming two
decimals because most ISO currencies have two is how a three-decimal Company currency, or a Site
configured with a different number format, silently produces a false verification.

The resolution follows the pinned source:

    frappe@fcf94125c523f1eecbd84f5fa4d59233a096b2b9:frappe/model/meta.py::get_field_precision
      a Currency field with no explicit precision takes `get_currency_precision()`, and otherwise
      `get_precision_from_currency_format(currency)`
    frappe@...:frappe/model/meta.py::get_precision_from_currency_format
      when the system setting `use_number_format_from_currency` is on, the precision is
      `NumberFormat.from_string(Currency.<currency>.number_format).precision`
    frappe@...:frappe/utils/number_format.py::NUMBER_FORMAT_MAP
      the closed table that maps a number-format string to its decimal precision

    erpnext@58f9eef4af9a05a9a37e20d095716f0da49e7edf:erpnext/accounts/doctype/gl_entry/gl_entry.json
      `debit` and `credit` are Currency fields with options "Company:company:default_currency",
      so their precision is the Company's default-currency precision

A format string outside that table cannot be resolved, and this module refuses rather than guessing:
an unresolved precision is a verification that cannot be reproduced.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

#: frappe/utils/number_format.py::NUMBER_FORMAT_MAP at the pinned commit: format -> (precision).
NUMBER_FORMAT_PRECISION: dict[str, int] = {
    "#,###.##": 2,
    "#.###,##": 2,
    "# ###.##": 2,
    "# ###,##": 2,
    "#'###.##": 2,
    "#, ###.##": 2,
    "#,##,###.##": 2,
    "#,###.###": 3,
    "#.###": 0,
    "#,###": 0,
    "#.########": 8,
}

#: The System Setting that decides whether the Currency's own number format is used.
NUMBER_FORMAT_SETTING = "use_number_format_from_currency"


class PrecisionUnavailable(Exception):
    """The accounting precision could not be established, so nothing can be verified."""


@dataclass(frozen=True)
class CurrencyPrecision:
    """The precision a Company's ledger stores amounts at, with where it came from."""

    currency: str
    decimals: int
    number_format: str
    source: str

    def __post_init__(self) -> None:
        if not self.currency or len(self.currency) != 3:
            raise PrecisionUnavailable(f"{self.currency!r} is not a three-letter currency code")
        if self.decimals < 0 or self.decimals > 8:
            raise PrecisionUnavailable(f"{self.decimals} is not a usable decimal precision")

    @property
    def quantum(self) -> Decimal:
        return Decimal(1).scaleb(-self.decimals)

    @property
    def minor_unit(self) -> Decimal:
        """One minor unit: 0.01 for two decimals, 1 for zero, 0.001 for three."""
        return self.quantum

    def quantize(self, value: Any) -> Decimal:
        return _decimal(value).quantize(self.quantum, rounding=ROUND_HALF_UP)

    def is_representable(self, value: Any) -> bool:
        """Whether the value can be stored at this precision without rounding."""
        return self.quantize(value) == _decimal(value)

    def as_evidence(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "decimals": self.decimals,
            "minor_unit": format(self.minor_unit, "f"),
            "number_format": self.number_format,
            "source": self.source,
        }

    @classmethod
    def from_number_format(
        cls, currency: str, number_format: str, *, source: str
    ) -> "CurrencyPrecision":
        code = (currency or "").strip().upper()
        try:
            decimals = NUMBER_FORMAT_PRECISION[number_format]
        except KeyError:
            raise PrecisionUnavailable(
                f"the number format {number_format!r} configured for {code or 'the Company'} is "
                "not one the pinned framework resolves to a precision"
            ) from None
        return cls(currency=code, decimals=decimals, number_format=number_format, source=source)


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PrecisionUnavailable(f"{value!r} is not a monetary amount") from exc


__all__ = [
    "CurrencyPrecision",
    "NUMBER_FORMAT_PRECISION",
    "NUMBER_FORMAT_SETTING",
    "PrecisionUnavailable",
]

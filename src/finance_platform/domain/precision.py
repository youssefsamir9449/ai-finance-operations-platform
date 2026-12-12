"""Monetary precision, resolved the way the pinned framework resolves it.

An amount is only comparable at the precision the ledger actually stores it at. Assuming two
decimals because most ISO currencies have two is how a three-decimal Company currency, or a Site
configured with a different number format, silently produces a false verification.

The resolution follows the pinned source exactly:

    frappe@fcf94125c523f1eecbd84f5fa4d59233a096b2b9:frappe/model/meta.py::get_field_precision
      1. an explicit DocField `precision` wins
      2. otherwise a Currency field takes `get_currency_precision()`
      3. otherwise `get_precision_from_currency_format(currency)`
    frappe@...:frappe/utils/data.py::get_currency_precision
      `frappe.db.get_default("currency_precision")`; None or "" means "not configured", and a
      configured 0 is a real precision, not a missing value
    frappe@...:frappe/defaults.py::get_global_default / frappe/database/database.py::get_default
      the global default comes from the DefaultValue table
    frappe@...:frappe/model/meta.py::get_precision_from_currency_format
      `System Settings.use_number_format_from_currency` selects the Currency's own `number_format`;
      otherwise, or when that format is empty, the global number format is used
    frappe@...:frappe/utils/number_format.py::NUMBER_FORMAT_MAP
      the closed table that maps a number-format string to its decimal precision

`Currency.smallest_currency_fraction_value` is **not** part of that resolution. The framework uses
it in a separate rounding path, so it is carried as supplementary metadata and never overrides a
resolved precision or invalidates a legitimate global override.

None of these settings is readable through standard Frappe REST: `DefaultValue` is a child table with
no standalone read permission, and `System Settings` grants its read permission to System Manager,
which the integration account must never hold. The configuration therefore arrives from a narrowly
scoped Site-side method (see `docs/integrations/erpnext-precision-extension.md`), and this module
recomputes the precision from the reported inputs and rejects any disagreement with what the Site
itself resolved.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Mapping, cast

#: frappe/utils/number_format.py::NUMBER_FORMAT_MAP at the pinned commit: format -> precision.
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

#: The Site-side method that reports the configuration. Not part of standard Frappe REST.
PRECISION_METHOD = "finance_platform.api.get_company_gl_precision"

#: The role the Site-side method requires. Never System Manager or Administrator.
PRECISION_ROLE = "Finance Precision Reader"

#: The GL Entry amount fields whose precision is resolved, and the DocField options that make them
#: Company-currency amounts. Both are pinned metadata (erpnext/accounts/doctype/gl_entry/gl_entry.json).
GL_ENTRY_AMOUNT_FIELDS: tuple[str, ...] = ("debit", "credit")
COMPANY_CURRENCY_OPTIONS = "Company:company:default_currency"

MAX_PRECISION = 9


class PrecisionUnavailable(Exception):
    """The accounting precision could not be established, so nothing can be verified."""


@dataclass(frozen=True)
class CurrencyPrecision:
    """The precision a Company's ledger stores amounts at, with where it came from."""

    currency: str
    decimals: int
    number_format: str
    source: str
    #: Which step of the framework's precedence produced this value.
    resolution: str = "number_format"

    def __post_init__(self) -> None:
        if not self.currency or len(self.currency) != 3:
            raise PrecisionUnavailable(f"{self.currency!r} is not a three-letter currency code")
        if self.decimals < 0 or self.decimals > MAX_PRECISION:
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
            "resolution": self.resolution,
            "source": self.source,
        }

    @classmethod
    def from_number_format(
        cls, currency: str, number_format: str, *, source: str
    ) -> "CurrencyPrecision":
        """Resolve from a number format alone. Used by tests and by the resolver's format step."""
        code = (currency or "").strip().upper()
        return cls(
            currency=code,
            decimals=_precision_of_format(number_format, code),
            number_format=number_format,
            source=source,
            resolution="number_format",
        )


def _precision_of_format(number_format: str, currency: str) -> int:
    try:
        return NUMBER_FORMAT_PRECISION[number_format]
    except KeyError:
        raise PrecisionUnavailable(
            f"the number format {number_format!r} configured for {currency or 'the Company'} is "
            "not one the pinned framework resolves to a precision"
        ) from None


@dataclass(frozen=True)
class PrecisionConfiguration:
    """What the Site reports about how it resolved the GL Entry Currency field's precision.

    Every field here is an input the platform re-derives the answer from, so a Site that reports a
    precision its own configuration does not produce is refused rather than believed.
    """

    company: str
    currency: str
    field_doctype: str
    field_name: str
    field_type: str
    field_options: str
    #: An explicit DocField `precision`, if the Site's metadata carries one.
    field_precision: int | None
    global_currency_precision_configured: bool
    global_currency_precision: int | None
    global_number_format: str
    use_number_format_from_currency: bool
    currency_number_format: str
    effective_precision: int
    effective_number_format: str
    smallest_currency_fraction_value: str | None
    source: str

    @classmethod
    def from_site_response(
        cls,
        message: Mapping[str, Any],
        *,
        company: str,
        currency: str,
        field_name: str = "debit",
    ) -> "PrecisionConfiguration":
        """Parse the Site-side method's response strictly, or refuse.

        A missing key, a value of the wrong type, a boolean where an integer belongs, a Company or
        currency other than the one asked for, or an unexpected envelope all fail closed. Nothing is
        defaulted, because a default here is a precision the platform invented.
        """
        field_name_expected = field_name
        if not isinstance(cast("object", message), Mapping):
            raise PrecisionUnavailable(
                "the precision endpoint did not return an object, so the configuration cannot be read"
            )
        reported_company = _required_text(message, "company")
        reported_currency = _required_text(message, "currency").upper()
        if reported_company != company:
            raise PrecisionUnavailable(
                f"the precision endpoint answered for {reported_company!r}, not {company!r}"
            )
        if reported_currency != currency.upper():
            raise PrecisionUnavailable(
                f"the precision endpoint answered for {reported_currency!r}, not {currency!r}"
            )

        field = message.get("field")
        if not isinstance(field, Mapping):
            raise PrecisionUnavailable("the precision endpoint returned no GL Entry field metadata")
        field = cast("Mapping[str, Any]", field)
        field_doctype = _required_text(field, "doctype")
        reported_field_name = _required_text(field, "fieldname")
        if field_doctype != "GL Entry":
            raise PrecisionUnavailable(
                f"the precision endpoint resolved {field_doctype}.{reported_field_name}, not a GL "
                "Entry field"
            )
        if reported_field_name != field_name_expected:
            raise PrecisionUnavailable(
                f"the precision endpoint answered for GL Entry.{reported_field_name} when GL Entry."
                f"{field_name_expected} was asked for"
            )
        field_type = _required_text(field, "fieldtype")
        if field_type != "Currency":
            raise PrecisionUnavailable(
                f"GL Entry.{reported_field_name} is reported as {field_type}, not a Currency field, "
                "so its "
                "precision does not describe an amount"
            )
        field_options = _required_text(field, "options")
        if field_options != COMPANY_CURRENCY_OPTIONS:
            raise PrecisionUnavailable(
                f"GL Entry.{reported_field_name} is reported with options {field_options!r} instead "
                "of "
                f"{COMPANY_CURRENCY_OPTIONS!r}, so it is not a Company-currency amount"
            )
        field_precision = _optional_int(field.get("precision"), "field.precision")

        override = message.get("global_currency_precision")
        if not isinstance(override, Mapping):
            raise PrecisionUnavailable(
                "the precision endpoint did not report whether a global currency precision is "
                "configured"
            )
        override = cast("Mapping[str, Any]", override)
        configured = override.get("configured")
        if not isinstance(configured, bool):
            raise PrecisionUnavailable(
                "the precision endpoint did not report `configured` as a boolean"
            )
        override_value = _optional_int(override.get("value"), "global_currency_precision.value")
        if configured and override_value is None:
            raise PrecisionUnavailable(
                "the precision endpoint says a global currency precision is configured but reports "
                "no value"
            )
        if not configured and override_value is not None:
            raise PrecisionUnavailable(
                "the precision endpoint reports a global currency precision value without saying it "
                "is configured"
            )

        use_currency_format = message.get(NUMBER_FORMAT_SETTING)
        if not isinstance(use_currency_format, bool):
            raise PrecisionUnavailable(
                f"the precision endpoint did not report {NUMBER_FORMAT_SETTING} as a boolean"
            )

        return cls(
            company=reported_company,
            currency=reported_currency,
            field_doctype=field_doctype,
            field_name=reported_field_name,
            field_type=field_type,
            field_options=field_options,
            field_precision=field_precision,
            global_currency_precision_configured=configured,
            global_currency_precision=override_value,
            global_number_format=str(message.get("global_number_format") or ""),
            use_number_format_from_currency=use_currency_format,
            currency_number_format=str(message.get("currency_number_format") or ""),
            effective_precision=_required_int(message, "effective_precision"),
            effective_number_format=str(message.get("effective_number_format") or ""),
            smallest_currency_fraction_value=_optional_text(
                message.get("smallest_currency_fraction_value")
            ),
            source=_required_text(message, "source"),
        )


def resolve(config: PrecisionConfiguration) -> CurrencyPrecision:
    """Apply the pinned precedence and check the Site's own answer against it."""
    if config.field_precision is not None:
        decimals = config.field_precision
        number_format = ""
        resolution = "docfield.precision"
    elif config.global_currency_precision_configured:
        if config.global_currency_precision is None:  # pragma: no cover - guarded on parse
            raise PrecisionUnavailable(
                "a global currency precision is configured but its value was not reported"
            )
        decimals = config.global_currency_precision
        number_format = ""
        resolution = "global.currency_precision"
    else:
        if config.use_number_format_from_currency and config.currency_number_format:
            number_format = config.currency_number_format
            resolution = "currency.number_format"
        elif config.global_number_format:
            number_format = config.global_number_format
            resolution = "global.number_format"
        else:
            raise PrecisionUnavailable(
                "no global currency precision is configured and no number format was reported, so "
                "the precision cannot be reproduced"
            )
        decimals = _precision_of_format(number_format, config.currency)
        if config.effective_number_format and config.effective_number_format != number_format:
            raise PrecisionUnavailable(
                f"the precision endpoint used the number format {config.effective_number_format!r} "
                f"but its own configuration resolves to {number_format!r}"
            )

    if decimals < 0 or decimals > MAX_PRECISION:
        raise PrecisionUnavailable(f"{decimals} is not a usable decimal precision")
    if config.effective_precision != decimals:
        raise PrecisionUnavailable(
            f"the Site resolved {config.effective_precision} decimals for "
            f"{config.field_doctype}.{config.field_name} but its own configuration resolves to "
            f"{decimals}; the platform will not choose between them"
        )
    return CurrencyPrecision(
        currency=config.currency,
        decimals=decimals,
        number_format=number_format,
        source=(
            f"erpnext:GL Entry.{config.field_name} via {config.source} "
            f"({resolution}, {config.currency})"
        ),
        resolution=resolution,
    )


def resolve_gl_entry_precision(
    debit: PrecisionConfiguration, credit: PrecisionConfiguration
) -> CurrencyPrecision:
    """Resolve both GL Entry amount fields and require them to agree.

    Each field is resolved from its own validated metadata. The two answers must then be the same
    precision: matching raw metadata does not prove matching effective precision, and silently
    applying one field's answer to the other would hide a Site where the two disagree.
    """
    if (debit.company, debit.currency) != (credit.company, credit.currency):
        raise PrecisionUnavailable(
            "the debit and credit configurations are for different Companies or currencies"
        )
    debit_precision = resolve(debit)
    credit_precision = resolve(credit)
    if debit_precision.decimals != credit_precision.decimals:
        raise PrecisionUnavailable(
            f"GL Entry.debit resolves to {debit_precision.decimals} decimals "
            f"({debit_precision.resolution}) but GL Entry.credit resolves to "
            f"{credit_precision.decimals} ({credit_precision.resolution}); the platform will not "
            "choose one for both"
        )
    return CurrencyPrecision(
        currency=debit_precision.currency,
        decimals=debit_precision.decimals,
        number_format=debit_precision.number_format,
        source=(
            f"{debit_precision.source} and {credit_precision.source} (both amount fields agree)"
        ),
        resolution=debit_precision.resolution,
    )


def _required_text(source: Mapping[str, Any], key: str) -> str:
    value = source.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PrecisionUnavailable(f"the precision endpoint did not report a usable {key!r}")
    return value.strip()


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise PrecisionUnavailable("the precision endpoint reported a boolean where text belongs")
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if not isinstance(value, str):
        raise PrecisionUnavailable("the precision endpoint reported a non-text metadata value")
    return value.strip() or None


def _required_int(source: Mapping[str, Any], key: str) -> int:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PrecisionUnavailable(f"the precision endpoint did not report {key!r} as an integer")
    return value


def _optional_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise PrecisionUnavailable(f"the precision endpoint reported {label} as not-an-integer")
    return value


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
    "COMPANY_CURRENCY_OPTIONS",
    "CurrencyPrecision",
    "GL_ENTRY_AMOUNT_FIELDS",
    "MAX_PRECISION",
    "NUMBER_FORMAT_PRECISION",
    "NUMBER_FORMAT_SETTING",
    "PRECISION_METHOD",
    "PRECISION_ROLE",
    "PrecisionConfiguration",
    "PrecisionUnavailable",
    "resolve",
    "resolve_gl_entry_precision",
]

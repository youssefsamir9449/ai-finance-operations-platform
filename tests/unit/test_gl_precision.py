"""Monetary precision comes from the Company, not from an assumption of two decimals.

The platform supports several customers, Sites and currencies. A Company whose currency has zero or
three decimals stores its amounts at that precision, and a verifier that quantizes at 0.01 would
either reject a correct posting or accept a wrong one. These tests pin the rule for each case, and
pin the refusal when the precision cannot be resolved.
"""

from decimal import Decimal

import pytest

from finance_platform.domain.gl import (
    UnsupportedTreatment,
    expected_gl,
    verify_gl,
)
from finance_platform.domain.precision import (
    CurrencyPrecision,
    PrecisionUnavailable,
)

COMPANY = "Acme Trading LLC"
VOUCHER = "PI-0001"

TWO = CurrencyPrecision.from_number_format("USD", "#,###.##", source="test:Currency/USD")
ZERO = CurrencyPrecision.from_number_format("JPY", "#,###", source="test:Currency/JPY")
THREE = CurrencyPrecision.from_number_format("KWD", "#,###.###", source="test:Currency/KWD")


def financial(*, net: str, tax: str, total: str) -> dict:
    return {
        "header": {
            "company": COMPANY,
            "supplier": "SUP-1",
            "bill_no": "INV-1",
            "currency": "USD",
            "conversion_rate": "1.000000",
            "credit_to": "Creditors - ATL",
            "project": "",
            "is_return": "0",
            "update_stock": "0",
        },
        "items": [
            {
                "expense_account": "Expenses - ATL",
                "amount": net,
                "cost_center": "Main - ATL",
                "project": "",
            }
        ],
        "taxes": [
            {
                "account_head": "VAT - ATL",
                "tax_amount": tax,
                "category": "Total",
                "add_deduct_tax": "Add",
                "cost_center": "",
            }
        ],
        "totals": {"net_total": net, "tax_total": tax, "grand_total": total},
    }


def row(account: str, *, debit: str = "0", credit: str = "0", **extra) -> dict:
    values = {
        "account": account,
        "debit": float(Decimal(debit)),
        "credit": float(Decimal(credit)),
        "party_type": "",
        "party": "",
        "cost_center": "",
        "project": "",
        "voucher_type": "Purchase Invoice",
        "voucher_no": VOUCHER,
        "company": COMPANY,
        "account_currency": "USD",
        "posting_date": "2026-12-01",
        "is_cancelled": 0,
    }
    values.update(extra)
    return values


def entries(*, credit: str, debit: str, tax: str, **extra) -> list[dict]:
    return [
        row("Creditors - ATL", credit=credit, party_type="Supplier", party="SUP-1", **extra),
        row("Expenses - ATL", debit=debit, cost_center="Main - ATL"),
        row("VAT - ATL", debit=tax),
    ]


def check(precision: CurrencyPrecision, entries_, *, net, tax, total):
    return verify_gl(
        entries_,
        expected_gl(financial(net=net, tax=tax, total=total), precision=precision),
        company=COMPANY,
        voucher_no=VOUCHER,
        precision=precision,
    )


# -- the policy itself ---------------------------------------------------------------------------
def test_the_number_format_decides_the_precision():
    assert TWO.decimals == 2 and TWO.minor_unit == Decimal("0.01")
    assert ZERO.decimals == 0 and ZERO.minor_unit == Decimal("1")
    assert THREE.decimals == 3 and THREE.minor_unit == Decimal("0.001")


def test_a_format_the_framework_does_not_resolve_is_refused():
    with pytest.raises(PrecisionUnavailable):
        CurrencyPrecision.from_number_format("USD", "#,##0.00", source="test")
    with pytest.raises(PrecisionUnavailable):
        CurrencyPrecision.from_number_format("", "#,###.##", source="test")


def test_the_expected_effect_requires_an_explicit_precision():
    with pytest.raises(TypeError):
        expected_gl(financial(net="100.00", tax="14.00", total="114.00"))  # type: ignore[call-arg]


def test_the_precision_is_reported_for_the_evidence():
    assert TWO.as_evidence() == {
        "currency": "USD",
        "decimals": 2,
        "minor_unit": "0.01",
        "number_format": "#,###.##",
        "source": "test:Currency/USD",
    }


# -- two decimals --------------------------------------------------------------------------------
def test_a_two_decimal_company_verifies_at_its_own_precision():
    result = check(
        TWO,
        entries(credit="114.00", debit="100.00", tax="14.00"),
        net="100.00",
        tax="14.00",
        total="114.00",
    )
    assert result.verified is True, result.reasons
    assert result.tolerance == "0.01"


def test_two_decimal_tolerance_is_exactly_one_minor_unit():
    passing = check(
        TWO,
        entries(credit="114.01", debit="100.01", tax="14.00"),
        net="100.00",
        tax="14.00",
        total="114.00",
    )
    assert passing.verified is True, passing.reasons
    failing = check(
        TWO,
        entries(credit="114.02", debit="100.02", tax="14.00"),
        net="100.00",
        tax="14.00",
        total="114.00",
    )
    assert failing.verified is False
    assert any("amount differs" in reason for reason in failing.reasons)


# -- zero decimals -------------------------------------------------------------------------------
def test_a_zero_decimal_company_verifies_without_decimals():
    result = check(
        ZERO,
        entries(credit="114", debit="100", tax="14"),
        net="100",
        tax="14",
        total="114",
    )
    assert result.verified is True, result.reasons
    assert result.tolerance == "1"


def test_zero_decimal_tolerance_is_one_unit_and_no_wider():
    passing = check(
        ZERO,
        entries(credit="115", debit="100", tax="15"),
        net="100",
        tax="14",
        total="114",
    )
    assert passing.verified is True, passing.reasons
    failing = check(
        ZERO,
        entries(credit="116", debit="100", tax="16"),
        net="100",
        tax="14",
        total="114",
    )
    assert failing.verified is False
    assert any("amount differs" in reason for reason in failing.reasons)


def test_a_zero_decimal_company_rejects_a_fractional_posting():
    result = check(
        ZERO,
        entries(credit="114.5", debit="100.5", tax="14"),
        net="100",
        tax="14",
        total="114",
    )
    assert result.verified is False
    assert any("more precision" in reason for reason in result.reasons)


# -- three decimals ------------------------------------------------------------------------------
def test_a_three_decimal_company_verifies_at_three_decimals():
    result = check(
        THREE,
        entries(credit="114.000", debit="100.000", tax="14.000"),
        net="100.000",
        tax="14.000",
        total="114.000",
    )
    assert result.verified is True, result.reasons
    assert result.tolerance == "0.001"


def test_three_decimal_tolerance_is_one_minor_unit():
    passing = check(
        THREE,
        entries(credit="114.001", debit="100.001", tax="14.000"),
        net="100.000",
        tax="14.000",
        total="114.000",
    )
    assert passing.verified is True, passing.reasons
    failing = check(
        THREE,
        entries(credit="114.002", debit="100.002", tax="14.000"),
        net="100.000",
        tax="14.000",
        total="114.000",
    )
    assert failing.verified is False


def test_a_two_decimal_assumption_would_have_rejected_a_three_decimal_posting():
    """The amount is correct at the Company's precision, and wrong only under a 2dp assumption."""
    entries_ = entries(credit="114.001", debit="100.000", tax="14.001")
    at_three = check(
        THREE, entries_, net="100.000", tax="14.001", total="114.001"
    )
    assert at_three.verified is True, at_three.reasons
    at_two = check(TWO, entries_, net="100.000", tax="14.001", total="114.001")
    assert at_two.verified is False


def test_each_row_is_rounded_at_the_configured_precision_then_merged():
    """ERPNext rounds each row at the Company precision before merging similar entries."""
    two_lines = [
        {"expense_account": "Expenses - ATL", "amount": "0.004", "cost_center": "Main - ATL"},
        {"expense_account": "Expenses - ATL", "amount": "0.004", "cost_center": "Main - ATL"},
    ]
    data = financial(net="0.008", tax="0", total="0.008")
    data["items"] = two_lines
    expense = [
        item
        for item in expected_gl(data, precision=THREE)
        if item.account == "Expenses - ATL"
    ][0]
    assert expense.amount == Decimal("0.008")



def test_approved_amounts_finer_than_the_company_precision_are_quantized():
    expected = expected_gl(
        financial(net="100.001", tax="14.00", total="114.001"), precision=TWO
    )
    for item in expected:
        assert item.amount == item.amount.quantize(Decimal("0.01"))
    # And a posting that carries those extra decimals is refused rather than rounded to fit.
    result = verify_gl(
        entries(credit="114.001", debit="100.001", tax="14.00"),
        expected,
        company=COMPANY,
        voucher_no=VOUCHER,
        precision=TWO,
    )
    assert result.verified is False
    assert any("more precision" in reason for reason in result.reasons)

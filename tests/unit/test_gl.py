"""The GL expected-effect contract.

A balanced journal is not a correct one. These tests compare ERPNext-shaped GL entries against the
postings the approved snapshot implies, and every mismatch is a failure even when debits equal
credits.
"""

from decimal import Decimal

import pytest

from finance_platform.domain.gl import (
    UnsupportedTreatment,
    expected_gl,
    verify_gl,
)
from finance_platform.domain.precision import CurrencyPrecision

#: The precision ERPNext stores this Company's amounts at, resolved the way the adapter resolves it.
PRECISION = CurrencyPrecision.from_number_format("USD", "#,###.##", source="test:Currency/USD")

COMPANY = "Acme Trading LLC"
VOUCHER = "PI-0001"


def financial(**overrides):
    values = {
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
                "amount": "100.00",
                "cost_center": "Main - ATL",
                "project": "",
            }
        ],
        "taxes": [
            {
                "account_head": "VAT - ATL",
                "tax_amount": "14.00",
                "category": "Total",
                "add_deduct_tax": "Add",
                "cost_center": "",
            }
        ],
        "totals": {"net_total": "100.00", "tax_total": "14.00", "grand_total": "114.00"},
    }
    values.update(overrides)
    return values


def entry(
    account: str,
    *,
    debit: str = "0.00",
    credit: str = "0.00",
    party_type: str = "",
    party: str = "",
    cost_center: str = "",
    project: str = "",
    is_cancelled: int = 0,
    **extra,
):
    row = {
        "account": account,
        "debit": float(Decimal(debit)),
        "credit": float(Decimal(credit)),
        "debit_in_account_currency": float(Decimal(debit)),
        "credit_in_account_currency": float(Decimal(credit)),
        "party_type": party_type,
        "party": party,
        "cost_center": cost_center,
        "project": project,
        "voucher_type": "Purchase Invoice",
        "voucher_no": VOUCHER,
        "company": COMPANY,
        "account_currency": "USD",
        "posting_date": "2026-12-01",
        "against": "Expenses - ATL",
        "is_cancelled": is_cancelled,
    }
    row.update(extra)
    return row


def correct_entries():
    return [
        entry("Creditors - ATL", credit="114.00", party_type="Supplier", party="SUP-1"),
        entry("Expenses - ATL", debit="100.00", cost_center="Main - ATL"),
        entry("VAT - ATL", debit="14.00"),
    ]


def verify(entries, **overrides):
    return verify_gl(
        entries,
        expected_gl(financial(**overrides), precision=PRECISION),
        company=COMPANY,
        voucher_no=VOUCHER,
        precision=PRECISION,
    )


# -- the expected effect -------------------------------------------------------------------------
def test_the_expected_effect_is_payable_credit_items_and_tax():
    expected = {item.key(): item for item in expected_gl(financial(), precision=PRECISION)}
    creditor = expected[("Creditors - ATL", "credit", "Supplier", "SUP-1", "", "")]
    assert creditor.amount == Decimal("114.00")
    expense = expected[("Expenses - ATL", "debit", "", "", "Main - ATL", "")]
    assert expense.amount == Decimal("100.00")
    tax = expected[("VAT - ATL", "debit", "", "", "", "")]
    assert tax.amount == Decimal("14.00")


def test_similar_rows_are_merged_the_way_erpnext_merges_them():
    two_lines = [
        {"expense_account": "Expenses - ATL", "amount": "60.00", "cost_center": "Main - ATL"},
        {"expense_account": "Expenses - ATL", "amount": "40.00", "cost_center": "Main - ATL"},
    ]
    expected = expected_gl(financial(items=two_lines), precision=PRECISION)
    debits = [item for item in expected if item.side == "debit" and item.account == "Expenses - ATL"]
    assert len(debits) == 1
    assert debits[0].amount == Decimal("100.00")


def test_the_conversion_rate_scales_the_base_amounts():
    expected = expected_gl(
        financial(header={**financial()["header"], "conversion_rate": "2.000000"}), precision=PRECISION
    )
    creditor = [item for item in expected if item.account == "Creditors - ATL"][0]
    assert creditor.amount == Decimal("228.00")


# -- passing cases -------------------------------------------------------------------------------
def test_the_correct_effect_passes():
    result = verify(correct_entries())
    assert result.verified is True, result.reasons


def test_a_documented_rounding_difference_within_tolerance_passes():
    entries = correct_entries()
    entries[0]["credit"] = 114.01  # one minor unit from independent FX rounding
    entries[1]["debit"] = 100.01
    result = verify(entries)
    assert result.verified is True, result.reasons


def test_an_unexpected_cancelled_entry_on_a_submitted_voucher_is_refused():
    """Cancelling a voucher cancels the document, so a cancelled row cannot belong to a submitted one.

    Source: erpnext@58f9eef4.../erpnext/accounts/general_ledger.py::make_reverse_gl_entries, which
    sets is_cancelled on the voucher's own entries as the document is cancelled. Dropping such a row
    would hide an integrity anomaly, so it is refused instead of filtered.
    """
    entries = correct_entries() + [
        entry("Expenses - ATL", debit="100.00", cost_center="Main - ATL", is_cancelled=1)
    ]
    result = verify(entries)
    assert result.verified is False
    assert any("cancelled" in reason for reason in result.reasons)


def test_a_valid_submitted_invoice_with_no_cancelled_entries_passes():
    assert verify(correct_entries()).verified is True


# -- balanced but wrong --------------------------------------------------------------------------
def test_a_balanced_journal_with_the_wrong_expense_account_fails():
    entries = correct_entries()
    entries[1]["account"] = "Other Expenses - ATL"
    result = verify(entries)
    assert result.verified is False
    assert any("missing posting" in reason for reason in result.reasons)
    assert any("unexpected posting" in reason for reason in result.reasons)


def test_a_balanced_journal_with_the_wrong_payable_account_fails():
    entries = correct_entries()
    entries[0]["account"] = "Other Creditors - ATL"
    assert verify(entries).verified is False


def test_a_balanced_journal_with_the_wrong_tax_account_fails():
    entries = correct_entries()
    entries[2]["account"] = "GST - ATL"
    assert verify(entries).verified is False


def test_a_balanced_journal_with_the_wrong_direction_fails():
    entries = correct_entries()
    entries[0] = entry("Creditors - ATL", debit="114.00", party_type="Supplier", party="SUP-1")
    entries[1] = entry("Expenses - ATL", credit="100.00", cost_center="Main - ATL")
    entries[2] = entry("VAT - ATL", credit="14.00")
    result = verify(entries)
    assert result.verified is False
    assert result.reasons


def test_a_balanced_journal_with_a_wrong_per_account_amount_fails():
    entries = correct_entries()
    entries[1]["debit"] = 101.00
    entries[2]["debit"] = 13.00
    result = verify(entries)
    assert result.verified is False
    assert any("amount differs" in reason for reason in result.reasons)


def test_a_missing_posting_fails():
    entries = correct_entries()[:-1]
    entries[0]["credit"] = 100.00
    entries[1]["debit"] = 100.00
    result = verify(entries)
    assert result.verified is False
    assert any("missing posting" in reason for reason in result.reasons)


def test_an_extra_posting_fails():
    entries = correct_entries() + [entry("Suspense - ATL", debit="1.00")]
    entries[0]["credit"] = 115.00
    result = verify(entries)
    assert result.verified is False
    assert any("unexpected posting" in reason for reason in result.reasons)


def test_a_duplicate_entry_fails():
    entries = correct_entries()
    duplicate = dict(entries[1])
    entries.append(duplicate)
    result = verify(entries)
    assert result.verified is False
    assert any("duplicates" in reason for reason in result.reasons)


def test_the_wrong_party_fails():
    entries = correct_entries()
    entries[0]["party"] = "SUP-2"
    assert verify(entries).verified is False


def test_a_missing_party_on_the_creditor_line_fails():
    entries = correct_entries()
    entries[0]["party"] = ""
    entries[0]["party_type"] = ""
    assert verify(entries).verified is False


def test_the_wrong_company_fails():
    entries = correct_entries()
    entries[0]["company"] = "Acme Foods LLC"
    assert verify(entries).verified is False


def test_the_wrong_cost_centre_fails():
    entries = correct_entries()
    entries[1]["cost_center"] = "Other - ATL"
    assert verify(entries).verified is False


def test_the_wrong_project_fails():
    entries = correct_entries()
    entries[1]["project"] = "PRJ-9"
    assert verify(entries).verified is False


def test_an_entry_for_another_voucher_fails():
    entries = correct_entries()
    entries[1]["voucher_no"] = "PI-0002"
    assert verify(entries).verified is False


def test_an_entry_against_another_document_type_fails():
    entries = correct_entries()
    entries[1]["against_voucher_type"] = "Journal Entry"
    assert verify(entries).verified is False


def test_an_entry_with_both_debit_and_credit_fails():
    entries = correct_entries()
    entries[1]["credit"] = 1.0
    assert verify(entries).verified is False


def test_an_unbalanced_journal_fails():
    entries = correct_entries()
    entries[0]["credit"] = 113.00
    result = verify(entries)
    assert result.verified is False


def test_no_entries_at_all_fails():
    result = verify([])
    assert result.verified is False
    assert result.reasons


def test_an_unmodelled_field_on_an_entry_fails_closed():
    entries = correct_entries()
    entries[1]["cost_center_dimension_override"] = "X"
    result = verify(entries)
    assert result.verified is False
    assert any("does not model" in reason for reason in result.reasons)


# -- unsupported treatments fail closed ----------------------------------------------------------
@pytest.mark.parametrize(
    "overrides",
    [
        {"header": {**financial()["header"], "is_return": "1"}},
        {"header": {**financial()["header"], "update_stock": "1"}},
        {"header": {**financial()["header"], "credit_to": ""}},
        {"header": {**financial()["header"], "apply_tds": "1"}},
        {"taxes": [{**financial()["taxes"][0], "category": "Valuation"}]},
        {"taxes": [{**financial()["taxes"][0], "add_deduct_tax": "Transfer"}]},
        {"taxes": [{**financial()["taxes"][0], "account_head": ""}]},
        {"totals": {"net_total": "100.00", "tax_total": "14.00", "grand_total": "115.00"}},
        {"items": [{"expense_account": "", "amount": "100.00"}]},
    ],
)
def test_an_unsupported_treatment_is_refused(overrides):
    with pytest.raises(UnsupportedTreatment):
        expected_gl(financial(**overrides), precision=PRECISION)


def test_a_tax_row_whose_total_does_not_match_the_declared_tax_is_refused():
    with pytest.raises(UnsupportedTreatment):
        expected_gl(
            financial(
                taxes=[{**financial()["taxes"][0], "tax_amount": "10.00"}],
            ),
            precision=PRECISION,
        )

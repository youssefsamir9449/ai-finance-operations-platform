from datetime import date
from decimal import Decimal

from finance_platform.domain.finance_processes.ap_invoice import (
    InvoiceLine,
    SupplierInvoicePayload,
)
from finance_platform.domain.policies import (
    RuleOutcome,
    ValidationContext,
    ValidationPolicy,
    validate_supplier_invoice,
)


def line(**overrides) -> InvoiceLine:
    values = dict(
        description="Consulting hours",
        quantity=Decimal("10"),
        unit_price=Decimal("10.00"),
        net_amount=Decimal("100.00"),
        tax_rate=Decimal("14"),
        tax_amount=Decimal("14.00"),
        expense_account="Expenses - ATL",
    )
    values.update(overrides)
    return InvoiceLine(**values)


def payload(**overrides) -> SupplierInvoicePayload:
    values = dict(
        customer_id="cust-a",
        legal_entity="ATL",
        company="Acme Trading LLC",
        site="acme.frappe.test",
        supplier_ref="SUP-1",
        supplier_invoice_number="INV-1",
        invoice_date=date(2026, 12, 1),
        currency="USD",
        lines=(line(),),
        net_total=Decimal("100.00"),
        tax_total=Decimal("14.00"),
        grand_total=Decimal("114.00"),
        document_sha256="a" * 64,
    )
    values.update(overrides)
    return SupplierInvoicePayload(**values)


def context(**overrides) -> ValidationContext:
    values = dict(
        known_supplier_refs=frozenset({"SUP-1"}),
        existing_invoice_numbers=frozenset(),
        company_currency="USD",
    )
    values.update(overrides)
    return ValidationContext(**values)


def test_a_clean_invoice_passes():
    report = validate_supplier_invoice(payload(), context())
    assert report.passed, [r.detail for r in report.failures]


def test_line_arithmetic_failure():
    broken = payload(lines=(line(net_amount=Decimal("99.00")),), net_total=Decimal("99.00"))
    report = validate_supplier_invoice(broken, context())
    assert report.outcome_of("line_arithmetic") is RuleOutcome.FAIL
    assert not report.passed


def test_tax_mismatch_is_a_failure():
    broken = payload(lines=(line(tax_amount=Decimal("5.00")),))
    report = validate_supplier_invoice(broken, context())
    assert report.outcome_of("tax_recomputation") is RuleOutcome.FAIL


def test_grand_total_must_equal_net_plus_tax():
    broken = payload(grand_total=Decimal("120.00"))
    report = validate_supplier_invoice(broken, context())
    assert report.outcome_of("grand_total") is RuleOutcome.FAIL


def test_duplicate_supplier_invoice_is_refused():
    report = validate_supplier_invoice(
        payload(), context(existing_invoice_numbers=frozenset({"INV-1"}))
    )
    assert report.outcome_of("duplicate_invoice") is RuleOutcome.FAIL


def test_unknown_supplier_is_refused():
    report = validate_supplier_invoice(payload(), context(known_supplier_refs=frozenset({"SUP-9"})))
    assert report.outcome_of("supplier_known") is RuleOutcome.FAIL


def test_currency_must_match_the_company():
    report = validate_supplier_invoice(payload(), context(company_currency="EUR"))
    assert report.outcome_of("currency_consistency") is RuleOutcome.FAIL


def test_closed_period_is_refused():
    report = validate_supplier_invoice(payload(), context(closed_periods=frozenset({"2026-12"})))
    assert report.outcome_of("period_open") is RuleOutcome.FAIL


def test_purchase_order_tolerance():
    over = payload(purchase_order_ref="PO-1", grand_total=Decimal("114.00"))
    report = validate_supplier_invoice(
        over, context(purchase_order_total=Decimal("100.00"))
    )
    assert report.outcome_of("po_tolerance") is RuleOutcome.FAIL

    within = validate_supplier_invoice(
        payload(purchase_order_ref="PO-1", grand_total=Decimal("101.00"), net_total=Decimal("88.60"), tax_total=Decimal("12.40")),
        context(purchase_order_total=Decimal("100.00")),
    )
    assert within.outcome_of("po_tolerance") is RuleOutcome.PASS


def test_approval_threshold_is_a_warning_not_a_failure():
    report = validate_supplier_invoice(
        payload(), context(), ValidationPolicy(approval_threshold=Decimal("50"))
    )
    assert report.outcome_of("approval_threshold") is RuleOutcome.WARN
    assert report.passed


def test_validation_is_deterministic():
    first = validate_supplier_invoice(payload(), context())
    second = validate_supplier_invoice(payload(), context())
    assert [r.outcome for r in first.results] == [r.outcome for r in second.results]

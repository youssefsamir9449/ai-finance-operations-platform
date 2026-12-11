"""The approval binds the whole financial identity, not a subset of the document."""

from datetime import date
from decimal import Decimal

from finance_platform.domain.finance_processes.ap_invoice import (
    InvoiceLine,
    SupplierInvoicePayload,
    approval_subject,
    draft_matches_approval,
)
from finance_platform.domain.ids import payload_hash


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
        lines=(
            InvoiceLine(
                description="Consulting hours",
                quantity=Decimal("10"),
                unit_price=Decimal("10.00"),
                net_amount=Decimal("100.00"),
                tax_rate=Decimal("14"),
                tax_amount=Decimal("14.00"),
                expense_account="Expenses - ATL",
                cost_center="Main - ATL",
            ),
        ),
        net_total=Decimal("100.00"),
        tax_total=Decimal("14.00"),
        grand_total=Decimal("114.00"),
        tax_account="VAT - ATL",
        document_sha256="a" * 64,
    )
    values.update(overrides)
    return SupplierInvoicePayload(**values)


def subject_hash(**overrides) -> str:
    return payload_hash(approval_subject(payload(**overrides), process_id="proc-1"))


def test_the_snapshot_carries_identity_and_every_material_field():
    snapshot = approval_subject(payload(), process_id="proc-1")
    for key in (
        "customer_id",
        "site",
        "legal_entity",
        "company",
        "doctype",
        "supplier_invoice_number",
        "currency",
        "grand_total",
        "items",
        "taxes",
        "process_id",
    ):
        assert key in snapshot
    assert snapshot["items"][0]["cost_center"] == "Main - ATL"
    assert snapshot["taxes"][0]["account_head"] == "VAT - ATL"


def test_changing_a_cost_centre_changes_the_hash():
    assert subject_hash() != subject_hash(
        lines=(
            InvoiceLine(
                description="Consulting hours",
                quantity=Decimal("10"),
                unit_price=Decimal("10.00"),
                net_amount=Decimal("100.00"),
                tax_rate=Decimal("14"),
                tax_amount=Decimal("14.00"),
                expense_account="Expenses - ATL",
                cost_center="Other - ATL",
            ),
        )
    )


def test_changing_an_expense_account_changes_the_hash():
    assert subject_hash() != subject_hash(
        lines=(
            InvoiceLine(
                description="Consulting hours",
                quantity=Decimal("10"),
                unit_price=Decimal("10.00"),
                net_amount=Decimal("100.00"),
                tax_rate=Decimal("14"),
                tax_amount=Decimal("14.00"),
                expense_account="Other Expenses - ATL",
                cost_center="Main - ATL",
            ),
        )
    )


def test_changing_the_tax_account_changes_the_hash():
    assert subject_hash() != subject_hash(tax_account="GST - ATL")


def test_changing_the_company_or_entity_changes_the_hash():
    assert subject_hash() != subject_hash(company="Acme Foods LLC")
    assert subject_hash() != subject_hash(legal_entity="AFL")


def test_the_process_identity_is_part_of_the_subject():
    a = payload_hash(approval_subject(payload(), process_id="proc-1"))
    b = payload_hash(approval_subject(payload(), process_id="proc-2"))
    assert a != b


def test_a_draft_that_differs_in_a_material_field_does_not_match():
    document = payload().to_erpnext_document()
    document["name"] = "PI-1"
    document["docstatus"] = 0
    document["grand_total"] = 114.0
    ok, _ = draft_matches_approval(payload(), document)
    assert ok is True

    document["items"][0]["cost_center"] = "Other - ATL"
    ok, detail = draft_matches_approval(payload(), document)
    assert ok is False
    assert "item" in detail


def test_a_draft_with_a_different_amount_does_not_match():
    document = payload().to_erpnext_document()
    document["grand_total"] = 999.0
    ok, detail = draft_matches_approval(payload(), document)
    assert ok is False
    assert "grand_total" in detail

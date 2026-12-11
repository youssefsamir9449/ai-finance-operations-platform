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
    tenant = snapshot["tenant"]
    process = snapshot["process"]
    financial = snapshot["financial"]
    assert tenant["customer_id"] == "cust-a"
    assert tenant["site"] == "acme.frappe.test"
    assert tenant["legal_entity"] == "ATL"
    assert tenant["company"] == "Acme Trading LLC"
    assert process["process_id"] == "proc-1"
    assert process["doctype"] == "Purchase Invoice"
    assert financial["header"]["bill_no"] == "INV-1"
    assert financial["header"]["currency"] == "USD"
    assert financial["totals"]["grand_total"] == "114.00"
    assert financial["items"][0]["cost_center"] == "Main - ATL"
    assert financial["taxes"][0]["account_head"] == "VAT - ATL"
    assert snapshot["schema"] == "approval-snapshot/3"


def test_the_envelope_binds_tenant_and_process_identity():
    snapshot = approval_subject(payload(), process_id="proc-1", workflow_id="wf-1")
    assert snapshot["tenant"]["customer_id"] == "cust-a"
    assert snapshot["process"]["workflow_id"] == "wf-1"
    other = approval_subject(payload(), process_id="proc-1", workflow_id="wf-2")
    assert payload_hash(snapshot) != payload_hash(other)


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


def test_changing_the_posting_date_changes_the_hash():
    assert subject_hash() != subject_hash(posting_date=date(2026, 12, 2))


def test_changing_the_conversion_rate_changes_the_hash():
    assert subject_hash() != subject_hash(conversion_rate=Decimal("1.25"))


def test_changing_the_payable_account_changes_the_hash():
    assert subject_hash() != subject_hash(payable_account="Other Creditors - ATL")


def test_changing_the_project_on_a_line_changes_the_hash():
    from decimal import Decimal as D

    assert subject_hash() != subject_hash(
        lines=(
            InvoiceLine(
                description="Consulting hours",
                quantity=D("10"),
                unit_price=D("10.00"),
                net_amount=D("100.00"),
                tax_rate=D("14"),
                tax_amount=D("14.00"),
                expense_account="Expenses - ATL",
                cost_center="Main - ATL",
                project="PRJ-1",
            ),
        )
    )


def test_an_accounting_setting_the_payload_cannot_express_is_refused():
    document = payload().to_erpnext_document()
    document["is_return"] = 1
    ok, detail = draft_matches_approval(payload(), document)
    assert ok is False
    assert "is_return" in detail


def test_an_unmodelled_tax_treatment_is_refused():
    document = payload().to_erpnext_document()
    document["taxes"][0]["charge_type"] = "Actual"
    ok, detail = draft_matches_approval(payload(), document)
    assert ok is False
    assert "charge_type" in detail


def test_a_deferred_expense_line_is_refused():
    document = payload().to_erpnext_document()
    document["items"][0]["enable_deferred_expense"] = 1
    ok, detail = draft_matches_approval(payload(), document)
    assert ok is False
    assert "deferred" in detail

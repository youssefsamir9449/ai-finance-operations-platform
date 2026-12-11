"""The typed boundary between extraction and finance fields."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from finance_platform.domain.finance_processes.ap_invoice import ExtractedDocument
from finance_platform.domain.finance_processes.extraction import (
    ExtractionConflict,
    ExtractionIncomplete,
    UnsupportedLineData,
    apply_human_correction,
    normalise_extraction,
)
from finance_platform.security.context import ActorKind, Permission
from finance_platform.security.identity import PrincipalClaims

DECLARED = {
    "supplier_ref": "SUP-1",
    "supplier_invoice_number": "INV-1",
    "invoice_date": "2026-12-01",
    "currency": "USD",
    "net_total": "100.00",
    "tax_total": "14.00",
    "grand_total": "114.00",
}

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)

#: The one line layout the reader supports, plus the labelled header fields and totals.
DOCUMENT_TEXT = (
    "Supplier: SUP-1\n"
    "Invoice Number: INV-1\n"
    "Invoice Date: 2026-12-01\n"
    "Currency: USD\n"
    "Description | Qty | Unit price | Net amount | Tax rate | Tax amount\n"
    "Consulting hours | 10 | 10.00 | 100.00 | 14 | 14.00\n"
    "Net total 100.00\n"
    "Tax 14.00\n"
    "Total 114.00\n"
)


def extracted(text: str = DOCUMENT_TEXT) -> ExtractedDocument:
    return ExtractedDocument(
        source_sha256="a" * 64,
        filename="inv.pdf",
        text=text,
        page_count=1,
        engine="docling",
        engine_version="test",
    )


def normalise(text: str = DOCUMENT_TEXT, declared: dict[str, str] | None = None):
    return normalise_extraction(
        extracted(text),
        declared=declared if declared is not None else DECLARED,
        process_id="proc-1",
        customer_id="cust-a",
    )


def correcting_claims(**overrides) -> PrincipalClaims:
    values = dict(
        principal_id="youssef",
        kind=ActorKind.HUMAN_APPROVER,
        permissions=frozenset({Permission.CORRECT_EXTRACTION}),
        customer_ids=frozenset({"cust-a"}),
        legal_entities=frozenset({"ATL"}),
        authenticated_at=NOW,
        expires_at=datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
        method="test-identity",
        session_ref="session-1",
    )
    values.update(overrides)
    return PrincipalClaims(**values)


def correct(normalised, *, field="grand_total", value="114.50", claims=None, **kwargs):
    return apply_human_correction(
        normalised,
        field=field,
        value=value,
        claims=claims or correcting_claims(),
        reason=kwargs.pop("reason", "supplier issued a credit"),
        customer_id=kwargs.pop("customer_id", "cust-a"),
        site=kwargs.pop("site", "acme.frappe.test"),
        process_id=kwargs.pop("process_id", "proc-1"),
        **kwargs,
    )


def test_fields_present_in_the_document_are_corroborated():
    normalised = normalise()
    assert normalised.complete is True
    assert normalised.minimum_confidence == 1.0
    assert normalised.grand_total == Decimal("114.00")
    assert normalised.source_sha256 == "a" * 64
    assert normalised.engine_version == "test"
    assert normalised.process_id == "proc-1"


def test_a_missing_required_field_stops_the_flow():
    text = DOCUMENT_TEXT.replace("Invoice Number: INV-1\n", "")
    with pytest.raises(ExtractionIncomplete) as exc:
        normalise(text)
    assert "supplier_invoice_number" in str(exc.value)


def test_a_value_the_document_contradicts_is_a_conflict():
    declared = dict(DECLARED)
    declared["grand_total"] = "999.00"
    with pytest.raises(ExtractionConflict):
        normalise(declared=declared)


def test_a_value_the_document_does_not_mention_is_not_trusted():
    declared = dict(DECLARED)
    declared["supplier_ref"] = "SUP-OTHER"
    with pytest.raises((ExtractionIncomplete, ExtractionConflict)):
        normalise(declared=declared)


def test_formatting_differences_do_not_break_corroboration():
    text = (
        "SUPPLIER :  SUP-1\n"
        "INVOICE NO: INV-1\n"
        "INVOICE DATE: 2026-12-01\n"
        "CURRENCY: USD\n"
        "Description | Qty | Unit price | Net amount | Tax rate | Tax amount\n"
        "Consulting hours | 100 | 10.00 | 1,000.00 | 14 | 140.00\n"
        "NET TOTAL 1,000.00\n"
        "TAX 140.00\n"
        "TOTAL 1,140.00\n"
    )
    declared = dict(DECLARED, net_total="1000.00", tax_total="140.00", grand_total="1140.00")
    normalised = normalise(text, declared=declared)
    assert normalised.complete is True
    assert normalised.grand_total == Decimal("1140.00")


def test_the_result_records_per_field_evidence():
    normalised = normalise()
    fields = {f.field: f for f in normalised.fields}
    assert fields["currency"].corroborated is True
    assert fields["currency"].confidence == 1.0


# -- the document is the authority ---------------------------------------------------------------
def test_the_document_value_is_used_rather_than_the_claim():
    normalised = normalise()
    assert normalised.grand_total == Decimal("114.00")
    assert normalised.supplier_invoice_number == "INV-1"
    assert normalised.invoice_date == "2026-12-01"


def test_an_extracted_invoice_number_that_differs_from_the_claim_is_a_conflict():
    declared = dict(DECLARED, supplier_invoice_number="INV-9")
    with pytest.raises(ExtractionConflict):
        normalise(declared=declared)


def test_an_extracted_date_that_differs_from_the_claim_is_a_conflict():
    declared = dict(DECLARED, invoice_date="2026-11-30")
    with pytest.raises(ExtractionConflict):
        normalise(declared=declared)


def test_an_extracted_currency_that_differs_from_the_claim_is_a_conflict():
    declared = dict(DECLARED, currency="EUR")
    with pytest.raises(ExtractionConflict):
        normalise(declared=declared)


def test_an_extracted_supplier_that_differs_from_the_claim_is_a_conflict():
    declared = dict(DECLARED, supplier_ref="SUP-9")
    with pytest.raises(ExtractionConflict):
        normalise(declared=declared)


def test_two_different_values_for_the_same_field_are_refused():
    text = DOCUMENT_TEXT.replace("Total 114.00\n", "Total 114.00\nTotal 115.00\n")
    with pytest.raises(ExtractionIncomplete):
        normalise(text)


def test_a_source_hash_mismatch_is_refused():
    with pytest.raises(ExtractionIncomplete):
        normalise_extraction(extracted(), declared=DECLARED, expected_sha256="b" * 64)


def test_evidence_records_where_each_value_came_from():
    normalised = normalise()
    fields = {field.field: field for field in normalised.fields}
    assert fields["grand_total"].origin == "document"
    assert "114.00" in fields["grand_total"].source_excerpt
    assert fields["grand_total"].confidence == 1.0


# -- lines come from a bounded labelled parser, never from a matching total ----------------------
def test_the_lines_are_read_with_evidence_per_field():
    normalised = normalise()
    assert len(normalised.lines) == 1
    line = normalised.lines[0]
    assert line.description == "Consulting hours"
    assert line.quantity == Decimal("10")
    assert line.unit_price == Decimal("10.00")
    assert line.net_amount == Decimal("100.00")
    assert line.tax_rate == Decimal("14")
    assert line.tax_amount == Decimal("14.00")
    assert {item.field for item in line.evidence} == {
        "lines[0].description",
        "lines[0].quantity",
        "lines[0].unit_price",
        "lines[0].net_amount",
        "lines[0].tax_rate",
        "lines[0].tax_amount",
    }
    assert all(item.origin == "document" for item in line.evidence)


def test_a_document_without_a_supported_line_table_is_refused():
    text = (
        "Supplier: SUP-1\n"
        "Invoice Number: INV-1\n"
        "Invoice Date: 2026-12-01\n"
        "Currency: USD\n"
        "Net total 100.00\n"
        "Tax 14.00\n"
        "Total 114.00\n"
    )
    with pytest.raises(UnsupportedLineData):
        normalise(text)


def test_a_line_that_does_not_compute_is_refused():
    text = DOCUMENT_TEXT.replace(
        "Consulting hours | 10 | 10.00 | 100.00 | 14 | 14.00",
        "Consulting hours | 10 | 10.00 | 105.00 | 14 | 14.00",
    ).replace("Net total 100.00", "Net total 105.00").replace("Total 114.00", "Total 119.00")
    with pytest.raises(ExtractionConflict):
        normalise(text)


def test_lines_that_do_not_add_up_to_the_stated_total_are_refused():
    text = DOCUMENT_TEXT.replace("Net total 100.00", "Net total 90.00").replace(
        "Total 114.00", "Total 104.00"
    )
    with pytest.raises(ExtractionConflict):
        normalise(text)


def test_a_claim_the_document_does_not_establish_is_never_promoted():
    """A value only present in unlabelled text is not an accounting fact."""
    text = DOCUMENT_TEXT.replace("Invoice Date: 2026-12-01\n", "Reference 2026-12-01\n")
    with pytest.raises(ExtractionIncomplete):
        normalise(text)


# -- human corrections ---------------------------------------------------------------------------
def test_a_human_correction_is_attributable_and_changes_the_value():
    normalised = normalise()
    corrected = correct(normalised)
    assert corrected.grand_total == Decimal("114.50")
    assert corrected.corrections
    evidence = {field.field: field for field in corrected.fields}["grand_total"]
    assert evidence.origin == "human:youssef"
    assert "supplier issued a credit" in evidence.source_excerpt


def test_a_correction_is_bound_to_the_document_customer_and_process():
    normalised = normalise()
    correction = correct(normalised).corrections[0]
    assert correction.document_sha256 == normalised.source_sha256
    assert correction.customer_id == "cust-a"
    assert correction.process_id == "proc-1"
    assert correction.site == "acme.frappe.test"
    assert correction.principal_id == "youssef"
    assert correction.principal_method == "test-identity"
    assert correction.previous_value == "114.00"
    assert correction.new_value == "114.50"
    assert correction.reason == "supplier issued a credit"
    assert correction.authorization["document_sha256"] == normalised.source_sha256


def test_a_correction_without_a_person_or_reason_is_refused():
    normalised = normalise()
    with pytest.raises(ExtractionIncomplete):
        correct(normalised, claims=correcting_claims(principal_id=""))
    with pytest.raises(ExtractionIncomplete):
        correct(normalised, reason="")


def test_a_correction_requires_a_verified_principal_not_a_supplied_name():
    normalised = normalise()
    with pytest.raises(ExtractionIncomplete):
        correct(normalised, claims=correcting_claims(method=""))
    with pytest.raises(ExtractionIncomplete):
        correct(normalised, claims=correcting_claims(authenticated_at=None))
    with pytest.raises(ExtractionIncomplete):
        correct(
            normalised,
            claims=correcting_claims(permissions=frozenset({Permission.APPROVE_TRANSACTION})),
        )
    with pytest.raises(ExtractionIncomplete):
        correct(normalised, claims=correcting_claims(kind=ActorKind.CLIENT_FINANCE_AGENT))


def test_a_correction_cannot_be_replayed_onto_another_process_or_customer():
    normalised = normalise()
    with pytest.raises(ExtractionIncomplete):
        correct(normalised, process_id="proc-2")
    with pytest.raises(ExtractionIncomplete):
        correct(normalised, customer_id="cust-b")
    with pytest.raises(ExtractionIncomplete):
        correct(normalised, site="")


def test_an_unsupported_field_cannot_be_corrected():
    normalised = normalise()
    with pytest.raises(ExtractionIncomplete):
        correct(normalised, field="tax_rate", value="1")

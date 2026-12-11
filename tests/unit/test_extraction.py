"""The typed boundary between extraction and finance fields."""

import pytest

from finance_platform.domain.finance_processes.ap_invoice import ExtractedDocument
from finance_platform.domain.finance_processes.extraction import (
    ExtractionConflict,
    ExtractionIncomplete,
    apply_human_correction,
    normalise_extraction,
)

DECLARED = {
    "supplier_ref": "SUP-1",
    "supplier_invoice_number": "INV-1",
    "invoice_date": "2026-12-01",
    "currency": "USD",
    "net_total": "100.00",
    "tax_total": "14.00",
    "grand_total": "114.00",
}


def extracted(
    text: str = "Invoice INV-1 from SUP-1 dated 2026-12-01 net 100.00 tax 14.00 total 114.00 USD",
) -> ExtractedDocument:
    return ExtractedDocument(
        source_sha256="a" * 64,
        filename="inv.pdf",
        text=text,
        page_count=1,
        engine="docling",
        engine_version="test",
    )


def test_fields_present_in_the_document_are_corroborated():
    normalised = normalise_extraction(extracted(), declared=DECLARED)
    assert normalised.complete is True
    assert normalised.minimum_confidence == 1.0
    assert normalised.grand_total == __import__("decimal").Decimal("114.00")
    assert normalised.source_sha256 == "a" * 64
    assert normalised.engine_version == "test"


def test_a_missing_required_field_stops_the_flow():
    text = "Invoice from SUP-1 dated 2026-12-01 net 100.00 tax 14.00 total 114.00 USD"
    with pytest.raises(ExtractionIncomplete) as exc:
        normalise_extraction(extracted(text), declared=DECLARED)
    assert "supplier_invoice_number" in str(exc.value)


def test_a_value_the_document_contradicts_is_a_conflict():
    declared = dict(DECLARED)
    declared["grand_total"] = "999.00"
    with pytest.raises(ExtractionConflict):
        normalise_extraction(extracted(), declared=declared)


def test_a_value_the_document_does_not_mention_is_not_trusted():
    declared = dict(DECLARED)
    declared["supplier_ref"] = "SUP-OTHER"
    with pytest.raises((ExtractionIncomplete, ExtractionConflict)):
        normalise_extraction(extracted(), declared=declared)


def test_formatting_differences_do_not_break_corroboration():
    text = "INVOICE INV-1, SUP-1, 2026-12-01, NET 100.00, TAX 14.00, TOTAL 1,000.00 USD"
    declared = dict(DECLARED)
    declared["grand_total"] = "1000.00"
    normalised = normalise_extraction(extracted(text), declared=declared)
    assert normalised.complete is True


def test_the_result_records_per_field_evidence():
    normalised = normalise_extraction(extracted(), declared=DECLARED)
    fields = {f.field: f for f in normalised.fields}
    assert fields["currency"].corroborated is True
    assert fields["currency"].confidence == 1.0


# -- the document is the authority ---------------------------------------------------------------
def test_the_document_value_is_used_rather_than_the_claim():
    normalised = normalise_extraction(extracted(), declared=DECLARED)
    assert normalised.grand_total == __import__("decimal").Decimal("114.00")
    assert normalised.supplier_invoice_number == "INV-1"
    assert normalised.invoice_date == "2026-12-01"


def test_an_extracted_invoice_number_that_differs_from_the_claim_is_a_conflict():
    declared = dict(DECLARED, supplier_invoice_number="INV-9")
    with pytest.raises(ExtractionConflict):
        normalise_extraction(extracted(), declared=declared)


def test_an_extracted_date_that_differs_from_the_claim_is_a_conflict():
    declared = dict(DECLARED, invoice_date="2026-11-30")
    with pytest.raises(ExtractionConflict):
        normalise_extraction(extracted(), declared=declared)


def test_an_extracted_currency_that_differs_from_the_claim_is_a_conflict():
    declared = dict(DECLARED, currency="EUR")
    with pytest.raises(ExtractionConflict):
        normalise_extraction(extracted(), declared=declared)


def test_an_extracted_supplier_that_differs_from_the_claim_is_a_conflict():
    declared = dict(DECLARED, supplier_ref="SUP-9")
    with pytest.raises(ExtractionConflict):
        normalise_extraction(extracted(), declared=declared)


def test_two_different_values_for_the_same_field_are_refused():
    text = "Invoice INV-1 total 114.00 USD\nInvoice INV-2 total 114.00 USD"
    with pytest.raises(ExtractionIncomplete):
        normalise_extraction(extracted(text), declared=DECLARED)


def test_a_source_hash_mismatch_is_refused():
    with pytest.raises(ExtractionIncomplete):
        normalise_extraction(extracted(), declared=DECLARED, expected_sha256="b" * 64)


def test_evidence_records_where_each_value_came_from():
    normalised = normalise_extraction(extracted(), declared=DECLARED)
    fields = {field.field: field for field in normalised.fields}
    assert fields["grand_total"].origin == "document"
    assert "114.00" in fields["grand_total"].source_excerpt
    assert fields["grand_total"].confidence == 1.0


def test_a_human_correction_is_attributable_and_changes_the_value():
    declared = dict(DECLARED, grand_total="999.00")
    try:
        normalised = normalise_extraction(extracted(), declared=declared)
    except ExtractionConflict:
        normalised = normalise_extraction(extracted(), declared=DECLARED)
    corrected = apply_human_correction(
        normalised,
        field="grand_total",
        value="114.50",
        principal="youssef",
        reason="supplier issued a credit for 0.50",
    )
    assert corrected.grand_total == __import__("decimal").Decimal("114.50")
    assert corrected.corrections
    evidence = {field.field: field for field in corrected.fields}["grand_total"]
    assert evidence.origin == "human:youssef"
    assert "supplier issued a credit" in evidence.source_excerpt


def test_a_correction_without_a_person_or_reason_is_refused():
    normalised = normalise_extraction(extracted(), declared=DECLARED)
    with pytest.raises(ExtractionIncomplete):
        apply_human_correction(normalised, field="grand_total", value="1.00", principal="", reason="x")
    with pytest.raises(ExtractionIncomplete):
        apply_human_correction(normalised, field="grand_total", value="1.00", principal="youssef", reason="")


def test_an_unsupported_field_cannot_be_corrected():
    normalised = normalise_extraction(extracted(), declared=DECLARED)
    with pytest.raises(ExtractionIncomplete):
        apply_human_correction(normalised, field="tax_rate", value="1", principal="y", reason="r")

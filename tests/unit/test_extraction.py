"""The typed boundary between extraction and finance fields."""

import pytest

from finance_platform.domain.finance_processes.ap_invoice import ExtractedDocument
from finance_platform.domain.finance_processes.extraction import (
    ExtractionIncomplete,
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


def test_a_value_not_in_the_document_is_not_trusted():
    declared = dict(DECLARED)
    declared["grand_total"] = "999.00"
    with pytest.raises(ExtractionIncomplete):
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

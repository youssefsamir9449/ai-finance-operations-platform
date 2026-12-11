"""The normalized invoice travels between activities; nothing is remembered between them.

Temporal does not promise that every activity of a workflow runs on the same object, in the same
process, or on the same worker. These tests exercise the real boundary: the record an activity
returns is serialized with the configured data converter, deserialized by a *different* activity
instance, and only then used to build the payload.
"""

import inspect
from decimal import Decimal

import pytest
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError

from finance_platform.domain.finance_processes.extraction import (
    ExtractionConflict,
    ExtractionIncomplete,
    NormalizedInvoice,
    UnsupportedLineData,
    apply_human_correction,
)
from finance_platform.security.context import ActorKind, Permission
from finance_platform.security.identity import PrincipalClaims
from finance_platform.temporal import workflows
from tests.fakes import SUPPLIER_INVOICE_TEXT
from tests.harness import NOW
from tests.slice_fixtures import build, normalise, payload_for, request

CONVERTER = pydantic_data_converter.payload_converter


def over_the_wire(record: NormalizedInvoice) -> NormalizedInvoice:
    """Exactly what Temporal does to an activity result: a payload, then a typed record again."""
    payload = CONVERTER.to_payload(record)
    decoded = CONVERTER.from_payload(payload, type_hint=NormalizedInvoice)
    assert isinstance(decoded, NormalizedInvoice)
    return decoded


def another_worker(acts):
    """A fresh activity instance over the same dependencies, as a new worker process would build."""
    from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities

    return APInvoiceActivities(
        registry=acts.registry,
        extractor=acts.extractor,
        euron_factory=acts.euron_factory,
        erpnext_factory=acts.erpnext_factory,
        approvals=acts.approvals,
        store=acts.store,
        gateway=acts.gateway,
        service_account=acts.service_account,
    )


def correcting_claims(**overrides) -> PrincipalClaims:
    values = dict(
        principal_id="youssef",
        kind=ActorKind.HUMAN_APPROVER,
        permissions=frozenset({Permission.CORRECT_EXTRACTION}),
        customer_ids=frozenset({"cust-a"}),
        legal_entities=frozenset({"ATL"}),
        authenticated_at=NOW,
        expires_at=None,
        session_unlimited=True,
        method="test-identity",
        session_ref="session-1",
    )
    values.update(overrides)
    return PrincipalClaims(**values)


# -- the boundary --------------------------------------------------------------------------------
def test_the_normalized_record_survives_the_activity_serialization_boundary():
    acts, _site = build()
    record = normalise(acts, request())

    decoded = over_the_wire(record)

    assert decoded == record
    assert decoded.grand_total == Decimal("114.00")
    assert decoded.lines[0].net_amount == Decimal("100.00")
    assert {field.field: field.origin for field in decoded.fields}["grand_total"] == "document"


def test_a_new_activity_instance_loses_nothing():
    acts, _site = build()
    req = request()
    record = over_the_wire(normalise(acts, req))
    first = acts.build_payload(req, record)

    restarted = another_worker(acts)
    second = restarted.build_payload(req, record)

    assert second == first
    assert second.financial_projection() == first.financial_projection()


def test_no_instance_dictionary_is_required():
    acts, _site = build()
    assert not hasattr(acts, "_normalised")
    # The payload is built from the argument, so an instance that has never seen this process
    # still produces the same payload.
    req = request()
    record = normalise(acts, req)
    assert another_worker(acts).build_payload(req, record) == acts.build_payload(req, record)


def test_a_missing_normalized_record_cannot_fall_back_to_the_request():
    acts, _site = build()
    with pytest.raises(ApplicationError) as exc:
        acts.build_payload(request(), None)
    assert exc.value.type == "NormalizedDocumentMissing"
    assert not exc.value.non_retryable is False


def test_a_normalized_record_from_another_document_is_refused():
    acts, _site = build()
    req = request()
    other = normalise(acts, req).model_copy(update={"source_sha256": "b" * 64})
    with pytest.raises(ApplicationError) as exc:
        acts.build_payload(req, other)
    assert exc.value.type == "NormalizedDocumentMismatch"


def test_a_normalized_record_from_another_process_is_refused():
    acts, _site = build()
    req = request()
    other = normalise(acts, req).model_copy(update={"process_id": "proc-2"})
    with pytest.raises(ApplicationError) as exc:
        acts.build_payload(req, other)
    assert exc.value.type == "NormalizedDocumentMismatch"


# -- no fallback to the request ------------------------------------------------------------------
def test_a_missing_invoice_date_cannot_fall_back_to_the_request():
    acts, _site = build()
    req = request()
    record = normalise(acts, req).model_copy(update={"invoice_date": ""})
    with pytest.raises(ApplicationError) as exc:
        acts.build_payload(req, record)
    assert exc.value.type == "ExtractionIncomplete"
    assert "invoice_date" in str(exc.value)


def test_a_document_with_no_invoice_date_stops_before_a_payload_exists():
    acts, _site = build()
    acts.extractor.text = SUPPLIER_INVOICE_TEXT.replace("Invoice Date: 2026-12-01\n", "")
    req = request()
    with pytest.raises(ApplicationError) as exc:
        normalise(acts, req)
    assert exc.value.type == "ExtractionIncomplete"


def test_unsupported_line_data_never_reaches_approval():
    acts, _site = build()
    acts.extractor.text = (
        "Supplier: SUP-1\nInvoice Number: INV-1\nInvoice Date: 2026-12-01\nCurrency: USD\n"
        "Net total 100.00\nTax 14.00\nTotal 114.00\n"
    )
    req = request()
    with pytest.raises(ApplicationError) as exc:
        normalise(acts, req)
    assert exc.value.type == "UnsupportedLineData"
    assert acts.approvals.store.get("anything") is None


def test_a_record_without_lines_cannot_reach_a_payload():
    acts, _site = build()
    req = request()
    record = normalise(acts, req).model_copy(update={"lines": ()})
    with pytest.raises(ApplicationError) as exc:
        acts.build_payload(req, record)
    assert exc.value.type == "ExtractionIncomplete"


def test_a_conflicting_request_and_document_stop_progression():
    acts, _site = build()
    with pytest.raises(ApplicationError) as exc:
        normalise(acts, request(grand_total=Decimal("999.00")))
    assert exc.value.type in ("ExtractionConflict", "ExtractionIncomplete")
    assert acts.approvals.store.get("anything") is None


def test_a_claimed_purchase_order_the_document_does_not_state_stops_progression():
    acts, _site = build()
    with pytest.raises(ApplicationError) as exc:
        normalise(acts, request(purchase_order_ref="PO-1"))
    assert exc.value.type == "ExtractionIncomplete"
    assert "purchase_order_ref" in str(exc.value)


# -- what the payload is built from --------------------------------------------------------------
def test_the_final_payload_holds_the_exact_normalized_and_configured_values():
    acts, _site = build()
    req = request()
    record = normalise(acts, req)
    payload = acts.build_payload(req, record)

    assert payload.supplier_ref == record.supplier_ref == "SUP-1"
    assert payload.supplier_invoice_number == record.supplier_invoice_number == "INV-1"
    assert payload.invoice_date.isoformat() == record.invoice_date == "2026-12-01"
    assert payload.currency == record.currency == "USD"
    assert payload.net_total == record.net_total == Decimal("100.00")
    assert payload.tax_total == record.tax_total == Decimal("14.00")
    assert payload.grand_total == record.grand_total == Decimal("114.00")
    assert len(payload.lines) == len(record.lines)
    # The allocation is configuration, never a document or agent guess.
    assert payload.lines[0].expense_account == "Expenses - ATL"
    assert payload.lines[0].cost_center == "Main - ATL"
    assert payload.payable_account == "Creditors - ATL"
    assert payload.tax_account == "VAT - ATL"
    assert payload.document_sha256 == req.document.sha256


def test_the_payload_records_where_every_field_came_from():
    acts, _site = build()
    req = request()
    payload = acts.build_payload(req, normalise(acts, req))
    record = [r for r in acts._evidence_log(req).records if r.kind == "payload_built"][-1]

    origins = record.detail["origins"]
    assert origins["supplier_invoice_number"] == "document"
    assert origins["grand_total"] == "document"
    assert origins["payable_account"].startswith("config:")
    assert origins["lines[].expense_account"].startswith("config:")
    assert payload.grand_total == Decimal("114.00")


def test_a_worker_restart_cannot_change_the_source_of_financial_data():
    acts, _site = build()
    req = request()
    record = normalise(acts, req)

    # The request claims different amounts; the document is the only source that may reach a payload.
    contradictory = request(net_total=Decimal("50.00"), grand_total=Decimal("57.00"))
    first = acts.build_payload(req, record)

    for _attempt in range(3):
        restarted = another_worker(acts)
        replayed = restarted.build_payload(req, over_the_wire(record))
        assert replayed.financial_projection() == first.financial_projection()
        assert replayed.grand_total == Decimal("114.00")

    # And a request whose claims contradict the document never produces a payload at all.
    with pytest.raises(ApplicationError):
        normalise(acts, contradictory)


# -- corrections ---------------------------------------------------------------------------------
def test_a_human_correction_is_carried_into_the_payload_and_the_evidence():
    acts, _site = build()
    req = request()
    record = normalise(acts, req)
    corrected = apply_human_correction(
        record,
        field="supplier_invoice_number",
        value="INV-1A",
        claims=correcting_claims(),
        reason="supplier reissued the invoice with a suffix",
        customer_id="cust-a",
        site="acme.frappe.test",
        process_id="proc-1",
    )

    payload = acts.build_payload(req, over_the_wire(corrected))

    assert payload.supplier_invoice_number == "INV-1A"
    assert corrected.corrections[0].document_sha256 == req.document.sha256
    assert corrected.corrections[0].principal_id == "youssef"
    assert corrected.origin_of("supplier_invoice_number") == "human:youssef"


def test_validation_uses_the_record_it_is_given():
    acts, _site = build()
    req = request()
    record = normalise(acts, req)
    assert acts.validate_rules(req, record).passed is True

    broken = record.model_copy(
        update={
            "lines": (
                record.lines[0].model_copy(update={"net_amount": Decimal("90.00")}),
            )
        }
    )
    summary = acts.validate_rules(req, broken)
    assert summary.passed is False
    assert "grand_total" in summary.failed_rules() or "line_arithmetic" in summary.failed_rules()


def test_the_workflow_hands_the_normalized_record_to_both_steps():
    """The workflow keeps the value the activity returned and passes it on, by argument."""
    source = inspect.getsource(workflows.ap_invoice)
    assert "normalised = await workflow.execute_activity(" in source
    assert "APInvoiceActivities.validate_rules,\n            args=[request, normalised]" in source
    assert "APInvoiceActivities.build_payload,\n            args=[request, normalised]" in source
    assert "self._normalised" not in source


def test_a_record_that_was_never_normalized_is_not_accepted():
    acts, _site = build()
    req = request()
    with pytest.raises(ApplicationError) as exc:
        acts.build_payload(req, {"supplier_ref": "SUP-1"})  # type: ignore[arg-type]
    assert exc.value.type == "NormalizedDocumentMissing"


def test_an_uncorroborated_field_cannot_be_promoted_by_a_request():
    acts, _site = build()
    acts.extractor.text = SUPPLIER_INVOICE_TEXT.replace("Supplier: SUP-1\n", "")
    with pytest.raises(ApplicationError) as exc:
        normalise(acts, request())
    assert exc.value.type == "ExtractionIncomplete"


def test_a_line_total_that_the_document_does_not_support_is_a_conflict():
    acts, _site = build()
    acts.extractor.text = SUPPLIER_INVOICE_TEXT.replace("Total 114.00", "Total 115.00")
    with pytest.raises(ApplicationError) as exc:
        normalise(acts, request())
    assert exc.value.type in ("ExtractionConflict", "UnsupportedLineData")


def test_an_amount_the_projection_cannot_express_is_refused_rather_than_rounded():
    """A three-decimal transaction currency is outside the projection's contract, so it stops."""
    acts, _site = build()
    req = request()
    record = normalise(acts, req).model_copy(
        update={"grand_total": Decimal("114.001"), "tax_total": Decimal("14.001")}
    )
    with pytest.raises(ApplicationError) as exc:
        acts.build_payload(req, record)
    assert exc.value.type == "UnrepresentableDocument"
    assert "grand_total" in str(exc.value)

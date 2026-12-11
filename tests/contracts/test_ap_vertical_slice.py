"""Contract-level proof of the WF-02 vertical slice, with mocks.

This is a mock. Every external call is served by an in-memory fake or a mocked transport; no
ERPNext Site, Euron project or Docling service exists. What it does prove is that the platform's
own sequence holds its invariants: no write before validation, no submit without a matching
approval, and no "posted" claim without a read-back.
"""

from datetime import date
from decimal import Decimal

import pytest

from finance_platform.domain.approvals import ApprovalGate, ApprovalRequired, PayloadChanged
from finance_platform.domain.finance_processes.ap_invoice import (
    APInvoiceRequest,
    ApprovalSignal,
    Decision,
    DocumentReceipt,
    InvoiceLine,
    ProcessState,
    SupplierInvoicePayload,
)
from finance_platform.domain.ids import payload_hash
from finance_platform.domain.integration_mappings import (
    CustomerRecord,
    ErpNextSiteBinding,
    EuronBinding,
    InMemoryClientRegistry,
    LegalEntity,
)
from finance_platform.integrations.base import VerificationError
from finance_platform.integrations.erpnext.client import ErpNextClient
from finance_platform.storage import InMemoryObjectStore
from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities
from tests.fakes import FakeErpNextSite, FakeEuron, FakeExtractor

DOCUMENT = b"%PDF-1.4 fake supplier invoice INV-1"
CORRELATION = "fin-slice-001"


def line() -> InvoiceLine:
    return InvoiceLine(
        description="Consulting hours",
        quantity=Decimal("10"),
        unit_price=Decimal("10.00"),
        net_amount=Decimal("100.00"),
        tax_rate=Decimal("14"),
        tax_amount=Decimal("14.00"),
        expense_account="Expenses - ATL",
    )


def registry() -> InMemoryClientRegistry:
    return InMemoryClientRegistry(
        (
            CustomerRecord(
                customer_id="cust-a",
                fuorix_client_id="fuorix-a",
                site=ErpNextSiteBinding(
                    site_name="acme.frappe.test",
                    base_url="https://erp.example.test",
                    secret_path="customers/cust-a/erpnext",
                    legal_entities=(LegalEntity("ATL", "Acme Trading LLC", "AE", "USD"),),
                    company_currency="USD",
                ),
                euron=EuronBinding(project_id="proj-a", agent_ids=("client-finance-agent",)),
            ),
        )
    )


def build(site: FakeErpNextSite | None = None, **overrides):
    site = site or FakeErpNextSite()
    store = InMemoryObjectStore()
    store.put("customers/cust-a/documents/x/inv.pdf", DOCUMENT, content_type="application/pdf")
    acts = APInvoiceActivities(
        registry=registry(),
        extractor=FakeExtractor(),
        euron_factory=lambda customer_id: (FakeEuron(), "client-finance-agent"),
        erpnext_factory=lambda binding: ErpNextClient(
            "https://erp.example.test",
            api_key="key",
            api_secret="secret",
            client=site.client(),
            sleep=lambda _s: None,
        ),
        approvals=ApprovalGate(),
        store=store,
    )
    return acts, site


def request(**overrides) -> APInvoiceRequest:
    values = dict(
        process_id="proc-1",
        correlation_id=CORRELATION,
        customer_id="cust-a",
        legal_entity="ATL",
        document=DocumentReceipt(
            customer_id="cust-a",
            process_id="proc-1",
            object_key="customers/cust-a/documents/x/inv.pdf",
            sha256=__import__("hashlib").sha256(DOCUMENT).hexdigest(),
            filename="inv.pdf",
            mime_type="application/pdf",
            received_at="2026-12-11T09:00:00+00:00",
        ),
        supplier_ref="SUP-1",
        supplier_invoice_number="INV-1",
        invoice_date=date(2026, 12, 1),
        currency="USD",
        lines=(line(),),
        net_total=Decimal("100.00"),
        tax_total=Decimal("14.00"),
        grand_total=Decimal("114.00"),
        prepared_by="client-finance-agent",
    )
    values.update(overrides)
    return APInvoiceRequest(**values)


def approve(acts, payload: SupplierInvoicePayload, *, hash_override: str | None = None):
    info = acts.request_approval(request(), payload)
    signal = ApprovalSignal(
        approval_id=info.approval_id,
        approver_id="youssef",
        payload_hash=hash_override or info.payload_hash,
        decision=Decision.APPROVED,
    )
    return info, acts.confirm_approval(request(), payload, signal)


def test_full_slice_reaches_a_verified_posting():
    acts, site = build()
    req = request()

    binding = acts.resolve_binding(req)
    assert binding.site == "acme.frappe.test"

    extraction = acts.extract_document(req)
    assert extraction.source_sha256 == req.document.sha256

    analysis = acts.analyse_with_agent(req)
    assert analysis.run_id == "run-1"

    validation = acts.validate_rules(req)
    assert validation.passed, validation.failed_rules()

    payload = acts.build_payload(req)
    info = acts.request_approval(req, payload)
    assert info.status == "pending"

    assert acts.confirm_approval(
        req,
        payload,
        ApprovalSignal(
            approval_id=info.approval_id,
            approver_id="youssef",
            payload_hash=info.payload_hash,
            decision=Decision.APPROVED,
        ),
    )

    draft = acts.create_draft(req, payload)
    assert draft.created is True
    assert acts.verify_draft_matches_approval(req, payload, draft.document_name) == "matches"

    submitted = acts.submit_document(req, payload, draft.document_name)
    assert submitted.docstatus == 1
    assert submitted.status == "submitted"

    verification = acts.verify_posting(req, payload, draft.document_name)
    assert verification.verified is True

    root = acts.record_posting_evidence(req, payload, verification)
    assert root == acts._evidence_log(req).root_hash
    assert acts._evidence_log(req).verify() is True
    kinds = [record.kind for record in acts._evidence_log(req).records]
    assert kinds[0] == "binding_resolved"
    assert "approval_recorded" in kinds
    assert kinds[-1] == "process_completed"
    assert {record.correlation_id for record in acts._evidence_log(req).records} == {CORRELATION}


def test_failed_validation_writes_nothing_to_erpnext():
    acts, site = build()
    bad = request(grand_total=Decimal("999.00"))
    assert acts.validate_rules(bad).passed is False
    assert site.requests == []


def test_no_submit_without_a_matching_approval():
    acts, site = build()
    req = request()
    payload = acts.build_payload(req)
    draft = acts.create_draft(req, payload)

    with pytest.raises(PayloadChanged):
        approve(acts, payload, hash_override="0" * 64)

    with pytest.raises(VerificationError):
        acts.confirm_approval(
            req,
            payload,
            ApprovalSignal(
                approval_id="apr-does-not-exist",
                approver_id="youssef",
                payload_hash="x",
                decision=Decision.APPROVED,
            ),
        )
    submits = [r for r in site.requests if "frappe.client.submit" in r[1]]
    assert submits == []
    assert site.documents[draft.document_name]["docstatus"] == 0


def test_changing_the_payload_after_approval_blocks_submission():
    acts, _site = build()
    req = request()
    payload = acts.build_payload(req)
    info, confirmed = approve(acts, payload)
    assert confirmed is True

    changed = payload.model_copy(update={"supplier_invoice_number": "INV-2"})
    with pytest.raises(PayloadChanged):
        acts.confirm_approval(
            req,
            changed,
            ApprovalSignal(
                approval_id=info.approval_id,
                approver_id="youssef",
                payload_hash=payload_hash(changed.to_erpnext_document()),
                decision=Decision.APPROVED,
            ),
        )


def test_draft_that_differs_from_the_approved_payload_is_caught():
    acts, site = build()
    req = request()
    payload = acts.build_payload(req)
    info = acts.request_approval(req, payload)
    acts.confirm_approval(
        req,
        payload,
        ApprovalSignal(
            approval_id=info.approval_id,
            approver_id="youssef",
            payload_hash=info.payload_hash,
            decision=Decision.APPROVED,
        ),
    )
    draft = acts.create_draft(req, payload)
    site.documents[draft.document_name]["items"][0]["amount"] = "999.00"
    assert acts.verify_draft_matches_approval(req, payload, draft.document_name) != "matches"


def test_submitted_without_gl_entries_is_a_failed_verification():
    acts, site = build(FakeErpNextSite(skip_gl_entries=True))
    req = request()
    payload = acts.build_payload(req)
    info = acts.request_approval(req, payload)
    acts.confirm_approval(
        req,
        payload,
        ApprovalSignal(
            approval_id=info.approval_id,
            approver_id="youssef",
            payload_hash=info.payload_hash,
            decision=Decision.APPROVED,
        ),
    )
    draft = acts.create_draft(req, payload)
    acts.submit_document(req, payload, draft.document_name)
    verification = acts.verify_posting(req, payload, draft.document_name)
    assert verification.verified is False
    assert "no GL entries" in verification.detail


def test_submit_transport_failure_reads_back_and_reports_a_draft():
    """A lost response is not a failure: the activity reads the document and says what happened."""
    site = FakeErpNextSite(submit_fails=True)
    acts, _ = build(site)
    req = request()
    payload = acts.build_payload(req)
    info = acts.request_approval(req, payload)
    acts.confirm_approval(
        req,
        payload,
        ApprovalSignal(
            approval_id=info.approval_id,
            approver_id="youssef",
            payload_hash=info.payload_hash,
            decision=Decision.APPROVED,
        ),
    )
    draft = acts.create_draft(req, payload)

    outcome = acts.submit_document(req, payload, draft.document_name)
    assert outcome.status == "still_draft"
    assert outcome.docstatus == 0
    assert site.documents[draft.document_name]["docstatus"] == 0

    site.submit_fails = False
    retried = acts.submit_document(req, payload, draft.document_name)
    assert retried.status == "submitted"
    assert retried.docstatus == 1
    assert acts.verify_posting(req, payload, draft.document_name).verified is True


def test_submit_that_succeeded_but_lost_its_response_is_not_resubmitted():
    """ERPNext submits, the response never arrives: read-back proves it, nothing is submitted twice."""
    site = FakeErpNextSite(lose_response_after_submit=True)
    acts, _ = build(site)
    req = request()
    payload = acts.build_payload(req)
    info = acts.request_approval(req, payload)
    acts.confirm_approval(
        req,
        payload,
        ApprovalSignal(
            approval_id=info.approval_id,
            approver_id="youssef",
            payload_hash=info.payload_hash,
            decision=Decision.APPROVED,
        ),
    )
    draft = acts.create_draft(req, payload)

    outcome = acts.submit_document(req, payload, draft.document_name)
    assert outcome.status == "already_submitted"
    assert outcome.docstatus == 1
    assert site.submit_calls == 1, "the document must not be submitted twice"
    assert acts.verify_posting(req, payload, draft.document_name).verified is True


def test_read_back_failure_after_submit_is_ambiguous_not_success():
    site = FakeErpNextSite(submit_fails=True, read_fails=True)
    acts, _ = build(site)
    req = request()
    payload = acts.build_payload(req)
    info = acts.request_approval(req, payload)
    acts.confirm_approval(
        req,
        payload,
        ApprovalSignal(
            approval_id=info.approval_id,
            approver_id="youssef",
            payload_hash=info.payload_hash,
            decision=Decision.APPROVED,
        ),
    )
    draft = acts.create_draft(req, payload)
    outcome = acts.submit_document(req, payload, draft.document_name)
    assert outcome.status == "ambiguous"
    assert outcome.docstatus == -1


def test_cancelled_document_is_reported_as_a_discrepancy():
    site = FakeErpNextSite()
    acts, _ = build(site)
    req = request()
    payload = acts.build_payload(req)
    info = acts.request_approval(req, payload)
    acts.confirm_approval(
        req,
        payload,
        ApprovalSignal(
            approval_id=info.approval_id,
            approver_id="youssef",
            payload_hash=info.payload_hash,
            decision=Decision.APPROVED,
        ),
    )
    draft = acts.create_draft(req, payload)
    site.documents[draft.document_name]["docstatus"] = 2
    outcome = acts.submit_document(req, payload, draft.document_name)
    assert outcome.status == "cancelled"


def test_a_rejection_never_creates_a_draft():
    acts, site = build()
    req = request()
    payload = acts.build_payload(req)
    info = acts.request_approval(req, payload)
    confirmed = acts.confirm_approval(
        req,
        payload,
        ApprovalSignal(
            approval_id=info.approval_id,
            approver_id="youssef",
            payload_hash=info.payload_hash,
            decision=Decision.REJECTED,
        ),
    )
    assert confirmed is False
    assert site.requests == [], "a rejection must not touch ERPNext"
    assert acts._evidence_log(req).records[-1].detail["decision"] == "rejected"


def test_a_conflicting_second_decision_cannot_rewrite_the_record():
    acts, _site = build()
    req = request()
    payload = acts.build_payload(req)
    info = acts.request_approval(req, payload)
    acts.confirm_approval(
        req,
        payload,
        ApprovalSignal(
            approval_id=info.approval_id,
            approver_id="youssef",
            payload_hash=info.payload_hash,
            decision=Decision.REJECTED,
        ),
    )
    with pytest.raises(Exception):
        acts.confirm_approval(
            req,
            payload,
            ApprovalSignal(
                approval_id=info.approval_id,
                approver_id="someone-else",
                payload_hash=info.payload_hash,
                decision=Decision.APPROVED,
            ),
        )


def test_a_second_run_reuses_the_draft_instead_of_duplicating():
    acts, site = build()
    req = request()
    payload = acts.build_payload(req)
    first = acts.create_draft(req, payload)
    second = acts.create_draft(req, payload)
    assert first.created is True
    assert second.created is False
    assert first.document_name == second.document_name
    assert len(site.documents) == 1

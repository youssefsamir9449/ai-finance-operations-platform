"""Contract-level proof of the WF-02 vertical slice, with mocks.

This is a mock. Every external call is served by an in-memory fake or a mocked transport; no
ERPNext Site, Euron project, Docling service or identity provider exists. What it does prove is that
the platform's own sequence holds its invariants: no write before validation, no submit without an
approval that is valid at the moment of submission, and no "posted" claim without a read-back.
"""

import hashlib
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from temporalio.exceptions import ApplicationError

from finance_platform.domain.approvals import (
    ApprovalDecision,
    ApprovalStatus,
    PayloadChanged,
)
from finance_platform.domain.finance_processes.ap_invoice import (
    APInvoiceRequest,
    Decision,
    DecisionReference,
    DocumentReceipt,
    InvoiceLine,
    SupplierInvoicePayload,
)
from finance_platform.domain.integration_mappings import (
    CustomerRecord,
    ErpNextSiteBinding,
    EuronBinding,
    InMemoryClientRegistry,
    LegalEntity,
)
from finance_platform.integrations.base import VerificationError
from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.integrations.erpnext.client import ErpNextClient, ErpNextCompanyBinding
from finance_platform.storage import InMemoryObjectStore
from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities
from tests.fakes import FakeErpNextSite, FakeEuron, FakeExtractor
from tests.harness import (
    PREPARER_ASSERTION,
    REVIEWER_ASSERTION,
    claims,
    decide,
    posting_gateway,
    service,
)

DOCUMENT = b"%PDF-1.4 fake supplier invoice INV-1"
CORRELATION = "fin-slice-001"
WORKFLOW = "wf-proc-1"


def line() -> InvoiceLine:
    return InvoiceLine(
        description="Consulting hours",
        quantity=Decimal("10"),
        unit_price=Decimal("10.00"),
        net_amount=Decimal("100.00"),
        tax_rate=Decimal("14"),
        tax_amount=Decimal("14.00"),
        expense_account="Expenses - ATL",
        cost_center="Main - ATL",
    )


def registry() -> InMemoryClientRegistry:
    return InMemoryClientRegistry(
        (
            CustomerRecord(
                customer_id="cust-a",
                site=ErpNextSiteBinding(
                    site_name="acme.frappe.test",
                    base_url="https://erp.example.test",
                    secret_path="customers/cust-a/erpnext",
                    legal_entities=(LegalEntity("ATL", "Acme Trading LLC", "AE", "USD", payable_account="Creditors - ATL", default_tax_account="VAT - ATL", default_expense_account="Expenses - ATL", default_cost_center="Main - ATL"),),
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
    reg = registry()
    gateway, actor = posting_gateway(reg)
    acts = APInvoiceActivities(
        registry=reg,
        extractor=FakeExtractor(),
        euron_factory=lambda customer_id: (FakeEuron(), "client-finance-agent"),
        erpnext_factory=lambda binding: ErpNextClient(
            "https://erp.example.test",
            api_key="key",
            api_secret="secret",
            company_binding=ErpNextCompanyBinding.from_site_binding(binding),
            client=site.client(),
            sleep=lambda _s: None,
            idempotency=InMemoryIdempotencyStore(),
        ),
        approvals=service(),
        store=store,
        gateway=gateway,
        service_account=actor,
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
            sha256=hashlib.sha256(DOCUMENT).hexdigest(),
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
        prepared_by_assertion=PREPARER_ASSERTION,
        reviewed_by_assertion=REVIEWER_ASSERTION,
    )
    values.update(overrides)
    return APInvoiceRequest(**values)


def approve(acts, info, *, decision=ApprovalDecision.APPROVED, **overrides):
    state = acts.approvals.get(info.approval_id)
    assert state is not None
    return decide(acts.approvals, state, decision=decision, **overrides)


def reference(acts, info) -> DecisionReference:
    state = acts.approvals.get(info.approval_id)
    assert state is not None and state.record is not None
    return DecisionReference(
        approval_id=info.approval_id,
        decision=Decision(state.record.decision.value),
        decision_ref=state.record.decision_ref,
    )


def normalise(acts, req: APInvoiceRequest):
    """Extraction plus normalization: the record the payload is built from."""
    return acts.normalise_invoice(req, acts.extract_document(req))


def payload_for(acts, req: APInvoiceRequest):
    return acts.build_payload(req, normalise(acts, req))


def ready(acts, req: APInvoiceRequest):
    """Everything up to and including an authenticated approval."""
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    approve(acts, info)
    return payload, info


# -- the slice ----------------------------------------------------------------------------------
def test_full_slice_reaches_a_verified_posting():
    acts, _site = build()
    req = request()

    binding = acts.resolve_binding(req)
    assert binding.site == "acme.frappe.test"

    extraction = acts.extract_document(req)
    assert extraction.source_sha256 == req.document.sha256

    analysis = acts.analyse_with_agent(req)
    assert analysis.run_id == "run-1"

    validation = acts.validate_rules(req, normalise(acts, req))
    assert validation.passed, validation.failed_rules()

    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    assert info.status == "pending"

    approve(acts, info)
    check = acts.load_approval(req, reference(acts, info), WORKFLOW)
    assert check.approved is True

    draft = acts.create_draft(req, payload)
    assert draft.created is True
    assert acts.verify_draft_matches_approval(req, info.approval_id, draft.document_name, WORKFLOW) == "matches"

    submitted = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert submitted.docstatus == 1
    assert submitted.status == "submitted"
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.POSTED

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is True

    root = acts.record_posting_evidence(req, payload, verification)
    assert root == acts._evidence_log(req).root_hash
    assert acts._evidence_log(req).verify() is True
    kinds = [record.kind for record in acts._evidence_log(req).records]
    assert kinds[0] == "binding_resolved"
    assert "approval_requested" in kinds
    assert kinds[-1] == "process_completed"
    assert {record.correlation_id for record in acts._evidence_log(req).records} == {CORRELATION}


def test_registry_binding_reaches_the_client_used_by_the_customer_workflow():
    acts, _site = build()
    req = request()
    site_binding = acts.resolve_binding(req)

    client = acts._erpnext(req)
    expected = ErpNextCompanyBinding.from_site_binding(site_binding)
    assert client.company_binding == expected
    assert (
        expected.customer_id, expected.site, expected.site_base_url, expected.secret_path,
        expected.legal_entity, expected.company, expected.currency,
    ) == (
        "cust-a", "acme.frappe.test", "https://erp.example.test",
        "customers/cust-a/erpnext", "ATL", "Acme Trading LLC", "USD",
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("customer_id", "cust-b"),
        ("site", "other.frappe.test"),
        ("site_base_url", "https://other.example.test"),
        ("secret_path", "customers/cust-b/erpnext"),
        ("legal_entity", "OTHER"),
        ("company", "Another Trading LLC"),
        ("currency", "EUR"),
    ],
)
def test_factory_cannot_substitute_any_registry_company_binding_field(field, value):
    acts, site = build()
    req = request()
    acts.resolve_binding(req)

    def forged_factory(binding):
        substituted = replace(ErpNextCompanyBinding.from_site_binding(binding), **{field: value})
        return ErpNextClient(
            binding.site_base_url,
            api_key="key",
            api_secret="secret",
            company_binding=substituted,
            client=site.client(),
            sleep=lambda _s: None,
        )

    acts.erpnext_factory = forged_factory
    with pytest.raises(ApplicationError) as exc:
        acts._erpnext(req)
    assert exc.value.type == "CompanyBindingMismatch"
    assert site.requests == []


def test_two_legal_entities_on_one_customer_site_get_distinct_company_bindings():
    acts, _site = build()
    current = acts.registry.get("cust-a")
    second = LegalEntity(
        "BETA", "Acme Distribution LLC", "AE", "USD",
        payable_account="Creditors - BETA", default_tax_account="VAT - BETA",
        default_expense_account="Expenses - BETA", default_cost_center="Main - BETA",
    )
    acts.registry.add(
        CustomerRecord(
            customer_id=current.customer_id,
            site=ErpNextSiteBinding(
                site_name=current.site.site_name, base_url=current.site.base_url,
                secret_path=current.site.secret_path,
                legal_entities=current.site.legal_entities + (second,),
                company_currency=current.site.company_currency,
            ),
            euron=current.euron,
        )
    )

    atl_client = acts._erpnext(request(legal_entity="ATL"))
    beta_client = acts._erpnext(request(legal_entity="BETA"))
    assert atl_client.company_binding is not None and beta_client.company_binding is not None
    assert atl_client.company_binding.customer_id == beta_client.company_binding.customer_id
    assert atl_client.company_binding.site == beta_client.company_binding.site
    assert atl_client.company_binding.site_base_url == beta_client.company_binding.site_base_url
    assert atl_client.company_binding.secret_path == beta_client.company_binding.secret_path
    assert atl_client.company_binding.legal_entity != beta_client.company_binding.legal_entity
    assert atl_client.company_binding.company != beta_client.company_binding.company


def test_failed_validation_writes_nothing_to_erpnext():
    from finance_platform.domain.policies import ValidationContext

    acts, site = build()
    # The document is internally consistent, so extraction passes; the invoice is in a currency the
    # Company does not keep its books in, which is a validation failure.
    acts.validation_context = lambda _r: ValidationContext(company_currency="AED")
    req = request()
    assert acts.validate_rules(req, normalise(acts, req)).passed is False
    assert site.requests == []


# -- the submission boundary --------------------------------------------------------------------
def test_submitting_without_an_approval_record_is_refused():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    draft = acts.create_draft(req, payload)

    with pytest.raises(VerificationError):
        acts.submit_document(req, "apr-does-not-exist", draft.document_name, WORKFLOW)
    assert site.submit_calls == 0
    assert site.documents[draft.document_name]["docstatus"] == 0


def test_a_decision_on_another_payload_cannot_be_recorded():
    acts, _site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    state = acts.approvals.get(info.approval_id)
    with pytest.raises(PayloadChanged):
        decide(acts.approvals, state, payload_hash_seen="0" * 64)


def test_changing_the_payload_after_approval_blocks_submission():
    acts, site = build()
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)

    # A different supplier invoice number is a different business document. The normalized record
    # is the only input, so a record carrying another invoice number is another transaction.
    other = normalise(acts, req).model_copy(update={"supplier_invoice_number": "INV-2"})
    changed = acts.build_payload(req, other)
    draft2 = acts.create_draft(req, changed)
    with pytest.raises(ApplicationError) as exc:
        acts.submit_document(req, info.approval_id, draft2.document_name, WORKFLOW)
    assert exc.value.type in ("ApprovalOwnershipMismatch", "PayloadChanged")
    assert site.submit_calls == 0
    assert draft.document_name != draft2.document_name


def test_an_approval_from_another_workflow_cannot_submit_this_one():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    approve(acts, info)
    draft = acts.create_draft(req, payload)

    with pytest.raises(ApplicationError) as exc:
        acts.submit_document(req, info.approval_id, draft.document_name, "wf-somewhere-else")
    assert exc.value.type == "ApprovalOwnershipMismatch"
    assert site.submit_calls == 0


def test_a_draft_that_differs_from_the_approved_payload_is_caught():
    acts, site = build()
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)
    site.documents[draft.document_name]["items"][0]["cost_center"] = "Other - ATL"
    assert acts.verify_draft_matches_approval(req, info.approval_id, draft.document_name, WORKFLOW) != "matches"
    with pytest.raises(ApplicationError) as exc:
        acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert exc.value.type == "PayloadChanged"
    assert site.submit_calls == 0


def test_a_draft_with_an_unmodelled_accounting_setting_is_refused():
    acts, site = build()
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)
    site.documents[draft.document_name]["is_return"] = 1
    with pytest.raises(ApplicationError) as exc:
        acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert exc.value.type == "UnrepresentableDocument"
    assert site.submit_calls == 0


def test_submitting_after_the_approval_expired_is_refused():
    acts, site = build()
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)
    acts.approvals.mark_expired(info.approval_id)
    with pytest.raises(ApplicationError) as exc:
        acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert exc.value.type == "ApprovalExpired"
    assert site.submit_calls == 0


def test_a_rejected_approval_cannot_submit():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    approve(acts, info, decision=ApprovalDecision.REJECTED)
    draft = acts.create_draft(req, payload)
    with pytest.raises(ApplicationError) as exc:
        acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert exc.value.type == "ApprovalRejected"
    assert site.submit_calls == 0


def test_a_second_document_cannot_consume_the_same_approval():
    acts, site = build()
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)
    acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.POSTED

    # A second posting attempt with the same approval is refused before any ERPNext call.
    before = site.submit_calls
    with pytest.raises(ApplicationError) as exc:
        acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert exc.value.type in ("ApprovalRequired", "ApprovalAlreadyConsumed")
    assert site.submit_calls == before


def test_the_service_account_must_hold_the_posting_scope():
    acts, site = build()
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)
    acts.gateway.revoke_scope(
        __import__("finance_platform.domain.ids", fromlist=["idempotency_key"]).idempotency_key(
            "posting-scope", "cust-a", "proc-1"
        )
    )
    with pytest.raises(ApplicationError) as exc:
        acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert exc.value.type == "ScopeViolation"
    assert site.submit_calls == 0


# -- recovery -----------------------------------------------------------------------------------
def test_submitted_without_gl_entries_is_a_failed_verification():
    acts, _site = build(FakeErpNextSite(skip_gl_entries=True))
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)
    acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False
    assert "missing posting" in verification.detail


def test_submit_transport_failure_reads_back_and_reports_a_draft():
    """A lost response is not a failure: the activity reads the document and says what happened."""
    site = FakeErpNextSite(submit_fails=True)
    acts, _ = build(site)
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)

    outcome = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert outcome.status == "still_draft"
    assert outcome.docstatus == 0
    assert site.documents[draft.document_name]["docstatus"] == 0
    # The claim stays with this operation, so the retry is the same business attempt.
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.POSTING_CLAIMED

    site.submit_fails = False
    retried = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert retried.status == "submitted"
    assert retried.docstatus == 1
    assert site.submit_calls == 2
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.POSTED
    assert acts.verify_posting(req, payload, draft.document_name, info.approval_id).verified is True


def test_submit_that_succeeded_but_lost_its_response_is_not_resubmitted():
    """ERPNext submits, the response never arrives: read-back proves it, nothing is submitted twice."""
    site = FakeErpNextSite(lose_response_after_submit=True)
    acts, _ = build(site)
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)

    outcome = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert outcome.status == "already_submitted"
    assert outcome.docstatus == 1
    assert site.submit_calls == 1, "the document must not be submitted twice"
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.POSTED
    assert acts.verify_posting(req, payload, draft.document_name, info.approval_id).verified is True


def test_read_back_failure_after_submit_is_ambiguous_not_success():
    site = FakeErpNextSite(submit_fails=True, read_fails=True)
    acts, _ = build(site)
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)
    with pytest.raises(Exception):
        # The pre-submit read of the draft fails before any authorization is claimed.
        acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.APPROVED


def test_a_read_back_failure_after_a_submit_attempt_leaves_the_outcome_unknown():
    site = FakeErpNextSite()
    acts, _ = build(site)
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)
    original = site.handle

    def handle(request_):  # fail reads only after the submit has been attempted
        if site.submit_calls and request_.method == "GET":
            return __import__("httpx").Response(503, text="unavailable")
        return original(request_)

    site.handle = handle  # type: ignore[assignment]
    outcome = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert outcome.status == "ambiguous"
    assert outcome.docstatus == -1
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.OUTCOME_UNKNOWN


def test_cancelled_document_is_reported_as_a_discrepancy():
    site = FakeErpNextSite()
    acts, _ = build(site)
    req = request()
    payload, info = ready(acts, req)
    draft = acts.create_draft(req, payload)
    site.documents[draft.document_name]["docstatus"] = 2
    outcome = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert outcome.status == "cancelled"
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.FAILED


# -- decisions ----------------------------------------------------------------------------------
def test_a_rejection_never_creates_a_draft():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    approve(acts, info, decision=ApprovalDecision.REJECTED)
    check = acts.load_approval(req, reference(acts, info), WORKFLOW)
    assert check.rejected is True
    assert site.requests == [], "a rejection must not touch ERPNext"
    assert acts._evidence_log(req).records[-1].detail["decision"] == "rejected"


def test_a_conflicting_second_decision_cannot_rewrite_the_record():
    acts, _site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    approve(acts, info, decision=ApprovalDecision.REJECTED)
    with pytest.raises(Exception):
        approve(acts, info)


def test_a_signal_that_does_not_match_the_record_is_invalid():
    acts, _site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    approve(acts, info)
    forged = DecisionReference(
        approval_id=info.approval_id, decision=Decision.APPROVED, decision_ref="0" * 64
    )
    assert acts.load_approval(req, forged, WORKFLOW).status == "invalid"


def test_an_approval_from_another_customer_is_not_this_workflows():
    acts, _site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    approve(acts, info)
    other = acts.load_approval(req, reference(acts, info), "wf-other")
    assert other.status == "invalid"


def test_a_second_run_reuses_the_draft_instead_of_duplicating():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    first = acts.create_draft(req, payload)
    second = acts.create_draft(req, payload)
    assert first.created is True
    assert second.created is False
    assert first.document_name == second.document_name
    assert len(site.documents) == 1


# -- the document is the input, not the claim ----------------------------------------------------
def test_a_document_that_contradicts_the_request_stops_for_review():
    acts, site = build()
    req = request(supplier_invoice_number="INV-9")  # the document says INV-1
    extraction = acts.extract_document(req)
    with pytest.raises(ApplicationError) as exc:
        acts.normalise_invoice(req, extraction)
    assert exc.value.type in ("ExtractionConflict", "ExtractionIncomplete")
    assert site.requests == []


def correcting_claims():
    """A principal a trusted verifier authenticated, holding the correction permission."""
    from finance_platform.security.context import ActorKind, Permission
    from finance_platform.security.identity import PrincipalClaims
    from tests.harness import NOW

    return PrincipalClaims(
        principal_id="youssef",
        kind=ActorKind.HUMAN_APPROVER,
        permissions=frozenset({Permission.CORRECT_EXTRACTION}),
        customer_ids=frozenset({"cust-a"}),
        legal_entities=frozenset({"ATL"}),
        authenticated_at=NOW,
        expires_at=NOW + __import__("datetime").timedelta(hours=1),
        method="test-identity",
        session_ref="session-1",
    )


def test_the_payload_is_built_from_the_normalised_document():
    from finance_platform.domain.finance_processes.extraction import apply_human_correction

    acts, _site = build()
    req = request()
    extraction = acts.extract_document(req)
    normalised = acts.normalise_invoice(req, extraction)
    corrected = apply_human_correction(
        normalised,
        field="grand_total",
        value="114.00",
        claims=correcting_claims(),
        reason="confirmed against the supplier statement",
        customer_id="cust-a",
        site="acme.frappe.test",
        process_id="proc-1",
    )
    payload = acts.build_payload(req, corrected)
    assert payload.grand_total == Decimal("114.00")
    assert payload.supplier_invoice_number == "INV-1"
    assert "human:youssef" in {
        field.origin for field in corrected.fields if field.field == "grand_total"
    }


def test_an_uncorroborated_document_never_reaches_an_approval():
    acts, _site = build()
    req = request()
    extraction = acts.extract_document(req)
    extraction = extraction.model_copy(update={"text": "a scanned page with no readable fields"})
    with pytest.raises(ApplicationError):
        acts.normalise_invoice(req, extraction)
    assert acts.approvals.store.get("anything") is None

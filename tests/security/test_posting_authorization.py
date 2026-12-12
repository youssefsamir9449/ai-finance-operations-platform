"""Security regression matrix for the approval-to-posting chain.

Every denied path here proves the same two things: the submission is refused, and ERPNext received
zero submit calls. These are mock-level tests against the real domain service, the real activity code
and a fake Site; they establish the platform's controls, not that a real ERPNext deployment enforces
anything.
"""

import hashlib
import threading
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError
from temporalio.exceptions import ApplicationError

from finance_platform.domain.approvals import (
    ApprovalAlreadyConsumed,
    ApprovalDecision,
    ApprovalStatus,
    ApprovalService,
    ConcurrentModification,
)
from finance_platform.domain.canonical import ApprovalIdentity
from finance_platform.domain.finance_processes.ap_invoice import (
    APInvoiceRequest,
    DocumentReceipt,
    InvoiceLine,
)
from finance_platform.domain.integration_mappings import (
    CustomerRecord,
    ErpNextSiteBinding,
    EuronBinding,
    InMemoryClientRegistry,
    LegalEntity,
)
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

DOCUMENT = b"%PDF-1.4 supplier invoice"
WORKFLOW = "wf-sec-1"


def line(**overrides) -> InvoiceLine:
    values = dict(
        description="Consulting hours",
        quantity=Decimal("10"),
        unit_price=Decimal("10.00"),
        net_amount=Decimal("100.00"),
        tax_rate=Decimal("14"),
        tax_amount=Decimal("14.00"),
        expense_account="Expenses - ATL",
        cost_center="Main - ATL",
    )
    values.update(overrides)
    return InvoiceLine(**values)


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
            CustomerRecord(
                customer_id="cust-b",
                site=ErpNextSiteBinding(
                    site_name="btl.frappe.test",
                    base_url="https://erp.example.test",
                    secret_path="customers/cust-b/erpnext",
                    legal_entities=(LegalEntity("BTL", "Beta Trading LLC", "AE", "USD", payable_account="Creditors - BTL", default_tax_account="VAT - BTL", default_expense_account="Expenses - BTL", default_cost_center="Main - BTL"),),
                    company_currency="USD",
                ),
                euron=EuronBinding(project_id="proj-b", agent_ids=("client-finance-agent",)),
            ),
        )
    )


def build(site: FakeErpNextSite | None = None):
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


def normalise(acts, req: APInvoiceRequest):
    """Extraction plus normalization: the record the payload is built from."""
    return acts.normalise_invoice(req, acts.extract_document(req))


def payload_for(acts, req: APInvoiceRequest):
    return acts.build_payload(req, normalise(acts, req))


def request(**overrides) -> APInvoiceRequest:
    values = dict(
        process_id="proc-1",
        correlation_id="fin-sec-1",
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


def approved(acts, req=None):
    """An approval for this request, with no draft created yet."""
    req = req or request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    decide(acts.approvals, acts.approvals.get(info.approval_id))
    return req, payload, info


def ready(acts, req=None):
    req, payload, info = approved(acts, req)
    draft = acts.create_draft(req, payload)
    return req, payload, info, draft


def refuses(acts, site, call):
    """The submission is refused and ERPNext never sees a submit."""
    before = site.submit_calls
    with pytest.raises((ApplicationError, Exception)) as exc:
        call()
    assert site.submit_calls == before, "a refused submission must not reach ERPNext"
    return exc.value


# -- 1. approval ownership ----------------------------------------------------------------------
def test_an_unknown_approval_id_cannot_submit():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    draft = acts.create_draft(req, payload)
    refuses(acts, site, lambda: acts.submit_document(req, "apr-unknown", draft.document_name, WORKFLOW))


@pytest.mark.parametrize("field", ["customer_id", "process_id"])
def test_a_request_cannot_carry_another_customers_or_processes_document(field):
    """The receipt and the request must name the same customer and the same process.

    This is refused when the request is built, before any adapter is asked to do anything: a payload
    with two identities is one identity too many unless they agree.
    """
    values = {"customer_id": "cust-b"} if field == "customer_id" else {"process_id": "proc-2"}
    with pytest.raises(ValidationError):
        request(**values)


@pytest.mark.parametrize(
    "field,value,acceptable",
    [
        # A legal entity that is not part of that Site's binding cannot even be resolved.
        (
            "legal_entity",
            "BTL",
            {"UnknownLegalEntity", "ApprovalOwnershipMismatch", "AuthorizationError"},
        ),
        # A request that contradicts the document stops before any approval is involved.
        (
            "supplier_invoice_number",
            "INV-9",
            {"ApprovalOwnershipMismatch", "PayloadChanged", "ExtractionConflict"},
        ),
    ],
)
def test_an_approval_cannot_cross_its_own_identity(field, value, acceptable):
    acts, site = build()
    req, _payload, info = approved(acts)
    other = request(**{field: value})

    def attempt() -> None:
        payload = payload_for(acts, other)
        draft = acts.create_draft(other, payload)
        acts.submit_document(other, info.approval_id, draft.document_name, WORKFLOW)

    failure = refuses(acts, site, attempt)
    assert getattr(failure, "type", type(failure).__name__) in acceptable


def test_two_customers_with_identical_invoices_never_share_authorization():
    svc = service()
    financial = {"totals": {"grand_total": "114.00"}}
    one = svc.request(
        identity=ApprovalIdentity(
            customer_id="cust-a",
            site="acme.frappe.test",
            legal_entity="ATL",
            company="Acme Trading LLC",
            process_id="proc-1",
            workflow_id="wf-1",
            doctype="Purchase Invoice",
            subject_ref="SUP-1:INV-1",
        ),
        financial=financial,
        requested_by="agent",
        amount=Decimal("114.00"),
    )
    two = svc.request(
        identity=ApprovalIdentity(
            customer_id="cust-b",
            site="btl.frappe.test",
            legal_entity="BTL",
            company="Beta Trading LLC",
            process_id="proc-1",
            workflow_id="wf-1",
            doctype="Purchase Invoice",
            subject_ref="SUP-1:INV-1",
        ),
        financial=financial,
        requested_by="agent",
        amount=Decimal("114.00"),
    )
    assert one.request.payload_hash != two.request.payload_hash


def test_a_rejected_approval_is_never_usable():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    decide(acts.approvals, acts.approvals.get(info.approval_id), decision=ApprovalDecision.REJECTED)
    draft = acts.create_draft(req, payload)
    failure = refuses(acts, site, lambda: acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW))
    assert getattr(failure, "type", "") == "ApprovalRejected"


def test_an_expired_approval_is_never_usable():
    acts, site = build()
    req, _payload, info, draft = ready(acts)
    acts.approvals.mark_expired(info.approval_id)
    failure = refuses(acts, site, lambda: acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW))
    assert getattr(failure, "type", "") == "ApprovalExpired"


def test_a_superseded_approval_is_never_usable():
    acts, site = build()
    req, _payload, info, draft = ready(acts)
    acts.approvals.supersede(info.approval_id, by_approval_id="apr-new")
    failure = refuses(acts, site, lambda: acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW))
    assert getattr(failure, "type", "") == "ApprovalRequired"


# -- 2. human identity --------------------------------------------------------------------------
def test_an_agent_cannot_approve():
    svc = service()
    state = svc.request(
        identity=ApprovalIdentity(
            customer_id="cust-a",
            site="acme.frappe.test",
            legal_entity="ATL",
            company="Acme Trading LLC",
            process_id="proc-1",
            workflow_id="wf-1",
            doctype="Purchase Invoice",
            subject_ref="SUP-1:INV-1",
        ),
        financial={"totals": {"grand_total": "114.00"}},
        requested_by="client-finance-agent",
        amount=Decimal("114.00"),
    )
    with pytest.raises(Exception):
        decide(
            svc,
            state,
            claims_=claims(
                payload_hash_reviewed=state.request.payload_hash,
                kind=__import__(
                    "finance_platform.security.context", fromlist=["ActorKind"]
                ).ActorKind.CLIENT_FINANCE_AGENT,
            ),
        )


def test_an_unauthenticated_approval_cannot_be_recorded():
    svc = service()
    state = svc.request(
        identity=ApprovalIdentity(
            customer_id="cust-a",
            site="acme.frappe.test",
            legal_entity="ATL",
            company="Acme Trading LLC",
            process_id="proc-1",
            workflow_id="wf-1",
            doctype="Purchase Invoice",
            subject_ref="SUP-1:INV-1",
        ),
        financial={"totals": {"grand_total": "114.00"}},
        requested_by="agent",
        amount=Decimal("114.00"),
    )
    with pytest.raises(Exception):
        svc.decide(
            assertion="not-an-assertion",
            approval_id=state.approval_id,
            decision=ApprovalDecision.APPROVED,
            payload_hash_seen=state.request.payload_hash,
        )


def test_a_signal_with_no_authoritative_record_authorizes_nothing():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    draft = acts.create_draft(req, payload)
    # No decision was ever recorded, so even the correct approval id cannot submit.
    failure = refuses(acts, site, lambda: acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW))
    assert getattr(failure, "type", "") == "ApprovalRequired"


# -- 3. payload integrity -----------------------------------------------------------------------
def _changed_line(normalised, **changes):
    return (normalised.lines[0].model_copy(update=changes),)


@pytest.mark.parametrize(
    "change",
    [
        {"supplier_ref": "SUP-2"},
        {"currency": "EUR"},
        {"purchase_order_ref": "PO-1"},
        {"lines": {"net_amount": Decimal("90.00"), "unit_price": Decimal("9.00")}},
        {"lines": {"tax_rate": Decimal("15"), "tax_amount": Decimal("15.00")}},
        {"lines": {"description": "Different work"}},
    ],
)
def test_a_material_change_invalidates_the_approval(change):
    """A material change to the record the payload is built from cannot reuse the approval.

    The normalized record is the only input, so this is where a change now has to be expressed: the
    request is no longer able to alter the payload, and a request that disagrees with the document
    stops before an approval exists.
    """
    acts, site = build()
    req = request()
    normalised = normalise(acts, req)
    _req, _payload, info = approved(acts, req)
    if "lines" in change:
        other = normalised.model_copy(
            update={"lines": _changed_line(normalised, **change["lines"])}
        )
    else:
        other = normalised.model_copy(update=change)
    payload = acts.build_payload(req, other)
    draft = acts.create_draft(req, payload)
    failure = refuses(
        acts, site, lambda: acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    )
    assert getattr(failure, "type", "") in ("ApprovalOwnershipMismatch", "PayloadChanged")


def test_a_draft_modified_after_approval_cannot_submit():
    acts, site = build()
    req, _payload, info, draft = ready(acts)
    site.documents[draft.document_name]["items"][0]["amount"] = "99.00"
    failure = refuses(acts, site, lambda: acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW))
    assert getattr(failure, "type", "") == "PayloadChanged"


# -- 4. posting boundary and consumption ---------------------------------------------------------
def test_a_direct_submit_without_an_approval_cannot_happen_through_the_activity():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    draft = acts.create_draft(req, payload)
    failure = refuses(acts, site, lambda: acts.submit_document(req, "", draft.document_name, WORKFLOW))
    assert getattr(failure, "type", "") in ("ApprovalNotFound", "")


def test_one_approval_authorizes_one_posting_operation():
    acts, site = build()
    req, _payload, info, draft = ready(acts)
    acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.POSTED
    failure = refuses(acts, site, lambda: acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW))
    assert getattr(failure, "type", "") in ("ApprovalRequired", "ApprovalAlreadyConsumed")


def test_two_racing_claims_cannot_both_win():
    svc = service()
    state = svc.request(
        identity=ApprovalIdentity(
            customer_id="cust-a",
            site="acme.frappe.test",
            legal_entity="ATL",
            company="Acme Trading LLC",
            process_id="proc-1",
            workflow_id="wf-1",
            doctype="Purchase Invoice",
            subject_ref="SUP-1:INV-1",
        ),
        financial={"totals": {"grand_total": "114.00"}},
        requested_by="agent",
        amount=Decimal("114.00"),
    )
    decide(svc, state)

    outcomes: list[str] = []

    def claim(operation: str) -> None:
        try:
            svc.claim_posting(
                state.approval_id,
                operation_id=operation,
                document_ref="PI-1",
                service_account_id="svc",
            )
            outcomes.append("claimed")
        except (ApprovalAlreadyConsumed, ConcurrentModification):
            outcomes.append("refused")

    threads = [threading.Thread(target=claim, args=(f"op-{index}",)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count("claimed") == 1, outcomes
    assert outcomes.count("refused") == 7


def test_the_service_account_cannot_post_without_its_scope():
    acts, site = build()
    req, _payload, info, draft = ready(acts)
    acts.gateway = None
    failure = refuses(acts, site, lambda: acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW))
    assert getattr(failure, "type", "") == "ScopeViolation"


# -- 5. verification ----------------------------------------------------------------------------
def test_unbalanced_gl_entries_are_not_a_verified_posting():
    site = FakeErpNextSite()
    acts, _ = build(site)
    req, payload, info, draft = ready(acts)
    acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    site.gl_entries[draft.document_name] = [
        {"name": "GLE-1", "account": "Creditors - ATL", "credit": 114.0, "debit": 0.0, "is_cancelled": 0}
    ]
    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False


def test_missing_gl_entries_are_not_a_verified_posting():
    site = FakeErpNextSite(skip_gl_entries=True)
    acts, _ = build(site)
    req, payload, info, draft = ready(acts)
    acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False


def test_a_legitimate_pre_approval_draft_stays_unsubmitted():
    acts, site = build()
    req = request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    draft = acts.create_draft(req, payload)
    assert draft.created is True
    assert site.documents[draft.document_name]["docstatus"] == 0
    assert site.submit_calls == 0
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.PENDING


# -- 6. a document the platform did not post ------------------------------------------------------
def test_a_document_already_submitted_is_never_resubmitted_or_claimed_as_success():
    site = FakeErpNextSite()
    acts, _ = build(site)
    req, _payload, info = approved(acts)
    payload = payload_for(acts, req)
    draft = acts.create_draft(req, payload)
    site.documents[draft.document_name]["docstatus"] = 1  # submitted outside the platform

    outcome = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert outcome.status == "previously_submitted"
    assert site.submit_calls == 0
    assert acts.approvals.get(info.approval_id).status is ApprovalStatus.FAILED


def test_a_cancelled_document_is_never_resubmitted():
    site = FakeErpNextSite()
    acts, _ = build(site)
    req, _payload, info = approved(acts)
    payload = payload_for(acts, req)
    draft = acts.create_draft(req, payload)
    site.documents[draft.document_name]["docstatus"] = 2
    outcome = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert outcome.status == "cancelled"
    assert site.submit_calls == 0


def test_a_read_back_failure_records_no_post_submit_figures():
    site = FakeErpNextSite()
    acts, _ = build(site)
    req, _payload, info = approved(acts)
    payload = payload_for(acts, req)
    draft = acts.create_draft(req, payload)
    original = site.handle

    def handle(request_):
        if site.submit_calls and request_.method == "GET":
            return __import__("httpx").Response(503, text="unavailable")
        return original(request_)

    site.handle = handle  # type: ignore[assignment]
    outcome = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert outcome.status == "ambiguous"
    record = [r for r in acts._evidence_log(req).records if r.kind == "submit_attempted"][-1]
    assert record.detail["read_back_available"] is False
    assert record.detail["read_back_grand_total"] == ""


def test_a_failed_finalization_is_not_reported_as_a_posting():
    from temporalio.exceptions import ApplicationError as TemporalError

    acts, _site = build()
    req, _payload, info, draft = ready(acts)
    acts.approvals.finalize = lambda *a, **k: (_ for _ in ()).throw(  # type: ignore[assignment]
        __import__("finance_platform.domain.approvals", fromlist=["ConcurrentModification"]).ConcurrentModification("store unavailable")
    )
    with pytest.raises(TemporalError) as exc:
        acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert exc.value.type == "ApprovalFinalizationFailed"
    assert exc.value.non_retryable is False


# -- 7. approval creation is idempotent ----------------------------------------------------------
def test_requesting_the_same_approval_twice_returns_one_record():
    acts, _site = build()
    req = request()
    payload = payload_for(acts, req)
    first = acts.request_approval(req, payload, WORKFLOW)
    second = acts.request_approval(req, payload, WORKFLOW)
    assert first.approval_id == second.approval_id
    assert first.payload_hash == second.payload_hash


def test_the_same_approval_id_cannot_cover_a_different_payload():
    from finance_platform.domain.approvals import InvalidApproval
    from finance_platform.domain.canonical import ApprovalIdentity, build_snapshot, snapshot_hash

    svc = service()
    identity = ApprovalIdentity(
        customer_id="cust-a",
        site="acme.frappe.test",
        legal_entity="ATL",
        company="Acme Trading LLC",
        process_id="proc-1",
        workflow_id="wf-1",
        doctype="Purchase Invoice",
        subject_ref="SUP-1:INV-1",
    )
    state = svc.request(
        identity=identity,
        financial={"totals": {"grand_total": "114.00"}},
        requested_by="agent",
        amount=Decimal("114.00"),
    )
    # A second request with a different financial content has a different id, and the store refuses
    # to overwrite an existing approval with a different payload.
    other = svc.request(
        identity=identity,
        financial={"totals": {"grand_total": "115.00"}},
        requested_by="agent",
        amount=Decimal("115.00"),
    )
    assert other.approval_id != state.approval_id
    assert svc.get(state.approval_id).request.payload_hash == snapshot_hash(
        build_snapshot(identity, {"totals": {"grand_total": "114.00"}})
    )

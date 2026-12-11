"""One composition of the WF-02 slice, shared by the contract tests that need a real Site.

The fake Site speaks the same HTTP shapes the adapter sends, so the adapter, its request, the
response and the verifier are all exercised rather than bypassed.
"""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal

from finance_platform.domain.approvals import ApprovalDecision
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
from finance_platform.integrations.erpnext.client import ErpNextClient, ErpNextCompanyBinding
from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.storage import InMemoryObjectStore
from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities
from tests.fakes import FakeErpNextSite, FakeEuron, FakeExtractor
from tests.harness import (
    PREPARER_ASSERTION,
    REVIEWER_ASSERTION,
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
                    legal_entities=(
                        LegalEntity(
                            "ATL",
                            "Acme Trading LLC",
                            "AE",
                            "USD",
                            payable_account="Creditors - ATL",
                            default_tax_account="VAT - ATL",
                            default_expense_account="Expenses - ATL",
                            default_cost_center="Main - ATL",
                        ),
                    ),
                    company_currency="USD",
                ),
                euron=EuronBinding(project_id="proj-a", agent_ids=("client-finance-agent",)),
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


def normalise(acts, req: APInvoiceRequest):
    """Extraction plus normalization: the record the payload is built from."""
    return acts.normalise_invoice(req, acts.extract_document(req))


def payload_for(acts, req: APInvoiceRequest):
    return acts.build_payload(req, normalise(acts, req))


def approve(acts, info, *, decision=ApprovalDecision.APPROVED):
    state = acts.approvals.get(info.approval_id)
    assert state is not None
    return decide(acts.approvals, state, decision=decision)


def submitted(acts, site, req: APInvoiceRequest | None = None):
    """The whole slice up to a submitted document: returns (request, payload, info, draft)."""
    req = req or request()
    payload = payload_for(acts, req)
    info = acts.request_approval(req, payload, WORKFLOW)
    approve(acts, info)
    draft = acts.create_draft(req, payload)
    outcome = acts.submit_document(req, info.approval_id, draft.document_name, WORKFLOW)
    assert outcome.docstatus == 1, outcome.detail
    return req, payload, info, draft

import json
from decimal import Decimal

import httpx
import pytest

from finance_platform.domain.finance_processes.ap_invoice import (
    InvoiceLine,
    SupplierInvoicePayload,
)
from finance_platform.integrations.base import (
    AuthenticationError,
    NotFoundError,
    TransientError,
    VerificationError,
)
from finance_platform.integrations.erpnext.client import ErpNextClient, ErpNextCompanyBinding
from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from tests.harness import PermissiveAuthorizer
from tests.fakes import FakeErpNextSite


def payload() -> SupplierInvoicePayload:
    return SupplierInvoicePayload(
        customer_id="cust-a",
        legal_entity="ATL",
        company="Acme Trading LLC",
        site="acme.frappe.test",
        supplier_ref="SUP-1",
        supplier_invoice_number="INV-1",
        invoice_date=__import__("datetime").date(2026, 12, 1),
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
            ),
        ),
        net_total=Decimal("100.00"),
        tax_total=Decimal("14.00"),
        grand_total=Decimal("114.00"),
        document_sha256="a" * 64,
        # The accounting meaning the platform verifies against: without these the expected effect
        # cannot be derived, and the verification refuses rather than checking only the balance.
        payable_account="Creditors - ATL",
        tax_account="VAT - ATL",
    )


def verify(erp: ErpNextClient, name: str):
    """Verify through the one path: the approved content, the resolved precision and the Company."""
    return erp.verify_posted(
        "Purchase Invoice",
        name,
        financial=payload().financial_projection(),
        precision=erp.currency_precision(company="Acme Trading LLC", currency="USD"),
        company="Acme Trading LLC",
    )


def client(site: FakeErpNextSite, *, timeout: float = 5.0) -> ErpNextClient:
    return ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        authorizer=PermissiveAuthorizer(),
        company_binding=ErpNextCompanyBinding(
            customer_id="cust-a", site="acme.frappe.test", site_base_url="https://erp.example.test",
            secret_path="customers/cust-a/erpnext", legal_entity="ATL",
            company="Acme Trading LLC", currency="USD",
        ),
        idempotency=InMemoryIdempotencyStore(),
        timeout=timeout,
        client=site.client(),
        sleep=lambda _s: None,
    )


def test_company_binding() -> ErpNextCompanyBinding:
    """A complete registry-shaped binding for isolated adapter transport tests."""
    return ErpNextCompanyBinding(
        customer_id="cust-a", site="acme.frappe.test",
        site_base_url="https://erp.example.test",
        secret_path="customers/cust-a/erpnext", legal_entity="ATL",
        company="Acme Trading LLC", currency="USD",
    )
def test_auth_header_is_a_frappe_token():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["correlation"] = request.headers.get("x-correlation-id")
        return httpx.Response(200, json={"data": {"name": "PI-1", "docstatus": 0, "company": "Acme Trading LLC"}})

    erp = ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        authorizer=PermissiveAuthorizer(),
        company_binding=test_company_binding(),
        idempotency=InMemoryIdempotencyStore(),
        client=httpx.Client(
            base_url="https://erp.example.test", transport=httpx.MockTransport(handler)
        ),
    )
    erp.get_document("Purchase Invoice", "PI-1")
    assert captured["auth"] == "token key:secret"


def test_missing_document_raises_not_found():
    site = FakeErpNextSite()
    with pytest.raises(NotFoundError):
        client(site).get_document("Purchase Invoice", "PI-404")


def test_draft_creation_is_idempotent_by_business_identity():
    site = FakeErpNextSite()
    erp = client(site)
    document = payload().to_erpnext_document()
    filters = [["bill_no", "=", "INV-1"], ["supplier", "=", "SUP-1"], ["company", "=", "Acme Trading LLC"]]

    first = erp.ensure_draft("Purchase Invoice", document, match_filters=filters)
    second = erp.ensure_draft("Purchase Invoice", document, match_filters=filters)

    assert first.created is True
    assert second.created is False
    assert first.document["name"] == second.document["name"]
    assert len(site.documents) == 1


def test_submit_then_verify_posting():
    site = FakeErpNextSite()
    erp = client(site)
    draft = erp.ensure_draft(
        "Purchase Invoice", payload().to_erpnext_document(), match_filters=[],
        idempotency_key="test-draft-1",
    )
    erp.submit_document("Purchase Invoice", draft.document["name"])
    verification = verify(erp, draft.document["name"])
    assert verification.verified is True
    assert verification.docstatus == 1
    assert verification.gl_entry_count == 3


def test_submitted_document_without_gl_entries_is_not_posted():
    site = FakeErpNextSite(skip_gl_entries=True)
    erp = client(site)
    draft = erp.ensure_draft(
        "Purchase Invoice", payload().to_erpnext_document(), match_filters=[],
        idempotency_key="test-draft-1",
    )
    erp.submit_document("Purchase Invoice", draft.document["name"])
    verification = verify(erp, draft.document["name"])
    assert verification.verified is False
    assert "missing posting" in verification.detail
    with pytest.raises(VerificationError):
        erp.require_posted("Purchase Invoice", draft.document["name"], financial=payload().financial_projection(), precision=erp.currency_precision(company="Acme Trading LLC", currency="USD"), company="Acme Trading LLC")


def test_amount_mismatch_after_submit_is_not_verified():
    site = FakeErpNextSite()
    erp = client(site)
    draft = erp.ensure_draft(
        "Purchase Invoice", payload().to_erpnext_document(), match_filters=[],
        idempotency_key="test-draft-1",
    )
    erp.submit_document("Purchase Invoice", draft.document["name"])
    site.documents[draft.document["name"]]["grand_total"] = 999.0
    verification = verify(erp, draft.document["name"])
    assert verification.verified is False
    assert "grand_total" in verification.detail


def test_submit_is_not_retried_on_server_error():
    site = FakeErpNextSite(submit_fails=True)
    erp = client(site)
    draft = erp.ensure_draft(
        "Purchase Invoice", payload().to_erpnext_document(), match_filters=[],
        idempotency_key="test-draft-1",
    )
    with pytest.raises(TransientError):
        erp.submit_document("Purchase Invoice", draft.document["name"])
    submits = [r for r in site.requests if r[0] == "POST" and r[1].endswith("/method/submit")]
    assert len(submits) == 1


def test_auth_failure_is_not_retried():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401, json={"exc_type": "AuthenticationError"})

    erp = ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        authorizer=PermissiveAuthorizer(),
        company_binding=test_company_binding(),
        idempotency=InMemoryIdempotencyStore(),
        client=httpx.Client(
            base_url="https://erp.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
    )
    with pytest.raises(AuthenticationError):
        erp.get_document("Purchase Invoice", "PI-1")
    assert len(calls) == 1


def test_transient_read_is_retried():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json={"data": {"name": "PI-1", "docstatus": 0, "company": "Acme Trading LLC"}})

    erp = ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        authorizer=PermissiveAuthorizer(),
        company_binding=test_company_binding(),
        idempotency=InMemoryIdempotencyStore(),
        client=httpx.Client(
            base_url="https://erp.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
    )
    assert erp.get_document("Purchase Invoice", "PI-1")["name"] == "PI-1"
    assert attempts["n"] == 2


def test_timeout_is_reported_as_transient():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    erp = ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        authorizer=PermissiveAuthorizer(),
        company_binding=test_company_binding(),
        idempotency=InMemoryIdempotencyStore(),
        client=httpx.Client(
            base_url="https://erp.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
    )
    with pytest.raises(TransientError):
        erp.get_document("Purchase Invoice", "PI-1")


# -- submit path selection (Frappe API v1 vs v2) ----------------------------


def test_default_submit_uses_the_v2_document_method():
    site = FakeErpNextSite()
    erp = client(site)
    draft = erp.ensure_draft(
        "Purchase Invoice", payload().to_erpnext_document(), match_filters=[],
        idempotency_key="test-draft-1",
    )
    erp.submit_document("Purchase Invoice", draft.document["name"])
    submits = [path for method, path in site.requests if path.endswith("/method/submit")]
    assert submits == [
        f"/api/v2/document/Purchase Invoice/{draft.document['name']}/method/submit"
    ]
    assert verify(erp, draft.document["name"]).verified


def test_v1_sites_still_submit_through_frappe_client_submit():
    site = FakeErpNextSite()
    erp = ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        authorizer=PermissiveAuthorizer(),
        idempotency=InMemoryIdempotencyStore(),
        api_version="v1",
        company_binding=ErpNextCompanyBinding(
            customer_id="cust-a", site="acme.frappe.test", site_base_url="https://erp.example.test",
            secret_path="customers/cust-a/erpnext", legal_entity="ATL",
            company="Acme Trading LLC", currency="USD",
        ),
        client=site.client(),
        sleep=lambda _s: None,
    )
    draft = erp.ensure_draft(
        "Purchase Invoice", payload().to_erpnext_document(), match_filters=[],
        idempotency_key="test-draft-1",
    )
    erp.submit_document("Purchase Invoice", draft.document["name"])
    assert ("POST", "/api/method/frappe.client.submit") in site.requests
    assert verify(erp, draft.document["name"]).verified


def test_unknown_api_version_is_refused():
    with pytest.raises(ValueError):
        ErpNextClient(
            "https://erp.example.test", api_key="k", api_secret="s", api_version="v3"
        )


def test_frappe_server_messages_are_surfaced_in_the_error():
    from finance_platform.integrations.base import PermanentError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            417,
            json={
                "exc_type": "ValidationError",
                "_server_messages": json.dumps(
                    [json.dumps({"message": "Supplier invoice number is mandatory"})]
                ),
            },
        )

    erp = ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        authorizer=PermissiveAuthorizer(),
        company_binding=test_company_binding(),
        idempotency=InMemoryIdempotencyStore(),
        client=httpx.Client(
            base_url="https://erp.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
    )
    with pytest.raises(PermanentError) as exc:
        erp.get_document("Purchase Invoice", "PI-1")
    assert "Supplier invoice number is mandatory" in str(exc.value)

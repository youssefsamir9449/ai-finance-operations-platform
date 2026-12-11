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
from finance_platform.integrations.erpnext.client import (
    ErpNextClient,
    ErpNextCompanyBinding,
    ErpRequestRefused,
)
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


def client(
    site: FakeErpNextSite, *, timeout: float = 5.0, api_version: str = "v2"
) -> ErpNextClient:
    return ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        api_version=api_version,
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


def company_binding() -> ErpNextCompanyBinding:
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
        company_binding=company_binding(),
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
        company_binding=company_binding(),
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
        company_binding=company_binding(),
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
        company_binding=company_binding(),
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
        company_binding=company_binding(),
        idempotency=InMemoryIdempotencyStore(),
        client=httpx.Client(
            base_url="https://erp.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
    )
    with pytest.raises(PermanentError) as exc:
        erp.get_document("Purchase Invoice", "PI-1")
    assert "Supplier invoice number is mandatory" in str(exc.value)



def test_fake_frappe_list_defaults_to_name_and_returns_only_requested_stored_fields():
    site = FakeErpNextSite()
    site.documents.update({
        "PI-FULL": {
            "name": "PI-FULL", "company": "Acme Trading LLC", "docstatus": 1,
            "bill_no": "INV-FULL",
        },
        "PI-SPARSE": {"name": "PI-SPARSE", "bill_no": "INV-SPARSE"},
    })
    http = site.client()
    default_rows = http.get("/api/resource/Purchase Invoice").json()["data"]
    assert default_rows == [{"name": "PI-FULL"}, {"name": "PI-SPARSE"}]

    selected_rows = http.get(
        "/api/resource/Purchase Invoice",
        params={"fields": json.dumps(["name", "docstatus", "company"])},
    ).json()["data"]
    assert selected_rows == [
        {"name": "PI-FULL", "docstatus": 1, "company": "Acme Trading LLC"},
        {"name": "PI-SPARSE"},
    ]


@pytest.mark.parametrize("api_version", ["v1", "v2"])
def test_ensure_draft_requests_explicit_lifecycle_and_company_projection_before_no_match_create(
    api_version,
):
    site = FakeErpNextSite()
    erp = client(site, api_version=api_version)
    filters = [
        ["bill_no", "=", "INV-1"],
        ["supplier", "=", "SUP-1"],
        ["company", "=", "Acme Trading LLC"],
    ]

    result = erp.ensure_draft(
        "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters
    )

    assert result.created is True
    assert type(result.document["docstatus"]) is int and result.document["docstatus"] == 0
    assert result.document["company"] == "Acme Trading LLC"
    assert json.loads(site.query_requests[0]["fields"]) == ["name", "docstatus", "company"]
    assert ["company", "=", "Acme Trading LLC"] in json.loads(
        site.query_requests[0]["filters"]
    )
    assert [method for method, path in site.requests if method == "POST"] == ["POST"]


@pytest.mark.parametrize("api_version", ["v1", "v2"])
def test_ensure_draft_adopts_one_existing_explicit_draft_only_after_fresh_read(api_version):
    site = FakeErpNextSite()
    existing = payload().to_erpnext_document()
    existing.update({
        "name": "PI-EXISTING",
        "doctype": "Purchase Invoice",
        "company": "Acme Trading LLC",
        "docstatus": 0,
    })
    site.documents["PI-EXISTING"] = existing
    erp = client(site, api_version=api_version)
    filters = [
        ["bill_no", "=", "INV-1"],
        ["supplier", "=", "SUP-1"],
        ["company", "=", "Acme Trading LLC"],
    ]

    result = erp.ensure_draft(
        "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters
    )

    assert result.created is False
    assert result.document["name"] == "PI-EXISTING"
    assert type(result.document["docstatus"]) is int and result.document["docstatus"] == 0
    assert result.document["company"] == "Acme Trading LLC"
    assert json.loads(site.query_requests[0]["fields"]) == ["name", "docstatus", "company"]
    assert ("GET", "/api/resource/Purchase Invoice/PI-EXISTING") in site.requests
    assert site.requests.count(("GET", "/api/resource/Purchase Invoice/PI-EXISTING")) == 1
    assert not [path for method, path in site.requests if method == "POST"]


@pytest.mark.parametrize(
    "status",
    [1, 2, "missing", None, False, True, 0.0, "0", "1", {"unexpected": "value"}],
    ids=["submitted", "cancelled", "missing", "null", "false", "true", "float-zero", "string-zero", "string-one", "malformed"],
)
def test_ensure_draft_refuses_matching_invoice_without_exact_integer_draft_status(status):
    site = FakeErpNextSite()
    existing = {
        "name": "PI-NON-DRAFT",
        "doctype": "Purchase Invoice",
        "company": "Acme Trading LLC",
        "bill_no": "INV-1",
        "supplier": "SUP-1",
    }
    if status != "missing":
        existing["docstatus"] = status
    site.documents["PI-NON-DRAFT"] = existing
    erp = client(site)
    filters = [
        ["bill_no", "=", "INV-1"],
        ["supplier", "=", "SUP-1"],
        ["company", "=", "Acme Trading LLC"],
    ]

    with pytest.raises(ErpRequestRefused, match="not explicitly Draft"):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters
        )

    assert json.loads(site.query_requests[0]["fields"]) == ["name", "docstatus", "company"]
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 1


def test_ensure_draft_detects_duplicates_when_site_caps_list_page_to_one():
    site = FakeErpNextSite(purchase_invoice_page_cap=1)
    for name in ("PI-FIRST", "PI-SECOND"):
        site.documents[name] = {
            "name": name,
            "doctype": "Purchase Invoice",
            "company": "Acme Trading LLC",
            "docstatus": 0,
            "bill_no": "INV-1",
            "supplier": "SUP-1",
        }
    erp = client(site)
    filters = [
        ["bill_no", "=", "INV-1"],
        ["supplier", "=", "SUP-1"],
        ["company", "=", "Acme Trading LLC"],
    ]

    with pytest.raises(ErpRequestRefused, match="across list pages"):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters
        )

    assert len(site.query_requests) == 2
    assert site.query_requests[1]["limit_start"] == "1"
    assert len(site.documents) == 2
    assert not [path for method, path in site.requests if method == "POST"]
    assert not [
        path for method, path in site.requests
        if path.endswith("/PI-FIRST") or path.endswith("/PI-SECOND")
    ]


def test_ensure_draft_refuses_multiple_matching_invoices_without_choosing_one():
    site = FakeErpNextSite()
    for name in ("PI-FIRST", "PI-SECOND"):
        site.documents[name] = {
            "name": name,
            "doctype": "Purchase Invoice",
            "company": "Acme Trading LLC",
            "docstatus": 0,
            "bill_no": "INV-1",
            "supplier": "SUP-1",
        }
    erp = client(site)
    filters = [
        ["bill_no", "=", "INV-1"],
        ["supplier", "=", "SUP-1"],
        ["company", "=", "Acme Trading LLC"],
    ]

    with pytest.raises(ErpRequestRefused, match="ambiguous adoption"):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters
        )

    assert len(site.documents) == 2
    assert not [path for method, path in site.requests if method == "POST"]
    assert not [path for method, path in site.requests if path.endswith("/PI-FIRST") or path.endswith("/PI-SECOND")]


@pytest.mark.parametrize(
    ("read_back", "message"),
    [
        (
            {"name": "PI-OTHER", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0},
            "identity",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Beta Trading LLC", "docstatus": 0},
            "Company",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 1},
            "Draft",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC"},
            "Draft",
        ),
    ],
    ids=["identity-changed", "company-changed", "submitted-on-read-back", "status-missing-on-read-back"],
)
def test_ensure_draft_refuses_candidate_when_fresh_document_read_does_not_prove_identity_company_and_draft(
    read_back, message
):
    site = FakeErpNextSite()
    site.documents["PI-EXISTING"] = {
        "name": "PI-EXISTING",
        "doctype": "Purchase Invoice",
        "company": "Acme Trading LLC",
        "docstatus": 0,
        "bill_no": "INV-1",
        "supplier": "SUP-1",
    }
    original = site.handle

    def handle(request):
        if request.method == "GET" and request.url.path.endswith("/PI-EXISTING"):
            site.requests.append(("GET", "/api/resource/Purchase Invoice/PI-EXISTING"))
            site.query_requests.append(dict(request.url.params))
            return httpx.Response(200, json={"data": read_back})
        return original(request)

    site.handle = handle
    erp = client(site)
    filters = [
        ["bill_no", "=", "INV-1"],
        ["supplier", "=", "SUP-1"],
        ["company", "=", "Acme Trading LLC"],
    ]

    with pytest.raises(ErpRequestRefused):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters
        )

    assert ("GET", "/api/resource/Purchase Invoice/PI-EXISTING") in site.requests
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 1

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
from finance_platform.domain.idempotency import (
    InMemoryIdempotencyStore,
    OperationState,
    UncertainOperation,
    fingerprint_of,
)
from tests.harness import PermissiveAuthorizer
from finance_platform.security.policy import OperationNotPermitted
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
    site: FakeErpNextSite,
    *,
    timeout: float = 5.0,
    api_version: str = "v2",
    idempotency_store: InMemoryIdempotencyStore | None = None,
    authorizer=None,
) -> ErpNextClient:
    return ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        api_version=api_version,
        authorizer=authorizer or PermissiveAuthorizer(),
        company_binding=ErpNextCompanyBinding(
            customer_id="cust-a", site="acme.frappe.test", site_base_url="https://erp.example.test",
            secret_path="customers/cust-a/erpnext", legal_entity="ATL",
            company="Acme Trading LLC", currency="USD",
        ),
        idempotency=idempotency_store or InMemoryIdempotencyStore(),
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
        return httpx.Response(200, json={"data": {"doctype": "Purchase Invoice", "name": "PI-1", "docstatus": 0, "company": "Acme Trading LLC"}})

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
        return httpx.Response(200, json={"data": {"doctype": "Purchase Invoice", "name": "PI-1", "docstatus": 0, "company": "Acme Trading LLC"}})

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
    assert result.document["bill_no"] == "INV-1"
    assert result.document["supplier"] == "SUP-1"
    assert site.match_requests == [{
        "company": "Acme Trading LLC", "bill_no": "INV-1", "supplier": "SUP-1"
    }]
    assert ("GET", "/api/method/finance_platform.api.find_purchase_invoice_matches") in site.requests
    assert not [path for method, path in site.requests if method == "GET" and path == "/api/resource/Purchase Invoice"]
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
    assert result.document["bill_no"] == "INV-1"
    assert result.document["supplier"] == "SUP-1"
    assert site.match_requests == [{
        "company": "Acme Trading LLC", "bill_no": "INV-1", "supplier": "SUP-1"
    }]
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

    with pytest.raises(ErpRequestRefused):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters
        )

    assert len(site.match_requests) == 1
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 1


def test_complete_match_detects_duplicates_even_when_normal_list_page_is_capped_to_one():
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

    with pytest.raises(ErpRequestRefused, match="multiple matching"):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters
        )

    assert len(site.match_requests) == 1
    assert not [path for method, path in site.requests if method == "GET" and path == "/api/resource/Purchase Invoice"]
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
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0, "bill_no": "INV-OTHER", "supplier": "SUP-1"},
            "bill_no",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0, "bill_no": "INV-1", "supplier": "SUP-OTHER"},
            "supplier",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0, "supplier": "SUP-1"},
            "bill_no",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0, "bill_no": "INV-1"},
            "supplier",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0, "bill_no": 42, "supplier": "SUP-1"},
            "bill_no",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0, "bill_no": "", "supplier": "SUP-1"},
            "bill_no",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0, "bill_no": "INV-1", "supplier": ["SUP-1"]},
            "supplier",
        ),
        (
            {"name": "PI-EXISTING", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0, "bill_no": "INV-1", "supplier": ""},
            "supplier",
        ),
    ],
    ids=[
        "identity-changed", "company-changed", "submitted-on-read-back", "status-missing-on-read-back",
        "bill-no-changed", "supplier-changed", "bill-no-missing", "supplier-missing",
        "bill-no-malformed", "bill-no-empty", "supplier-malformed", "supplier-empty",
    ],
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

    with pytest.raises(ErpRequestRefused, match=message):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters
        )

    assert ("GET", "/api/resource/Purchase Invoice/PI-EXISTING") in site.requests
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 1



def _match_message(*, company="Acme Trading LLC", bill_no="INV-1", supplier="SUP-1", matches=None, **overrides):
    rows = [] if matches is None else matches
    message = {
        "contract": "finance-platform.purchase-invoice-match.v2",
        "authorized": True,
        "company": company,
        "identity": {"bill_no": bill_no, "supplier": supplier},
        "complete": True,
        "overflow": False,
        "match_count": len(rows),
        "match_count_lower_bound": None,
        "matches": rows,
    }
    message.update(overrides)
    return {"message": message}


@pytest.mark.parametrize(
    ("mode", "status"),
    [
        ("missing", 404),
        ("disabled", 403),
        ("unauthorized", 403),
        ("runtime-unavailable", 503),
    ],
)
def test_missing_unauthorized_or_unavailable_complete_match_capability_never_creates(mode, status):
    store = InMemoryIdempotencyStore()
    site = FakeErpNextSite()
    if mode == "missing":
        site.match_lookup_enabled = False
    elif mode == "disabled":
        site.match_lookup_disabled = True
    else:
        site.match_lookup_status = status
    erp = client(site, idempotency_store=store)
    with pytest.raises(ErpRequestRefused, match="complete matching could not be established"):
        erp.ensure_draft(
            "Purchase Invoice",
            payload().to_erpnext_document(),
            match_filters=[],
            idempotency_key=f"match-{mode}",
        )
    record = store.get(f"match-{mode}")
    assert record is not None and record.state is OperationState.FAILED
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 0


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ({"data": []}, "message envelope"),
        (_match_message(complete=False), "complete"),
        (
            {"message": {
                "contract": "finance-platform.purchase-invoice-match.v2",
                "authorized": True, "company": "Acme Trading LLC",
                "identity": {"bill_no": "INV-1", "supplier": "SUP-1"},
                "match_count": 0, "matches": [],
            }},
            "malformed envelope",
        ),
        (_match_message(contract="finance-platform.purchase-invoice-match.v3"), "contract"),
        (_match_message(authorized=False), "authorised"),
        (_match_message(company="Other Company"), "different Company"),
        (_match_message(identity={"bill_no": "OTHER", "supplier": "SUP-1"}), "different invoice identity"),
        (_match_message(match_count=1), "matching result is complete"),
    ],
    ids=[
        "malformed-envelope", "incomplete", "missing-completeness-evidence",
        "unsupported-contract", "unauthorized-principal", "wrong-company", "wrong-identity",
        "count-does-not-match",
    ],
)
def test_malformed_or_unverifiable_complete_match_response_refuses_without_create(response, reason):
    site = FakeErpNextSite(match_lookup_response=response)
    erp = client(site)
    with pytest.raises(ErpRequestRefused, match=reason):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=[],
            idempotency_key="malformed-match",
        )
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 0


@pytest.mark.parametrize(
    "row",
    [
        {"doctype": "Sales Invoice", "name": "PI-1", "company": "Acme Trading LLC", "docstatus": 0},
        {"doctype": "Purchase Invoice", "name": "PI-1", "company": "Other Company", "docstatus": 0},
        {"doctype": "Purchase Invoice", "name": "", "company": "Acme Trading LLC", "docstatus": 0},
        {"doctype": "Purchase Invoice", "name": "PI-1", "company": "Acme Trading LLC", "docstatus": True},
        {"doctype": "Purchase Invoice", "name": "PI-1", "company": "Acme Trading LLC", "docstatus": 0.0},
        {"doctype": "Purchase Invoice", "name": "PI-1", "company": "Acme Trading LLC"},
    ],
    ids=["wrong-doctype", "foreign-company", "missing-identity", "boolean-status", "float-status", "missing-status"],
)
def test_complete_match_rejects_malformed_or_foreign_rows(row):
    site = FakeErpNextSite(match_lookup_response=_match_message(matches=[row]))
    erp = client(site)
    with pytest.raises(ErpRequestRefused):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=[],
            idempotency_key="bad-row",
        )
    assert not [path for method, path in site.requests if method == "POST"]


def test_complete_match_overflow_is_explicit_and_never_adopted():
    site = FakeErpNextSite()
    for name in ("PI-FIRST", "PI-SECOND", "PI-THIRD"):
        site.documents[name] = {
            "name": name,
            "doctype": "Purchase Invoice",
            "company": "Acme Trading LLC",
            "docstatus": 0,
            "bill_no": "INV-1",
            "supplier": "SUP-1",
        }
    erp = client(site)
    with pytest.raises(ErpRequestRefused, match="overflowed"):
        erp.find_purchase_invoice_matches(bill_no="INV-1", supplier="SUP-1")
    assert len(site.match_requests) == 1
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 3


def test_complete_match_refuses_site_page_cap_instead_of_accepting_partial_rows():
    site = FakeErpNextSite(match_lookup_page_cap=1)
    for name in ("PI-FIRST", "PI-SECOND"):
        site.documents[name] = {
            "name": name, "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
            "docstatus": 0, "bill_no": "INV-1", "supplier": "SUP-1",
        }
    erp = client(site)
    with pytest.raises(ErpRequestRefused, match="did not prove"):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=[],
            idempotency_key="site-page-cap",
        )
    assert len(site.match_requests) == 1
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 2


@pytest.mark.parametrize(
    "hidden_field",
    ["permission_hidden_invoice_names", "permission_query_hidden_invoice_names"],
    ids=["user-permission-filter", "custom-permission-query-filter"],
)
def test_hidden_stored_invoice_is_not_missed_when_normal_get_list_is_permission_filtered(hidden_field):
    site = FakeErpNextSite()
    site.documents["PI-HIDDEN"] = {
        "name": "PI-HIDDEN", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
        "docstatus": 0, "bill_no": "INV-1", "supplier": "SUP-1",
    }
    getattr(site, hidden_field).add("PI-HIDDEN")
    erp = client(site)
    filters = [
        ["bill_no", "=", "INV-1"], ["supplier", "=", "SUP-1"],
        ["company", "=", "Acme Trading LLC"],
    ]
    assert erp.find_documents(
        "Purchase Invoice", filters, fields=["name", "company"], limit=10
    ) == []
    result = erp.ensure_draft(
        "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters,
        idempotency_key=f"hidden-{hidden_field}",
    )
    assert result.created is False
    assert result.document["name"] == "PI-HIDDEN"
    assert len(site.documents) == 1
    assert not [path for method, path in site.requests if method == "POST"]


def test_hidden_invoice_and_missing_site_capability_refuses_instead_of_creating_duplicate():
    store = InMemoryIdempotencyStore()
    site = FakeErpNextSite(match_lookup_enabled=False)
    site.documents["PI-HIDDEN"] = {
        "name": "PI-HIDDEN", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
        "docstatus": 0, "bill_no": "INV-1", "supplier": "SUP-1",
    }
    site.permission_query_hidden_invoice_names.add("PI-HIDDEN")
    erp = client(site, idempotency_store=store)
    filters = [
        ["bill_no", "=", "INV-1"], ["supplier", "=", "SUP-1"],
        ["company", "=", "Acme Trading LLC"],
    ]
    assert erp.find_documents(
        "Purchase Invoice", filters, fields=["name", "company"], limit=10
    ) == []
    with pytest.raises(ErpRequestRefused):
        erp.ensure_draft(
            "Purchase Invoice", payload().to_erpnext_document(), match_filters=filters,
            idempotency_key="hidden-without-capability",
        )
    record = store.get("hidden-without-capability")
    assert record is not None and record.state is OperationState.FAILED
    assert len(site.documents) == 1
    assert not [path for method, path in site.requests if method == "POST"]


def test_uncertain_idempotency_record_is_not_retried_even_when_complete_lookup_says_no_match():
    store = InMemoryIdempotencyStore()
    document = payload().to_erpnext_document()
    key = "previously-uncertain"
    store.claim(
        key=key,
        operation="erpnext.ensure_draft.Purchase Invoice",
        fingerprint=fingerprint_of(document),
    )
    store.transition(
        key, expected=(OperationState.PENDING,), state=OperationState.UNCERTAIN,
        detail="previous create outcome unknown",
    )
    site = FakeErpNextSite()
    erp = client(site, idempotency_store=store)
    with pytest.raises(UncertainOperation):
        erp.ensure_draft(
            "Purchase Invoice", document, match_filters=[], idempotency_key=key
        )
    assert store.get(key).state is OperationState.UNCERTAIN
    assert not [path for method, path in site.requests if method == "POST"]


def test_complete_match_endpoint_is_bound_to_purchase_invoice_only_and_exact_parameters():
    site = FakeErpNextSite()
    erp = client(site)
    with pytest.raises(ErpRequestRefused):
        erp.request(
            "GET",
            "/api/method/finance_platform.api.find_purchase_invoice_matches",
            params={"company": "Other Company", "bill_no": "INV-1", "supplier": "SUP-1"},
        )
    assert not site.match_requests
    with pytest.raises(ErpRequestRefused):
        erp.request(
            "GET",
            "/api/method/finance_platform.api.find_purchase_invoice_matches",
            params={
                "company": "Acme Trading LLC", "bill_no": "INV-1", "supplier": "SUP-1",
                "doctype": "Sales Invoice",
            },
        )
    assert not site.match_requests


@pytest.mark.parametrize(
    "read_back",
    [
        {"name": "PI-RECORDED", "doctype": "Sales Invoice", "company": "Acme Trading LLC", "docstatus": 0},
        {"name": "PI-RECORDED", "company": "Acme Trading LLC", "docstatus": 0},
        {"name": "PI-RECORDED", "doctype": "Purchase Invoice", "docstatus": 0},
        {"name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 1},
        {"name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": True},
    ],
    ids=["wrong-doctype", "missing-doctype", "missing-company", "submitted", "boolean-status"],
)
def test_completed_idempotency_record_requires_fresh_identity_company_and_exact_draft_read(read_back):
    store = InMemoryIdempotencyStore()
    document = payload().to_erpnext_document()
    key = "completed-record-fresh-read"
    store.claim(
        key=key,
        operation="erpnext.ensure_draft.Purchase Invoice",
        fingerprint=fingerprint_of(document),
    )
    store.transition(
        key, expected=(OperationState.PENDING,), state=OperationState.SUCCEEDED,
        remote_ref="PI-RECORDED", detail="previously completed",
    )
    site = FakeErpNextSite()
    site.documents["PI-RECORDED"] = {
        "name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
        "docstatus": 0, "bill_no": "INV-1", "supplier": "SUP-1",
    }
    original = site.handle

    def handle(request):
        if request.method == "GET" and request.url.path.endswith("/PI-RECORDED"):
            site.requests.append(("GET", "/api/resource/Purchase Invoice/PI-RECORDED"))
            site.query_requests.append(dict(request.url.params))
            return httpx.Response(200, json={"data": read_back})
        return original(request)

    site.handle = handle
    erp = client(site, idempotency_store=store)
    with pytest.raises(ErpRequestRefused):
        erp.ensure_draft(
            "Purchase Invoice", document, match_filters=[], idempotency_key=key
        )
    completed = store.get(key)
    assert completed.state is OperationState.SUCCEEDED
    assert completed.remote_ref == "PI-RECORDED"
    assert completed.detail == "previously completed"
    assert ("GET", "/api/resource/Purchase Invoice/PI-RECORDED") in site.requests
    assert not site.match_requests
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 1



@pytest.mark.parametrize(
    ("read_back", "field_name"),
    [
        (
            {"name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
             "docstatus": 0, "bill_no": "INV-OTHER", "supplier": "SUP-1"},
            "bill_no",
        ),
        (
            {"name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
             "docstatus": 0, "bill_no": "INV-1", "supplier": "SUP-OTHER"},
            "supplier",
        ),
        (
            {"name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
             "docstatus": 0, "supplier": "SUP-1"},
            "bill_no",
        ),
        (
            {"name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
             "docstatus": 0, "bill_no": "INV-1"},
            "supplier",
        ),
        (
            {"name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
             "docstatus": 0, "bill_no": 17, "supplier": "SUP-1"},
            "bill_no",
        ),
        (
            {"name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
             "docstatus": 0, "bill_no": "INV-1", "supplier": ["SUP-1"]},
            "supplier",
        ),
    ],
    ids=[
        "wrong-bill-no", "wrong-supplier", "missing-bill-no", "missing-supplier",
        "malformed-bill-no", "malformed-supplier",
    ],
)
def test_completed_idempotency_record_refuses_wrong_supplier_invoice_business_identity(read_back, field_name):
    store = InMemoryIdempotencyStore()
    document = payload().to_erpnext_document()
    key = "completed-record-business-identity"
    store.claim(
        key=key,
        operation="erpnext.ensure_draft.Purchase Invoice",
        fingerprint=fingerprint_of(document),
    )
    store.transition(
        key, expected=(OperationState.PENDING,), state=OperationState.SUCCEEDED,
        remote_ref="PI-RECORDED", detail="previously completed",
    )
    site = FakeErpNextSite()
    site.documents["PI-RECORDED"] = {
        "name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
        "docstatus": 0, "bill_no": "INV-1", "supplier": "SUP-1",
    }
    original = site.handle

    def handle(request):
        if request.method == "GET" and request.url.path.endswith("/PI-RECORDED"):
            site.requests.append(("GET", "/api/resource/Purchase Invoice/PI-RECORDED"))
            site.query_requests.append(dict(request.url.params))
            return httpx.Response(200, json={"data": read_back})
        return original(request)

    site.handle = handle
    erp = client(site, idempotency_store=store)
    with pytest.raises(ErpRequestRefused, match=field_name):
        erp.ensure_draft(
            "Purchase Invoice", document, match_filters=[], idempotency_key=key
        )

    completed = store.get(key)
    assert completed.state is OperationState.SUCCEEDED
    assert completed.remote_ref == "PI-RECORDED"
    assert completed.detail == "previously completed"
    assert ("GET", "/api/resource/Purchase Invoice/PI-RECORDED") in site.requests
    assert not site.match_requests
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 1


def test_completed_idempotency_record_reuses_only_exact_supplier_invoice_identity():
    store = InMemoryIdempotencyStore()
    document = payload().to_erpnext_document()
    key = "completed-record-exact-business-identity"
    store.claim(
        key=key,
        operation="erpnext.ensure_draft.Purchase Invoice",
        fingerprint=fingerprint_of(document),
    )
    store.transition(
        key, expected=(OperationState.PENDING,), state=OperationState.SUCCEEDED,
        remote_ref="PI-RECORDED", detail="previously completed",
    )
    site = FakeErpNextSite()
    site.documents["PI-RECORDED"] = {
        "name": "PI-RECORDED", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
        "docstatus": 0, "bill_no": "INV-1", "supplier": "SUP-1",
    }
    erp = client(site, idempotency_store=store)

    result = erp.ensure_draft(
        "Purchase Invoice", document, match_filters=[], idempotency_key=key
    )

    assert result.created is False
    assert result.document["name"] == "PI-RECORDED"
    assert result.document["bill_no"] == "INV-1"
    assert result.document["supplier"] == "SUP-1"
    assert ("GET", "/api/resource/Purchase Invoice/PI-RECORDED") in site.requests
    assert not site.match_requests
    assert not [path for method, path in site.requests if method == "POST"]
    assert store.get(key).state is OperationState.SUCCEEDED


def corrupt_ensure_response(site, mutate):
    """Let the Site commit, then make the ensure response unverifiable on its way back.

    The atomic endpoint has already written the Purchase Invoice when the body is corrupted, which is
    exactly the case these tests are about: HTTP 200 that cannot prove what the Site did.
    """
    original = site.handle

    def handle(request):
        response = original(request)
        if request.method != "POST" or request.url.path != "/api/method/finance_platform.api.ensure_purchase_invoice_draft":
            return response
        return mutate(response)

    site.handle = handle
    return site


def _ensure_message_of(response):
    return dict(response.json()["message"])


@pytest.mark.parametrize(
    ("field_name", "returned_value"),
    [
        ("bill_no", "INV-OTHER"),
        ("supplier", "SUP-OTHER"),
        ("bill_no", None),
        ("supplier", None),
        ("bill_no", 17),
        ("bill_no", ""),
        ("supplier", ["SUP-1"]),
        ("supplier", ""),
    ],
    ids=[
        "changed-bill-no", "changed-supplier", "missing-bill-no", "missing-supplier",
        "malformed-bill-no", "empty-bill-no", "malformed-supplier", "empty-supplier",
    ],
)
def test_ensure_response_identity_mismatch_is_uncertain_and_never_retried(field_name, returned_value):
    store = InMemoryIdempotencyStore()
    site = FakeErpNextSite()

    def mutate(response):
        message = _ensure_message_of(response)
        message["identity"] = {**message["identity"], field_name: returned_value}
        return httpx.Response(response.status_code, json={"message": message})

    corrupt_ensure_response(site, mutate)
    erp = client(site, idempotency_store=store)
    document = payload().to_erpnext_document()
    key = f"create-response-{field_name}"

    with pytest.raises(TransientError, match="identity"):
        erp.ensure_draft(
            "Purchase Invoice", document, match_filters=[], idempotency_key=key
        )

    record = store.get(key)
    assert record is not None and record.state is OperationState.UNCERTAIN
    assert len(site.documents) == 1
    ensure_posts = [
        path for method, path in site.requests
        if method == "POST" and path == "/api/method/finance_platform.api.ensure_purchase_invoice_draft"
    ]
    assert len(ensure_posts) == 1

    # A retry with the same key does not send another create: reconciliation reads the invoice the
    # Site did commit, proves its identity, and settles the record. `created` stays False because this
    # call did not create it.
    reconciled = erp.ensure_draft(
        "Purchase Invoice", document, match_filters=[], idempotency_key=key
    )
    assert reconciled.created is False
    assert reconciled.document["name"] == next(iter(site.documents))
    assert store.get(key).state is OperationState.SUCCEEDED
    assert len(site.documents) == 1
    ensure_posts = [
        path for method, path in site.requests
        if method == "POST" and path == "/api/method/finance_platform.api.ensure_purchase_invoice_draft"
    ]
    assert len(ensure_posts) == 1


@pytest.mark.parametrize("field_name", ["bill_no", "supplier"])
def test_ensure_response_missing_identity_field_is_uncertain_and_not_retried(field_name):
    store = InMemoryIdempotencyStore()
    site = FakeErpNextSite()

    def mutate(response):
        message = _ensure_message_of(response)
        message["identity"] = {k: v for k, v in message["identity"].items() if k != field_name}
        return httpx.Response(response.status_code, json={"message": message})

    corrupt_ensure_response(site, mutate)
    erp = client(site, idempotency_store=store)
    document = payload().to_erpnext_document()
    key = f"create-response-missing-{field_name}"

    with pytest.raises(TransientError, match="identity"):
        erp.ensure_draft(
            "Purchase Invoice", document, match_filters=[], idempotency_key=key
        )

    record = store.get(key)
    assert record is not None and record.state is OperationState.UNCERTAIN
    assert len(site.documents) == 1
    ensure_posts = [
        path for method, path in site.requests
        if method == "POST" and path == "/api/method/finance_platform.api.ensure_purchase_invoice_draft"
    ]
    assert len(ensure_posts) == 1

    reconciled = erp.ensure_draft(
        "Purchase Invoice", document, match_filters=[], idempotency_key=key
    )
    assert reconciled.created is False
    assert reconciled.document["name"] == next(iter(site.documents))
    assert store.get(key).state is OperationState.SUCCEEDED
    assert len(site.documents) == 1
    ensure_posts = [
        path for method, path in site.requests
        if method == "POST" and path == "/api/method/finance_platform.api.ensure_purchase_invoice_draft"
    ]
    assert len(ensure_posts) == 1


@pytest.mark.parametrize(
    "response_mode",
    [
        "missing-company",
        "foreign-company",
        "missing-docstatus",
        "boolean-docstatus",
        "string-docstatus",
        "submitted-docstatus",
        "missing-envelope",
        "malformed-envelope",
        "non-json-body",
    ],
    ids=[
        "missing-company",
        "foreign-company",
        "missing-docstatus",
        "boolean-docstatus",
        "string-docstatus",
        "submitted-docstatus",
        "missing-envelope",
        "envelope-is-not-an-object",
        "non-json",
    ],
)
def test_successful_ensure_with_unverifiable_response_is_uncertain_and_reconciled(response_mode):
    store = InMemoryIdempotencyStore()
    site = FakeErpNextSite()

    def mutate(response):
        # FakeErpNextSite has already persisted the valid Purchase Invoice. Only the response
        # travelling back to this client is corrupted or made unverifiable.
        if response_mode == "non-json-body":
            return httpx.Response(response.status_code, text="not a JSON response")
        if response_mode == "missing-envelope":
            return httpx.Response(response.status_code, json={"message": "created"})
        if response_mode == "malformed-envelope":
            return httpx.Response(response.status_code, json={"message": ["created"]})

        message = _ensure_message_of(response)
        if response_mode == "missing-company":
            message.pop("company", None)
        elif response_mode == "foreign-company":
            message["company"] = "Other Company"
        elif response_mode == "missing-docstatus":
            message.pop("docstatus", None)
        elif response_mode == "boolean-docstatus":
            message["docstatus"] = True
        elif response_mode == "string-docstatus":
            message["docstatus"] = "0"
        elif response_mode == "submitted-docstatus":
            message["docstatus"] = 1
        else:  # pragma: no cover - protects the fixture if the parameter list is edited
            raise AssertionError(f"unhandled response mode: {response_mode}")
        return httpx.Response(response.status_code, json={"message": message})

    corrupt_ensure_response(site, mutate)
    erp = client(site, idempotency_store=store)
    document = payload().to_erpnext_document()
    key = f"post-response-validation-{response_mode}"

    # The first call must not return a DraftResult at all: HTTP 200 does not prove that the
    # response carries a document whose Company and lifecycle can be trusted.
    with pytest.raises(TransientError, match="could not be validated") as raised:
        erp.ensure_draft(
            "Purchase Invoice", document, match_filters=[], idempotency_key=key
        )
    assert raised.value.retryable is True
    assert raised.value.operation == "ensure Purchase Invoice response validation"

    record = store.get(key)
    assert record is not None and record.state is OperationState.UNCERTAIN
    assert len(site.documents) == 1
    persisted = next(iter(site.documents.values()))
    assert persisted["doctype"] == "Purchase Invoice"
    assert persisted["company"] == "Acme Trading LLC"
    assert persisted["docstatus"] == 0
    assert persisted["bill_no"] == "INV-1"
    assert persisted["supplier"] == "SUP-1"
    document_name = persisted["name"]

    ensure_posts = [
        path for method, path in site.requests
        if method == "POST" and path == "/api/method/finance_platform.api.ensure_purchase_invoice_draft"
    ]
    assert len(ensure_posts) == 1

    # The stored document remains readable. A retry may leave UNCERTAIN only after the
    # complete-match contract and a fresh authorized GET prove that exact same invoice.
    read_back = erp.get_document("Purchase Invoice", document_name)
    assert read_back["name"] == document_name
    assert read_back["bill_no"] == "INV-1"
    assert read_back["supplier"] == "SUP-1"

    fresh_key_result = erp.ensure_draft(
        "Purchase Invoice", document, match_filters=[],
        idempotency_key=f"{key}-fresh-key",
    )
    assert fresh_key_result.created is False
    assert fresh_key_result.document["name"] == document_name
    assert store.get(key).state is OperationState.UNCERTAIN

    same_key_result = erp.ensure_draft(
        "Purchase Invoice", document, match_filters=[], idempotency_key=key
    )
    assert same_key_result.created is False
    assert same_key_result.document["name"] == document_name
    assert store.get(key).state is OperationState.SUCCEEDED
    assert store.get(key).remote_ref == document_name
    assert len(site.documents) == 1
    ensure_posts = [
        path for method, path in site.requests
        if method == "POST" and path == "/api/method/finance_platform.api.ensure_purchase_invoice_draft"
    ]
    assert len(ensure_posts) == 1


class ReadOnlyCustomerAuthorizer(PermissiveAuthorizer):
    """Allow invoice matching but refuse the later create before any HTTP request."""

    def authorize(self, operation: str) -> None:
        if operation == "erpnext.create_draft":
            raise OperationNotPermitted("this authority grants reads but not draft creation")


def test_create_authorization_refused_before_post_is_failed_not_uncertain():
    store = InMemoryIdempotencyStore()
    site = FakeErpNextSite()
    erp = client(
        site,
        idempotency_store=store,
        authorizer=ReadOnlyCustomerAuthorizer(),
    )
    key = "create-authorization-refused-before-send"

    with pytest.raises(ErpRequestRefused, match="authorization was refused before the request was sent") as raised:
        erp.ensure_draft(
            "Purchase Invoice",
            payload().to_erpnext_document(),
            match_filters=[],
            idempotency_key=key,
        )

    assert isinstance(raised.value.__cause__, OperationNotPermitted)
    record = store.get(key)
    assert record is not None and record.state is OperationState.FAILED
    assert site.match_requests
    assert not [path for method, path in site.requests if method == "POST"]
    assert len(site.documents) == 0


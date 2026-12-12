"""The atomic ensure capability, from the platform's side.

What these tests can prove: the request the platform sends, what it accepts as proof, and what it
reports as `created`. What they cannot prove: that two transactions cannot commit two invoices with
the same identity - that is the Site's database, and the tests for it are in
`tests/integration/test_purchase_invoice_identity_concurrency.py`.
"""

from __future__ import annotations

import httpx
import pytest

from finance_platform.domain.idempotency import InMemoryIdempotencyStore, OperationState
from finance_platform.integrations.base import PermanentError, TransientError
from finance_platform.integrations.erpnext.client import (
    PURCHASE_INVOICE_CAPABILITY_CONTRACT,
    PURCHASE_INVOICE_ENSURE_CONTRACT,
    ErpRequestRefused,
)
from finance_platform.integrations.readiness import check_customer_purchase_invoice_identity
from tests.contracts.test_erpnext_adapter import client, payload
from tests.fakes import FakeErpNextSite

IDENTITY_FILTERS = [
    ["bill_no", "=", "INV-1"],
    ["supplier", "=", "SUP-1"],
    ["company", "=", "Acme Trading LLC"],
]


def ensure(site: FakeErpNextSite, **kwargs):
    erp = client(site, idempotency_store=kwargs.pop("store", InMemoryIdempotencyStore()))
    document = payload().to_erpnext_document()
    return erp.ensure_draft("Purchase Invoice", document, match_filters=IDENTITY_FILTERS, **kwargs)


# -- what the platform sends -------------------------------------------
def test_the_ensure_request_carries_only_the_identity_and_the_document():
    site = FakeErpNextSite()
    ensure(site)
    assert len(site.ensure_requests) == 1
    body = site.ensure_requests[0]
    assert set(body) == {"company", "bill_no", "supplier", "document"}
    assert body["company"] == "Acme Trading LLC"
    assert body["bill_no"] == "INV-1"
    assert body["supplier"] == "SUP-1"
    assert "docstatus" not in body["document"]
    # The generic create route is no longer the write path.
    assert not [path for method, path in site.requests if method == "POST" and path == "/api/resource/Purchase Invoice"]


def test_the_ensure_route_refuses_query_parameters():
    site = FakeErpNextSite()
    erp = client(site, idempotency_store=InMemoryIdempotencyStore())
    with pytest.raises(ErpRequestRefused):
        erp.request(
            "POST",
            "/api/method/finance_platform.api.ensure_purchase_invoice_draft",
            params={"company": "Acme Trading LLC"},
            json={"company": "Acme Trading LLC", "bill_no": "INV-1", "supplier": "SUP-1", "document": {}},
        )
    assert not site.ensure_requests


def test_the_ensure_route_refuses_a_body_that_is_not_exactly_the_contract():
    site = FakeErpNextSite()
    erp = client(site, idempotency_store=InMemoryIdempotencyStore())
    for body in (
        {"company": "Acme Trading LLC", "bill_no": "INV-1", "supplier": "SUP-1"},
        {
            "company": "Acme Trading LLC",
            "bill_no": "INV-1",
            "supplier": "SUP-1",
            "document": {},
            "docstatus": 1,
        },
        {"company": "Other Company", "bill_no": "INV-1", "supplier": "SUP-1", "document": {}},
        {"company": "Acme Trading LLC", "bill_no": "", "supplier": "SUP-1", "document": {}},
    ):
        with pytest.raises(ErpRequestRefused):
            erp.request(
                "POST",
                "/api/method/finance_platform.api.ensure_purchase_invoice_draft",
                json=body,
            )
    assert not site.ensure_requests


def test_the_ensure_route_is_post_only():
    site = FakeErpNextSite()
    erp = client(site, idempotency_store=InMemoryIdempotencyStore())
    with pytest.raises(ErpRequestRefused):
        erp.request("GET", "/api/method/finance_platform.api.ensure_purchase_invoice_draft")


# -- created is the Site's answer, not the writer's callback -----------
def test_created_is_true_when_the_site_created_the_invoice():
    site = FakeErpNextSite()
    result = ensure(site)
    assert result.created is True
    assert result.document["name"] == next(iter(site.documents))
    assert result.document["docstatus"] == 0


def test_created_is_false_when_the_site_returned_an_invoice_that_already_owned_the_identity():
    """The writer invoked its create callback; the Site says another actor got there first."""
    site = FakeErpNextSite()
    site.ensure_winner = ("PI-9001", 0)
    site.documents["PI-9001"] = {
        "name": "PI-9001",
        "doctype": "Purchase Invoice",
        "company": "Acme Trading LLC",
        "bill_no": "INV-1",
        "supplier": "SUP-1",
        "docstatus": 0,
    }
    result = ensure(site)
    assert result.created is False
    assert result.document["name"] == "PI-9001"
    assert len(site.documents) == 1


def test_a_second_call_after_a_lost_response_does_not_report_created():
    site = FakeErpNextSite()
    store = InMemoryIdempotencyStore()
    first = ensure(site, store=store)
    assert first.created is True
    second = ensure(site, store=store)
    assert second.created is False
    assert second.document["name"] == first.document["name"]
    assert len(site.documents) == 1
    assert len(site.ensure_requests) == 1


def test_a_submitted_owner_is_refused_and_nothing_is_created():
    site = FakeErpNextSite()
    site.ensure_winner = ("PI-7000", 1)
    store = InMemoryIdempotencyStore()
    with pytest.raises(PermanentError):
        ensure(site, store=store)
    assert site.documents == {}
    record = store.get("draft:Purchase Invoice:bill_no=INV-1:supplier=SUP-1:company=Acme Trading LLC")
    assert record is not None and record.state is OperationState.FAILED


# -- the capability probe ----------------------------------------------
def test_the_capability_probe_reads_the_sites_contract():
    site = FakeErpNextSite()
    erp = client(site)
    answer = erp.probe_purchase_invoice_ensure_capability()
    assert answer["contract"] == PURCHASE_INVOICE_CAPABILITY_CONTRACT
    assert answer["ensure_contract"] == PURCHASE_INVOICE_ENSURE_CONTRACT
    assert answer["uniqueness"] == "database primary key of the identity DocType"


@pytest.mark.parametrize(
    ("change", "value"),
    [
        ("contract", "finance-platform.purchase-invoice-identity-capability.v4"),
        ("ensure_contract", "finance-platform.purchase-invoice-ensure.v0"),
        ("match_contract", "finance-platform.purchase-invoice-match.v0"),
        ("identity_doctype", "Something Else"),
        ("uniqueness", "a python lock"),
        ("database", "sqlite"),
        ("database", "postgres"),
        ("frappe_version", "17.0.0"),
        ("frappe_version", "not-a-version"),
        ("frappe_version", "15.130.1garbage"),
        ("database_version", "10.5.9-MariaDB"),
        ("database_version", "10.11.8garbage"),
        ("transaction_isolation", ""),
        ("doctype_installed", False),
        ("schema_columns", ["name", "reservation_key"]),
        ("identity_primary_key", ["reservation_key"]),
        ("identity_autoname", "hash"),
        ("identity_unique_field", "bill_no"),
        ("schema_verified", False),
        ("backfill_patch", "another.patch"),
        ("backfill_completed", False),
        ("backfill_coverage_verified", False),
        ("backfill_invoice_count", -1),
        ("backfill_reservation_count", -1),
        ("ready", False),
        ("authorized_as", ""),
    ],
)
def test_a_site_that_cannot_honour_the_contract_is_refused(change, value):
    site = FakeErpNextSite()
    site.capability_response = {**site._capability_message(), change: value}
    with pytest.raises(ErpRequestRefused):
        client(site).probe_purchase_invoice_ensure_capability()


def test_frappe_16_requires_mariadb_11_8_or_newer():
    site = FakeErpNextSite()
    site.capability_response = {
        **site._capability_message(),
        "frappe_version": "16.63.0",
        "database_version": "11.8.2-MariaDB",
    }
    answer = client(site).probe_purchase_invoice_ensure_capability()
    assert answer["frappe_version"] == "16.63.0"
    assert answer["database_version"] == "11.8.2-MariaDB"

    site.capability_response = {**site.capability_response, "database_version": "10.11.8-MariaDB"}
    with pytest.raises(ErpRequestRefused, match="below the supported minimum"):
        client(site).probe_purchase_invoice_ensure_capability()


def test_postgres_capability_is_refused_for_supported_erpnext_releases():
    site = FakeErpNextSite()
    site.capability_response = {
        **site._capability_message(),
        "database": "postgres",
        "database_version": "15.6",
        "transaction_isolation": "read committed",
    }
    with pytest.raises(ErpRequestRefused, match="PostgreSQL is not supported"):
        client(site).probe_purchase_invoice_ensure_capability()


def test_capability_rejects_missing_readiness_fields():
    site = FakeErpNextSite()
    site.capability_response = {
        key: value for key, value in site._capability_message().items()
        if key != "backfill_completed"
    }
    with pytest.raises(ErpRequestRefused, match="malformed envelope"):
        client(site).probe_purchase_invoice_ensure_capability()


def test_an_absent_capability_endpoint_is_a_refusal_not_a_pass():
    site = FakeErpNextSite()
    site.capability_enabled = False
    with pytest.raises(PermanentError):
        client(site).probe_purchase_invoice_ensure_capability()


# -- readiness ---------------------------------------------------------
def test_readiness_reports_the_identity_capability_available():
    check = check_customer_purchase_invoice_identity(client(FakeErpNextSite()))
    assert check.available is True


def test_readiness_fails_closed_when_the_site_cannot_reserve_identities():
    site = FakeErpNextSite()
    site.capability_response = {**site._capability_message(), "uniqueness": "a python lock"}
    check = check_customer_purchase_invoice_identity(client(site))
    assert check.available is False
    assert "identity reservation" in check.detail


def test_readiness_fails_closed_when_the_client_cannot_probe():
    class Bare:
        company_binding = object()

    check = check_customer_purchase_invoice_identity(Bare())
    assert check.available is False
    assert "probe" in check.detail


def test_a_client_without_a_company_binding_cannot_probe_the_capability():
    class Unbound:
        company_binding = None

    assert check_customer_purchase_invoice_identity(Unbound()).available is False


def test_the_ensure_response_is_not_trusted_without_a_draft_docstatus():
    site = FakeErpNextSite()

    def mutate(response):
        message = dict(response.json()["message"])
        message["docstatus"] = 1
        return httpx.Response(response.status_code, json={"message": message})

    original = site.handle

    def handle(request):
        response = original(request)
        if request.url.path.endswith("ensure_purchase_invoice_draft"):
            return mutate(response)
        return response

    site.handle = handle
    with pytest.raises(TransientError):
        ensure(site)


@pytest.mark.parametrize(
    ("change", "value"),
    [
        ("innodb_snapshot_isolation", "ON"),
        ("innodb_snapshot_isolation", "unknown"),
        ("runtime_hook_registered", False),
        ("runtime_hook_expected", "another.handler"),
        ("runtime_hook_handlers", ["another.handler"]),
        ("readiness_errors", ["hook missing"]),
    ],
)
def test_capability_parser_refuses_unsafe_snapshot_or_runtime_hook_evidence(change, value):
    site = FakeErpNextSite()
    site.capability_response = {**site._capability_message(), change: value}
    with pytest.raises(ErpRequestRefused):
        client(site).probe_purchase_invoice_ensure_capability()


def test_capability_parser_accepts_explicit_not_available_snapshot_on_old_mariadb():
    site = FakeErpNextSite()
    site.capability_response = {
        **site._capability_message(),
        "database_version": "10.6.6-MariaDB",
        "innodb_snapshot_isolation": "not_available",
    }
    answer = client(site).probe_purchase_invoice_ensure_capability()
    assert answer["innodb_snapshot_isolation"] == "not_available"


def test_capability_parser_rejects_not_available_when_mariadb_has_snapshot_setting():
    site = FakeErpNextSite()
    site.capability_response = {
        **site._capability_message(),
        "innodb_snapshot_isolation": "not_available",
    }
    with pytest.raises(ErpRequestRefused, match="did not prove innodb_snapshot_isolation=OFF"):
        client(site).probe_purchase_invoice_ensure_capability()

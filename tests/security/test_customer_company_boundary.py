"""Company-bound customer ERPNext operations, tested at the actual HTTP boundary."""

from __future__ import annotations

import json

import httpx
import pytest

from finance_platform.integrations.base import RetryPolicy
from finance_platform.integrations.erpnext.client import ErpNextClient, ErpNextCompanyBinding, ErpRequestRefused
from finance_platform.security.authorization import AuthorizationBoundary
from tests.fakes import FakeErpNextSite

SITE = "https://erp.example.test"
A = "Acme Trading LLC"
B = "Beta Trading LLC"
READ = "erpnext.read_document"
WRITE = "erpnext.create_draft"
GL = "erpnext.read_gl"
SUBMIT = "erpnext.submit_document"


class CompanyAuthorizer:
    boundary = AuthorizationBoundary.CUSTOMER
    customer_id = "cust-a"
    site = "acme.frappe.test"
    transport_base_url = SITE
    credential_ref = "customers/cust-a/erpnext"

    def __init__(self, company=A, legal_entity="ATL", allowed=None):
        self.company = company
        self.company_currency = "USD"
        self.legal_entity = legal_entity
        self.allowed = frozenset(allowed or (READ, WRITE, GL, SUBMIT))

    def authorize(self, operation):
        if operation not in self.allowed:
            from finance_platform.security.policy import OperationNotPermitted
            raise OperationNotPermitted(operation)


def make(site, company=A, *, api_version="v2", allowed=None):
    legal_entity = "ATL" if company == A else "BTL"
    client = ErpNextClient(
        SITE, api_key="key", api_secret="secret", api_version=api_version,
        company_binding=ErpNextCompanyBinding(
            customer_id="cust-a", site="acme.frappe.test", site_base_url=SITE,
            secret_path="customers/cust-a/erpnext", legal_entity=legal_entity,
            company=company, currency="USD",
        ),
        authorizer=CompanyAuthorizer(company, legal_entity, allowed),
        client=site.client(), retry_policy=RetryPolicy(max_attempts=1), sleep=lambda _s: None,
    )
    return client


def methods(site, method):
    return [path for verb, path in site.requests if verb == method]


def test_unfiltered_list_is_company_restricted_and_foreign_rows_are_excluded():
    site = FakeErpNextSite()
    site.documents.update({
        "PI-A": {"name": "PI-A", "company": A},
        "PI-B": {"name": "PI-B", "company": B},
    })
    rows = make(site).find_documents("Purchase Invoice", [], fields=["name"])
    assert [row["name"] for row in rows] == ["PI-A"]
    assert ["company", "=", A] in json.loads(site.query_requests[0]["filters"])


@pytest.mark.parametrize("operator,value", [
    ("!=", A), ("like", "%"), ("in", [A, B]), (">", A),
])
def test_company_filter_loosening_operators_are_refused(operator, value):
    site = FakeErpNextSite()
    with pytest.raises(ErpRequestRefused):
        make(site).request(
            "GET", "/api/resource/Purchase Invoice",
            params={"filters": json.dumps([["company", operator, value]])},
        )
    assert site.requests == []


def test_company_b_filter_is_refused_for_list_and_count():
    for path in ("/api/resource/Purchase Invoice", "/api/v2/doctype/GL Entry/count"):
        site = FakeErpNextSite()
        with pytest.raises(ErpRequestRefused):
            make(site).request(
                "GET", path, params={"filters": json.dumps([["company", "=", B]])}
            )
        assert site.requests == []


def test_count_uses_the_same_company_filter():
    site = FakeErpNextSite()
    site.gl_entries["A"] = [{"name": "GL-A", "company": A}]
    site.gl_entries["B"] = [{"name": "GL-B", "company": B}]
    assert make(site).count_documents("GL Entry", []) == 1
    assert ["company", "=", A] in json.loads(site.query_requests[0]["filters"])


@pytest.mark.parametrize("company", [B, None])
def test_get_refuses_foreign_or_unattributed_document(company):
    site = FakeErpNextSite()
    site.documents["PI-1"] = {"name": "PI-1", "doctype": "Purchase Invoice", "company": company}
    if company is None:
        site.omit_company_on_reads = True
    with pytest.raises(ErpRequestRefused):
        make(site).get_document("Purchase Invoice", "PI-1")
    assert methods(site, "GET") == ["/api/resource/Purchase Invoice/PI-1"]


def test_create_requires_matching_company_and_checks_response():
    site = FakeErpNextSite()
    assert make(site).create_document("Purchase Invoice", {"company": A})["company"] == A
    assert methods(site, "POST") == ["/api/resource/Purchase Invoice"]
    other = FakeErpNextSite()
    with pytest.raises(ErpRequestRefused):
        make(other).create_document("Purchase Invoice", {"company": B})
    assert other.requests == []


def test_update_reads_and_validates_owner_before_put():
    site = FakeErpNextSite()
    site.documents["PI-A"] = {"name": "PI-A", "doctype": "Purchase Invoice", "company": A, "docstatus": 0}
    updated = make(site).update_document("Purchase Invoice", "PI-A", {"remarks": "ok"})
    assert updated["remarks"] == "ok"
    assert updated["docstatus"] == 0
    assert methods(site, "GET") == ["/api/resource/Purchase Invoice/PI-A"]
    assert methods(site, "PUT") == ["/api/resource/Purchase Invoice/PI-A"]


def test_update_foreign_or_unreadable_document_never_puts():
    site = FakeErpNextSite()
    site.documents["PI-B"] = {"name": "PI-B", "company": B}
    with pytest.raises(ErpRequestRefused):
        make(site).update_document("Purchase Invoice", "PI-B", {"remarks": "no"})
    assert methods(site, "PUT") == []
    failed = FakeErpNextSite(read_fails=True)
    with pytest.raises(Exception):
        make(failed).update_document("Purchase Invoice", "PI-404", {"remarks": "no"})
    assert methods(failed, "PUT") == []


def test_update_cannot_reassign_company():
    site = FakeErpNextSite()
    with pytest.raises(ErpRequestRefused):
        make(site).update_document("Purchase Invoice", "PI-1", {"company": B})
    assert site.requests == []


def test_precision_is_company_and_currency_bound():
    site = FakeErpNextSite()
    client = make(site)
    for company, currency in ((B, "USD"), (A, "EUR")):
        with pytest.raises(ErpRequestRefused):
            client.request(
                "GET", "/api/method/finance_platform.api.get_company_gl_precision",
                params={"company": company, "currency": currency, "field": "debit"},
            )
    assert site.requests == []


def test_submit_foreign_document_reads_but_never_posts():
    site = FakeErpNextSite()
    site.documents["PI-B"] = {"name": "PI-B", "company": B}
    with pytest.raises(ErpRequestRefused):
        make(site).request("POST", "/api/v2/document/Purchase Invoice/PI-B/method/submit", json={})
    assert methods(site, "GET") == ["/api/resource/Purchase Invoice/PI-B"]
    assert methods(site, "POST") == []


def test_two_legal_entity_clients_on_one_site_remain_isolated():
    site = FakeErpNextSite()
    site.documents.update({"PI-A": {"name": "PI-A", "company": A}, "PI-B": {"name": "PI-B", "company": B}})
    assert [r["name"] for r in make(site, A).find_documents("Purchase Invoice", [])] == ["PI-A"]
    assert [r["name"] for r in make(site, B).find_documents("Purchase Invoice", [])] == ["PI-B"]


def test_missing_company_binding_fails_closed():
    site = FakeErpNextSite()
    client = ErpNextClient(SITE, api_key="key", api_secret="secret", authorizer=CompanyAuthorizer(), client=site.client())
    with pytest.raises(ErpRequestRefused):
        client.request("GET", "/api/resource/Purchase Invoice")
    assert site.requests == []


def test_authorizer_must_match_immutable_company_binding():
    site = FakeErpNextSite()
    with pytest.raises(Exception):
        ErpNextClient(
            SITE, api_key="key", api_secret="secret",
            company_binding=ErpNextCompanyBinding(
                customer_id="cust-a", site="acme.frappe.test", site_base_url=SITE,
                secret_path="customers/cust-a/erpnext", legal_entity="ATL", company=A, currency="USD",
            ),
            authorizer=CompanyAuthorizer(B, "BTL"), client=site.client(),
        )
    assert site.requests == []


def test_agent_company_cannot_override_trusted_binding():
    site = FakeErpNextSite()
    with pytest.raises(ErpRequestRefused):
        make(site).create_document("Purchase Invoice", {"company": B})
    assert site.requests == []

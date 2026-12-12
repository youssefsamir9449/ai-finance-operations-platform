"""Each boundary declares its own route parameter policy, and none widens another.

`ROUTE_PARAMS` used to be one dictionary shared by the agency transport and the CRM client, so a
parameter added for one silently became acceptable at the other. Each client now declares its own
policy, and a customer Site declares a third with routes the others do not have. These tests hold the
separation, the default-deny for parameters nobody declared, and the JSON shapes a parameter must have.
"""

from __future__ import annotations

from typing import Any

import pytest

from finance_platform.integrations.erpnext.agency import (
    AGENCY_COMPANY_SCOPED_DOCTYPES,
    AGENCY_REQUIRED_DOCTYPES,
    AGENCY_ROUTE_PARAMS,
    PROJECT,
    QUOTATION,
    AgencyRequestRefused,
    AgencySiteTransport,
    _AgencySiteClient,
)
from finance_platform.integrations.erpnext.client import (
    ERP_ROUTE_PARAMS,
    ErpNextClient,
    ErpRequestRefused,
)
from finance_platform.integrations.frappe_crm.client import (
    CRM_REQUIRED_DOCTYPES,
    CRM_ROUTE_PARAMS,
    CRM_LEAD,
    CrmRequestRefused,
    FrappeCrmClient,
)
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from tests.fakes import FakeErpNextSite
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
SITE_A = "https://agency-a.frappe.test"
ERP_SITE = "https://erp.example.test"


class Permissive:
    """A customer authority that grants every operation: these tests are about the parameter policy."""

    from finance_platform.security.authorization import AuthorizationBoundary

    boundary = AuthorizationBoundary.CUSTOMER

    def __init__(self, base_url: str = ERP_SITE) -> None:
        self._base_url = base_url
        self.calls: list[str] = []

    @property
    def transport_base_url(self) -> str:
        return self._base_url

    def authorize(self, operation: str) -> None:
        self.calls.append(operation)


def agency_transport(fake: FakeFrappeSite) -> _AgencySiteClient:
    """The object that actually sends: the facade has no `request` at all."""
    return _AgencySiteClient(
        SITE_A,
        api_key="k",
        api_secret="s",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=AgencyAuthorizer(AgencyContext(actor=agency_actor(), site=SITE_A, company=AGENCY)),
    )


def crm_client(fake: FakeFrappeSite) -> FrappeCrmClient:
    return FrappeCrmClient(
        SITE_A,
        api_key="k",
        api_secret="s",
        site=SITE_A,
        company=AGENCY,
        actor=agency_actor(),
        client=fake.client(),
        sleep=lambda _s: None,
    )


def erp_client(fake: FakeErpNextSite) -> ErpNextClient:
    return ErpNextClient(
        ERP_SITE,
        api_key="k",
        api_secret="s",
        authorizer=Permissive(),
        client=fake.client(),
        sleep=lambda _s: None,
    )


def agency_site() -> FakeFrappeSite:
    fake = FakeFrappeSite()
    for doctype in (*AGENCY_REQUIRED_DOCTYPES, *CRM_REQUIRED_DOCTYPES):
        fake.rows.setdefault(doctype, [])
    fake.rows[QUOTATION] = [{"name": "QUO-1", "company": AGENCY, "party_name": "Acme"}]
    fake.rows[CRM_LEAD] = [{"name": "LEAD-1", "email": "buyer@acme.test", "first_name": "Buyer"}]
    return fake


# -- three separate policies --------------------------------------------
def test_each_boundary_declares_its_own_policy_object():
    assert AGENCY_ROUTE_PARAMS is not CRM_ROUTE_PARAMS
    assert AGENCY_ROUTE_PARAMS is not ERP_ROUTE_PARAMS
    assert CRM_ROUTE_PARAMS is not ERP_ROUTE_PARAMS


def test_the_agency_and_crm_policies_cover_the_routes_they_send():
    for policy in (AGENCY_ROUTE_PARAMS, CRM_ROUTE_PARAMS):
        assert set(policy) == {"list", "get", "create", "update", "count"}


def test_the_customer_policy_covers_the_routes_only_it_has():
    assert set(ERP_ROUTE_PARAMS) == {
        "list",
        "get",
        "create",
        "update",
        "count",
        "submit",
        "precision",
        "match",
        "ensure",
        "capability",
        "probe",
    }
    # The routes the other boundaries do not have are not silently shared with them.
    for policy in (AGENCY_ROUTE_PARAMS, CRM_ROUTE_PARAMS):
        assert "submit" not in policy
        assert "precision" not in policy
        assert "ensure" not in policy
        assert "capability" not in policy
    # The two new customer routes take no query parameters at all: the identity travels in the body
    # of the one, and the other answers about the Site rather than about a document.
    assert ERP_ROUTE_PARAMS["ensure"] == frozenset()
    assert ERP_ROUTE_PARAMS["capability"] == frozenset()


# -- a parameter added for one boundary does not widen another ----------
def test_a_parameter_added_to_one_policy_does_not_widen_the_other(monkeypatch):
    widened = {**AGENCY_ROUTE_PARAMS, "list": AGENCY_ROUTE_PARAMS["list"] | {"or_filters"}}
    monkeypatch.setattr(_AgencySiteClient, "ALLOWED_PARAMS", widened)
    fake = agency_site()
    # The agency transport now accepts it, because its own policy was widened on purpose...
    agency_transport(fake).request(
        "GET", f"/api/resource/{QUOTATION}", params={"or_filters": "[]"}
    )
    assert fake.requests
    # ...and the CRM client still refuses it, because its policy was not.
    with pytest.raises(CrmRequestRefused):
        crm_client(fake).request("GET", f"/api/resource/{CRM_LEAD}", params={"or_filters": "[]"})


def test_a_parameter_added_to_the_crm_policy_does_not_widen_the_agency(monkeypatch):
    widened = {**CRM_ROUTE_PARAMS, "list": CRM_ROUTE_PARAMS["list"] | {"group_by"}}
    monkeypatch.setattr(FrappeCrmClient, "ALLOWED_PARAMS", widened)
    fake = agency_site()
    crm_client(fake).request("GET", f"/api/resource/{CRM_LEAD}", params={"group_by": "status"})
    with pytest.raises(AgencyRequestRefused):
        agency_transport(fake).request(
            "GET", f"/api/resource/{QUOTATION}", params={"group_by": "status"}
        )


# -- default-deny for parameters ---------------------------------------
@pytest.mark.parametrize(
    ("params"),
    [
        {"or_filters": "[]"},
        {"group_by": "company"},
        {"fields": '["name"]'},
        {"limit": "5"},
    ],
)
def test_the_agency_transport_refuses_a_parameter_it_did_not_declare(params: dict[str, Any]):
    fake = agency_site()
    with pytest.raises(AgencyRequestRefused):
        agency_transport(fake).request(
            "GET", f"/api/resource/{QUOTATION}/QUO-1", params=params
        )
    assert fake.requests == []


@pytest.mark.parametrize(
    ("params"),
    [{"or_filters": "[]"}, {"group_by": "status"}, {"order_by": "status"}],
)
def test_the_crm_client_refuses_a_parameter_it_did_not_declare(params: dict[str, Any]):
    fake = agency_site()
    with pytest.raises(CrmRequestRefused):
        crm_client(fake).request("GET", f"/api/resource/{CRM_LEAD}/LEAD-1", params=params)
    assert fake.requests == []


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/api/resource/Purchase Invoice", {"or_filters": "[]"}),
        ("/api/resource/Purchase Invoice", {"group_by": "supplier"}),
        ("/api/v2/doctype/GL Entry/count", {"fields": '["name"]'}),
        ("/api/resource/Purchase Invoice/PI-1", {"fields": '["name"]'}),
    ],
)
def test_the_customer_client_refuses_a_parameter_it_did_not_declare(
    path: str, params: dict[str, Any]
):
    fake = FakeErpNextSite()
    with pytest.raises(ErpRequestRefused):
        erp_client(fake).request("GET", path, params=params)
    assert fake.requests == []


# -- malformed JSON shapes ---------------------------------------------
@pytest.mark.parametrize("raw", ["not json", '{"company": "x"}', "5"])
def test_the_agency_transport_refuses_a_malformed_filters_parameter(raw: str):
    fake = agency_site()
    with pytest.raises(AgencyRequestRefused):
        agency_transport(fake).request("GET", f"/api/resource/{QUOTATION}", params={"filters": raw})
    assert fake.requests == []


@pytest.mark.parametrize("raw", ["not json", '{"email": "x"}'])
def test_the_customer_client_refuses_a_malformed_filters_parameter(raw: str):
    fake = FakeErpNextSite()
    with pytest.raises(ErpRequestRefused):
        erp_client(fake).request("GET", "/api/resource/Purchase Invoice", params={"filters": raw})
    assert fake.requests == []


def test_the_customer_client_refuses_a_malformed_fields_parameter():
    fake = FakeErpNextSite()
    with pytest.raises(ErpRequestRefused):
        erp_client(fake).request(
            "GET", "/api/resource/Purchase Invoice", params={"fields": "not json"}
        )
    assert fake.requests == []


# -- a Company filter cannot loosen the agency boundary ----------------
@pytest.mark.parametrize(
    ("operator", "value"),
    [("!=", AGENCY), ("like", "%"), ("in", [AGENCY, "Other Company LLC"]), (">", "")],
)
def test_an_agency_company_filter_cannot_be_loosened(operator: str, value: Any):
    fake = agency_site()
    with pytest.raises(AgencyRequestRefused):
        agency_transport(fake).request(
            "GET", f"/api/resource/{QUOTATION}", params={"filters": f'[["company", "{operator}", {value!r}]]'.replace("'", '"')}
        )
    assert fake.requests == []


def test_a_company_scoped_doctype_is_still_scoped_by_the_agency_policy():
    fake = agency_site()
    rows = agency_transport(fake).request("GET", f"/api/resource/{PROJECT}").json()["data"]
    assert rows == []
    assert PROJECT in AGENCY_COMPANY_SCOPED_DOCTYPES

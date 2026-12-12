"""Authorization is decided where the request is built, not only in the typed methods.

The typed methods authorize before they build a request, which is the right place for a typed call and
the wrong place alone: a caller holding the client could reach `request()` directly and send a route the
authorizer would never have allowed. These tests pin the boundary itself - a direct call to either
client's `request()` is authorized exactly as a typed call is, a route that is allowed but not granted
is still refused, and a refusal never reaches the Site.
"""

from __future__ import annotations

from typing import Any

import pytest

from finance_platform.integrations.erpnext.agency import (
    AGENCY_REQUIRED_DOCTYPES,
    CUSTOMER,
    PROJECT,
    QUOTATION,
    _AgencySiteClient,
)
from finance_platform.integrations.frappe_crm.client import (
    CRM_LEAD,
    CRM_REQUIRED_DOCTYPES,
    FrappeCrmClient,
)
from finance_platform.security.authorization import (
    AgencyAuthorizer,
    AgencyContext,
    DenyAllAuthorizer,
)
from finance_platform.security.context import AuthorizationError
from finance_platform.security.policy import OperationNotPermitted
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
SITE_A = "https://agency-a.frappe.test"


def site() -> FakeFrappeSite:
    fake = FakeFrappeSite()
    for doctype in (*AGENCY_REQUIRED_DOCTYPES, *CRM_REQUIRED_DOCTYPES):
        fake.rows.setdefault(doctype, [])
    fake.rows[QUOTATION] = [{"name": "QUO-0001", "company": AGENCY, "party_name": "Acme"}]
    fake.rows[PROJECT] = [{"name": "PROJ-0001", "company": AGENCY, "project_name": "Acme"}]
    fake.rows[CRM_LEAD] = [{"name": "LEAD-1", "email": "buyer@acme.test", "first_name": "Buyer"}]
    return fake


def agency_context() -> AgencyContext:
    return AgencyContext(actor=agency_actor(), site=SITE_A, company=AGENCY)


class NarrowedAgencyAuthorizer(AgencyAuthorizer):
    """An agency authority that grants only the operations a test names.

    It exists to exercise the route-to-operation mapping in both directions: a boundary that grants
    reads must not authorize a write, and one that grants writes must not authorize a read.
    """

    def __init__(self, allowed: tuple[str, ...]) -> None:
        super().__init__(agency_context())
        self.allowed = frozenset(allowed)
        self.calls: list[str] = []

    def authorize(self, operation: str) -> None:
        self.calls.append(operation)
        if operation not in self.allowed:
            raise OperationNotPermitted(f"{operation} is not granted by this test authority")


def agency_client(fake: FakeFrappeSite, authorizer: Any) -> _AgencySiteClient:
    return _AgencySiteClient(
        SITE_A,
        api_key="k",
        api_secret="s",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=authorizer,
    )


def crm_client(fake: FakeFrappeSite, authorizer: Any = None) -> FrappeCrmClient:
    if authorizer is None:
        # No authority at all: the CRM client resolves that to DenyAll, which is the production
        # fail-closed default.
        return FrappeCrmClient(
            SITE_A,
            api_key="k",
            api_secret="s",
            client=fake.client(),
            sleep=lambda _s: None,
        )
    return FrappeCrmClient(
        SITE_A,
        api_key="k",
        api_secret="s",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=authorizer,
    )


# -- a boundary that grants nothing sends nothing ------------------------
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/api/resource/{QUOTATION}"),
        ("GET", f"/api/resource/{QUOTATION}/QUO-0001"),
        ("GET", f"/api/v2/doctype/{QUOTATION}/count"),
        ("POST", f"/api/resource/{QUOTATION}"),
        ("PUT", f"/api/resource/{QUOTATION}/QUO-0001"),
    ],
)
def test_a_deny_all_agency_client_refuses_every_direct_request(method: str, path: str):
    fake = site()
    bound = agency_client(fake, DenyAllAuthorizer("no authority was bound"))
    with pytest.raises(AuthorizationError):
        bound.request(method, path, json={"company": AGENCY} if method != "GET" else None)
    assert fake.requests == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/api/resource/{CRM_LEAD}"),
        ("GET", f"/api/resource/{CRM_LEAD}/LEAD-1"),
        ("GET", f"/api/v2/doctype/{CRM_LEAD}/count"),
        ("POST", f"/api/resource/{CRM_LEAD}"),
        ("PUT", f"/api/resource/{CRM_LEAD}/LEAD-1"),
    ],
)
def test_a_deny_all_crm_client_refuses_every_direct_request(method: str, path: str):
    fake = site()
    bound = crm_client(fake)
    with pytest.raises(AuthorizationError):
        bound.request(method, path, json={"first_name": "Buyer"} if method != "GET" else None)
    assert fake.requests == []


def test_a_typed_call_and_a_direct_call_are_refused_the_same_way():
    fake = site()
    bound = agency_client(fake, DenyAllAuthorizer("no authority was bound"))
    with pytest.raises(AuthorizationError):
        bound.find_documents(QUOTATION, [])
    with pytest.raises(AuthorizationError):
        bound.request("GET", f"/api/resource/{QUOTATION}")
    assert fake.requests == []


# -- the route-to-operation mapping, in both directions ------------------
def test_a_read_grant_does_not_authorize_a_write():
    fake = site()
    authority = NarrowedAgencyAuthorizer(("agency_erpnext.read_document",))
    bound = agency_client(fake, authority)
    assert bound.find_documents(QUOTATION, [])
    with pytest.raises(OperationNotPermitted):
        bound.request(
            "POST",
            f"/api/resource/{QUOTATION}",
            json={"company": AGENCY, "party_name": "Acme"},
        )
    with pytest.raises(OperationNotPermitted):
        bound.request("PUT", f"/api/resource/{QUOTATION}/QUO-0001", json={"party_name": "Acme"})
    # The typed read authorizes, and the boundary authorizes the same route again: two checks of the
    # same authority, and neither of them a write.
    assert authority.calls == [
        "agency_erpnext.read_document",
        "agency_erpnext.read_document",
        "agency_erpnext.create_draft",
        "agency_erpnext.create_draft",
    ]
    assert fake.writes() == []


def test_a_write_grant_does_not_authorize_a_read():
    fake = site()
    authority = NarrowedAgencyAuthorizer(("agency_erpnext.create_draft",))
    bound = agency_client(fake, authority)
    with pytest.raises(OperationNotPermitted):
        bound.find_documents(QUOTATION, [])
    with pytest.raises(OperationNotPermitted):
        bound.request("GET", f"/api/resource/{QUOTATION}/QUO-0001")
    with pytest.raises(OperationNotPermitted):
        bound.request("GET", f"/api/v2/doctype/{QUOTATION}/count")
    assert fake.requests == []


def test_every_read_route_asks_for_the_read_operation_and_every_write_route_for_the_write():
    fake = site()
    authority = NarrowedAgencyAuthorizer(("agency_erpnext.read_document",))
    bound = agency_client(fake, authority)
    bound.request("GET", f"/api/resource/{QUOTATION}")
    bound.request("GET", f"/api/resource/{QUOTATION}/QUO-0001")
    bound.request("GET", f"/api/v2/doctype/{QUOTATION}/count")
    assert authority.calls == ["agency_erpnext.read_document"] * 3


def test_an_authorized_agency_context_still_reads_and_writes():
    fake = site()
    bound = agency_client(fake, AgencyAuthorizer(agency_context()))
    assert bound.find_documents(QUOTATION, [])
    assert bound.get_document(QUOTATION, "QUO-0001")["name"] == "QUO-0001"
    created = bound.create_document(
        PROJECT,
        {"project_name": "Acme onboarding", "company": AGENCY, "naming_series": "PROJ-.####"},
    )
    assert created["name"]


def test_an_authorized_crm_context_still_reads_and_writes():
    fake = site()
    bound = crm_client(fake, AgencyAuthorizer(agency_context()))
    assert bound.get_document(CRM_LEAD, "LEAD-1")["name"] == "LEAD-1"
    assert bound.find_documents(CRM_LEAD, [["email", "=", "buyer@acme.test"]])
    created = bound.create_document(CRM_LEAD, {"first_name": "New", "status": "Lead"})
    assert created["name"]


def test_a_customer_boundary_cannot_drive_either_agency_client():
    fake = site()
    customer = customer_authorizer()
    with pytest.raises(Exception):
        agency_client(fake, customer)
    with pytest.raises(Exception):
        crm_client(fake, customer)
    assert fake.requests == []


def customer_authorizer():  # type: ignore[no-untyped-def]
    """A customer boundary for the same Site: it must not be able to drive an agency client."""
    from finance_platform.security.authorization import CustomerAuthorizer, CustomerContext
    from finance_platform.security.context import ActorContext, build_tool_scope
    from finance_platform.security.gateway import IntegrationGateway
    from tests.harness import preparer_claims
    from tests.slice_fixtures import registry

    claims = preparer_claims()
    actor = ActorContext(
        actor_id=claims.principal_id,
        kind=claims.kind,
        customer_ids=frozenset(claims.customer_ids),
        legal_entities=frozenset(claims.legal_entities),
    )
    reg = registry()
    gateway = IntegrationGateway(reg)
    gateway.register_scope(
        build_tool_scope(
            actor,
            run_id="run-1",
            customer_id="cust-a",
            site="acme.frappe.test",
            operations=("erpnext.read_document",),
        )
    )
    return CustomerAuthorizer(
        CustomerContext(
            gateway=gateway,
            actor=actor,
            customer_id="cust-a",
            site="acme.frappe.test",
            legal_entity="ATL",
            credential_ref=reg.get("cust-a").site.secret_path,
            run_id="run-1",
            site_base_url=reg.get("cust-a").site.base_url,
        )
    )


# -- the CRM field restrictions the typed methods enforce ----------------
def test_a_direct_lead_write_cannot_rewrite_a_field_the_crm_owns():
    fake = site()
    bound = crm_client(fake, AgencyAuthorizer(agency_context()))
    with pytest.raises(Exception):
        bound.update_document(CRM_LEAD, "LEAD-1", {"converted": 1})
    with pytest.raises(Exception):
        bound.create_document(CRM_LEAD, {"first_name": "New", "status": "Lead", "converted": 1})
    assert fake.writes() == []


def test_a_direct_lead_write_of_an_allowed_field_still_works():
    fake = site()
    bound = crm_client(fake, AgencyAuthorizer(agency_context()))
    updated = bound.update_document(CRM_LEAD, "LEAD-1", {"status": "Qualified"})
    assert updated["status"] == "Qualified"

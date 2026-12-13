"""The agency transport's Site, Company and DocType boundaries, and the rebinding rules.

The typed adapter checks the Company, but a transport that can be repurposed is a transport whose
authority is decided by whoever holds it last. These tests hold the transport itself to the Site and
Company it was composed for, and show that refused calls never reach the Site.
"""

from __future__ import annotations

import pytest
import httpx

from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.integrations.erpnext.agency import (
    AGENCY_REQUIRED_DOCTYPES,
    PROJECT,
    QUOTATION,
    AgencyErpNext,
    AgencyRequestRefused,
    AgencySiteTransport,
)
from finance_platform.integrations.frappe_crm.client import (
    CRM_LEAD,
    CRM_REQUIRED_DOCTYPES,
    FrappeCrmClient,
)
from finance_platform.security.authorization import (
    AgencyAuthorizer,
    AgencyContext,
    CustomerAuthorizer,
    CustomerContext,
)
from finance_platform.security.context import ActorContext, ActorKind, AuthorizationError, build_tool_scope
from finance_platform.security.gateway import IntegrationGateway
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor, preparer_claims
from tests.slice_fixtures import registry

AGENCY = "Agency Studio LLC"
OTHER_COMPANY = "Other Company LLC"
SITE_A = "https://agency-a.frappe.test"
SITE_B = "https://agency-b.frappe.test"


def site() -> FakeFrappeSite:
    fake = FakeFrappeSite()
    for doctype in (*AGENCY_REQUIRED_DOCTYPES, *CRM_REQUIRED_DOCTYPES):
        fake.rows.setdefault(doctype, [])
    return fake


def authorizer(*, site_url: str = SITE_A, company: str = AGENCY) -> AgencyAuthorizer:
    return AgencyAuthorizer(
        AgencyContext(actor=agency_actor(), site=site_url, company=company)
    )


def transport(fake: FakeFrappeSite, *, base_url: str = SITE_A, **kw) -> AgencySiteTransport:  # type: ignore[no-untyped-def]
    return AgencySiteTransport(
        base_url,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        **kw,
    )


def customer_authorizer(*, site_name: str = "acme.frappe.test", site_url: str = "") -> CustomerAuthorizer:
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
            site=site_name,
            operations=("erpnext.read_document",),
        )
    )
    return CustomerAuthorizer(
        CustomerContext(
            gateway=gateway,
            actor=actor,
            customer_id="cust-a",
            site=site_name,
            legal_entity="ATL",
            credential_ref=reg.get("cust-a").site.secret_path,
            run_id="run-1",
            site_base_url=site_url,
        )
    )


# -- Site binding --------------------------------------------------------
def test_an_authorizer_for_one_site_cannot_authorize_a_transport_for_another():
    fake = site()
    with pytest.raises(AuthorizationError):
        transport(fake, base_url=SITE_B, authorizer=authorizer(site_url=SITE_A))
    assert fake.requests == []


def test_a_customer_authority_cannot_be_bound_to_an_agency_transport():
    fake = site()
    # Refused either by the Site check (a customer context names a Site name, not this URL) or by
    # the transport's own rule that only an agency boundary may drive it.
    with pytest.raises((AuthorizationError, AgencyRequestRefused)):
        transport(fake, authorizer=customer_authorizer())
    assert fake.requests == []


def test_a_customer_transport_cannot_be_pointed_at_another_site():
    from finance_platform.integrations.erpnext.client import ErpNextClient

    with pytest.raises(AuthorizationError):
        ErpNextClient(
            "https://other.example.test",
            api_key="k",
            api_secret="s",
            authorizer=customer_authorizer(site_url="https://erp.example.test"),
        )


# -- Company binding -----------------------------------------------------
def test_an_adapter_whose_authority_names_another_company_is_refused():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        AgencyErpNext(
            transport(fake, authorizer=authorizer()),
            company=OTHER_COMPANY,
            site=SITE_A,
            authorizer=authorizer(company=AGENCY),
            idempotency=InMemoryIdempotencyStore(),
        )
    assert fake.requests == []


def test_an_adapter_bound_to_another_site_than_its_transport_is_refused():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        AgencyErpNext(
            transport(fake, authorizer=authorizer()),
            company=AGENCY,
            site=SITE_B,
            authorizer=authorizer(site_url=SITE_A),
            idempotency=InMemoryIdempotencyStore(),
        )
    assert fake.requests == []


# -- the transport itself ------------------------------------------------
def test_a_generic_write_cannot_use_another_company():
    fake = site()
    bound = transport(fake, authorizer=authorizer())
    with pytest.raises(AgencyRequestRefused):
        bound.create_document(
            QUOTATION,
            {
                "naming_series": "QUO-.YYYY.-",
                "party_name": "Acme Trading LLC",
                "company": OTHER_COMPANY,
            },
        )
    assert fake.requests == []


def test_a_generic_write_must_name_the_agency_company():
    fake = site()
    bound = transport(fake, authorizer=authorizer())
    with pytest.raises(AgencyRequestRefused):
        bound.create_document(QUOTATION, {"naming_series": "QUO-.YYYY.-"})
    assert fake.requests == []


def test_a_generic_update_cannot_move_a_record_to_another_company():
    fake = site()
    bound = transport(fake, authorizer=authorizer())
    with pytest.raises(AgencyRequestRefused):
        bound.update_document(PROJECT, "PROJ-0001", {"company": OTHER_COMPANY})
    assert fake.requests == []


def test_a_generic_write_to_a_doctype_outside_the_agency_set_is_refused():
    fake = site()
    bound = transport(fake, authorizer=authorizer())
    with pytest.raises(AgencyRequestRefused):
        bound.create_document("User", {"email": "someone@example.test"})
    with pytest.raises(AgencyRequestRefused):
        bound.get_document("User", "Administrator")
    assert fake.requests == []


def test_the_agency_transport_still_writes_its_own_company():
    fake = site()
    bound = transport(fake, authorizer=authorizer())
    created = bound.create_document(
        PROJECT,
        {"project_name": "Acme onboarding", "company": AGENCY, "naming_series": "PROJ-.####"},
    )
    assert created["name"]
    assert len(fake.created(PROJECT)) == 1


def test_submission_remains_structurally_impossible():
    # The agency transport is a facade whose supported API has no submit operation at all, so this is
    # stronger than the refusal it used to assert: there is no method to call, and nothing reaches
    # the Site.
    fake = site()
    bound = transport(fake, authorizer=authorizer())
    assert not hasattr(bound, "submit_document")
    with pytest.raises(AttributeError):
        bound.submit_document(QUOTATION, "QUO-0001")  # type: ignore[attr-defined]
    assert AgencySiteTransport.SUBMIT_OPERATION is None
    assert fake.requests == []


# -- rebinding -----------------------------------------------------------
def test_a_bound_transport_cannot_be_rebound_to_another_authority():
    fake = site()
    bound = transport(fake, authorizer=authorizer())
    with pytest.raises((AuthorizationError, AgencyRequestRefused)):
        bound.bind_authorizer(authorizer(company=OTHER_COMPANY))
    with pytest.raises((AuthorizationError, AgencyRequestRefused)):
        bound.bind_authorizer(authorizer(site_url=SITE_B))
    with pytest.raises((AuthorizationError, AgencyRequestRefused)):
        bound.bind_authorizer(customer_authorizer())
    assert bound.authorizer.company == AGENCY


def test_the_same_authority_may_be_offered_again():
    fake = site()
    first = authorizer()
    bound = transport(fake, authorizer=first)
    bound.ensure_authorizer(authorizer())  # same boundary, same Site, same Company
    assert bound.authorizer.company == AGENCY


def test_a_crm_client_whose_authority_names_another_site_is_refused():
    fake = site()
    with pytest.raises(Exception):
        FrappeCrmClient(
            SITE_A,
            api_key="k",
            api_secret="s",
            site=SITE_B,
            company=AGENCY,
            actor=agency_actor(),
            client=fake.client(),
            sleep=lambda _s: None,
        )
    assert fake.requests == []


# -- the CRM client's own DocType boundary -------------------------------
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


def test_the_crm_client_refuses_a_doctype_outside_its_own():
    """It inherits generic reads and writes, so the boundary has to hold where the request is sent."""
    fake = site()
    bound = crm_client(fake)
    with pytest.raises(Exception):
        bound.get_document("Sales Invoice", "SINV-0001")
    with pytest.raises(Exception):
        bound.create_document("Sales Invoice", {"company": AGENCY})
    with pytest.raises(Exception):
        bound.find_documents("User", [])
    assert fake.requests == []


def test_the_crm_client_refuses_an_rpc_submit_or_parameter_it_does_not_know():
    fake = site()
    bound = crm_client(fake)
    for method, path in (
        ("POST", "/api/method/frappe.client.submit"),
        ("POST", "/api/v2/document/CRM Deal/DEAL-1/method/submit"),
        ("GET", "/api/resource/CRM Lead/../User"),
        ("DELETE", "/api/resource/CRM Lead/LEAD-1"),
    ):
        with pytest.raises(Exception):
            bound.request(method, path)
    with pytest.raises(Exception):
        bound.request("GET", "/api/resource/CRM Lead", params={"or_filters": "[]"})
    assert fake.requests == []


def test_the_crm_client_still_reads_and_writes_its_own_doctypes():
    fake = site()
    fake.rows[CRM_LEAD] = [{"name": "LEAD-1", "email": "buyer@acme.test"}]
    bound = crm_client(fake)
    assert bound.get_document(CRM_LEAD, "LEAD-1")["name"] == "LEAD-1"
    assert bound.find_documents(CRM_LEAD, [["email", "=", "buyer@acme.test"]])


# -- the native Customer-creation gate is readable but never writable --------
def test_the_erpnext_crm_sync_settings_are_read_only_through_the_agency_transport():
    """The platform reads the native gate; even a direct write through the transport is refused."""
    from finance_platform.integrations.erpnext.agency import (
        ERPNEXT_CRM_SYNC_FIELD,
        ERPNEXT_CRM_SYNC_SETTINGS,
    )

    fake = site()
    fake.rows[ERPNEXT_CRM_SYNC_SETTINGS] = [
        {"name": ERPNEXT_CRM_SYNC_SETTINGS, ERPNEXT_CRM_SYNC_FIELD: 0}
    ]
    bound = transport(fake, authorizer=authorizer())

    # The read works: it is how the platform verifies the native path cannot create a Customer.
    settings = bound.get_document(ERPNEXT_CRM_SYNC_SETTINGS, ERPNEXT_CRM_SYNC_SETTINGS)
    assert settings[ERPNEXT_CRM_SYNC_FIELD] == 0

    # The writes are refused at the boundary, before any request is sent - including through the
    # inherited generic methods, so a Site-wide switch cannot be flipped through this transport.
    with pytest.raises(AgencyRequestRefused):
        bound.create_document(ERPNEXT_CRM_SYNC_SETTINGS, {ERPNEXT_CRM_SYNC_FIELD: 1})
    with pytest.raises(AgencyRequestRefused):
        bound.update_document(
            ERPNEXT_CRM_SYNC_SETTINGS, ERPNEXT_CRM_SYNC_SETTINGS, {ERPNEXT_CRM_SYNC_FIELD: 1}
        )
    assert fake.writes() == []
    assert settings[ERPNEXT_CRM_SYNC_FIELD] == 0


# -- the origin claim: one allowlisted RPC, narrower than the conditional update ----
def test_the_origin_claim_is_post_only_and_takes_exactly_two_arguments():
    """The allowlisted path answers a GET and a smuggled extra key with a refusal, before the Site."""
    from finance_platform.integrations.erpnext.agency import (
        CUSTOMER_ORIGIN_CLAIM_PATH,
        _AgencySiteClient,
        AgencyRequestRefused,
    )

    fake = site()
    fake.rows["Customer"] = [
        {"name": "CUST-1", "customer_type": "Company", "crm_deal": ""}
    ]
    # A handle on the object that sends, standing in for a caller who reached it directly.
    direct = _AgencySiteClient(
        SITE_A,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=authorizer(),
    )

    with pytest.raises(AgencyRequestRefused):
        direct.request(
            "GET", CUSTOMER_ORIGIN_CLAIM_PATH, json={"customer": "CUST-1", "deal": "CRM-DEAL-1"}
        )
    with pytest.raises(AgencyRequestRefused):
        direct.request(
            "POST",
            CUSTOMER_ORIGIN_CLAIM_PATH,
            json={"customer": "CUST-1", "deal": "CRM-DEAL-1", "doctype": "Sales Invoice"},
        )
    assert fake.requests == []


def test_the_origin_claim_answer_is_validated_not_trusted():
    """An answer naming another Customer, or claiming to have written another Deal, is refused."""
    from finance_platform.integrations.erpnext.agency import (
        CUSTOMER_ORIGIN_CLAIM_PATH,
        AgencyRequestRefused,
    )

    fake = site()
    fake.rows["Customer"] = [
        {"name": "CUST-1", "customer_type": "Company", "crm_deal": ""}
    ]
    bound = transport(fake, authorizer=authorizer())

    def answer_for_another_customer(request):
        return httpx.Response(
            200,
            json={"message": {"claimed": True, "crm_deal": "CRM-DEAL-1", "customer": "CUST-9"}},
        )

    def claim_wrote_another_deal(request):
        return httpx.Response(
            200,
            json={"message": {"claimed": True, "crm_deal": "CRM-OTHER", "customer": "CUST-1"}},
        )

    def answer_without_a_claimed_flag(request):
        return httpx.Response(
            200, json={"message": {"crm_deal": "CRM-DEAL-1", "customer": "CUST-1"}}
        )

    for responder in (answer_for_another_customer, claim_wrote_another_deal, answer_without_a_claimed_flag):
        fake.overrides[CUSTOMER_ORIGIN_CLAIM_PATH] = responder
        with pytest.raises(AgencyRequestRefused):
            bound.claim_customer_origin("CUST-1", "CRM-DEAL-1")
        fake.overrides.clear()

    # The Customer record was never touched by any of the refused answers: the claim POSTs
    # reached the Site-side endpoint only, and no resource route was written.
    resource_writes = [
        (method, path)
        for method, path, _params, _payload in fake.requests
        if method in {"POST", "PUT"} and path.startswith("/api/resource/")
    ]
    assert resource_writes == []
    assert fake.rows["Customer"][0]["crm_deal"] == ""

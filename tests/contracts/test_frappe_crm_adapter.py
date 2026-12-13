"""The Frappe CRM adapter against a Site double.

Every test here goes through the real client, the real request builder and the real response
validation. Nothing is handed a hand-built document: what the Site returns is what the adapter has
to survive. No test in this file proves anything about a live Frappe Site, because none exists.
"""

from __future__ import annotations

import httpx
import pytest

from finance_platform.integrations.base import (
    AuthenticationError,
    ForbiddenError,
    NotFoundError,
    PermanentError,
    TransientError,
)
from finance_platform.integrations.frappe_crm.client import (
    CRM_DEAL,
    CRM_LEAD,
    CRM_ORGANIZATION,
    CRM_REQUIRED_DOCTYPES,
    CrmRequestRefused,
    FrappeCrmClient,
)
from tests.frappe_fake import FakeFrappeSite

STATUS = "New"
AGENCY = "Agency Studio LLC"


def crm(site: FakeFrappeSite) -> FrappeCrmClient:
    from finance_platform.domain.idempotency import InMemoryIdempotencyStore
    from tests.harness import agency_actor

    return FrappeCrmClient(
        "https://agency.frappe.test",
        api_key="integration-key",
        api_secret="integration-secret",
        site="https://agency.frappe.test",
        company=AGENCY,
        actor=agency_actor(),
        idempotency=InMemoryIdempotencyStore(),
        client=site.client(),
        sleep=lambda _s: None,
    )


def site_with_doctypes() -> FakeFrappeSite:
    site = FakeFrappeSite()
    for doctype in CRM_REQUIRED_DOCTYPES:
        site.rows.setdefault(doctype, [])
    return site


# -- authentication and authorization ------------------------------------
def test_the_credential_is_a_frappe_api_key_pair_not_a_session():
    site = site_with_doctypes()
    seen: dict[str, str | None] = {}

    def capture(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"data": []})

    site.overrides["/api/resource/CRM Lead"] = capture
    crm(site).find_lead_by_email("buyer@acme.test")
    assert seen["authorization"] == "token integration-key:integration-secret"


def test_a_rejected_credential_is_an_authentication_error():
    site = site_with_doctypes()
    site.overrides["/api/resource/CRM Lead"] = lambda _r: httpx.Response(
        401, json={"exc_type": "AuthenticationError", "exception": "Invalid API key"}
    )
    with pytest.raises(AuthenticationError):
        crm(site).find_lead_by_email("buyer@acme.test")


def test_a_missing_permission_is_refused_and_never_retried():
    site = site_with_doctypes()
    site.forbidden.add(CRM_LEAD)
    with pytest.raises(ForbiddenError):
        crm(site).find_lead_by_email("buyer@acme.test")
    assert len(site.requests) == 1


def test_a_transient_failure_is_retried_for_a_read_and_not_for_a_write():
    site = site_with_doctypes()
    site.overrides["/api/resource/CRM Lead"] = lambda _r: httpx.Response(503, text="unavailable")
    with pytest.raises(TransientError):
        crm(site).find_lead_by_email("buyer@acme.test")
    assert len(site.requests) == 3  # a read is idempotent, so the retry policy applies

    site = site_with_doctypes()
    site.create_status = 503
    with pytest.raises(TransientError):
        crm(site).ensure_lead(email="buyer@acme.test", first_name="Nadia", status=STATUS)
    assert len(site.writes()) == 1  # a create is never replayed


# -- organizations -------------------------------------------------------
def test_an_organization_is_created_once_and_found_again_on_replay():
    site = site_with_doctypes()
    first = crm(site).ensure_organization("Acme Trading LLC")
    second = crm(site).ensure_organization("Acme Trading LLC")

    assert first.created is True
    assert second.created is False
    assert first.name == second.name
    assert len(site.created(CRM_ORGANIZATION)) == 1


def test_an_organization_needs_a_name():
    site = site_with_doctypes()
    with pytest.raises(CrmRequestRefused):
        crm(site).ensure_organization("   ")
    assert site.requests == []


# -- leads ---------------------------------------------------------------
def test_a_lead_is_created_with_the_fields_the_pinned_doctype_requires():
    site = site_with_doctypes()
    lead = crm(site).ensure_lead(
        email="buyer@acme.test", first_name="Nadia", status=STATUS, organization="Acme Trading LLC"
    )

    assert lead.created is True
    assert lead.email == "buyer@acme.test"
    assert lead.status == STATUS
    [payload] = site.created(CRM_LEAD)
    assert payload["first_name"] == "Nadia"
    assert payload["status"] == STATUS
    assert payload["organization"] == "Acme Trading LLC"


def test_the_same_email_does_not_create_a_second_lead():
    site = site_with_doctypes()
    site.rows[CRM_LEAD].append(
        {"name": "CRM-LEAD-0001", "email": "buyer@acme.test", "status": STATUS, "converted": 0}
    )
    lead = crm(site).ensure_lead(email="buyer@acme.test", first_name="Nadia", status=STATUS)

    assert lead.created is False
    assert lead.name == "CRM-LEAD-0001"
    assert site.created(CRM_LEAD) == []


def test_a_lead_without_a_status_is_refused_before_any_request():
    """`status` is a required Link, and the platform does not invent a value for it."""
    site = site_with_doctypes()
    with pytest.raises(CrmRequestRefused):
        crm(site).ensure_lead(email="buyer@acme.test", first_name="Nadia", status="")
    assert site.requests == []


def test_a_lead_needs_an_email_address_to_be_identified_by():
    site = site_with_doctypes()
    with pytest.raises(CrmRequestRefused):
        crm(site).ensure_lead(email="not-an-address", first_name="Nadia", status=STATUS)
    with pytest.raises(CrmRequestRefused):
        crm(site).ensure_lead(email="", first_name="Nadia", status=STATUS)
    assert site.requests == []


def test_a_lead_needs_a_first_name():
    site = site_with_doctypes()
    with pytest.raises(CrmRequestRefused):
        crm(site).ensure_lead(email="buyer@acme.test", first_name="", status=STATUS)
    assert site.requests == []


def test_only_the_allowed_lead_fields_can_be_updated():
    site = site_with_doctypes()
    site.rows[CRM_LEAD].append({"name": "CRM-LEAD-0001", "email": "buyer@acme.test"})
    updated = crm(site).update_lead("CRM-LEAD-0001", {"status": "Qualified"})
    assert updated.status == "Qualified"

    with pytest.raises(CrmRequestRefused) as exc:
        crm(site).update_lead("CRM-LEAD-0001", {"converted": 1})
    assert "converted" in str(exc.value)


def test_an_empty_update_is_refused():
    site = site_with_doctypes()
    with pytest.raises(CrmRequestRefused):
        crm(site).update_lead("CRM-LEAD-0001", {})
    assert site.requests == []


def test_a_lead_that_does_not_exist_is_a_not_found_error():
    site = site_with_doctypes()
    with pytest.raises(NotFoundError):
        crm(site).get_lead("CRM-LEAD-9999")


# -- deals ---------------------------------------------------------------
def test_the_same_opportunity_identifier_resolves_to_the_existing_deal():
    site = site_with_doctypes()
    site.rows[CRM_DEAL].append(
        {
            "name": "CRM-DEAL-0001",
            "organization": "Acme Trading LLC",
            "status": STATUS,
            "platform_opportunity_id": "opp-1",
        }
    )
    deal = crm(site).ensure_deal(
        external_opportunity_id="opp-1", organization="Acme Trading LLC", status=STATUS
    )

    assert deal.name == "CRM-DEAL-0001"
    assert site.created(CRM_DEAL) == []


def test_a_deal_is_created_with_the_organization_and_status_it_was_given():
    site = site_with_doctypes()
    deal = crm(site).ensure_deal(
        external_opportunity_id="opp-2",
        organization="Acme Trading LLC",
        status="Qualification",
        expected_deal_value="12000",
    )
    assert deal.status == "Qualification"
    assert deal.deal_value == "12000"
    [payload] = site.created(CRM_DEAL)
    assert payload["organization"] == "Acme Trading LLC"


def test_a_deal_needs_an_organization_a_status_and_an_opportunity_identity():
    site = site_with_doctypes()
    with pytest.raises(CrmRequestRefused):
        crm(site).ensure_deal(
            external_opportunity_id="opp-3", organization="", status=STATUS
        )
    with pytest.raises(CrmRequestRefused):
        crm(site).ensure_deal(
            external_opportunity_id="opp-3", organization="Acme Trading LLC", status=""
        )
    with pytest.raises(CrmRequestRefused):
        crm(site).ensure_deal(
            external_opportunity_id="", organization="Acme Trading LLC", status=STATUS
        )
    assert site.requests == []


# -- failure shapes ------------------------------------------------------
def test_a_malformed_list_response_is_refused_not_read_as_no_rows():
    site = site_with_doctypes()
    site.overrides["/api/resource/CRM Lead"] = lambda _r: httpx.Response(
        200, json={"data": None}
    )
    with pytest.raises(PermanentError):
        crm(site).find_lead_by_email("buyer@acme.test")


def test_a_site_that_refuses_the_document_is_a_permanent_error_with_the_sites_message():
    site = site_with_doctypes()
    site.create_status = 417
    site.create_error = "Status New is not valid for CRM Lead"
    with pytest.raises(PermanentError) as exc:
        crm(site).ensure_lead(email="buyer@acme.test", first_name="Nadia", status=STATUS)
    assert "not valid" in str(exc.value)


# -- readiness -----------------------------------------------------------
def test_a_site_with_every_crm_doctype_reports_nothing_missing():
    site = site_with_doctypes()
    assert crm(site).missing_doctypes() == ()


def test_a_site_without_the_crm_app_reports_every_doctype_missing():
    site = FakeFrappeSite()
    for doctype in CRM_REQUIRED_DOCTYPES:
        site.missing.add(doctype)
    assert set(crm(site).missing_doctypes()) == set(CRM_REQUIRED_DOCTYPES)


def test_a_credential_that_cannot_read_a_doctype_reports_it_missing():
    site = site_with_doctypes()
    site.forbidden.add(CRM_DEAL)
    assert crm(site).missing_doctypes() == (CRM_DEAL,)


def test_a_readiness_probe_does_not_hide_a_rejected_credential():
    site = site_with_doctypes()
    site.overrides["/api/resource/CRM Lead"] = lambda _r: httpx.Response(
        401, json={"exc_type": "AuthenticationError"}
    )
    with pytest.raises(AuthenticationError):
        crm(site).missing_doctypes()


# -- deal contacts and the individual legal identity ----------------------
def test_a_deal_carries_its_crm_contacts_child_rows():
    """The pinned `CRM Contacts` child table is read with the Deal, primary flag included."""
    site = site_with_doctypes()
    site.rows[CRM_DEAL].append(
        {
            "name": "CRM-DEAL-0001",
            "organization": "",
            "status": STATUS,
            "contacts": [
                {
                    "contact": "CONTACT-0001",
                    "full_name": "Nadia Person",
                    "email": "nadia@person.test",
                    "is_primary": 1,
                },
                {"contact": "CONTACT-0002", "full_name": "Other Person", "is_primary": 0},
            ],
        }
    )
    deal = crm(site).get_deal("CRM-DEAL-0001")
    assert [row.contact for row in deal.contacts] == ["CONTACT-0001", "CONTACT-0002"]
    assert deal.contacts[0].is_primary is True
    assert deal.contacts[1].is_primary is False
    assert deal.contacts[0].full_name == "Nadia Person"


def test_a_deal_without_contacts_reads_as_no_contacts():
    site = site_with_doctypes()
    site.rows[CRM_DEAL].append({"name": "CRM-DEAL-0002", "organization": "Acme", "status": STATUS})
    assert crm(site).get_deal("CRM-DEAL-0002").contacts == ()


def test_a_contact_is_read_by_its_own_route_and_keeps_its_primary_email():
    from finance_platform.integrations.frappe_crm.client import CRM_CONTACT

    site = site_with_doctypes()
    site.rows[CRM_CONTACT].append(
        {
            "name": "CONTACT-0001",
            "first_name": "Nadia",
            "last_name": "Person",
            "email_ids": [{"email_id": "nadia@person.test", "is_primary": 1}],
        }
    )
    contact = crm(site).get_contact("CONTACT-0001")
    assert contact.name == "CONTACT-0001"
    assert contact.first_name == "Nadia"
    assert contact.last_name == "Person"
    assert contact.primary_email == "nadia@person.test"


def test_a_contact_that_does_not_exist_is_a_not_found_error():
    site = site_with_doctypes()
    with pytest.raises(NotFoundError):
        crm(site).get_contact("CONTACT-404")


# -- the CRM app settings are one half of the answer ----------------------
def test_the_crm_settings_shape_gates_the_status_change_hook_path_only():
    """The CRM app's own settings: the checkbox, the integration and the same-Site requirement.

    This is the CRM-app half of the single-authority configuration. The checkbox does not gate the
    Sales Order and Quotation paths - those semantics are transcribed from the pinned source in
    tests/unit/test_customer_lifecycle.py, and the ERPNext-side gate they are actually subject to is
    read by AgencyErpNext.native_crm_customer_creation_blocked.
    """
    from finance_platform.integrations.frappe_crm.client import CrmSettings

    shape = CrmSettings(
        enabled=True, create_customer_on_status_change=False, is_erpnext_in_different_site=False
    )
    assert shape.supports_platform_customer_creation() is True
    assert CrmSettings(
        enabled=True, create_customer_on_status_change=True, is_erpnext_in_different_site=False
    ).supports_platform_customer_creation() is False
    assert "create_customer_on_status_change" in CrmSettings(
        enabled=True, create_customer_on_status_change=True, is_erpnext_in_different_site=False
    ).refusal()
    assert CrmSettings(
        enabled=True, create_customer_on_status_change=False, is_erpnext_in_different_site=True
    ).supports_platform_customer_creation() is False
    assert CrmSettings(
        enabled=False, create_customer_on_status_change=False, is_erpnext_in_different_site=False
    ).supports_platform_customer_creation() is False

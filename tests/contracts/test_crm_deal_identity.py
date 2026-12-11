"""CRM Deal identity: an opportunity identifier, not an organization plus a status.

Two opportunities for one organization at the same stage are two Deals. The same opportunity is
always the same Deal, however old it is and however many Deals the organization has. A Site that
cannot store the identifier cannot be used to create a Deal at all, because a Deal the platform could
not find again is a duplicate waiting to happen.
"""

from __future__ import annotations

import httpx
import pytest

from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.integrations.frappe_crm.client import (
    CRM_DEAL,
    CRM_REQUIRED_DOCTYPES,
    CrmCapabilityUnavailable,
    CrmRequestRefused,
    DEAL_IDENTITY_FIELD,
    FrappeCrmClient,
)
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
SITE = "https://agency.frappe.test"
STATUS = "Qualification"


def site_with_deals() -> FakeFrappeSite:
    site = FakeFrappeSite()
    for doctype in CRM_REQUIRED_DOCTYPES:
        site.rows.setdefault(doctype, [])
    return site


def crm(site: FakeFrappeSite) -> FrappeCrmClient:
    return FrappeCrmClient(
        SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        site=SITE,
        company=AGENCY,
        actor=agency_actor(),
        idempotency=InMemoryIdempotencyStore(),
        client=site.client(),
        sleep=lambda _s: None,
    )


def test_two_opportunities_for_the_same_organization_and_status_stay_separate():
    site = site_with_deals()
    client = crm(site)

    first = client.ensure_deal(
        external_opportunity_id="opp-1", organization="Acme Trading LLC", status=STATUS
    )
    second = client.ensure_deal(
        external_opportunity_id="opp-2", organization="Acme Trading LLC", status=STATUS
    )

    assert first.name != second.name
    assert len(site.created(CRM_DEAL)) == 2
    assert {first.opportunity_id, second.opportunity_id} == {"opp-1", "opp-2"}


def test_the_same_opportunity_resolves_to_the_same_deal():
    site = site_with_deals()
    client = crm(site)
    first = client.ensure_deal(
        external_opportunity_id="opp-3", organization="Acme Trading LLC", status=STATUS
    )
    second = client.ensure_deal(
        external_opportunity_id="opp-3", organization="Acme Trading LLC", status="Negotiation"
    )
    assert first.name == second.name
    assert len(site.created(CRM_DEAL)) == 1


def test_an_opportunity_older_than_the_latest_fifty_deals_is_still_found():
    site = site_with_deals()
    site.rows[CRM_DEAL].append(
        {
            "name": "CRM-DEAL-OLD",
            "organization": "Acme Trading LLC",
            "status": STATUS,
            DEAL_IDENTITY_FIELD: "opp-old",
        }
    )
    for index in range(60):
        site.rows[CRM_DEAL].append(
            {
                "name": f"CRM-DEAL-{index:04d}",
                "organization": "Acme Trading LLC",
                "status": STATUS,
                DEAL_IDENTITY_FIELD: f"opp-new-{index}",
            }
        )

    deal = crm(site).ensure_deal(
        external_opportunity_id="opp-old", organization="Acme Trading LLC", status=STATUS
    )
    assert deal.name == "CRM-DEAL-OLD"
    assert site.created(CRM_DEAL) == []


def test_the_diagnostic_lookup_is_paginated_and_not_an_identity_path():
    site = site_with_deals()
    for index in range(150):
        site.rows[CRM_DEAL].append(
            {
                "name": f"CRM-DEAL-{index:04d}",
                "organization": "Acme Trading LLC",
                "status": STATUS,
            }
        )
    deals = crm(site).find_deals_for_organization("Acme Trading LLC")
    assert len(deals) == 150


def test_a_missing_identity_is_refused_before_any_request():
    site = site_with_deals()
    with pytest.raises(CrmRequestRefused):
        crm(site).ensure_deal(
            external_opportunity_id="", organization="Acme Trading LLC", status=STATUS
        )
    assert site.requests == []


def test_a_site_without_the_identity_field_cannot_create_a_deal():
    site = site_with_deals()
    original = site.handle

    def handle(request):  # type: ignore[no-untyped-def]
        if request.method == "GET" and DEAL_IDENTITY_FIELD in request.url.params.get(
            "fields", ""
        ):
            return httpx.Response(
                417,
                json={"exc_type": "ValidationError", "exception": "Unknown column"},
            )
        return original(request)

    site.handle = handle  # type: ignore[assignment]
    with pytest.raises(CrmCapabilityUnavailable):
        crm(site).ensure_deal(
            external_opportunity_id="opp-4",
            organization="Acme Trading LLC",
            status=STATUS,
        )
    assert site.created(CRM_DEAL) == []


def test_the_identity_is_written_to_the_deal():
    site = site_with_deals()
    crm(site).ensure_deal(
        external_opportunity_id="opp-5", organization="Acme Trading LLC", status=STATUS
    )
    [payload] = site.created(CRM_DEAL)
    assert payload[DEAL_IDENTITY_FIELD] == "opp-5"

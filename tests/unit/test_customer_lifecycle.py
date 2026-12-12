"""The Customer lifecycle: one creation authority, two links, and no second Customer.

Frappe CRM can create a Customer from a Deal on two paths - the configured status change, and, on
every Sales Order and Quotation that has no Customer yet, regardless of that setting. The platform
creates the Customer itself through `AgencyErpNext.ensure_customer` and then links it, so the CRM
paths find it instead of creating another one.

What these tests prove: the platform's own sequence, the links it writes, that repeating it changes
nothing, that a conflict is refused instead of resolved by overwriting, and that a failed write never
leaves a registry binding claiming a link the Site does not hold. The Site is the fake in
`tests/frappe_fake.py`, so nothing here is evidence about a real Agency Site.
"""

from __future__ import annotations

from typing import Any

import pytest

from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.domain.integration_mappings import CustomerRecord, ErpNextSiteBinding, EuronBinding, LegalEntity
from finance_platform.integrations.erpnext.agency import (
    CUSTOMER,
    AgencyErpNext,
    AgencyRequestRefused,
    AgencySiteTransport,
)
from finance_platform.integrations.frappe_crm.client import (
    CRM_DEAL,
    ERP_NEXT_CUSTOMER_FIELD,
    FrappeCrmClient,
    CrmRequestRefused,
)
from finance_platform.onboarding.customer_lifecycle import CustomerLifecycle, CustomerLinkConflict
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from finance_platform.storage.sql_registry import SqlClientRegistry
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

SITE = "https://agency.frappe.test"
AGENCY = "Agency Studio LLC"
CUSTOMER_ID = "cust-acme"
ORGANIZATION = "Acme Org"
DEAL = "CRM-DEAL-0001"
OTHER_DEAL = "CRM-DEAL-0002"
CUSTOMER_NAME = "Acme Trading LLC"


def authorizer() -> AgencyAuthorizer:
    return AgencyAuthorizer(AgencyContext(actor=agency_actor(), site=SITE, company=AGENCY))


def site(*, deal: str = DEAL, organization: str = ORGANIZATION) -> FakeFrappeSite:
    """One Agency Site: the CRM's Deal and the ERPNext records live on the same Site."""
    fake = FakeFrappeSite()
    fake.rows[CRM_DEAL] = [
        {"name": DEAL, "organization": ORGANIZATION, "status": "New"},
        {"name": OTHER_DEAL, "organization": ORGANIZATION, "status": "New"},
    ]
    fake.rows[CUSTOMER] = []
    return fake


def agency(fake: FakeFrappeSite) -> AgencyErpNext:
    bound = AgencySiteTransport(
        SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=authorizer(),
    )
    return AgencyErpNext(
        bound,
        company=AGENCY,
        site=SITE,
        actor=agency_actor(),
        authorizer=authorizer(),
        idempotency=InMemoryIdempotencyStore(),
    )


def crm(fake: FakeFrappeSite) -> FrappeCrmClient:
    return FrappeCrmClient(
        SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        site=SITE,
        company=AGENCY,
        actor=agency_actor(),
        idempotency=InMemoryIdempotencyStore(),
        client=fake.client(),
        sleep=lambda _s: None,
    )


def binding(registry: SqlClientRegistry) -> CustomerRecord:
    return registry.get(CUSTOMER_ID)


def registry_with_customer(tmp_path: Any) -> SqlClientRegistry:
    registry = SqlClientRegistry(tmp_path / "registry.sqlite3")
    registry.add(
        CustomerRecord(
            customer_id=CUSTOMER_ID,
            site=ErpNextSiteBinding(
                site_name="acme",
                base_url="https://acme.erp.example.test",
                secret_path="secret/finplat/customers/acme",
                legal_entities=(
                    LegalEntity(code="ATL", name=CUSTOMER_NAME, country="US", currency="USD"),
                ),
                company_currency="USD",
            ),
            euron=EuronBinding(project_id="euron-project-a", agent_ids=("agent-1",)),
        )
    )
    return registry


def lifecycle(fake: FakeFrappeSite, registry: SqlClientRegistry) -> CustomerLifecycle:
    return CustomerLifecycle(agency=agency(fake), crm=crm(fake), registry=registry)


def provision(fake: FakeFrappeSite, registry: SqlClientRegistry, **overrides: str) -> CustomerRecord:
    arguments = {
        "customer_id": CUSTOMER_ID,
        "organization": ORGANIZATION,
        "deal": DEAL,
        "customer_name": CUSTOMER_NAME,
    }
    arguments.update(overrides)
    return lifecycle(fake, registry).ensure_linked_customer(**arguments)


def customer_rows(fake: FakeFrappeSite) -> list[dict[str, Any]]:
    return list(fake.rows.get(CUSTOMER, []))


def deal_row(fake: FakeFrappeSite, name: str = DEAL) -> dict[str, Any]:
    return next(row for row in fake.rows[CRM_DEAL] if row["name"] == name)


def upstream_local_customer(fake: FakeFrappeSite, deal: str) -> str:
    """Upstream's `get_local_customer()`: Customer.crm_deal first, then CRM Deal.erpnext_customer.

    A transcription of the pinned CRM 16.8.0 function, run against the fake's rows, so the test can
    state what the native Sales Order path would find. It proves the invariant upstream depends on,
    not that the native path has been exercised on a Site.
    """
    for row in customer_rows(fake):
        if str(row.get("crm_deal") or "") == deal:
            return str(row.get("name") or "")
    return str(deal_row(fake, deal).get(ERP_NEXT_CUSTOMER_FIELD) or "")


# -- 1-3: created and linked on both sides -------------------------------
def test_a_customer_is_created_once_and_linked_on_both_sides(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)

    returned = provision(fake, registry)

    rows = customer_rows(fake)
    assert len(rows) == 1
    customer = str(rows[0]["name"])
    assert returned.agency.erpnext_customer == customer
    assert returned.agency.crm_organization == ORGANIZATION
    assert returned.agency.crm_deal == DEAL
    # The Deal names the actual Customer, not a name the platform invented.
    assert deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] == customer
    # And the Customer records the Deal it came from.
    assert rows[0]["crm_deal"] == DEAL
    # The binding is the one the registry now holds, and the site binding was not disturbed.
    assert binding(registry) == returned
    assert returned.site.site_name == "acme"
    assert returned.euron.project_id == "euron-project-a"


# -- 4: repeating it changes nothing ------------------------------------
def test_repeating_provisioning_returns_the_same_customer_and_writes_nothing(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    first = provision(fake, registry)
    writes = len(fake.requests)

    second = provision(fake, registry)

    assert second == first
    assert len(customer_rows(fake)) == 1
    # Only reads after the first pass: no create, no update.
    assert [request for request in fake.requests[writes:] if request[0] in {"POST", "PUT"}] == []


# -- 5: an existing linked Customer is adopted --------------------------
def test_a_customer_the_deal_already_names_is_adopted_not_recreated(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    fake.rows[CUSTOMER].append({"name": "CUST-0009", "customer_name": CUSTOMER_NAME, "crm_deal": ""})
    deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] = "CUST-0009"

    returned = provision(fake, registry)

    assert returned.agency.erpnext_customer == "CUST-0009"
    assert len(customer_rows(fake)) == 1


# -- 6: the native Sales Order path would find it ------------------------
def test_the_native_sales_order_lookup_finds_the_platforms_customer(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    returned = provision(fake, registry)

    assert upstream_local_customer(fake, DEAL) == returned.agency.erpnext_customer


# -- 7: repeated Deal updates cannot duplicate --------------------------
def test_repeated_deal_updates_cannot_create_a_second_customer(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    provision(fake, registry)
    # Upstream's status-change hook runs on every Deal update; the Deal now carries the link.
    for _ in range(3):
        provision(fake, registry)
    assert len(customer_rows(fake)) == 1
    assert upstream_local_customer(fake, DEAL) == str(customer_rows(fake)[0]["name"])


# -- 8: two deals, one organization, and the conflict that is refused ---
def test_a_second_deal_for_the_same_organization_reuses_the_customer_and_keeps_the_origin(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    first = provision(fake, registry)

    second = provision(fake, registry, deal=OTHER_DEAL)

    assert len(customer_rows(fake)) == 1
    assert second.agency.erpnext_customer == first.agency.erpnext_customer
    # The reverse link still names the Deal that created the Customer.
    assert second.agency.crm_deal == DEAL
    assert deal_row(fake, OTHER_DEAL)[ERP_NEXT_CUSTOMER_FIELD] == first.agency.erpnext_customer


def test_two_deals_in_different_organizations_cannot_share_a_customer_name(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    provision(fake, registry)
    deal_row(fake, OTHER_DEAL)["organization"] = "Another Org"

    with pytest.raises(CustomerLinkConflict):
        provision(fake, registry, deal=OTHER_DEAL, organization="Another Org")

    # The second attempt changed nothing: one customer, and the first link still intact.
    assert len(customer_rows(fake)) == 1
    assert binding(registry).agency.crm_deal == DEAL


def test_a_deal_linked_to_another_customer_is_refused_rather_than_relinked(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    provision(fake, registry)
    deal_row(fake, OTHER_DEAL)[ERP_NEXT_CUSTOMER_FIELD] = "CUST-OTHER"
    fake.rows[CUSTOMER].append({"name": "CUST-OTHER", "customer_name": "Other", "crm_deal": ""})

    with pytest.raises(CustomerLinkConflict):
        provision(fake, registry, deal=OTHER_DEAL, customer_name="Other")

    assert deal_row(fake, OTHER_DEAL)[ERP_NEXT_CUSTOMER_FIELD] == "CUST-OTHER"


# -- 9: an interrupted attempt is resumed, not repeated -----------------
def test_an_attempt_that_stopped_before_linking_is_resumed_without_a_second_customer(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    # The Customer exists (a previous attempt created it) but neither link was written.
    fake.rows[CUSTOMER].append({"name": "CUST-0007", "customer_name": CUSTOMER_NAME, "crm_deal": ""})

    returned = provision(fake, registry)

    assert len(customer_rows(fake)) == 1
    assert returned.agency.erpnext_customer == "CUST-0007"
    assert deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] == "CUST-0007"


# -- 10: a failed write is not a success -------------------------------
def test_a_failed_deal_link_is_not_reported_as_a_success_and_is_not_recorded(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    deal_path = f"/api/resource/{CRM_DEAL}/{DEAL}"

    def refuse(request: Any) -> Any:
        import httpx

        return httpx.Response(500, json={"exc_type": "ServerError", "exception": "boom"})

    fake.overrides[deal_path] = refuse

    with pytest.raises(Exception):
        provision(fake, registry)

    # Nothing claims a link the Site does not hold.
    recorded = binding(registry).agency
    assert recorded.erpnext_customer == ""
    assert recorded.crm_deal == ""
    assert deal_row(fake).get(ERP_NEXT_CUSTOMER_FIELD) in (None, "")


def test_a_customer_recording_another_organization_refuses_the_binding(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    provision(fake, registry)
    deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] = ""

    with pytest.raises(CustomerLinkConflict):
        provision(fake, registry, organization="Another Org", customer_name="Another LLC")

    assert binding(registry).agency.crm_organization == ORGANIZATION


# -- the refusal paths of the two link writers -------------------------
def test_a_site_without_the_crm_deal_field_skips_the_reverse_link_rather_than_inventing_it(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    bound = agency(fake)
    assert bound.customer_deal_link_supported() is True
    fake.missing.add(CUSTOMER)
    assert bound.customer_deal_link_supported() is False
    with pytest.raises(AgencyRequestRefused):
        bound.link_customer_to_deal("CUST-0001", DEAL)


def test_the_crm_client_updates_only_the_customer_link_on_a_deal(tmp_path):
    fake = site()
    client = crm(fake)
    with pytest.raises(CrmRequestRefused):
        client.update_document(CRM_DEAL, DEAL, {"status": "Won"})
    assert deal_row(fake).get("status") == "New"

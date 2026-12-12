"""The Customer lifecycle: one creation authority, one identity, and no second Customer.

Frappe CRM can create a Customer from a Deal on two paths - the configured status change, and, on
every Sales Order and Quotation that has no Customer yet, regardless of that setting. The platform
creates the Customer itself through `AgencyErpNext.ensure_customer` and then links it, so the CRM
paths find it instead of creating another one.

The Customer's identity is the CRM Organization's document name, stored in `platform_crm_organization`
and unique on the Site. What these tests prove: the platform's own sequence, the links it writes, that
repeating it changes nothing, that a conflict is refused instead of resolved by overwriting, that a
failed write never leaves a registry binding claiming a link the Site does not hold, and that a second
attempt - including a genuinely concurrent one against a Site that enforces the unique index - adopts
the Customer that won instead of creating another.

The Site is the fake in `tests/frappe_fake.py`. Nothing here is evidence about a real Agency Site: the
unique index, the CRM's own hooks and the Quotation/Sales Order paths have not run against Frappe.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from typing import Any

import httpx
import pytest

from finance_platform.integrations.base import ForbiddenError
from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.domain.integration_mappings import (
    AgencyReferences,
    CustomerRecord,
    ErpNextSiteBinding,
    EuronBinding,
    LegalEntity,
)
from finance_platform.integrations.erpnext.agency import (
    CUSTOMER,
    CUSTOMER_ORGANIZATION_FIELD,
    AgencyErpNext,
    AgencyRequestRefused,
    AgencySiteTransport,
)
from finance_platform.integrations.frappe_crm.client import (
    CRM_DEAL,
    CRM_SETTINGS,
    ERP_NEXT_CUSTOMER_FIELD,
    CrmRequestRefused,
    FrappeCrmClient,
)
from finance_platform.onboarding.customer_lifecycle import (
    CustomerLifecycle,
    CustomerLifecycleBlocked,
    CustomerLinkConflict,
)
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from finance_platform.storage.sql_registry import SqlClientRegistry
from tests.frappe_fake import COMPLETE_READ_PATH, FakeFrappeSite
from tests.harness import agency_actor

SITE = "https://agency.frappe.test"
AGENCY = "Agency Studio LLC"
CUSTOMER_ID = "cust-acme"
ORGANIZATION = "Acme Org"
OTHER_ORGANIZATION = "Another Org"
DEAL = "CRM-DEAL-0001"
OTHER_DEAL = "CRM-DEAL-0002"
CUSTOMER_NAME = "Acme Trading LLC"

def frappe_metadata_missing_field_response(fieldname: str) -> httpx.Response:
    """Frappe 16 REST v1 DataError envelope from report_error() and _make_logs_v1()."""
    message = f"Field not permitted in query: {fieldname}"
    message_log_entry = {
        "message": message,
        "title": "Message",
        "indicator": "red",
        "raise_exception": 1,
        "__frappe_exc_id": "customer-lifecycle-regression",
    }
    return httpx.Response(
        417,
        json={
            "exc_type": "DataError",
            "_server_messages": json.dumps([json.dumps(message_log_entry)]),
        },
    )


def authorizer() -> AgencyAuthorizer:
    return AgencyAuthorizer(AgencyContext(actor=agency_actor(), site=SITE, company=AGENCY))


def _populate(fake: FakeFrappeSite, **settings: Any) -> FakeFrappeSite:
    fake.rows[CRM_DEAL] = [
        {"name": DEAL, "organization": ORGANIZATION, "status": "New"},
        {"name": OTHER_DEAL, "organization": ORGANIZATION, "status": "New"},
    ]
    fake.rows[CUSTOMER] = []
    supported = {
        "name": CRM_SETTINGS,
        "enabled": 1,
        "create_customer_on_status_change": 0,
        "is_erpnext_in_different_site": 0,
    }
    supported.update(settings)
    fake.rows[CRM_SETTINGS] = [supported]
    return fake


def site(**settings: Any) -> FakeFrappeSite:
    """One Agency Site: the CRM's Deal, its settings, and the ERPNext records on the same Site."""
    return _populate(FakeFrappeSite(), **settings)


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


def registry_with_customer(tmp_path: Any, customer_id: str = CUSTOMER_ID) -> SqlClientRegistry:
    registry = SqlClientRegistry(tmp_path / "registry.sqlite3")
    registry.add(
        CustomerRecord(
            customer_id=customer_id,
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
    state what the native Sales Order and Quotation paths would find. It proves the invariant upstream
    depends on, not that those paths have been exercised on a Site.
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
    assert rows[0][CUSTOMER_ORGANIZATION_FIELD] == ORGANIZATION
    assert returned.agency.erpnext_customer == customer
    assert returned.agency.crm_organization == ORGANIZATION
    assert returned.agency.crm_deal == DEAL
    assert deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] == customer
    assert rows[0]["crm_deal"] == DEAL
    assert registry.get(CUSTOMER_ID) == returned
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
    resource_writes = [
        request
        for request in fake.requests[writes:]
        if request[0] == "PUT" or (request[0] == "POST" and request[1].startswith("/api/resource/"))
    ]
    assert resource_writes == []


# -- 5: an existing linked Customer is adopted --------------------------
def test_a_customer_the_deal_already_names_is_adopted_not_recreated(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    fake.rows[CUSTOMER].append(
        {"name": "CUST-0009", "customer_name": CUSTOMER_NAME, "crm_deal": "", CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION}
    )
    deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] = "CUST-0009"

    returned = provision(fake, registry)

    assert returned.agency.erpnext_customer == "CUST-0009"
    assert len(customer_rows(fake)) == 1


# -- 6-7: the native lookups would find it ------------------------------
def test_the_native_sales_order_lookup_finds_the_platforms_customer(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    returned = provision(fake, registry)

    assert upstream_local_customer(fake, DEAL) == returned.agency.erpnext_customer


def test_the_native_quotation_lookup_resolves_the_same_customer(tmp_path):
    """`check_customer_for_deal` -> `get_local_customer`: the same lookup the Quotation path uses."""
    fake = site()
    registry = registry_with_customer(tmp_path)
    returned = provision(fake, registry)

    assert upstream_local_customer(fake, DEAL) == upstream_local_customer(fake, DEAL)
    assert upstream_local_customer(fake, DEAL) == returned.agency.erpnext_customer


def test_repeated_deal_updates_cannot_create_a_second_customer(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    provision(fake, registry)
    for _ in range(3):
        provision(fake, registry)
    assert len(customer_rows(fake)) == 1
    assert upstream_local_customer(fake, DEAL) == str(customer_rows(fake)[0]["name"])


# -- 8: two deals, one organization, and the conflicts ------------------
def test_a_second_deal_for_the_same_organization_reuses_the_customer_and_keeps_the_origin(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    first = provision(fake, registry)

    second = provision(fake, registry, deal=OTHER_DEAL)

    assert len(customer_rows(fake)) == 1
    assert second.agency.erpnext_customer == first.agency.erpnext_customer
    assert second.agency.crm_deal == DEAL
    assert deal_row(fake, OTHER_DEAL)[ERP_NEXT_CUSTOMER_FIELD] == first.agency.erpnext_customer


def test_two_organizations_with_the_same_display_name_get_two_customers(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    first = provision(fake, registry)

    deal_row(fake, OTHER_DEAL)["organization"] = OTHER_ORGANIZATION
    (tmp_path / "other").mkdir()
    other_registry = registry_with_customer(tmp_path / "other", customer_id="cust-other")
    second = provision(
        fake,
        other_registry,
        customer_id="cust-other",
        organization=OTHER_ORGANIZATION,
        deal=OTHER_DEAL,
        customer_name=CUSTOMER_NAME,
    )

    assert len(customer_rows(fake)) == 2
    assert second.agency.erpnext_customer != first.agency.erpnext_customer
    assert second.agency.erpnext_customer != ""
    # Both Customers carry the same display name and different identities.
    names = {str(row["customer_name"]) for row in customer_rows(fake)}
    assert names == {CUSTOMER_NAME}
    identities = {str(row[CUSTOMER_ORGANIZATION_FIELD]) for row in customer_rows(fake)}
    assert identities == {ORGANIZATION, OTHER_ORGANIZATION}


def test_a_deal_linked_to_another_organizations_customer_is_refused(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    provision(fake, registry)
    # A second Deal, in another organization, pointing at the first organization's Customer.
    deal_row(fake, OTHER_DEAL)["organization"] = OTHER_ORGANIZATION
    deal_row(fake, OTHER_DEAL)[ERP_NEXT_CUSTOMER_FIELD] = str(customer_rows(fake)[0]["name"])

    (tmp_path / "other").mkdir()
    with pytest.raises(CustomerLinkConflict):
        provision(
            fake,
            registry_with_customer(tmp_path / "other", customer_id="cust-other"),
            customer_id="cust-other",
            organization=OTHER_ORGANIZATION,
            deal=OTHER_DEAL,
            customer_name="Another LLC",
        )

    assert len(customer_rows(fake)) == 1
    assert deal_row(fake, OTHER_DEAL)[ERP_NEXT_CUSTOMER_FIELD] == str(customer_rows(fake)[0]["name"])


def test_a_legacy_customer_without_an_identity_is_adopted_only_with_proof(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    # No identity field, but its originating Deal proves which Organization it belongs to.
    fake.rows[CUSTOMER].append({"name": "CUST-0007", "customer_name": CUSTOMER_NAME, "crm_deal": DEAL})

    returned = provision(fake, registry)

    assert returned.agency.erpnext_customer == "CUST-0007"
    assert customer_rows(fake)[0][CUSTOMER_ORGANIZATION_FIELD] == ORGANIZATION
    assert len(customer_rows(fake)) == 1


def test_a_customer_that_records_this_deal_under_another_identity_is_refused(tmp_path):
    """The deal-linked Customer exists but belongs to another Organization: refused, not adopted."""
    fake = site()
    registry = registry_with_customer(tmp_path)
    fake.rows[CUSTOMER].append(
        {
            "name": "CUST-0007",
            "customer_name": CUSTOMER_NAME,
            "crm_deal": DEAL,
            CUSTOMER_ORGANIZATION_FIELD: OTHER_ORGANIZATION,
        }
    )

    with pytest.raises(CustomerLinkConflict):
        provision(fake, registry)

    assert len(customer_rows(fake)) == 1
    assert customer_rows(fake)[0][CUSTOMER_ORGANIZATION_FIELD] == OTHER_ORGANIZATION


def test_a_customer_with_no_identity_and_no_proof_is_refused_rather_than_adopted(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    fake.rows[CUSTOMER].append({"name": "CUST-0007", "customer_name": CUSTOMER_NAME, "crm_deal": ""})
    deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] = "CUST-0007"

    with pytest.raises(CustomerLinkConflict):
        provision(fake, registry)

    assert customer_rows(fake)[0].get(CUSTOMER_ORGANIZATION_FIELD) in (None, "")


# -- 9: partial failures and retries ------------------------------------
def test_an_attempt_that_stopped_before_linking_is_resumed_without_a_second_customer(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    fake.rows[CUSTOMER].append(
        {"name": "CUST-0007", "customer_name": CUSTOMER_NAME, "crm_deal": "", CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION}
    )

    returned = provision(fake, registry)

    assert len(customer_rows(fake)) == 1
    assert returned.agency.erpnext_customer == "CUST-0007"
    assert deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] == "CUST-0007"


def test_a_failed_deal_link_is_not_reported_as_a_success_and_is_not_recorded(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    deal_path = f"/api/resource/{CRM_DEAL}/{DEAL}"

    def refuse(request: Any) -> Any:
        return httpx.Response(500, json={"exc_type": "ServerError", "exception": "boom"})

    fake.overrides[deal_path] = refuse

    with pytest.raises(Exception):
        provision(fake, registry)

    recorded = registry.get(CUSTOMER_ID).agency
    assert recorded.erpnext_customer == ""
    assert recorded.crm_deal == ""
    assert deal_row(fake).get(ERP_NEXT_CUSTOMER_FIELD) in (None, "")

    # The retry finds the Customer by its Organization identity and finishes the job.
    del fake.overrides[deal_path]
    retried = provision(fake, registry)
    assert len(customer_rows(fake)) == 1
    assert retried.agency.erpnext_customer == str(customer_rows(fake)[0]["name"])
    assert deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] == retried.agency.erpnext_customer


def test_a_unique_conflict_adopts_the_customer_that_won_the_race(tmp_path):
    """The losing attempt reads the winner back by identity instead of creating a second Customer."""
    fake = site()
    registry = registry_with_customer(tmp_path)
    deal_path = f"/api/resource/{CRM_DEAL}/{DEAL}"
    inserted: list[str] = []

    def lose_the_race(request: Any) -> Any:
        # Simulate the other attempt committing first: the row exists and the unique index refuses.
        if not inserted:
            inserted.append("CUST-RACE")
            fake.rows[CUSTOMER].append(
                {
                    "name": "CUST-RACE",
                    "customer_name": CUSTOMER_NAME,
                    "crm_deal": "",
                    CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION,
                }
            )
        return httpx.Response(
            417, json={"exc_type": "UniqueValidationError", "exception": "duplicate identity"}
        )

    # The Deal link write is what fails after the Customer creation attempt.
    fake.overrides[deal_path] = lose_the_race

    with pytest.raises(Exception):
        provision(fake, registry)

    del fake.overrides[deal_path]
    retried = provision(fake, registry)

    assert retried.agency.erpnext_customer == "CUST-RACE"
    assert len(customer_rows(fake)) == 1


# -- 10: genuine concurrency against a Site that enforces the identity --
class _UniqueIdentitySite(FakeFrappeSite):
    """A Site that enforces the unique index on the Customer's Organization identity.

    Both attempts are held until each has reached the create, then exactly one insert wins and the
    other receives the unique violation Frappe would answer. That is the ordering a real MariaDB index
    produces; the fake only makes it deterministic.
    """

    def __init__(self, barrier: threading.Barrier) -> None:
        super().__init__()
        self._barrier = barrier
        self._lock = threading.Lock()

    def _create(self, doctype: str, payload: dict[str, Any]) -> httpx.Response:
        if doctype != CUSTOMER:
            return super()._create(doctype, payload)
        self._barrier.wait(timeout=10)
        with self._lock:
            identity = payload.get(CUSTOMER_ORGANIZATION_FIELD)
            existing = [
                row
                for row in self.rows.get(CUSTOMER, [])
                if row.get(CUSTOMER_ORGANIZATION_FIELD) == identity
            ]
            if existing:
                return httpx.Response(
                    417,
                    json={
                        "exc_type": "UniqueValidationError",
                        "exception": "duplicate identity",
                    },
                )
            return super()._create(doctype, payload)


def test_two_concurrent_attempts_create_exactly_one_customer(tmp_path):
    fake = _UniqueIdentitySite(threading.Barrier(2))
    fake.rows[CRM_DEAL] = [
        {"name": DEAL, "organization": ORGANIZATION, "status": "New"},
        {"name": OTHER_DEAL, "organization": ORGANIZATION, "status": "New"},
    ]
    fake.rows[CUSTOMER] = []
    fake.rows[CRM_SETTINGS] = [
        {
            "name": CRM_SETTINGS,
            "enabled": 1,
            "create_customer_on_status_change": 0,
            "is_erpnext_in_different_site": 0,
        }
    ]
    registry = registry_with_customer(tmp_path)
    results: list[CustomerRecord] = []
    failures: list[BaseException] = []

    def attempt() -> None:
        try:
            results.append(provision(fake, registry))
        except BaseException as exc:  # noqa: BLE001 - the test reports what escaped
            failures.append(exc)

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert not failures, failures
    assert len(customer_rows(fake)) == 1
    assert len({result.agency.erpnext_customer for result in results}) == 1


# -- both identity sources are always read -----------------------------
def identity_reads(fake: FakeFrappeSite) -> list[str]:
    """The filters of every completeness-required Customer read, in the order they were sent."""
    return [
        str(payload.get("filters"))
        for method, path, _params, payload in fake.requests
        if method == "POST"
        and path == COMPLETE_READ_PATH
        and isinstance(payload, dict)
        and payload.get("doctype") == CUSTOMER
    ]


def customer_writes(fake: FakeFrappeSite) -> list[tuple[str, str, Any]]:
    return [
        (method, path, payload)
        for method, path, _params, payload in fake.requests
        if method == "PUT" or (method == "POST" and path.startswith("/api/resource/"))
    ]


def test_conflicting_organization_and_deal_customer_lookups_are_refused_before_writes(tmp_path):
    """Customer A owns the Deal, Customer B owns the Organization: refused, and nothing is touched."""
    fake = site()
    registry = registry_with_customer(tmp_path)
    # Two Customers with the same display name, each owning one of the two identity sources.
    fake.rows[CUSTOMER].append(
        {"name": "CUST-OLD", "customer_name": CUSTOMER_NAME, "crm_deal": DEAL}
    )
    fake.rows[CUSTOMER].append(
        {
            "name": "CUST-NEW",
            "customer_name": CUSTOMER_NAME,
            "crm_deal": "",
            CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION,
        }
    )

    with pytest.raises(CustomerLinkConflict) as refused:
        provision(fake, registry)

    # Both sources were read before the refusal, so neither was preferred by being found first.
    reads = identity_reads(fake)
    assert any(CUSTOMER_ORGANIZATION_FIELD in read for read in reads)
    assert any("crm_deal" in read for read in reads)
    assert "CUST-OLD" in str(refused.value) and "CUST-NEW" in str(refused.value)

    # Nothing was written and no relationship was rewritten.
    assert customer_writes(fake) == []
    rows = {str(row["name"]): row for row in customer_rows(fake)}
    assert set(rows) == {"CUST-OLD", "CUST-NEW"}
    assert rows["CUST-OLD"]["crm_deal"] == DEAL
    assert rows["CUST-OLD"].get(CUSTOMER_ORGANIZATION_FIELD) in (None, "")
    assert rows["CUST-NEW"][CUSTOMER_ORGANIZATION_FIELD] == ORGANIZATION
    assert rows["CUST-NEW"]["crm_deal"] == ""
    assert deal_row(fake).get(ERP_NEXT_CUSTOMER_FIELD) in (None, "")
    recorded = registry.get(CUSTOMER_ID).agency
    assert recorded.erpnext_customer == ""
    assert recorded.crm_deal == ""


def test_both_identity_lookups_run_even_when_the_organization_lookup_succeeds(tmp_path):
    """The Organization lookup finding a Customer does not end the resolution."""
    fake = site()
    registry = registry_with_customer(tmp_path)
    fake.rows[CUSTOMER].append(
        {
            "name": "CUST-0005",
            "customer_name": CUSTOMER_NAME,
            "crm_deal": "",
            CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION,
        }
    )

    provision(fake, registry)

    reads = identity_reads(fake)
    assert any(CUSTOMER_ORGANIZATION_FIELD in read for read in reads)
    assert any("crm_deal" in read for read in reads)


def test_both_identity_lookups_run_when_the_organization_lookup_finds_nothing(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)

    provision(fake, registry)

    reads = identity_reads(fake)
    assert any(CUSTOMER_ORGANIZATION_FIELD in read for read in reads)
    assert any("crm_deal" in read for read in reads)


def test_matching_sources_resolve_to_the_same_customer(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    fake.rows[CUSTOMER].append(
        {
            "name": "CUST-0005",
            "customer_name": CUSTOMER_NAME,
            "crm_deal": DEAL,
            CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION,
        }
    )

    returned = provision(fake, registry)

    assert returned.agency.erpnext_customer == "CUST-0005"
    assert len(customer_rows(fake)) == 1


def test_a_deal_reference_that_disagrees_with_the_identity_lookup_is_refused(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    fake.rows[CUSTOMER].append(
        {
            "name": "CUST-0005",
            "customer_name": CUSTOMER_NAME,
            "crm_deal": "",
            CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION,
        }
    )
    fake.rows[CUSTOMER].append(
        {"name": "CUST-0006", "customer_name": "Other", "crm_deal": "", CUSTOMER_ORGANIZATION_FIELD: OTHER_ORGANIZATION}
    )
    deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] = "CUST-0006"

    with pytest.raises(CustomerLinkConflict):
        provision(fake, registry)

    assert customer_writes(fake) == []
    assert deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] == "CUST-0006"


def test_a_registry_reference_that_disagrees_with_the_identity_lookup_is_refused(tmp_path):
    fake = site()
    registry = registry_with_customer(tmp_path)
    fake.rows[CUSTOMER].append(
        {
            "name": "CUST-0005",
            "customer_name": CUSTOMER_NAME,
            "crm_deal": "",
            CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION,
        }
    )
    fake.rows[CUSTOMER].append(
        {"name": "CUST-0006", "customer_name": "Other", "crm_deal": "", CUSTOMER_ORGANIZATION_FIELD: OTHER_ORGANIZATION}
    )
    # The platform's own binding names another Customer.
    current = registry.get(CUSTOMER_ID)
    registry.add(replace(current, agency=AgencyReferences(erpnext_customer="CUST-0006")))

    with pytest.raises(CustomerLinkConflict):
        provision(fake, registry)

    assert customer_writes(fake) == []


# -- a probe that could not be taken stops provisioning ----------------
class _RefusesTheDealProbe(FakeFrappeSite):
    """A Site that refuses the `crm_deal` capability probe with 403 and answers everything else."""

    def __init__(self) -> None:
        super().__init__()
        self.refused_probes: list[str] = []

    def handle(self, request: Any) -> Any:
        fields = str(request.url.params.get("fields") or "")
        if request.url.path == f"/api/resource/{CUSTOMER}" and "crm_deal" in fields:
            self.requests.append((request.method, request.url.path, dict(request.url.params), None))
            self.refused_probes.append(fields)
            return httpx.Response(
                403, json={"exc_type": "PermissionError", "exception": "no permission"}
            )
        return super().handle(request)


def test_a_permission_refusal_on_the_deal_probe_stops_provisioning_before_any_write(tmp_path):
    """The Organization lookup succeeds, the deal probe is refused, and nothing is written."""
    fake = _populate(_RefusesTheDealProbe())
    fake.rows[CUSTOMER].append(
        {
            "name": "CUST-NEW",
            "customer_name": CUSTOMER_NAME,
            "crm_deal": "",
            CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION,
        }
    )
    registry = registry_with_customer(tmp_path)

    with pytest.raises(ForbiddenError):
        provision(fake, registry)

    # The Organization identity lookup ran and returned the Customer.
    reads = identity_reads(fake)
    assert any(CUSTOMER_ORGANIZATION_FIELD in read for read in reads)
    # The deal probe was attempted and answered 403; it was not read as "the field is absent".
    assert fake.refused_probes
    # Nothing was written, created or rewritten.
    assert customer_writes(fake) == []
    rows = customer_rows(fake)
    assert [str(row["name"]) for row in rows] == ["CUST-NEW"]
    assert rows[0].get("crm_deal") in (None, "")
    assert rows[0][CUSTOMER_ORGANIZATION_FIELD] == ORGANIZATION
    assert deal_row(fake).get(ERP_NEXT_CUSTOMER_FIELD) in (None, "")
    recorded = registry.get(CUSTOMER_ID).agency
    assert recorded.erpnext_customer == ""
    assert recorded.crm_deal == ""


class _LacksTheDealField(FakeFrappeSite):
    """A Site whose metadata validator rejects the absent Customer.crm_deal field."""

    def __init__(self) -> None:
        super().__init__()
        self.missing_field_probes: list[str] = []

    def handle(self, request: Any) -> Any:
        fields = str(request.url.params.get("fields") or "")
        if request.url.path == f"/api/resource/{CUSTOMER}" and "crm_deal" in fields:
            self.requests.append((request.method, request.url.path, dict(request.url.params), None))
            self.missing_field_probes.append(fields)
            return frappe_metadata_missing_field_response("crm_deal")
        return super().handle(request)


def test_a_site_that_lacks_the_deal_field_still_onboards_by_organization_identity(tmp_path):
    """An existing Customer is adopted when Frappe rejects only the crm_deal metadata field."""
    fake = _populate(_LacksTheDealField())
    fake.rows[CUSTOMER].append(
        {
            "name": "CUST-NEW",
            "customer_name": CUSTOMER_NAME,
            CUSTOMER_ORGANIZATION_FIELD: ORGANIZATION,
        }
    )
    registry = registry_with_customer(tmp_path)

    returned = provision(fake, registry)

    rows = customer_rows(fake)
    assert len(rows) == 1
    assert rows[0]["name"] == "CUST-NEW"
    assert rows[0][CUSTOMER_ORGANIZATION_FIELD] == ORGANIZATION
    assert returned.agency.erpnext_customer == "CUST-NEW"
    assert fake.missing_field_probes
    assert all(json.loads(fields) == ["name", "crm_deal"] for fields in fake.missing_field_probes)
    assert any(CUSTOMER_ORGANIZATION_FIELD in read for read in identity_reads(fake))
    # No reverse Customer.crm_deal field exists, so no Customer-side write is attempted.
    assert rows[0].get("crm_deal") in (None, "")
    assert not any(
        method == "PUT" and path.startswith(f"/api/resource/{CUSTOMER}/")
        for method, path, _params, _payload in fake.requests
    )
    assert deal_row(fake)[ERP_NEXT_CUSTOMER_FIELD] == "CUST-NEW"
    # The Deal and persistent registry agree on the adopted Customer.
    assert registry.get(CUSTOMER_ID) == returned
    assert registry.get(CUSTOMER_ID).agency.erpnext_customer == "CUST-NEW"
    assert registry.get(CUSTOMER_ID).agency.crm_deal == DEAL


# -- 11: the competing CRM hook is refused -----------------------------
def test_the_lifecycle_refuses_when_the_crm_may_create_customers_itself(tmp_path):
    fake = site(create_customer_on_status_change=1)
    registry = registry_with_customer(tmp_path)

    with pytest.raises(CustomerLifecycleBlocked) as refused:
        provision(fake, registry)

    assert "create_customer_on_status_change" in str(refused.value)
    assert customer_rows(fake) == []
    assert registry.get(CUSTOMER_ID).agency.erpnext_customer == ""


def test_the_lifecycle_refuses_when_the_crm_talks_to_another_site(tmp_path):
    fake = site(is_erpnext_in_different_site=1)
    with pytest.raises(CustomerLifecycleBlocked):
        provision(fake, registry_with_customer(tmp_path))


def test_the_lifecycle_refuses_when_the_crm_integration_is_disabled(tmp_path):
    fake = site(enabled=0)
    with pytest.raises(CustomerLifecycleBlocked):
        provision(fake, registry_with_customer(tmp_path))


# -- the refusal paths of the writers ----------------------------------
def test_a_site_without_the_organization_identity_field_refuses_to_identify_a_customer(tmp_path):
    fake = site()
    bound = agency(fake)
    assert bound.customer_organization_identity_supported() is True
    # Frappe rejects the Organization identity field during metadata validation.
    fake.overrides["/api/resource/Customer"] = lambda _request: frappe_metadata_missing_field_response(
        CUSTOMER_ORGANIZATION_FIELD
    )
    assert bound.customer_organization_identity_supported() is False
    with pytest.raises(AgencyRequestRefused):
        bound.find_customer_by_organization(ORGANIZATION)
    with pytest.raises(AgencyRequestRefused):
        bound.ensure_customer(CUSTOMER_NAME, crm_organization=ORGANIZATION)


def test_the_crm_client_updates_only_the_customer_link_on_a_deal(tmp_path):
    fake = site()
    client = crm(fake)
    with pytest.raises(CrmRequestRefused):
        client.update_document(CRM_DEAL, DEAL, {"status": "Won"})
    assert deal_row(fake).get("status") == "New"

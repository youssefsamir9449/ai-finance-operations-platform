"""The agency ERPNext adapter's Company boundary.

The Company on the adapter is the authority. A caller may leave it out; a caller may not choose
another one, and the refusal happens before a single byte goes out. The project pre-read is scoped by
Company too, so a project that belongs to someone else's books can never be adopted as the agency's.
"""

from __future__ import annotations

import pytest

from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.integrations.erpnext.agency import (
    AGENCY_REQUIRED_DOCTYPES,
    AgencyErpNext,
    AgencyRequestRefused,
    AgencySiteTransport,
    PROJECT,
    QUOTATION,
)
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
OTHER = "Other Company LLC"
SITE = "https://agency.frappe.test"


def site_with_doctypes() -> FakeFrappeSite:
    site = FakeFrappeSite()
    for doctype in AGENCY_REQUIRED_DOCTYPES:
        site.rows.setdefault(doctype, [])
    return site


def adapter(site: FakeFrappeSite, company: str = AGENCY) -> AgencyErpNext:
    transport = AgencySiteTransport(
        SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        client=site.client(),
        sleep=lambda _s: None,
    )
    return AgencyErpNext(
        transport,
        company=company,
        site=SITE,
        actor=agency_actor(),
        idempotency=InMemoryIdempotencyStore(),
    )


def quotation(**overrides) -> dict:
    values = dict(
        customer="Acme Trading LLC",
        items=[{"item_name": "Retainer", "qty": 1, "rate": 100}],
        naming_series="QUO-.YYYY.-",
        currency="USD",
        conversion_rate="1.000000",
        selling_price_list="Standard Selling",
        price_list_currency="USD",
        plc_conversion_rate="1.000000",
        idempotency_key="company-boundary-quotation",
    )
    values.update(overrides)
    return values


def timesheet(**overrides) -> dict:
    values = dict(
        employee="HR-EMP-0001",
        time_logs=[{"hours": 2}],
        naming_series="TS-.YYYY.-",
        idempotency_key="company-boundary-timesheet",
    )
    values.update(overrides)
    return values


def sales_invoice(**overrides) -> dict:
    values = dict(
        customer="Acme Trading LLC",
        items=[{"item_name": "Retainer", "qty": 1, "rate": 100}],
        naming_series="SINV-.YYYY.-",
        currency="USD",
        conversion_rate="1.000000",
        selling_price_list="Standard Selling",
        price_list_currency="USD",
        plc_conversion_rate="1.000000",
        debit_to="Debtors - AS",
        idempotency_key="company-boundary-invoice",
    )
    values.update(overrides)
    return values


def payment_entry(**overrides) -> dict:
    values = dict(
        payment_type="Receive",
        party_type="Customer",
        party="Acme Trading LLC",
        paid_from="Debtors - AS",
        paid_from_account_currency="USD",
        paid_to="Cash - AS",
        paid_to_account_currency="USD",
        paid_amount="100",
        received_amount="100",
        source_exchange_rate="1.000000",
        target_exchange_rate="1.000000",
        naming_series="PE-.YYYY.-",
        idempotency_key="company-boundary-payment",
    )
    values.update(overrides)
    return values


# -- every write refuses another Company, before any request --------------
@pytest.mark.parametrize(
    "call",
    [
        lambda a: a.create_quotation(**quotation(company=OTHER)),
        lambda a: a.create_timesheet(**timesheet(company=OTHER)),
        lambda a: a.create_sales_invoice(**sales_invoice(company=OTHER)),
        lambda a: a.create_payment_entry(**payment_entry(company=OTHER)),
        lambda a: a.ensure_project("Acme onboarding", naming_series="PROJ-.####", company=OTHER),
    ],
)
def test_a_company_override_is_refused_before_any_request(call):
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused) as exc:
        call(adapter(site))
    assert OTHER in str(exc.value)
    assert site.requests == []


def test_the_configured_company_is_used_when_the_caller_leaves_it_out():
    site = site_with_doctypes()
    adapter(site).create_quotation(**quotation())
    [payload] = site.created(QUOTATION)
    assert payload["company"] == AGENCY


def test_the_configured_company_is_used_when_the_caller_repeats_it():
    site = site_with_doctypes()
    adapter(site).create_quotation(**quotation(company=AGENCY))
    [payload] = site.created(QUOTATION)
    assert payload["company"] == AGENCY


def test_a_company_value_that_only_differs_in_case_is_not_accepted():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        adapter(site).create_quotation(**quotation(company=AGENCY.upper()))
    assert site.requests == []


def test_a_missing_company_configuration_fails_safely():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        adapter(site, company="   ")
    assert site.requests == []


# -- the project pre-read is Company-scoped ------------------------------
def test_a_project_in_another_company_is_never_adopted():
    site = site_with_doctypes()
    site.rows[PROJECT].append(
        {"name": "PROJ-OTHER-1", "project_name": "Acme onboarding", "company": OTHER}
    )
    record = adapter(site).ensure_project("Acme onboarding", naming_series="PROJ-.####")
    assert record.name != "PROJ-OTHER-1"
    assert record.created is True
    [payload] = site.created(PROJECT)
    assert payload["company"] == AGENCY


def test_the_project_lookup_filters_by_company():
    site = site_with_doctypes()
    adapter(site).ensure_project("Acme onboarding", naming_series="PROJ-.####")
    lookups = [
        params
        for method, path, params, _payload in site.requests
        if method == "GET" and path.endswith("/api/resource/Project")
    ]
    assert lookups, "the adapter did not pre-read the project"
    pre_reads = [
        params for params in lookups if "project_name" in params.get("filters", "")
    ]
    assert pre_reads, "the adapter did not pre-read the project by name"
    for params in pre_reads:
        # Both the project identity and the configured Company are in the lookup, so a project in
        # another Company cannot be returned as a match.
        assert "project_name" in params["filters"]
        assert "company" in params["filters"]
        assert AGENCY in params["filters"]


def test_a_project_the_site_returns_for_another_company_is_refused():
    site = site_with_doctypes()
    site.rows[PROJECT].append(
        {"name": "PROJ-OTHER-1", "project_name": "Acme onboarding", "company": OTHER}
    )

    # A Site that ignores the company filter and returns the other Company's row must not be
    # mistaken for the agency's project.
    original = site.handle

    def handle(request):  # type: ignore[no-untyped-def]
        response = original(request)
        if request.method == "GET" and request.url.path.endswith("/api/resource/Project"):
            return __import__("httpx").Response(
                200,
                json={
                    "data": [
                        {"name": "PROJ-OTHER-1", "company": OTHER},
                    ]
                },
            )
        return response

    site.handle = handle  # type: ignore[assignment]
    with pytest.raises(AgencyRequestRefused):
        adapter(site).ensure_project("Acme onboarding", naming_series="PROJ-.####")
    assert site.created(PROJECT) == []


def test_a_project_the_agency_already_has_is_reused():
    site = site_with_doctypes()
    site.rows[PROJECT].append(
        {"name": "PROJ-0001", "project_name": "Acme onboarding", "company": AGENCY}
    )
    record = adapter(site).ensure_project("Acme onboarding", naming_series="PROJ-.####")
    assert record.name == "PROJ-0001"
    assert record.created is False
    assert site.created(PROJECT) == []

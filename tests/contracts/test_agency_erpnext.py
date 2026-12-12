"""The agency's own ERPNext operations, against a Site double.

These are the agency's books, not a customer's. The tests pin two things that matter more than the
happy path: a create is a draft and nothing here can submit, and a value the platform cannot know (a
naming series, a price list, a debit account) is refused when it is missing rather than invented.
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
from finance_platform.integrations.erpnext.agency import (
    AGENCY_REQUIRED_DOCTYPES,
    CUSTOMER,
    PAYMENT_ENTRY,
    PROJECT,
    QUOTATION,
    SALES_INVOICE,
    TASK,
    TIMESHEET,
    AgencyErpNext,
    AgencyRequestRefused,
    AgencySiteTransport,
)
from tests.frappe_fake import FakeFrappeSite

AGENCY = "Agency Studio LLC"


def site_with_doctypes() -> FakeFrappeSite:
    site = FakeFrappeSite()
    for doctype in AGENCY_REQUIRED_DOCTYPES:
        site.rows.setdefault(doctype, [])
    return site


def agency(site: FakeFrappeSite, company: str = AGENCY) -> AgencyErpNext:
    from finance_platform.domain.idempotency import InMemoryIdempotencyStore
    from finance_platform.integrations.erpnext.agency import AgencySiteTransport
    from tests.harness import agency_actor

    transport = AgencySiteTransport(
        "https://agency.frappe.test",
        api_key="integration-key",
        api_secret="integration-secret",
        client=site.client(),
        sleep=lambda _s: None,
    )
    return AgencyErpNext(
        transport,
        company=company,
        site="https://agency.frappe.test",
        actor=agency_actor(),
        idempotency=InMemoryIdempotencyStore(),
    )


def item(**overrides) -> dict:
    row = {
        "item_name": "Monthly retainer",
        "qty": 1,
        "uom": "Nos",
        "conversion_factor": 1,
        "rate": 2500,
    }
    row.update(overrides)
    return row


# -- the agency Company --------------------------------------------------
def test_agency_records_are_refused_without_a_company():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        agency(site, company="  ")
    assert site.requests == []


def test_every_agency_document_carries_the_agency_company():
    site = site_with_doctypes()
    agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    agency(site).ensure_project("Acme onboarding", naming_series="PROJ-.####")
    [customer] = site.created(CUSTOMER)
    [project] = site.created(PROJECT)
    assert customer["customer_name"] == "Acme Trading LLC"
    # The identity the Customer is created with is the CRM Organization's document name.
    assert customer["platform_crm_organization"] == "CRM-ORG-0001"
    assert project["company"] == AGENCY


# -- customers and projects ----------------------------------------------
def test_a_customer_is_created_once_and_found_again():
    site = site_with_doctypes()
    first = agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    second = agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")

    assert first.created is True
    assert second.created is False
    assert first.name == second.name
    assert len(site.created(CUSTOMER)) == 1


def test_a_customer_type_outside_the_pinned_options_is_refused():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001", customer_type="Partnership")
    assert site.requests == []


def test_a_project_needs_the_naming_series_the_doctype_declares_as_required():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        agency(site).ensure_project("Acme onboarding", naming_series="")
    assert site.requests == []


def test_a_project_is_created_once_and_found_again():
    site = site_with_doctypes()
    first = agency(site).ensure_project("Acme onboarding", naming_series="PROJ-.####")
    second = agency(site).ensure_project("Acme onboarding", naming_series="PROJ-.####")
    assert first.created is True
    assert second.created is False
    assert len(site.created(PROJECT)) == 1


# -- tasks ---------------------------------------------------------------
def test_a_task_is_created_once_and_the_reference_makes_the_replay_safe():
    site = site_with_doctypes()
    first = agency(site).ensure_task(
        subject="Chase supplier for a corrected invoice",
        project="PROJ-0001",
        reference="wf-123/step-4",
    )
    second = agency(site).ensure_task(
        subject="Chase supplier for a corrected invoice",
        project="PROJ-0001",
        reference="wf-123/step-4",
    )

    assert first.created is True
    assert second.created is False
    [payload] = site.created(TASK)
    assert payload["project"] == "PROJ-0001"
    assert "wf-123/step-4" in payload["description"]


def test_a_task_needs_a_subject():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        agency(site).ensure_task(subject="")
    assert site.requests == []


def test_no_agency_operation_can_submit_a_document():
    """There is no submit method here: an agency document is submitted through the approval path."""
    site = site_with_doctypes()
    client = agency(site)
    assert not hasattr(client, "submit")
    assert not hasattr(client, "submit_document")
    for method in ("create_quotation", "create_sales_invoice", "create_payment_entry"):
        assert getattr(client, method) is not None


# -- quotations ----------------------------------------------------------
def test_a_quotation_is_created_as_a_draft_with_the_price_list_it_was_given():
    site = site_with_doctypes()
    record = agency(site).create_quotation(
        customer="Acme Trading LLC",
        items=[item()],
        naming_series="QUO-.YYYY.-",
        currency="USD",
        conversion_rate="1.000000",
        selling_price_list="Standard Selling",
        price_list_currency="USD",
        plc_conversion_rate="1.000000",
        idempotency_key="test-quotation-1",
    )

    assert record.doctype == QUOTATION
    assert record.created is True
    [payload] = site.created(QUOTATION)
    assert payload["quotation_to"] == "Customer"
    assert payload["party_name"] == "Acme Trading LLC"
    assert payload["company"] == AGENCY
    assert payload["items"][0]["item_name"] == "Monthly retainer"
    assert "docstatus" not in payload  # a draft is the Site's default, never asserted by the client


def test_a_quotation_without_items_is_refused_before_any_request():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        agency(site).create_quotation(
            customer="Acme Trading LLC",
            items=[],
            naming_series="QUO-.YYYY.-",
            currency="USD",
            conversion_rate="1.000000",
            selling_price_list="Standard Selling",
            price_list_currency="USD",
            plc_conversion_rate="1.000000",
            idempotency_key="test-quotation-1",
        )
    assert site.requests == []


def test_a_quotation_without_a_price_list_is_refused_rather_than_guessed():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused) as exc:
        agency(site).create_quotation(
            customer="Acme Trading LLC",
            items=[item()],
            naming_series="QUO-.YYYY.-",
            currency="USD",
            conversion_rate="1.000000",
            selling_price_list="",
            price_list_currency="USD",
            plc_conversion_rate="1.000000",
            idempotency_key="test-quotation-1",
        )
    assert "selling_price_list" in str(exc.value)
    assert site.requests == []


# -- timesheets, invoices, payments --------------------------------------
def test_a_timesheet_needs_at_least_one_time_log():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        agency(site).create_timesheet(
            employee="HR-EMP-0001",
            time_logs=[],
            naming_series="TS-.YYYY.-",
            idempotency_key="test-timesheet-1",
        )
    assert site.requests == []


def test_a_timesheet_is_created_with_its_logs():
    site = site_with_doctypes()
    record = agency(site).create_timesheet(
        employee="HR-EMP-0001",
        time_logs=[{"activity_type": "Consulting", "hours": 2}],
        naming_series="TS-.YYYY.-",
        idempotency_key="test-timesheet-1",
    )
    assert record.doctype == TIMESHEET
    [payload] = site.created(TIMESHEET)
    assert payload["time_logs"][0]["hours"] == 2
    assert payload["company"] == AGENCY


def test_a_sales_invoice_needs_the_receivable_account_it_posts_to():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused) as exc:
        agency(site).create_sales_invoice(
            customer="Acme Trading LLC",
            items=[item(income_account="Services - AS", cost_center="Main - AS")],
            naming_series="SINV-.YYYY.-",
            currency="USD",
            conversion_rate="1.000000",
            selling_price_list="Standard Selling",
            price_list_currency="USD",
            plc_conversion_rate="1.000000",
            debit_to="",
            idempotency_key="test-invoice-1",
        )
    assert "debit_to" in str(exc.value)
    assert site.requests == []


def test_a_sales_invoice_is_created_as_a_draft():
    site = site_with_doctypes()
    record = agency(site).create_sales_invoice(
        customer="Acme Trading LLC",
        items=[item(income_account="Services - AS", cost_center="Main - AS")],
        naming_series="SINV-.YYYY.-",
        currency="USD",
        conversion_rate="1.000000",
        selling_price_list="Standard Selling",
        price_list_currency="USD",
        plc_conversion_rate="1.000000",
        debit_to="Debtors - AS",
        project="PROJ-0001",
        idempotency_key="test-invoice-1",
    )
    assert record.doctype == SALES_INVOICE
    [payload] = site.created(SALES_INVOICE)
    assert payload["debit_to"] == "Debtors - AS"
    assert payload["project"] == "PROJ-0001"


def test_a_payment_entry_type_outside_the_pinned_options_is_refused():
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        agency(site).create_payment_entry(
            payment_type="Refund",
            party_type="Customer",
            party="Acme Trading LLC",
            paid_from="Debtors - AS",
            paid_from_account_currency="USD",
            paid_to="Cash - AS",
            paid_to_account_currency="USD",
            paid_amount="2500",
            received_amount="2500",
            source_exchange_rate="1.000000",
            target_exchange_rate="1.000000",
            naming_series="PE-.YYYY.-",
            idempotency_key="test-payment-1",
        )
    assert site.requests == []


def test_a_payment_entry_is_created_as_a_draft_with_its_references():
    site = site_with_doctypes()
    record = agency(site).create_payment_entry(
        payment_type="Receive",
        party_type="Customer",
        party="Acme Trading LLC",
        paid_from="Debtors - AS",
        paid_from_account_currency="USD",
        paid_to="Cash - AS",
        paid_to_account_currency="USD",
        paid_amount="2500",
        received_amount="2500",
        source_exchange_rate="1.000000",
        target_exchange_rate="1.000000",
        naming_series="PE-.YYYY.-",
        references=[{"reference_doctype": SALES_INVOICE, "reference_name": "SINV-0001"}],
        idempotency_key="test-payment-1",
    )
    assert record.doctype == PAYMENT_ENTRY
    [payload] = site.created(PAYMENT_ENTRY)
    assert payload["references"][0]["reference_name"] == "SINV-0001"


# -- failures ------------------------------------------------------------
def test_a_site_validation_failure_is_a_permanent_error_and_never_a_silent_success():
    site = site_with_doctypes()
    site.create_status = 417
    site.create_error = "Naming series QUO-.YYYY.- is not valid"
    with pytest.raises(PermanentError) as exc:
        agency(site).create_quotation(
            customer="Acme Trading LLC",
            items=[item()],
            naming_series="QUO-.YYYY.-",
            currency="USD",
            conversion_rate="1.000000",
            selling_price_list="Standard Selling",
            price_list_currency="USD",
            plc_conversion_rate="1.000000",
            idempotency_key="test-quotation-1",
        )
    assert "Naming series" in str(exc.value)


def test_a_missing_document_is_not_found():
    from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
    from finance_platform.security.context import AuthorizationError
    from tests.harness import agency_actor

    site = site_with_doctypes()
    unbound = AgencySiteTransport(
        "https://agency.frappe.test",
        api_key="integration-key",
        api_secret="integration-secret",
        client=site.client(),
        sleep=lambda _s: None,
    )
    # An agency transport with no boundary refuses before it builds a request.
    with pytest.raises(AuthorizationError):
        unbound.get_document(PROJECT, "PROJ-9999")
    assert site.requests == []

    bound = AgencySiteTransport(
        "https://agency.frappe.test",
        api_key="integration-key",
        api_secret="integration-secret",
        client=site.client(),
        sleep=lambda _s: None,
        authorizer=AgencyAuthorizer(
            AgencyContext(
                actor=agency_actor(), site="https://agency.frappe.test", company=AGENCY
            )
        ),
    )
    with pytest.raises(NotFoundError):
        bound.get_document(PROJECT, "PROJ-9999")


def test_a_rejected_credential_on_the_agency_site_is_an_authentication_error():
    site = site_with_doctypes()
    site.overrides["/api/resource/Customer"] = lambda _r: httpx.Response(
        401, json={"exc_type": "AuthenticationError"}
    )
    with pytest.raises(AuthenticationError):
        agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")


# -- readiness -----------------------------------------------------------
def test_a_site_with_every_agency_doctype_reports_nothing_missing():
    site = site_with_doctypes()
    assert agency(site).missing_doctypes() == ()


def test_a_site_without_erpnext_reports_every_agency_doctype_missing():
    site = FakeFrappeSite()
    for doctype in AGENCY_REQUIRED_DOCTYPES:
        site.missing.add(doctype)
    assert set(agency(site).missing_doctypes()) == set(AGENCY_REQUIRED_DOCTYPES)


def test_a_credential_without_the_role_reports_the_doctype_missing():
    site = site_with_doctypes()
    site.forbidden.add(PAYMENT_ENTRY)
    assert agency(site).missing_doctypes() == (PAYMENT_ENTRY,)


def test_the_agency_client_is_bound_to_the_agency_site_not_a_customer_site():
    site = site_with_doctypes()
    adapter = agency(site)
    # No public raw client: the transport is not reachable through the adapter, so the draft-only
    # contract cannot be stepped around by grabbing it.
    assert not hasattr(adapter, "client")
    assert not hasattr(adapter, "_client")
    assert adapter.site == "https://agency.frappe.test"
    assert "customer" not in adapter.site


def test_an_unreachable_site_is_a_transient_error_on_a_read_and_is_retried():
    site = site_with_doctypes()
    site.timeout = True
    with pytest.raises(TransientError):
        agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    assert len(site.requests) == 3  # the pre-read is idempotent, so it is retried


def test_forbidden_writes_are_refused_without_a_retry():
    site = site_with_doctypes()
    site.forbidden.add(CUSTOMER)
    with pytest.raises(ForbiddenError):
        agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    # Nothing was written and the refusal was not retried.
    assert site.writes() == []

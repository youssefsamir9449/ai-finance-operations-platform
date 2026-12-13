"""The agency's own ERPNext operations, against a Site double.

These are the agency's books, not a customer's. The tests pin two things that matter more than the
happy path: a create is a draft and nothing here can submit, and a value the platform cannot know (a
naming series, a price list, a debit account) is refused when it is missing rather than invented.
"""

from __future__ import annotations

import json
from typing import Any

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
from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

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


def test_a_customer_needs_exactly_one_legal_crm_identity():
    """A Customer is one kind of legal party: an Organization or a Contact, never both, never neither."""
    site = site_with_doctypes()
    with pytest.raises(AgencyRequestRefused):
        agency(site).ensure_customer("Acme Trading LLC")
    with pytest.raises(AgencyRequestRefused):
        agency(site).ensure_customer(
            "Acme Trading LLC", crm_organization="CRM-ORG-0001", crm_contact="CONTACT-0001"
        )
    assert site.requests == []


def test_a_customer_found_by_identity_that_carries_the_other_identity_is_refused():
    """An existing record with both identity kinds is not adopted while its conflict stays on it."""
    site = site_with_doctypes()
    site.rows[CUSTOMER].append(
        {
            "name": "CUST-MIXED",
            "customer_name": "Acme Trading LLC",
            "customer_type": "Company",
            "platform_crm_organization": "CRM-ORG-0001",
            "platform_crm_contact": "CONTACT-0001",
        }
    )
    with pytest.raises(AgencyRequestRefused) as refused:
        agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    assert "one legal CRM record" in str(refused.value)
    # Nothing was written and neither field was cleared.
    assert site.writes() == []
    row = site.rows[CUSTOMER][0]
    assert row["platform_crm_organization"] == "CRM-ORG-0001"
    assert row["platform_crm_contact"] == "CONTACT-0001"


def test_a_customer_type_is_derived_from_the_legal_identity_not_chosen():
    """An Organization identity creates a Company Customer and a Contact identity an Individual."""
    site = site_with_doctypes()
    company = agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    person = agency(site).ensure_customer("Jane Person", crm_contact="CONTACT-0001")
    company_payload, person_payload = site.created(CUSTOMER)
    assert company_payload["customer_type"] == "Company"
    assert company_payload["platform_crm_organization"] == "CRM-ORG-0001"
    assert person_payload["customer_type"] == "Individual"
    assert person_payload["platform_crm_contact"] == "CONTACT-0001"
    assert company.created is True and person.created is True
    assert company.name != person.name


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


# -- the native Customer-creation gate, read from ERPNext's own CRM Settings --
def test_the_native_customer_creation_gate_is_read_from_the_erpnext_crm_settings():
    from finance_platform.integrations.erpnext.agency import (
        ERPNEXT_CRM_SYNC_FIELD,
        ERPNEXT_CRM_SYNC_SETTINGS,
    )

    closed = site_with_doctypes()
    closed.rows[ERPNEXT_CRM_SYNC_SETTINGS] = [
        {"name": ERPNEXT_CRM_SYNC_SETTINGS, ERPNEXT_CRM_SYNC_FIELD: 0}
    ]
    assert agency(closed).native_crm_customer_creation_blocked() is True

    open_gate = site_with_doctypes()
    open_gate.rows[ERPNEXT_CRM_SYNC_SETTINGS] = [
        {"name": ERPNEXT_CRM_SYNC_SETTINGS, ERPNEXT_CRM_SYNC_FIELD: 1}
    ]
    assert agency(open_gate).native_crm_customer_creation_blocked() is False


def test_a_site_without_the_erpnext_crm_settings_doctype_is_refused_rather_than_assumed_safe():
    """No ERPNext CRM Settings at all: the gate cannot be read, so the answer is a refusal."""
    site = site_with_doctypes()
    with pytest.raises(NotFoundError):
        agency(site).native_crm_customer_creation_blocked()


def test_a_crm_settings_row_without_the_gate_field_is_refused():
    from finance_platform.integrations.erpnext.agency import ERPNEXT_CRM_SYNC_SETTINGS

    site = site_with_doctypes()
    site.rows[ERPNEXT_CRM_SYNC_SETTINGS] = [{"name": ERPNEXT_CRM_SYNC_SETTINGS}]
    with pytest.raises(AgencyRequestRefused):
        agency(site).native_crm_customer_creation_blocked()


# -- the narrowed unique-identity race handling ----------------------------
def _bound(site: FakeFrappeSite, store: InMemoryIdempotencyStore) -> AgencyErpNext:
    transport = AgencySiteTransport(
        "https://agency.frappe.test",
        api_key="integration-key",
        api_secret="integration-secret",
        client=site.client(),
        sleep=lambda _s: None,
    )
    return AgencyErpNext(
        transport,
        company=AGENCY,
        site="https://agency.frappe.test",
        actor=agency_actor(),
        idempotency=store,
    )


def test_a_unique_race_winner_is_adopted_after_independent_verification():
    """The Site's validation refusal adopts the winner only after its own record is verified."""
    from finance_platform.domain.idempotency import OperationState
    from finance_platform.integrations.erpnext.agency import CUSTOMER_ORGANIZATION_FIELD

    store = InMemoryIdempotencyStore()
    site = site_with_doctypes()
    original = site.handle

    def lose_the_race(request: httpx.Request) -> httpx.Response:
        if not (
            request.method == "POST"
            and request.url.path.endswith("/api/resource/Customer")
        ):
            return original(request)
        # The other attempt commits first; the unique index then refuses this create.
        site.rows[CUSTOMER].append(
            {
                "name": "CUST-RACE",
                "customer_name": "Acme Trading LLC",
                "customer_type": "Company",
                "customer_group": "",
                "territory": "",
                CUSTOMER_ORGANIZATION_FIELD: "CRM-ORG-0001",
            }
        )
        return httpx.Response(
            417, json={"exc_type": "UniqueValidationError", "exception": "duplicate identity"}
        )

    site.handle = lose_the_race  # type: ignore[assignment]
    bound = _bound(site, store)

    adopted = bound.ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")

    assert adopted.name == "CUST-RACE"
    assert adopted.created is False
    # The winner is verified against its own record, and the durable record is completed with the
    # winner rather than tombstoning the identity as a failed create.
    record = store.get("agency:customer:organization:CRM-ORG-0001")
    assert record is not None and record.state is OperationState.SUCCEEDED
    assert record.remote_ref == "CUST-RACE"
    # A replay finds the winner by identity and does not create again.
    replay = bound.ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    assert replay.created is False and replay.name == "CUST-RACE"


def test_a_permission_refusal_on_create_is_not_read_as_a_unique_race():
    """A 403 create refusal propagates; it is not reinterpreted as another attempt winning."""
    site = site_with_doctypes()
    original = site.handle

    def refuse_writes(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/api/resource/Customer"):
            return httpx.Response(
                403, json={"exc_type": "PermissionError", "exception": "no create permission"}
            )
        return original(request)

    site.handle = refuse_writes  # type: ignore[assignment]
    with pytest.raises(ForbiddenError):
        agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    assert site.writes() == []


def test_a_validation_refusal_without_a_winner_is_not_an_adoption():
    """A 417 payload refusal with no concurrent Customer raises; nothing is adopted."""
    site = site_with_doctypes()
    original = site.handle

    def refuse_payload(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/api/resource/Customer"):
            return httpx.Response(
                417,
                json={
                    "exc_type": "ValidationError",
                    "exception": "Row #0: customer_group is required",
                },
            )
        return original(request)

    site.handle = refuse_payload  # type: ignore[assignment]
    with pytest.raises(PermanentError) as refusal:
        agency(site).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    assert "customer_group" in str(refusal.value)
    assert site.rows[CUSTOMER] == []


def test_a_timeout_after_the_site_committed_reconciles_by_operation_key_without_a_second_create():
    """The create times out after the Site committed: the replay reconciles, it never re-POSTs."""
    from finance_platform.domain.idempotency import OperationState
    from finance_platform.integrations.erpnext.agency import AGENCY_OPERATION_KEY_FIELD

    store = InMemoryIdempotencyStore()
    site = site_with_doctypes()
    original = site.handle
    posts: list[Any] = []

    def commit_then_time_out(request: httpx.Request) -> httpx.Response:
        if not (
            request.method == "POST"
            and request.url.path.endswith("/api/resource/Customer")
        ):
            return original(request)
        posts.append(json.loads(request.content))
        # The Site commits the document and then the response is lost.
        site.rows[CUSTOMER].append(
            {
                "name": "CUST-COMMITTED",
                "customer_name": "Acme Trading LLC",
                "customer_type": "Company",
                "customer_group": "",
                "territory": "",
                "platform_crm_organization": "CRM-ORG-0001",
                AGENCY_OPERATION_KEY_FIELD: "agency:customer:organization:CRM-ORG-0001",
            }
        )
        raise httpx.TimeoutException("timed out", request=request)

    site.handle = commit_then_time_out  # type: ignore[assignment]
    bound = _bound(site, store)

    with pytest.raises(TransientError):
        bound.ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    record = store.get("agency:customer:organization:CRM-ORG-0001")
    assert record is not None and record.state is OperationState.UNCERTAIN

    # The replay reconciles by the operation key, completes the record and does not POST again.
    reconciled = bound.ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    assert reconciled.name == "CUST-COMMITTED"
    assert reconciled.created is False
    record = store.get("agency:customer:organization:CRM-ORG-0001")
    assert record is not None and record.state is OperationState.SUCCEEDED
    assert len(posts) == 1


def test_an_unresolvable_ambiguous_create_stays_uncertain_and_is_never_recreated():
    """Without the operation-key field the outcome cannot be established, so it stays blocked."""
    from finance_platform.domain.idempotency import OperationState, UncertainOperation
    from finance_platform.integrations.erpnext.agency import AGENCY_OPERATION_KEY_FIELD
    from tests.frappe_fake import frappe_metadata_missing_field_response

    store = InMemoryIdempotencyStore()
    site = site_with_doctypes()
    original = site.handle
    posts: list[Any] = []

    def commit_then_time_out(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/api/resource/Customer"):
            posts.append(json.loads(request.content))
            raise httpx.TimeoutException("timed out", request=request)
        if request.url.path.endswith("/api/resource/Customer") and "platform_operation_key" in (
            request.url.params.get("fields") or ""
        ):
            # The Site has no operation-key field, so reconciliation has nothing to find.
            return frappe_metadata_missing_field_response(AGENCY_OPERATION_KEY_FIELD)
        return original(request)

    site.handle = commit_then_time_out  # type: ignore[assignment]
    bound = _bound(site, store)

    with pytest.raises(TransientError):
        bound.ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    with pytest.raises(UncertainOperation):
        bound.ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    record = store.get("agency:customer:organization:CRM-ORG-0001")
    assert record is not None and record.state is OperationState.UNCERTAIN
    assert len(posts) == 1  # no additional create after the ambiguous write

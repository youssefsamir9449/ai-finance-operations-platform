"""The four agency create methods, against a Site that cannot carry the platform's key.

Without `platform_operation_key` on the Site there is no way to look a created document up by the
platform's key, so an unresolved create can never be proven either way. The adapter must refuse to
create again rather than risk a second quotation, timesheet, invoice or payment.
"""

from __future__ import annotations

import httpx
import pytest

from finance_platform.domain.idempotency import InMemoryIdempotencyStore, OperationState, UncertainOperation
from finance_platform.integrations.erpnext.agency import (
    AGENCY_REQUIRED_DOCTYPES,
    QUOTATION,
    SALES_INVOICE,
    TIMESHEET,
    PAYMENT_ENTRY,
    AgencyErpNext,
    AgencySiteTransport,
)
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
SITE = "https://agency.frappe.test"


def site_without_the_platform_key() -> FakeFrappeSite:
    """A Site whose DocTypes have no `platform_operation_key`, and whose creates time out."""
    site = FakeFrappeSite()
    for doctype in AGENCY_REQUIRED_DOCTYPES:
        site.rows.setdefault(doctype, [])
    original = site.handle
    posts: list[str] = []

    def handle(request):  # type: ignore[no-untyped-def]
        if "platform_operation_key" in request.url.params.get("fields", ""):
            return httpx.Response(
                417, json={"exc_type": "ValidationError", "exception": "Unknown column"}
            )
        if request.method == "POST":
            posts.append(request.url.path)
            raise httpx.ReadTimeout("timed out", request=request)
        return original(request)

    site.handle = handle  # type: ignore[assignment]
    site.posts = posts  # type: ignore[attr-defined]
    return site


def adapter(site: FakeFrappeSite, store: InMemoryIdempotencyStore) -> AgencyErpNext:
    return AgencyErpNext(
        AgencySiteTransport(
            SITE,
            api_key="integration-key",
            api_secret="integration-secret",
            client=site.client(),
            sleep=lambda _s: None,
        ),
        company=AGENCY,
        site=SITE,
        actor=agency_actor(),
        idempotency=store,
    )


def quotation(key: str) -> dict:
    return dict(
        customer="Acme Trading LLC",
        items=[{"item_name": "Retainer", "qty": 1, "rate": 100}],
        naming_series="QUO-.YYYY.-",
        currency="USD",
        conversion_rate="1.000000",
        selling_price_list="Standard Selling",
        price_list_currency="USD",
        plc_conversion_rate="1.000000",
        idempotency_key=key,
    )


def timesheet(key: str) -> dict:
    return dict(
        employee="HR-EMP-0001",
        time_logs=[{"hours": 2}],
        naming_series="TS-.YYYY.-",
        idempotency_key=key,
    )


def sales_invoice(key: str) -> dict:
    return dict(
        customer="Acme Trading LLC",
        items=[{"item_name": "Retainer", "qty": 1, "rate": 100}],
        naming_series="SINV-.YYYY.-",
        currency="USD",
        conversion_rate="1.000000",
        selling_price_list="Standard Selling",
        price_list_currency="USD",
        plc_conversion_rate="1.000000",
        debit_to="Debtors - AS",
        idempotency_key=key,
    )


def payment_entry(key: str) -> dict:
    return dict(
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
        idempotency_key=key,
    )


CASES = [
    ("create_quotation", quotation, QUOTATION, "recovery-quotation"),
    ("create_timesheet", timesheet, TIMESHEET, "recovery-timesheet"),
    ("create_sales_invoice", sales_invoice, SALES_INVOICE, "recovery-invoice"),
    ("create_payment_entry", payment_entry, PAYMENT_ENTRY, "recovery-payment"),
]


@pytest.mark.parametrize("method,arguments,doctype,key", CASES)
def test_an_unresolved_create_is_never_repeated(method, arguments, doctype, key):
    store = InMemoryIdempotencyStore()
    site = site_without_the_platform_key()
    first = adapter(site, store)

    with pytest.raises(Exception):
        getattr(first, method)(**arguments(key))
    record = store.get(key)
    assert record is not None and record.state is OperationState.UNCERTAIN
    assert len(site.posts) == 1  # type: ignore[attr-defined]
    assert site.created(doctype) == []

    # A second attempt, through a fresh adapter, must not send another create.
    second = adapter(site, store)
    with pytest.raises(UncertainOperation):
        getattr(second, method)(**arguments(key))
    assert len(site.posts) == 1  # type: ignore[attr-defined]
    assert site.created(doctype) == []


@pytest.mark.parametrize("method,arguments,doctype,key", CASES)
def test_a_successful_create_is_recorded_and_replayed(method, arguments, doctype, key):
    store = InMemoryIdempotencyStore()
    site = FakeFrappeSite()
    for name in AGENCY_REQUIRED_DOCTYPES:
        site.rows.setdefault(name, [])
    client = adapter(site, store)

    first = getattr(client, method)(**arguments(key))
    second = getattr(client, method)(**arguments(key))
    assert first.name == second.name
    assert second.created is False
    assert len(site.created(doctype)) == 1

"""Idempotent external writes, driven through the adapters against a Site double.

The point of these tests is that the adapters use the durable record, not a pre-read: a replay is
answered from the record, a different payload under the same key is a conflict, an ambiguous create
is not retried, and an adapter with no store refuses to write at all.
"""

from __future__ import annotations

import httpx
import pytest

from finance_platform.domain.idempotency import (
    IdempotencyConflict,
    IdempotencyStoreUnavailable,
    InMemoryIdempotencyStore,
    OperationState,
    UncertainOperation,
)
from finance_platform.integrations.erpnext.agency import (
    AGENCY_REQUIRED_DOCTYPES,
    CUSTOMER,
    QUOTATION,
    AgencyErpNext,
    AgencySiteTransport,
)
from finance_platform.integrations.frappe_crm.client import (
    CRM_LEAD,
    CRM_ORGANIZATION,
    CRM_REQUIRED_DOCTYPES,
    FrappeCrmClient,
)
from finance_platform.storage.sql_idempotency import SqlIdempotencyStore
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
SITE = "https://agency.frappe.test"


def site_with(doctypes) -> FakeFrappeSite:  # type: ignore[no-untyped-def]
    site = FakeFrappeSite()
    for doctype in doctypes:
        site.rows.setdefault(doctype, [])
    return site


def agency(site: FakeFrappeSite, store=None) -> AgencyErpNext:  # type: ignore[no-untyped-def]
    transport = AgencySiteTransport(
        SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        client=site.client(),
        sleep=lambda _s: None,
    )
    return AgencyErpNext(
        transport,
        company=AGENCY,
        site=SITE,
        actor=agency_actor(),
        idempotency=store,
    )


def crm(site: FakeFrappeSite, store=None) -> FrappeCrmClient:  # type: ignore[no-untyped-def]
    return FrappeCrmClient(
        SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        site=SITE,
        company=AGENCY,
        actor=agency_actor(),
        idempotency=store,
        client=site.client(),
        sleep=lambda _s: None,
    )


def quotation(key: str, **overrides) -> dict:  # type: ignore[no-untyped-def]
    values = dict(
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
    values.update(overrides)
    return values


# -- agency ERPNext ------------------------------------------------------
def test_an_ensure_is_one_logical_write_even_across_adapter_instances(tmp_path):
    store = SqlIdempotencyStore(tmp_path / "idem.db")
    site = site_with(AGENCY_REQUIRED_DOCTYPES)

    first = agency(site, store).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    second = agency(site, store).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")

    assert first.name == second.name
    assert first.created is True
    assert second.created is False
    assert len(site.created(CUSTOMER)) == 1


def test_the_same_key_with_a_different_payload_is_a_conflict():
    store = InMemoryIdempotencyStore()
    site = site_with(AGENCY_REQUIRED_DOCTYPES)
    adapter = agency(site, store)

    adapter.create_quotation(**quotation("quote-1"))
    with pytest.raises(IdempotencyConflict):
        adapter.create_quotation(**quotation("quote-1", currency="EUR"))
    assert len(site.created(QUOTATION)) == 1


def test_a_replayed_quotation_key_does_not_create_a_second_document():
    store = InMemoryIdempotencyStore()
    site = site_with(AGENCY_REQUIRED_DOCTYPES)
    adapter = agency(site, store)

    first = adapter.create_quotation(**quotation("quote-2"))
    second = adapter.create_quotation(**quotation("quote-2"))

    assert first.name == second.name
    assert second.created is False
    assert len(site.created(QUOTATION)) == 1


def test_an_ambiguous_create_is_recorded_and_never_retried():
    store = InMemoryIdempotencyStore()
    site = site_with(AGENCY_REQUIRED_DOCTYPES)
    original = site.handle
    attempts: list[str] = []

    def handle(request):  # type: ignore[no-untyped-def]
        if request.method == "POST":
            attempts.append("post")
            raise httpx.ReadTimeout("timed out", request=request)
        return original(request)

    site.handle = handle  # type: ignore[assignment]
    # The client is built after the handler is replaced: the double binds its transport once.
    adapter = agency(site, store)
    with pytest.raises(Exception):
        adapter.create_quotation(**quotation("quote-3"))
    assert attempts == ["post"]
    record = store.get("quote-3")
    assert record is not None and record.state is OperationState.UNCERTAIN

    site.handle = original  # type: ignore[assignment]
    retry = agency(site, store)
    with pytest.raises(UncertainOperation):
        retry.create_quotation(**quotation("quote-3"))
    assert attempts == ["post"]


def test_an_adapter_without_a_store_refuses_to_write():
    site = site_with(AGENCY_REQUIRED_DOCTYPES)
    with pytest.raises(IdempotencyStoreUnavailable):
        agency(site, None).ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    assert site.writes() == []


def test_the_operation_key_is_sent_when_the_site_supports_it():
    store = InMemoryIdempotencyStore()
    site = site_with(AGENCY_REQUIRED_DOCTYPES)
    agency(site, store).create_quotation(**quotation("quote-4"))
    [payload] = site.created(QUOTATION)
    assert payload["platform_operation_key"] == "quote-4"


def test_the_operation_key_is_not_sent_when_the_site_does_not_support_it():
    store = InMemoryIdempotencyStore()
    site = site_with(AGENCY_REQUIRED_DOCTYPES)
    original = site.handle

    def handle(request):  # type: ignore[no-untyped-def]
        fields = request.url.params.get("fields", "")
        if "platform_operation_key" in fields:
            return httpx.Response(
                417, json={"exc_type": "ValidationError", "exception": "Unknown column"}
            )
        return original(request)

    site.handle = handle  # type: ignore[assignment]
    agency(site, store).create_quotation(**quotation("quote-5"))
    [payload] = site.created(QUOTATION)
    assert "platform_operation_key" not in payload


# -- CRM -----------------------------------------------------------------
def test_a_replayed_lead_is_one_lead():
    store = InMemoryIdempotencyStore()
    site = site_with(CRM_REQUIRED_DOCTYPES)
    client = crm(site, store)

    first = client.ensure_lead(email="buyer@acme.test", first_name="Nadia", status="New")
    second = client.ensure_lead(email="buyer@acme.test", first_name="Nadia", status="New")

    assert first.name == second.name
    assert len(site.created(CRM_LEAD)) == 1


def test_a_replayed_organization_is_one_organization():
    store = InMemoryIdempotencyStore()
    site = site_with(CRM_REQUIRED_DOCTYPES)
    client = crm(site, store)

    first = client.ensure_organization("Acme Trading LLC")
    second = client.ensure_organization("Acme Trading LLC")

    assert first.name == second.name
    assert first.created is True
    assert second.created is False
    assert len(site.created(CRM_ORGANIZATION)) == 1


def test_a_crm_client_without_a_store_refuses_to_write():
    site = site_with(CRM_REQUIRED_DOCTYPES)
    with pytest.raises(IdempotencyStoreUnavailable):
        crm(site, None).ensure_organization("Acme Trading LLC")
    assert site.writes() == []

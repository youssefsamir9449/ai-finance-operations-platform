"""Every agency read is scoped to the agency's Company, and no raw path escapes that.

The Company boundary used to be a write-side rule. That left the read side open: a read of another
Company's quotation, or a list that never named a Company at all, returned whatever the Site held,
and a caller holding the transport could reach any URL it liked. These tests hold the read paths to
the same Company the transport was composed for, and hold the transport's own raw request path to
the DocTypes it exists for.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import unquote

import pytest

from finance_platform.integrations.erpnext.agency import (
    AGENCY_COMPANY_SCOPED_DOCTYPES,
    AGENCY_REQUIRED_DOCTYPES,
    CUSTOMER,
    PAYMENT_ENTRY,
    PROJECT,
    QUOTATION,
    SALES_INVOICE,
    TIMESHEET,
    AgencyRequestRefused,
    AgencySiteTransport,
)
from finance_platform.integrations.frappe_crm.client import CRM_REQUIRED_DOCTYPES
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
OTHER_COMPANY = "Other Company LLC"
SITE_A = "https://agency-a.frappe.test"


def site() -> FakeFrappeSite:
    fake = FakeFrappeSite()
    for doctype in (*AGENCY_REQUIRED_DOCTYPES, *CRM_REQUIRED_DOCTYPES):
        fake.rows.setdefault(doctype, [])
    return fake


def authorizer(*, company: str = AGENCY) -> AgencyAuthorizer:
    return AgencyAuthorizer(AgencyContext(actor=agency_actor(), site=SITE_A, company=company))


def transport(fake: FakeFrappeSite, *, company: str = AGENCY) -> AgencySiteTransport:
    return AgencySiteTransport(
        SITE_A,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=authorizer(company=company),
    )


def sent_filters(fake: FakeFrappeSite, index: int = -1) -> list[list[Any]]:
    raw = fake.requests[index][2].get("filters")
    assert raw, "the request carried no filters at all"
    return json.loads(raw)


def quotation(name: str, company: str) -> dict[str, Any]:
    return {"name": name, "company": company, "party_name": "Acme Trading LLC"}


# -- single-document reads ----------------------------------------------
def test_a_read_of_another_companys_document_is_refused():
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0002", OTHER_COMPANY)]
    with pytest.raises(AgencyRequestRefused):
        transport(fake).get_document(QUOTATION, "QUO-0002")


def test_a_company_scoped_document_that_names_no_company_is_refused():
    fake = site()
    fake.rows[PROJECT] = [{"name": "PROJ-0009", "project_name": "Unattributed"}]
    with pytest.raises(AgencyRequestRefused):
        transport(fake).get_document(PROJECT, "PROJ-0009")


def test_a_read_of_the_agency_company_still_works():
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0001", AGENCY)]
    document = transport(fake).get_document(QUOTATION, "QUO-0001")
    assert document["name"] == "QUO-0001"
    assert fake.paths() == [f"/api/resource/{QUOTATION}/QUO-0001"]


def test_a_read_of_a_doctype_without_a_company_is_not_company_checked():
    fake = site()
    fake.rows[CUSTOMER] = [{"name": "CUST-0001", "customer_name": "Acme Trading LLC"}]
    document = transport(fake).get_document(CUSTOMER, "CUST-0001")
    assert document["name"] == "CUST-0001"


@pytest.mark.parametrize("doctype", sorted(AGENCY_COMPANY_SCOPED_DOCTYPES))
def test_every_company_scoped_doctype_refuses_a_foreign_record_on_read(doctype: str):
    fake = site()
    fake.rows[doctype] = [{"name": f"{doctype}-X", "company": OTHER_COMPANY}]
    with pytest.raises(AgencyRequestRefused):
        transport(fake).get_document(doctype, f"{doctype}-X")


# -- list reads ---------------------------------------------------------
def test_a_list_is_always_scoped_to_the_agency_company():
    fake = site()
    fake.rows[QUOTATION] = [
        quotation("QUO-0001", AGENCY),
        quotation("QUO-0002", OTHER_COMPANY),
    ]
    rows = transport(fake).find_documents(QUOTATION, [])
    assert [row["name"] for row in rows] == ["QUO-0001"]
    assert ["company", "=", AGENCY] in sent_filters(fake)


def test_a_list_with_no_caller_filters_still_carries_the_company():
    fake = site()
    fake.rows[SALES_INVOICE] = [{"name": "SI-0001", "company": AGENCY}]
    transport(fake).find_documents(SALES_INVOICE, [])
    assert sent_filters(fake) == [["company", "=", AGENCY]]


def test_a_list_that_answers_with_another_companys_row_is_refused():
    """A Site that ignores the filter must not be able to hand back a foreign row."""

    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0003", OTHER_COMPANY)]
    fake.overrides[f"/api/resource/{QUOTATION}"] = lambda _request: _json_response(
        {"data": [quotation("QUO-0003", OTHER_COMPANY)]}
    )
    with pytest.raises(AgencyRequestRefused):
        transport(fake).find_documents(QUOTATION, [])


def test_a_list_whose_row_omits_the_company_is_refused():
    fake = site()
    fake.overrides[f"/api/resource/{PROJECT}"] = lambda _request: _json_response(
        {"data": [{"name": "PROJ-0004", "project_name": "Unattributed"}]}
    )
    with pytest.raises(AgencyRequestRefused):
        transport(fake).find_documents(PROJECT, [])


def test_a_caller_cannot_ask_for_another_company():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).find_documents(QUOTATION, [["company", "=", OTHER_COMPANY]])
    assert fake.requests == []


@pytest.mark.parametrize(
    ("operator", "value"),
    [("!=", AGENCY), ("like", "%"), ("in", [AGENCY, OTHER_COMPANY]), (">", "")],
)
def test_a_caller_cannot_loosen_the_company_filter(operator: str, value: Any):
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).find_documents(QUOTATION, [["company", operator, value]])
    assert fake.requests == []


def test_a_caller_filter_for_the_agency_company_is_kept_and_not_duplicated():
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0001", AGENCY)]
    transport(fake).find_documents(QUOTATION, [["company", "=", AGENCY]])
    assert sent_filters(fake) == [["company", "=", AGENCY]]


def test_a_malformed_filter_is_refused_before_any_request():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).find_documents(QUOTATION, [["company"]])
    with pytest.raises(AgencyRequestRefused):
        transport(fake).find_documents(QUOTATION, ["company = Agency Studio LLC"])
    assert fake.requests == []


def test_the_company_is_fetched_and_stripped_when_the_caller_did_not_ask_for_it():
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0001", AGENCY)]
    rows = transport(fake).find_documents(QUOTATION, [], fields=["name", "party_name"])
    assert rows == [{"name": "QUO-0001", "party_name": "Acme Trading LLC"}]
    assert json.loads(fake.requests[-1][2]["fields"]) == ["name", "party_name", "company"]


def test_the_company_is_left_in_when_the_caller_asked_for_it():
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0001", AGENCY)]
    rows = transport(fake).find_documents(QUOTATION, [], fields=["name", "company"])
    assert rows[0]["company"] == AGENCY
    assert json.loads(fake.requests[-1][2]["fields"]) == ["name", "company"]


def test_a_list_of_a_doctype_without_a_company_is_not_scoped():
    fake = site()
    fake.rows[CUSTOMER] = [
        {"name": "CUST-0001", "customer_name": "Acme Trading LLC"},
        {"name": "CUST-0002", "customer_name": "Beta LLC"},
    ]
    rows = transport(fake).find_documents(CUSTOMER, [])
    assert len(rows) == 2
    assert sent_filters(fake) == []


# -- counts -------------------------------------------------------------
def test_a_count_is_always_scoped_to_the_agency_company():
    fake = site()
    fake.rows[QUOTATION] = [
        quotation("QUO-0001", AGENCY),
        quotation("QUO-0002", OTHER_COMPANY),
    ]
    assert transport(fake).count_documents(QUOTATION, []) == 1
    assert ["company", "=", AGENCY] in sent_filters(fake)


def test_a_count_cannot_be_asked_for_another_company():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).count_documents(SALES_INVOICE, [["company", "=", OTHER_COMPANY]])
    assert fake.requests == []


def test_a_count_of_another_doctype_is_refused():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).count_documents("GL Entry", [])
    assert fake.requests == []


# -- the raw request path ----------------------------------------------
def test_a_raw_request_cannot_reach_another_doctype():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).request("GET", "/api/resource/User/Administrator")
    with pytest.raises(AgencyRequestRefused):
        transport(fake).request("POST", "/api/resource/User", json={"email": "x@example.test"})
    assert fake.requests == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/method/frappe.client.submit",
        "/api/method/frappe.client.get_list",
        "/api/method/frappe.desk.form.save.savedocs",
        "/api/v1/method/frappe.client.submit",
        "/api/resource/Quotation/QUO-0001/submit",
        "/api/resource/Quotation/../User/Administrator",
        "/api/resource/%2e%2e/User",
        "/api/v2/doctype/User/count",
        "/api/resource/",
        "/",
    ],
)
def test_a_raw_request_cannot_reach_a_route_outside_the_agency_doctypes(path: str):
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).request("GET", path)
    assert fake.requests == []


@pytest.mark.parametrize(
    "path",
    [
        f"/api/resource/{QUOTATION}",
        f"/api/resource/{QUOTATION}/QUO-0001",
        f"/api/v2/doctype/{QUOTATION}/count",
        f"/api/resource/{SALES_INVOICE.replace(' ', '%20')}",
    ],
)
def test_the_raw_request_path_is_closed_even_for_agency_routes(path: str):
    """An allowed route reached directly would still be an unfiltered list or an unchecked write."""
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0001", AGENCY)]
    with pytest.raises(AgencyRequestRefused):
        transport(fake).request("GET", path, idempotent=True)
    assert fake.requests == []


def test_a_raw_write_cannot_create_a_record_for_another_company():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).request(
            "POST",
            f"/api/resource/{QUOTATION}",
            json={"company": OTHER_COMPANY, "party_name": "Acme Trading LLC"},
        )
    assert fake.requests == []


def test_a_raw_list_cannot_skip_the_company_filter():
    fake = site()
    fake.rows[QUOTATION] = [
        quotation("QUO-0001", AGENCY),
        quotation("QUO-0002", OTHER_COMPANY),
    ]
    with pytest.raises(AgencyRequestRefused):
        transport(fake).request("GET", f"/api/resource/{QUOTATION}")
    assert fake.requests == []


def test_a_raw_request_from_another_thread_cannot_ride_a_scoped_call():
    """The scope is per thread: one thread's typed read must not open the raw path for another."""
    import threading

    fake = site()
    inside = threading.Event()
    release = threading.Event()

    def slow(_request):  # type: ignore[no-untyped-def]
        inside.set()
        release.wait(5)
        return _json_response({"data": []})

    fake.overrides[f"/api/resource/{QUOTATION}"] = slow
    bound = transport(fake)
    errors: list[BaseException] = []

    def read() -> None:
        try:
            bound.find_documents(QUOTATION, [])
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    thread = threading.Thread(target=read)
    thread.start()
    assert inside.wait(5)
    try:
        with pytest.raises(AgencyRequestRefused):
            bound.request("GET", f"/api/resource/{QUOTATION}")
    finally:
        release.set()
        thread.join()
    assert errors == []


def test_the_readiness_probe_still_works_on_an_agency_doctype():
    fake = site()
    assert transport(fake).doctype_available(QUOTATION) is True
    assert fake.paths() == [f"/api/resource/{QUOTATION}"]


def test_the_readiness_probe_cannot_reach_another_doctype():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).doctype_available("GL Entry")
    assert fake.requests == []


def test_the_transport_still_has_no_submit_operation():
    assert AgencySiteTransport.SUBMIT_OPERATION is None


def test_an_agency_scope_without_a_company_cannot_be_built_at_all():
    """The empty-Company state is refused where the scope is built, not only where it is used."""
    from finance_platform.security.context import AuthorizationError

    with pytest.raises(AuthorizationError):
        AgencyContext(actor=agency_actor(), site=SITE_A, company="")


def test_a_payment_entry_read_is_company_checked():
    fake = site()
    fake.rows[PAYMENT_ENTRY] = [{"name": "PE-0001", "company": OTHER_COMPANY}]
    with pytest.raises(AgencyRequestRefused):
        transport(fake).get_document(PAYMENT_ENTRY, "PE-0001")


def test_a_timesheet_read_is_company_checked():
    fake = site()
    fake.rows[TIMESHEET] = [{"name": "TS-0001", "company": OTHER_COMPANY}]
    with pytest.raises(AgencyRequestRefused):
        transport(fake).get_document(TIMESHEET, "TS-0001")


def _json_response(body: Any):  # type: ignore[no-untyped-def]
    import httpx

    return httpx.Response(200, json=body)

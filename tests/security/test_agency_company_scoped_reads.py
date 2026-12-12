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
    _AgencySiteClient,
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


# -- the supported API has no raw request at all ------------------------
def test_the_transport_exposes_no_raw_request_and_no_privileged_window():
    """The old hole: a caller holding the transport opened a window and sent an unvalidated request.

    The supported API now has neither the window nor a raw request to open it with, and a caller who
    tries the old sequence gets an AttributeError before anything reaches the Site.
    """
    fake = site()
    bound = transport(fake)
    for name in ("request", "_scoped_call", "_scope", "submit_document", "_client"):
        assert not hasattr(bound, name), name
    with pytest.raises(AttributeError):
        bound.request("GET", f"/api/resource/{QUOTATION}")  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        bound._scoped_call("raw")  # type: ignore[attr-defined]
    assert fake.requests == []


def test_the_object_that_sends_is_not_part_of_the_supported_api():
    fake = site()
    bound = transport(fake)
    public = {name for name in dir(bound) if not name.startswith("_")}
    assert "request" not in public
    assert "submit_document" not in public
    assert {"get_document", "find_documents", "count_documents", "create_document"} <= public


# -- the choke point: reaching the sending object grants nothing --------
def site_client(fake: FakeFrappeSite, *, company: str = AGENCY) -> _AgencySiteClient:
    """A direct handle on the object that sends, standing in for a caller who reached it."""
    return _AgencySiteClient(
        SITE_A,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=authorizer(company=company),
    )


def test_a_direct_request_cannot_reach_another_doctype():
    fake = site()
    bound = site_client(fake)
    with pytest.raises(AgencyRequestRefused):
        bound.request("GET", "/api/resource/User/Administrator")
    with pytest.raises(AgencyRequestRefused):
        bound.request("POST", "/api/resource/User", json={"email": "x@example.test"})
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
        "/api/v2/document/Quotation/QUO-0001/method/submit",
        "/api/resource/",
        "/",
    ],
)
def test_a_direct_request_cannot_reach_a_route_outside_the_agency_doctypes(path: str):
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).request("GET", path)
    assert fake.requests == []


def test_a_direct_request_cannot_delete_or_post_to_a_document_route():
    fake = site()
    bound = site_client(fake)
    with pytest.raises(AgencyRequestRefused):
        bound.request("DELETE", f"/api/resource/{QUOTATION}/QUO-0001")
    with pytest.raises(AgencyRequestRefused):
        bound.request("POST", f"/api/resource/{QUOTATION}/QUO-0001", json={})
    assert fake.requests == []


def test_a_direct_list_request_still_carries_the_company_filter():
    """The enforcement is at the choke point, so a direct list is as scoped as a typed one."""
    fake = site()
    fake.rows[QUOTATION] = [
        quotation("QUO-0001", AGENCY),
        quotation("QUO-0002", OTHER_COMPANY),
    ]
    rows = site_client(fake).request("GET", f"/api/resource/{QUOTATION}").json()["data"]
    assert [row["name"] for row in rows] == ["QUO-0001"]
    assert ["company", "=", AGENCY] in sent_filters(fake)


def test_a_direct_count_request_still_carries_the_company_filter():
    fake = site()
    fake.rows[QUOTATION] = [
        quotation("QUO-0001", AGENCY),
        quotation("QUO-0002", OTHER_COMPANY),
    ]
    count = site_client(fake).request("GET", f"/api/v2/doctype/{QUOTATION}/count").json()["data"]
    assert count == 1
    assert ["company", "=", AGENCY] in sent_filters(fake)


def test_a_direct_write_cannot_create_a_record_for_another_company():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).request(
            "POST",
            f"/api/resource/{QUOTATION}",
            json={"company": OTHER_COMPANY, "party_name": "Acme Trading LLC"},
        )
    assert fake.requests == []


def test_a_direct_write_must_name_the_agency_company():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).request(
            "POST", f"/api/resource/{QUOTATION}", json={"party_name": "Acme Trading LLC"}
        )
    assert fake.requests == []


def test_a_direct_update_cannot_move_a_record_to_another_company():
    fake = site()
    fake.rows[PROJECT] = [{"name": "PROJ-0001", "company": AGENCY}]
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).request(
            "PUT", f"/api/resource/{PROJECT}/PROJ-0001", json={"company": OTHER_COMPANY}
        )
    assert fake.requests == []


def test_a_direct_update_that_does_not_touch_the_company_is_refused_too():
    """The rule is in the choke point, so reaching it directly changes nothing."""
    fake = site()
    fake.rows[PROJECT] = [{"name": "PROJ-0001", "company": AGENCY}]
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).request(
            "PUT", f"/api/resource/{PROJECT}/PROJ-0001", json={"status": "Open"}
        )
    assert fake.requests == []


def test_a_direct_single_document_read_is_company_checked():
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0002", OTHER_COMPANY)]
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).request("GET", f"/api/resource/{QUOTATION}/QUO-0002")


def test_a_direct_list_that_answers_with_a_foreign_row_is_refused():
    fake = site()
    fake.overrides[f"/api/resource/{QUOTATION}"] = lambda _request: _json_response(
        {"data": [quotation("QUO-0003", OTHER_COMPANY)]}
    )
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).request("GET", f"/api/resource/{QUOTATION}")


@pytest.mark.parametrize(
    ("route", "path", "params"),
    [
        ("list", f"/api/resource/{QUOTATION}", {"or_filters": '[["company", "=", "Other"]]'}),
        ("list", f"/api/resource/{QUOTATION}", {"fields": '["name"]', "group_by": "company"}),
        ("count", f"/api/v2/doctype/{QUOTATION}/count", {"or_filters": "[]"}),
        ("get", f"/api/resource/{QUOTATION}/QUO-0001", {"fields": '["name"]'}),
    ],
)
def test_a_direct_request_cannot_carry_a_parameter_the_boundary_does_not_understand(
    route: str, path: str, params: dict[str, Any]
):
    """An `or_filters` parameter is a filter dialect the Company check never sees, so it is refused."""
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0002", OTHER_COMPANY)]
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).request("GET", path, params=params)
    assert fake.requests == []


def test_a_direct_request_with_unreadable_parameters_is_refused():
    fake = site()
    bound = site_client(fake)
    with pytest.raises(AgencyRequestRefused):
        bound.request("GET", f"/api/resource/{QUOTATION}", params={"filters": "not json"})
    with pytest.raises(AgencyRequestRefused):
        bound.request("GET", f"/api/resource/{QUOTATION}", params={"filters": '{"company": "x"}'})
    assert fake.requests == []


# -- concurrency: nothing ambient, so nothing to borrow -----------------
def test_a_typed_read_in_another_thread_grants_nothing_to_a_direct_request():
    import threading

    fake = site()
    fake.rows[QUOTATION] = [
        quotation("QUO-0001", AGENCY),
        quotation("QUO-0002", OTHER_COMPANY),
    ]
    inside = threading.Event()
    release = threading.Event()

    def slow(_request):  # type: ignore[no-untyped-def]
        inside.set()
        release.wait(5)
        return _json_response({"data": [quotation("QUO-0001", AGENCY)]})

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
        # While the typed read is in flight in the other thread, a direct request is still refused.
        with pytest.raises(AgencyRequestRefused):
            site_client(fake).request("GET", "/api/method/frappe.client.get_list")
    finally:
        release.set()
        thread.join()
    assert errors == []


def test_two_concurrent_typed_reads_both_stay_scoped():
    import threading

    fake = site()
    fake.rows[QUOTATION] = [
        quotation("QUO-0001", AGENCY),
        quotation("QUO-0002", OTHER_COMPANY),
    ]
    bound = transport(fake)
    barrier = threading.Barrier(2)
    results: list[list[dict[str, Any]]] = []

    def read() -> None:
        barrier.wait()
        results.append(bound.find_documents(QUOTATION, []))

    threads = [threading.Thread(target=read) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [len(rows) for rows in results] == [1, 1]
    for _method, _path, params, _payload in fake.requests:
        assert ["company", "=", AGENCY] in json.loads(params["filters"])


def test_a_refused_request_leaves_no_window_open():
    """After a refusal, the next request is scoped exactly as it would have been before it."""
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0001", AGENCY)]
    bound = site_client(fake)
    with pytest.raises(AgencyRequestRefused):
        bound.request("GET", "/api/method/frappe.client.submit")
    rows = bound.request("GET", f"/api/resource/{QUOTATION}").json()["data"]
    assert [row["name"] for row in rows] == ["QUO-0001"]
    assert ["company", "=", AGENCY] in sent_filters(fake)


def test_a_nested_typed_call_stays_scoped():
    """`supports_field` runs a list read underneath; it is scoped like any other list."""
    fake = site()
    fake.rows[QUOTATION] = [quotation("QUO-0001", AGENCY)]
    assert transport(fake).supports_field(QUOTATION, "platform_operation_key") is True
    assert ["company", "=", AGENCY] in sent_filters(fake)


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


# -- updates: a PUT cannot prove the Company, so a Company-scoped update is not a PUT ----
def _owned(doctype: str, name: str, company: str) -> dict[str, Any]:
    return {"name": name, "company": company, "status": "Open"}


@pytest.mark.parametrize("doctype", sorted(AGENCY_COMPANY_SCOPED_DOCTYPES))
def test_a_partial_update_of_an_agency_owned_document_is_applied_through_the_site_method(
    doctype: str,
):
    """The update happens, and it happens in one Site-side operation that answers with the Company."""
    fake = site()
    fake.rows[doctype] = [_owned(doctype, f"{doctype}-1", AGENCY)]
    answered = site_client(fake).conditional_company_update(
        doctype, f"{doctype}-1", {"status": "Closed"}
    )
    assert answered["updated"] is True
    assert answered["company"] == AGENCY
    assert fake.rows[doctype][0]["status"] == "Closed"
    assert [method for method, _path, _params, _payload in fake.requests] == ["POST"]


@pytest.mark.parametrize("doctype", sorted(AGENCY_COMPANY_SCOPED_DOCTYPES))
def test_a_resource_route_update_of_a_company_scoped_document_is_refused(doctype: str):
    """The REST update path is closed, not documented: nothing is sent, so there is no window."""
    fake = site()
    fake.rows[doctype] = [_owned(doctype, f"{doctype}-1", AGENCY)]
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).update_document(doctype, f"{doctype}-1", {"status": "Closed"})
    assert fake.requests == []


@pytest.mark.parametrize("doctype", sorted(AGENCY_COMPANY_SCOPED_DOCTYPES))
def test_a_partial_update_of_another_companys_document_is_refused(doctype: str):
    """The Site refuses it, and the refusal is the platform's: the change is not reported as made."""
    fake = site()
    fake.rows[doctype] = [_owned(doctype, f"{doctype}-1", OTHER_COMPANY)]
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).conditional_company_update(doctype, f"{doctype}-1", {"status": "Closed"})
    assert fake.rows[doctype][0]["status"] == "Open"


def test_an_update_of_a_document_that_names_no_company_is_refused():
    fake = site()
    fake.rows[PROJECT] = [{"name": "PROJ-0001", "project_name": "Unattributed"}]
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).conditional_company_update(PROJECT, "PROJ-0001", {"status": "Closed"})
    assert fake.rows[PROJECT][0].get("status") is None


def test_an_update_of_a_document_the_site_does_not_have_is_refused():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).conditional_company_update(PROJECT, "PROJ-MISSING", {"status": "Closed"})


def test_an_update_on_a_site_without_the_endpoint_fails_closed():
    """A Site that cannot do the locked update refuses it; the platform does not fall back to a PUT."""
    fake = site()
    fake.rows[PROJECT] = [_owned(PROJECT, "PROJ-0001", AGENCY)]
    import httpx

    fake.overrides["company_update.conditional_update"] = lambda _request: httpx.Response(
        404, json={"exc_type": "DoesNotExistError", "exception": "method not found"}
    )
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).conditional_company_update(PROJECT, "PROJ-0001", {"status": "Closed"})
    assert [method for method, _path, _params, _payload in fake.requests] == ["POST"]
    assert fake.rows[PROJECT][0]["status"] == "Open"


def test_an_update_payload_cannot_assign_another_company():
    fake = site()
    fake.rows[PROJECT] = [_owned(PROJECT, "PROJ-0001", AGENCY)]
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).conditional_company_update(
            PROJECT, "PROJ-0001", {"company": OTHER_COMPANY, "status": "Closed"}
        )
    assert fake.requests == []


def test_an_update_response_naming_another_company_is_rejected():
    fake = site()
    name = "PROJ-0001"
    fake.rows[PROJECT] = [_owned(PROJECT, name, AGENCY)]
    fake.overrides["company_update.conditional_update"] = lambda _request: _json_response(
        {"message": {"updated": True, "company": OTHER_COMPANY}}
    )
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).conditional_company_update(PROJECT, name, {"status": "Closed"})


def test_an_update_response_without_a_company_is_rejected():
    fake = site()
    name = "PROJ-0001"
    fake.rows[PROJECT] = [_owned(PROJECT, name, AGENCY)]
    fake.overrides["company_update.conditional_update"] = lambda _request: _json_response(
        {"message": {"updated": True, "status": "Closed"}}
    )
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).conditional_company_update(PROJECT, name, {"status": "Closed"})


def test_an_update_response_that_does_not_confirm_the_change_is_rejected():
    fake = site()
    name = "PROJ-0001"
    fake.rows[PROJECT] = [_owned(PROJECT, name, AGENCY)]
    fake.overrides["company_update.conditional_update"] = lambda _request: _json_response(
        {"message": {"updated": False, "company": AGENCY, "reason": "locked by another session"}}
    )
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).conditional_company_update(PROJECT, name, {"status": "Closed"})


def test_an_update_response_that_is_not_an_object_is_rejected():
    fake = site()
    name = "PROJ-0001"
    fake.rows[PROJECT] = [_owned(PROJECT, name, AGENCY)]
    fake.overrides["company_update.conditional_update"] = lambda _request: _json_response({"message": "ok"})
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).conditional_company_update(PROJECT, name, {"status": "Closed"})


def test_the_site_method_is_the_only_rpc_the_transport_sends():
    """Every other RPC path stays refused: the exception is this one path, not a category."""
    fake = site()
    for path in (
        "/api/method/frappe.client.submit",
        "/api/method/finance_platform_staging.api.install",
        "/api/method/finance_platform_staging.company_update.conditional_update ",
        "/api/method/FINANCE_PLATFORM_STAGING.COMPANY_UPDATE.CONDITIONAL_UPDATE",
    ):
        with pytest.raises(AgencyRequestRefused):
            site_client(fake).request("POST", path, json={})
    assert fake.requests == []


def test_a_create_response_naming_another_company_is_rejected():
    fake = site()

    def responder(_request):  # type: ignore[no-untyped-def]
        return _json_response({"data": _owned(PROJECT, "PROJ-9999", OTHER_COMPANY)})

    fake.overrides[f"/api/resource/{PROJECT}"] = responder
    with pytest.raises(AgencyRequestRefused):
        site_client(fake).create_document(
            PROJECT, {"project_name": "Acme", "company": AGENCY, "naming_series": "PROJ-.####"}
        )

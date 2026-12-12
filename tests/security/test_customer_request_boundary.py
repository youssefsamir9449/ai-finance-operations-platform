"""The customer ERPNext client decides authorization where the request is built.

Its typed methods authorize before they build a request, which is the right place for a typed call and
not enough on its own: the client inherits `request()`, and a caller holding it could send a route the
typed methods would never have allowed - a submit without the submit operation, a GL count with a plain
document read, an arbitrary RPC path. These tests hold the boundary itself, and hold the typed
workflows to still working through it.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from finance_platform.integrations.base import MalformedResponse, TransientError
from finance_platform.integrations.erpnext.client import (
    CUSTOMER_DOCTYPE_POLICY,
    ERP_ROUTE_PARAMS,
    ErpNextClient,
    ErpNextCompanyBinding,
    ErpRequestRefused,
    erp_route,
)
from finance_platform.security.authorization import AuthorizationBoundary, DenyAllAuthorizer
from finance_platform.security.context import AuthorizationError
from finance_platform.security.policy import OperationNotPermitted
from tests.fakes import FakeErpNextSite

SITE = "https://erp.example.test"
READ = "erpnext.read_document"
WRITE = "erpnext.create_draft"
GL = "erpnext.read_gl"
SUBMIT = "erpnext.submit_document"


class ScopedAuthorizer:
    """A customer authority that grants exactly the operations a test names, and records the asks."""

    boundary = AuthorizationBoundary.CUSTOMER

    def __init__(self, allowed: tuple[str, ...] = (), *, base_url: str = SITE) -> None:
        self.allowed = frozenset(allowed)
        self.calls: list[str] = []
        self._base_url = base_url
        self.customer_id = "cust-a"
        self.site = "acme.frappe.test"
        self.legal_entity = "ATL"
        self.company = "Acme Trading LLC"
        self.company_currency = "USD"
        self.credential_ref = "customers/cust-a/erpnext"

    @property
    def transport_base_url(self) -> str:
        return self._base_url

    def authorize(self, operation: str) -> None:
        self.calls.append(operation)
        if operation not in self.allowed:
            raise OperationNotPermitted(f"{operation} is not granted by this test authority")


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def site() -> FakeErpNextSite:
    return FakeErpNextSite()


def client(
    fake: FakeErpNextSite,
    authorizer: Any,
    *,
    api_version: str = "v2",
    sleeps: Sleeps | None = None,
) -> ErpNextClient:
    from finance_platform.integrations.erpnext.client import ErpNextCompanyBinding

    return ErpNextClient(
        SITE,
        api_key="key",
        api_secret="secret",
        company_binding=ErpNextCompanyBinding(
            customer_id="cust-a", site="acme.frappe.test", site_base_url=SITE,
            secret_path="customers/cust-a/erpnext", legal_entity="ATL",
            company="Acme Trading LLC", currency="USD",
        ),
        api_version=api_version,
        authorizer=authorizer,
        client=fake.client(),
        sleep=sleeps or Sleeps(),
    )


#: Every privileged route a customer Site client can send, with a body where one is needed.
ROUTES: tuple[tuple[str, str, Any], ...] = (
    ("GET", "/api/resource/GL Entry", None),
    ("GET", "/api/resource/Purchase Invoice/PI-1", None),
    ("GET", "/api/v2/doctype/GL Entry/count", None),
    ("POST", "/api/resource/Purchase Invoice", {"supplier": "SUP-1"}),
    ("PUT", "/api/resource/Purchase Invoice/PI-1", {"supplier": "SUP-1"}),
    ("POST", "/api/v2/document/Purchase Invoice/PI-1/method/submit", {}),
    (
        "GET",
        "/api/method/finance_platform.api.get_company_gl_precision",
        None,
    ),
)


# -- customer DocType policy: missing entries and operations are denied -----
def test_the_customer_accounting_doctype_policy_is_explicit_and_gl_is_read_only():
    assert set(CUSTOMER_DOCTYPE_POLICY) == {"Purchase Invoice", "GL Entry"}
    purchase_invoice = CUSTOMER_DOCTYPE_POLICY["Purchase Invoice"]
    gl_entry = CUSTOMER_DOCTYPE_POLICY["GL Entry"]
    assert purchase_invoice.supports_submission is True
    assert purchase_invoice.read_only is False
    assert gl_entry.supports_submission is False
    assert gl_entry.read_only is True
    assert gl_entry.operation_authorities == {
        "list": "gl_read", "get": "gl_read", "count": "gl_read",
        "probe": "gl_read", "precision": "gl_read",
    }


@pytest.mark.parametrize(
    ("method", "path", "body", "params", "api_version"),
    [
        ("GET", "/api/resource/Journal Entry/JE-1", None, None, "v2"),
        ("GET", "/api/resource/Journal Entry", None, None, "v2"),
        ("POST", "/api/resource/Journal Entry", {"company": "Acme Trading LLC"}, None, "v2"),
        ("PUT", "/api/resource/Journal Entry/JE-1", {"remarks": "x"}, None, "v2"),
        ("GET", "/api/v2/doctype/Journal Entry/count", None, {"filters": "[]"}, "v2"),
        ("POST", "/api/v2/document/Journal Entry/JE-1/method/submit", {}, None, "v2"),
        ("POST", "/api/method/frappe.client.submit",
         {"doc": {"doctype": "Journal Entry", "name": "JE-1"}}, None, "v1"),
    ],
)
def test_unknown_customer_doctype_is_denied_for_every_direct_operation(method, path, body, params, api_version):
    fake = site()
    bound = client(fake, ScopedAuthorizer((READ, WRITE, GL, SUBMIT)), api_version=api_version)
    with pytest.raises(ErpRequestRefused):
        bound.request(method, path, json=body, params=params)
    assert fake.requests == []


def test_unknown_customer_doctype_is_denied_for_typed_helpers_before_transport():
    fake = site()
    bound = client(fake, ScopedAuthorizer((READ, WRITE, GL, SUBMIT)))
    actions = (
        lambda: bound.get_document("Journal Entry", "JE-1"),
        lambda: bound.find_documents("Journal Entry", []),
        lambda: bound.create_document("Journal Entry", {"company": "Acme Trading LLC"}),
        lambda: bound.update_document("Journal Entry", "JE-1", {"remarks": "x"}),
        lambda: bound.count_documents("Journal Entry", []),
        lambda: bound.submit_document("Journal Entry", "JE-1"),
    )
    for action in actions:
        with pytest.raises(ErpRequestRefused):
            action()
    assert fake.requests == []


@pytest.mark.parametrize(
    ("method", "path", "body", "api_version"),
    [
        ("POST", "/api/resource/GL Entry", {"company": "Acme Trading LLC"}, "v2"),
        ("PUT", "/api/resource/GL Entry/GLE-1", {"debit": "1000.00"}, "v2"),
        ("POST", "/api/v2/document/GL Entry/GLE-1/method/submit", {}, "v2"),
        ("POST", "/api/method/frappe.client.submit",
         {"doc": {"doctype": "GL Entry", "name": "GLE-1"}}, "v1"),
    ],
)
def test_gl_entry_write_and_submit_routes_are_denied_even_with_all_grants(method, path, body, api_version):
    fake = site()
    bound = client(fake, ScopedAuthorizer((READ, WRITE, GL, SUBMIT)), api_version=api_version)
    with pytest.raises(ErpRequestRefused):
        bound.request(method, path, json=body)
    assert fake.requests == []


def test_gl_entry_typed_writes_and_submit_are_denied_even_with_all_grants():
    fake = site()
    bound = client(fake, ScopedAuthorizer((READ, WRITE, GL, SUBMIT)))
    actions = (
        lambda: bound.create_document("GL Entry", {"company": "Acme Trading LLC"}),
        lambda: bound.update_document("GL Entry", "GLE-1", {"debit": "1000.00"}),
        lambda: bound.submit_document("GL Entry", "GLE-1"),
    )
    for action in actions:
        with pytest.raises(ErpRequestRefused):
            action()
    assert fake.requests == []


def test_gl_typed_get_list_and_count_use_gl_read_without_document_read():
    fake = site()
    original = fake.handle

    def handle(request_: httpx.Request) -> httpx.Response:
        path = request_.url.path.replace("%20", " ")
        if request_.method == "GET" and path == "/api/resource/GL Entry/GLE-1":
            fake.requests.append(("GET", path))
            fake.query_requests.append(dict(request_.url.params))
            return httpx.Response(200, json={"data": {
                "name": "GLE-1", "doctype": "GL Entry", "company": "Acme Trading LLC",
            }})
        return original(request_)

    fake.handle = handle
    authority = ScopedAuthorizer((GL,))
    bound = client(fake, authority)
    assert bound.get_document("GL Entry", "GLE-1")["name"] == "GLE-1"
    assert bound.find_documents("GL Entry", [], fields=["name"]) == []
    assert bound.count_documents("GL Entry", []) == 0
    assert authority.calls and set(authority.calls) == {GL}
    assert READ not in authority.calls


def test_read_alone_does_not_authorize_typed_gl_reads():
    fake = site()
    bound = client(fake, ScopedAuthorizer((READ, WRITE, SUBMIT)))
    with pytest.raises(OperationNotPermitted):
        bound.get_document("GL Entry", "GLE-1")
    with pytest.raises(OperationNotPermitted):
        bound.find_documents("GL Entry", [])
    with pytest.raises(OperationNotPermitted):
        bound.count_documents("GL Entry", [])
    assert fake.requests == []


def test_write_alone_does_not_authorize_purchase_invoice_typed_reads_or_update():
    fake = site()
    bound = client(fake, ScopedAuthorizer((WRITE,)))
    with pytest.raises(OperationNotPermitted):
        bound.find_documents("Purchase Invoice", [])
    with pytest.raises(OperationNotPermitted):
        bound.update_document("Purchase Invoice", "PI-1", {"remarks": "x"})
    assert fake.requests == []


def test_purchase_invoice_create_remains_write_authorized_and_company_bound():
    fake = site()
    bound = client(fake, ScopedAuthorizer((WRITE,)))
    created = bound.create_document(
        "Purchase Invoice", {"company": "Acme Trading LLC", "supplier": "SUP-1"}
    )
    assert created["company"] == "Acme Trading LLC"


def test_purchase_invoice_submit_requires_read_and_submit_for_typed_and_direct_paths():
    for typed in (True, False):
        fake = site()
        fake.documents["PI-1"] = {
            "name": "PI-1", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
        }
        with pytest.raises(OperationNotPermitted):
            if typed:
                client(fake, ScopedAuthorizer((SUBMIT,))).submit_document("Purchase Invoice", "PI-1")
            else:
                client(fake, ScopedAuthorizer((SUBMIT,))).request(
                    "POST", "/api/v2/document/Purchase Invoice/PI-1/method/submit", json={}
                )
        assert fake.requests == []


def test_submit_operation_none_disables_typed_and_direct_submission():
    class DraftOnlyClient(ErpNextClient):
        SUBMIT_OPERATION = None

    fake = site()
    draft_only = DraftOnlyClient(
        SITE, api_key="key", api_secret="secret",
        company_binding=ErpNextCompanyBinding(
            customer_id="cust-a", site="acme.frappe.test", site_base_url=SITE,
            secret_path="customers/cust-a/erpnext", legal_entity="ATL",
            company="Acme Trading LLC", currency="USD",
        ),
        authorizer=ScopedAuthorizer((READ, SUBMIT)),
        client=fake.client(),
        sleep=lambda _s: None,
    )
    from finance_platform.integrations.frappe.client import UnsupportedOperation
    with pytest.raises(UnsupportedOperation):
        draft_only.submit_document("Purchase Invoice", "PI-1")
    with pytest.raises(ErpRequestRefused):
        draft_only.request(
            "POST", "/api/v2/document/Purchase Invoice/PI-1/method/submit", json={}
        )
    assert fake.requests == []


def test_purchase_invoice_payload_cannot_override_the_route_doctype():
    fake = site()
    bound = client(fake, ScopedAuthorizer((WRITE,)))
    with pytest.raises(ErpRequestRefused):
        bound.request(
            "POST", "/api/resource/Purchase Invoice",
            json={"doctype": "Journal Entry", "company": "Acme Trading LLC"},
        )
    with pytest.raises(ErpRequestRefused):
        bound.request(
            "PUT", "/api/resource/Purchase Invoice/PI-1",
            json={"doctype": "Journal Entry"},
        )
    assert fake.requests == []


# -- Purchase Invoice lifecycle is draft-only outside submit -------------
def _override_json_response(fake, method: str, path: str, body: dict[str, Any]) -> None:
    original = fake.handle

    def handle(request_: httpx.Request) -> httpx.Response:
        actual_path = request_.url.path.replace("%20", " ")
        if request_.method == method and actual_path == path:
            fake.requests.append((method, path))
            fake.query_requests.append(dict(request_.url.params))
            return httpx.Response(200, json=body)
        return original(request_)

    fake.handle = handle


@pytest.mark.parametrize("docstatus", [1, 2, 0, True, "1", None])
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_purchase_invoice_create_rejects_every_caller_docstatus_before_transport(docstatus, typed):
    fake = site()
    payload = {"company": "Acme Trading LLC", "supplier": "SUP-1", "docstatus": docstatus}
    bound = client(fake, ScopedAuthorizer((WRITE,)))
    with pytest.raises(ErpRequestRefused):
        if typed:
            bound.create_document("Purchase Invoice", payload)
        else:
            bound.request("POST", "/api/resource/Purchase Invoice", json=payload)
    assert fake.requests == []


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_purchase_invoice_create_rejects_nested_child_docstatus_before_transport(typed):
    fake = site()
    payload = {
        "company": "Acme Trading LLC",
        "supplier": "SUP-1",
        "items": [{"item_code": "ITEM-1", "qty": 1, "docstatus": 1}],
    }
    bound = client(fake, ScopedAuthorizer((WRITE,)))
    with pytest.raises(ErpRequestRefused):
        if typed:
            bound.create_document("Purchase Invoice", payload)
        else:
            bound.request("POST", "/api/resource/Purchase Invoice", json=payload)
    assert fake.requests == []


@pytest.mark.parametrize(
    "response_status",
    [1, 2, "missing", "malformed", True, False, 0.0, None],
)
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_purchase_invoice_create_requires_explicit_integer_draft_response(response_status, typed):
    fake = site()
    document = {
        "name": "PI-RESP", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
    }
    if response_status != "missing":
        document["docstatus"] = {"malformed": "draft"}.get(response_status, response_status)
    _override_json_response(fake, "POST", "/api/resource/Purchase Invoice", {"data": document})
    bound = client(fake, ScopedAuthorizer((WRITE,)))
    with pytest.raises(TransientError) as raised:
        if typed:
            bound.create_document("Purchase Invoice", {"company": "Acme Trading LLC"})
        else:
            bound.request(
                "POST", "/api/resource/Purchase Invoice",
                json={"company": "Acme Trading LLC", "supplier": "SUP-1"},
            )
    assert raised.value.retryable is True
    assert raised.value.operation == "create Purchase Invoice response validation"
    assert [method for method, _ in fake.requests] == ["POST"]


def test_purchase_invoice_create_succeeds_only_with_explicit_draft_status_and_company():
    fake = site()
    created = client(fake, ScopedAuthorizer((WRITE,))).create_document(
        "Purchase Invoice", {"company": "Acme Trading LLC", "supplier": "SUP-1"}
    )
    assert created["company"] == "Acme Trading LLC"
    assert type(created["docstatus"]) is int and created["docstatus"] == 0
    assert [method for method, _ in fake.requests] == ["POST"]


@pytest.mark.parametrize("docstatus", [0, 1, 2, True, "1", None])
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_purchase_invoice_update_rejects_caller_docstatus_before_any_request(docstatus, typed):
    fake = site()
    fake.documents["PI-1"] = {
        "name": "PI-1", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0,
    }
    payload = {"remarks": "not permitted", "docstatus": docstatus}
    bound = client(fake, ScopedAuthorizer((READ, WRITE)))
    with pytest.raises(ErpRequestRefused):
        if typed:
            bound.update_document("Purchase Invoice", "PI-1", payload)
        else:
            bound.request("PUT", "/api/resource/Purchase Invoice/PI-1", json=payload)
    assert fake.requests == []


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_purchase_invoice_update_rejects_nested_child_docstatus_before_any_request(typed):
    fake = site()
    fake.documents["PI-1"] = {
        "name": "PI-1", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0,
    }
    payload = {"items": [{"name": "ROW-1", "docstatus": 1}]}
    bound = client(fake, ScopedAuthorizer((READ, WRITE)))
    with pytest.raises(ErpRequestRefused):
        if typed:
            bound.update_document("Purchase Invoice", "PI-1", payload)
        else:
            bound.request("PUT", "/api/resource/Purchase Invoice/PI-1", json=payload)
    assert fake.requests == []


@pytest.mark.parametrize(
    "existing_status",
    [1, 2, "missing", "malformed", True, False, 0.0, None],
)
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_purchase_invoice_update_requires_existing_document_to_be_exact_draft(existing_status, typed):
    fake = site()
    document = {"name": "PI-1", "doctype": "Purchase Invoice", "company": "Acme Trading LLC"}
    if existing_status != "missing":
        document["docstatus"] = {"malformed": "draft"}.get(existing_status, existing_status)
    fake.documents["PI-1"] = document
    bound = client(fake, ScopedAuthorizer((READ, WRITE)))
    with pytest.raises(ErpRequestRefused):
        if typed:
            bound.update_document("Purchase Invoice", "PI-1", {"remarks": "draft update"})
        else:
            bound.request(
                "PUT", "/api/resource/Purchase Invoice/PI-1", json={"remarks": "draft update"}
            )
    assert [method for method, _ in fake.requests] == ["GET"]


@pytest.mark.parametrize("response_status", [1, 2, "missing", "malformed", True, False, 0.0, None])
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_purchase_invoice_update_requires_explicit_draft_response(response_status, typed):
    fake = site()
    fake.documents["PI-1"] = {
        "name": "PI-1", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0,
    }
    response = {
        "name": "PI-1", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
    }
    if response_status != "missing":
        response["docstatus"] = {"malformed": "draft"}.get(response_status, response_status)
    _override_json_response(fake, "PUT", "/api/resource/Purchase Invoice/PI-1", {"data": response})
    bound = client(fake, ScopedAuthorizer((READ, WRITE)))
    with pytest.raises(ErpRequestRefused):
        if typed:
            bound.update_document("Purchase Invoice", "PI-1", {"remarks": "draft update"})
        else:
            bound.request(
                "PUT", "/api/resource/Purchase Invoice/PI-1", json={"remarks": "draft update"}
            )
    assert [method for method, _ in fake.requests] == ["GET", "PUT"]


def test_purchase_invoice_draft_update_succeeds_and_preserves_identity_and_company():
    fake = site()
    fake.documents["PI-1"] = {
        "name": "PI-1", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0,
    }
    updated = client(fake, ScopedAuthorizer((READ, WRITE))).update_document(
        "Purchase Invoice", "PI-1", {"remarks": "draft update"}
    )
    assert updated["name"] == "PI-1"
    assert updated["company"] == "Acme Trading LLC"
    assert type(updated["docstatus"]) is int and updated["docstatus"] == 0
    assert [method for method, _ in fake.requests] == ["GET", "PUT"]


@pytest.mark.parametrize("permissions", [(WRITE,), (READ, WRITE), (READ, WRITE, GL, SUBMIT)])
@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_no_permission_set_can_change_purchase_invoice_lifecycle_through_generic_writes(
    permissions, operation, typed
):
    fake = site()
    fake.documents["PI-1"] = {
        "name": "PI-1", "doctype": "Purchase Invoice", "company": "Acme Trading LLC", "docstatus": 0,
    }
    bound = client(fake, ScopedAuthorizer(permissions))
    payload = {"company": "Acme Trading LLC", "docstatus": 1} if operation == "create" else {"docstatus": 1}
    with pytest.raises(ErpRequestRefused):
        if operation == "create":
            if typed:
                bound.create_document("Purchase Invoice", payload)
            else:
                bound.request("POST", "/api/resource/Purchase Invoice", json=payload)
        else:
            if typed:
                bound.update_document("Purchase Invoice", "PI-1", payload)
            else:
                bound.request("PUT", "/api/resource/Purchase Invoice/PI-1", json=payload)
    assert fake.requests == []


# -- a boundary that grants nothing sends nothing ------------------------
@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_a_deny_all_customer_client_refuses_every_route(method: str, path: str, body: Any):
    fake = site()
    params = {"company": "Acme", "currency": "USD", "field": "debit"} if "precision" in path else None
    bound = client(fake, DenyAllAuthorizer("no authority was bound"))
    with pytest.raises(AuthorizationError):
        bound.request(method, path, params=params, json=body)
    assert fake.requests == []


# -- the route-to-operation mapping -------------------------------------
def test_a_read_grant_does_not_authorize_a_write_or_a_submit():
    fake = site()
    authority = ScopedAuthorizer((READ,))
    bound = client(fake, authority)
    with pytest.raises(OperationNotPermitted):
        bound.request("POST", "/api/resource/Purchase Invoice", json={"supplier": "SUP-1"})
    with pytest.raises(OperationNotPermitted):
        bound.request("PUT", "/api/resource/Purchase Invoice/PI-1", json={"supplier": "SUP-1"})
    with pytest.raises(OperationNotPermitted):
        bound.request("POST", "/api/v2/document/Purchase Invoice/PI-1/method/submit", json={})
    assert fake.requests == []


def test_a_write_grant_does_not_authorize_a_read_a_count_or_a_submit():
    fake = site()
    bound = client(fake, ScopedAuthorizer((WRITE,)))
    with pytest.raises(OperationNotPermitted):
        bound.request("GET", "/api/resource/Purchase Invoice/PI-1")
    with pytest.raises(OperationNotPermitted):
        bound.request("GET", "/api/v2/doctype/GL Entry/count", params={"filters": "[]"})
    with pytest.raises(OperationNotPermitted):
        bound.request("POST", "/api/v2/document/Purchase Invoice/PI-1/method/submit", json={})
    assert fake.requests == []


def test_a_gl_count_needs_the_gl_read_operation_not_a_document_read():
    fake = site()
    document_only = ScopedAuthorizer((READ,))
    with pytest.raises(OperationNotPermitted):
        client(fake, document_only).request(
            "GET", "/api/v2/doctype/GL Entry/count", params={"filters": "[]"}
        )
    assert fake.requests == []
    gl_only = ScopedAuthorizer((GL,))
    assert client(fake, gl_only).request(
        "GET", "/api/v2/doctype/GL Entry/count", params={"filters": "[]"}
    ).status_code == 200
    assert gl_only.calls == [GL]


def test_a_submit_needs_the_submit_operation():
    fake = site()
    fake.documents["PI-1"] = {"name": "PI-1", "docstatus": 0}
    authority = ScopedAuthorizer((READ, WRITE, GL))
    with pytest.raises(OperationNotPermitted):
        client(fake, authority).request(
            "POST", "/api/v2/document/Purchase Invoice/PI-1/method/submit", json={}
        )
    assert fake.requests == []
    submitting = ScopedAuthorizer((READ, SUBMIT))
    assert client(fake, submitting).submit_document("Purchase Invoice", "PI-1")["name"] == "PI-1"
    assert SUBMIT in submitting.calls


def test_the_precision_method_needs_the_gl_read_operation_and_its_own_parameters():
    fake = site()
    path = "/api/method/finance_platform.api.get_company_gl_precision"
    params = {"company": "Acme Trading LLC", "currency": "USD", "field": "debit"}
    with pytest.raises(OperationNotPermitted):
        client(fake, ScopedAuthorizer((READ,))).request("GET", path, params=params)
    assert fake.requests == []
    gl = ScopedAuthorizer((GL,))
    assert client(fake, gl).request("GET", path, params=params).status_code == 200
    assert gl.calls == [GL]


@pytest.mark.parametrize(
    "params",
    [
        {"company": "Acme", "currency": "USD"},
        {"company": "Acme", "currency": "USD", "field": "debit", "doc_type": "GL Entry"},
        {"company": "Acme", "currency": "USD", "field": "total"},
    ],
)
def test_the_precision_method_refuses_parameters_outside_its_contract(params: dict[str, str]):
    fake = site()
    with pytest.raises(ErpRequestRefused):
        client(fake, ScopedAuthorizer((GL,))).request(
            "GET", "/api/method/finance_platform.api.get_company_gl_precision", params=params
        )
    assert fake.requests == []


# -- routes and methods that do not exist here --------------------------
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/method/frappe.client.get_list"),
        ("POST", "/api/method/frappe.client.submit"),
        ("GET", "/api/method/frappe.client.get_count"),
        ("POST", "/api/method/finance_platform.api.get_company_gl_precision"),
        ("GET", "/api/v2/document/Purchase Invoice/PI-1/method/submit"),
        ("DELETE", "/api/resource/Purchase Invoice/PI-1"),
        ("GET", "/api/resource/Purchase Invoice/../User/Administrator"),
        ("GET", "https://evil.example.test/api/resource/User"),
        ("GET", "//evil.example.test/api/resource/User"),
        ("GET", "/api/resource/"),
        ("GET", "/"),
    ],
)
def test_a_route_or_method_this_client_does_not_send_is_refused(method: str, path: str):
    fake = site()
    with pytest.raises(ErpRequestRefused):
        client(fake, ScopedAuthorizer((READ, WRITE, GL, SUBMIT))).request(method, path)
    assert fake.requests == []


def test_the_v1_submit_route_is_only_available_to_a_v1_client():
    fake = site()
    fake.documents["PI-1"] = {"name": "PI-1", "docstatus": 0}
    with pytest.raises(ErpRequestRefused):
        client(fake, ScopedAuthorizer((SUBMIT,)), api_version="v2").request(
            "POST", "/api/method/frappe.client.submit", json={"doc": {"name": "PI-1"}}
        )
    assert fake.requests == []
    # The v1 compatibility path reads the document first and sends it in the RPC body, so it needs the
    # read operation as well as the submit one.
    v1 = client(fake, ScopedAuthorizer((READ, SUBMIT)), api_version="v1")
    assert v1.submit_document("Purchase Invoice", "PI-1")["name"] == "PI-1"


# -- the probe ----------------------------------------------------------
def test_the_metadata_probe_is_one_name_column_and_one_row():
    fake = site()
    probe = client(fake, ScopedAuthorizer((READ,)))
    assert probe.request(
        "GET",
        "/api/resource/Purchase Invoice",
        params={"fields": '["name"]', "limit_page_length": 1},
        idempotent=True,
    ).status_code == 200
    outbound = fake.query_requests[-1]
    assert __import__("json").loads(outbound["fields"]) == ["name"]
    assert __import__("json").loads(outbound["filters"]) == [["company", "=", "Acme Trading LLC"]]
    assert outbound["limit_page_length"] == "1"
    with pytest.raises(ErpRequestRefused):
        probe.request(
            "GET",
            "/api/resource/Purchase Invoice",
            params={"fields": '["name", "supplier"]', "limit_page_length": 1},
        )
    with pytest.raises(ErpRequestRefused):
        probe.request(
            "GET",
            "/api/resource/Purchase Invoice",
            params={"fields": '["name"]', "limit_page_length": 100},
        )



@pytest.mark.parametrize(
    "params",
    [
        {"limit_page_length": 1},
        {"fields": '["name"]'},
        {"fields": "not-json", "limit_page_length": 1},
        {"fields": '["name", "company"]', "limit_page_length": 1},
        {"fields": '["name"]', "limit_page_length": 2},
        {"fields": '["name"]', "limit_page_length": 1, "filters": "[]"},
    ],
)
def test_explicit_metadata_probe_rejects_missing_malformed_or_extra_parameters(params):
    fake = site()
    probe = client(fake, ScopedAuthorizer((READ,)))
    with pytest.raises(ErpRequestRefused):
        probe.request(
            "GET", "/api/resource/Purchase Invoice", params=params,
            operation="probe Purchase Invoice",
        )
    assert fake.requests == []


def test_company_scoped_probe_without_binding_is_refused_before_transport():
    fake = site()
    unbound = ErpNextClient(
        SITE, api_key="key", api_secret="secret",
        authorizer=ScopedAuthorizer((READ,)), client=fake.client(),
        sleep=lambda _s: None,
    )
    with pytest.raises(ErpRequestRefused):
        unbound.request(
            "GET", "/api/resource/Purchase Invoice",
            params={"fields": '["name"]', "limit_page_length": 1},
        )
    assert fake.requests == []


def test_gl_one_name_probe_keeps_one_column_and_enforces_the_company_filter():
    fake = site()
    bound = client(fake, ScopedAuthorizer((GL,)))
    params = {
        "fields": '["name"]',
        "limit_page_length": 1,
        "limit_start": 1,
        "order_by": "name asc",
        "filters": '[["voucher_no", "=", "PI-1"], ["voucher_type", "=", "Purchase Invoice"], ["company", "=", "Acme Trading LLC"]]',
    }
    bound.request("GET", "/api/resource/GL Entry", params=params, idempotent=True)
    outbound = fake.query_requests[-1]
    assert __import__("json").loads(outbound["fields"]) == ["name"]
    assert __import__("json").loads(outbound["filters"])[-1] == ["company", "=", "Acme Trading LLC"]
    assert "company" not in __import__("json").loads(outbound["fields"])


def test_gl_list_requires_gl_read_not_document_read():
    fake = site()
    with pytest.raises(OperationNotPermitted):
        client(fake, ScopedAuthorizer((READ,))).request(
            "GET", "/api/resource/GL Entry",
            params={"filters": "[]", "fields": '["name"]', "limit_page_length": 20},
        )
    assert fake.requests == []



def test_individual_gl_entry_read_requires_gl_read_not_document_read():
    fake = site()
    original = fake.handle
    def handle(request_: httpx.Request) -> httpx.Response:
        if request_.url.path in {"/api/resource/GL%20Entry/GLE-1", "/api/resource/GL Entry/GLE-1"}:
            fake.requests.append((request_.method, "/api/resource/GL Entry/GLE-1"))
            fake.query_requests.append(dict(request_.url.params))
            return httpx.Response(200, json={"data": {
                "name": "GLE-1", "doctype": "GL Entry", "company": "Acme Trading LLC",
            }})
        return original(request_)
    fake.handle = handle
    with pytest.raises(OperationNotPermitted):
        client(fake, ScopedAuthorizer((READ,))).request(
            "GET", "/api/resource/GL Entry/GLE-1",
        )
    assert fake.requests == []

    allowed = client(fake, ScopedAuthorizer((GL,)))
    assert allowed.request("GET", "/api/resource/GL Entry/GLE-1").status_code == 200

def test_company_scoped_create_rejects_an_invoice_payload_company_override():
    fake = site()
    bound = client(fake, ScopedAuthorizer((WRITE,)))
    with pytest.raises(ErpRequestRefused):
        bound.create_document(
            "Purchase Invoice",
            {"company": "Another Trading LLC", "supplier": "SUP-1"},
        )
    assert fake.requests == []


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("customer_id", "cust-b"),
        ("site", "another.frappe.test"),
        ("_base_url", "https://another.example.test"),
        ("legal_entity", "OTHER"),
        ("company", "Another Trading LLC"),
        ("company_currency", "EUR"),
        ("credential_ref", "customers/cust-b/erpnext"),
    ],
)
def test_company_client_refuses_authority_that_disagrees_with_immutable_binding(attribute, value):
    fake = site()
    authority = ScopedAuthorizer((READ,))
    setattr(authority, attribute, value)
    with pytest.raises(AuthorizationError):
        client(fake, authority)
    assert fake.requests == []

def test_the_metadata_probe_still_needs_a_read_operation():
    fake = site()
    with pytest.raises(OperationNotPermitted):
        client(fake, ScopedAuthorizer((WRITE,))).request(
            "GET",
            "/api/resource/Purchase Invoice",
            params={"fields": '["name"]', "limit_page_length": 1},
        )
    assert fake.requests == []


# -- typed and direct calls answer the same way -------------------------
def test_a_typed_call_and_a_direct_call_are_refused_the_same_way():
    fake = site()
    bound = client(fake, ScopedAuthorizer((READ,)))
    with pytest.raises(OperationNotPermitted):
        bound.create_document("Purchase Invoice", {"supplier": "SUP-1"})
    with pytest.raises(OperationNotPermitted):
        bound.request("POST", "/api/resource/Purchase Invoice", json={"supplier": "SUP-1"})
    assert fake.requests == []


def test_a_refusal_never_reaches_the_transport_and_never_sleeps():
    fake = site()
    sleeps = Sleeps()
    bound = client(fake, ScopedAuthorizer(()), sleeps=sleeps)
    with pytest.raises(OperationNotPermitted):
        bound.request("GET", "/api/resource/Purchase Invoice/PI-1", idempotent=True)
    assert fake.requests == []
    assert sleeps.calls == []


# -- the typed workflows still work ------------------------------------
def test_the_supported_customer_workflows_still_work():
    fake = site()
    fake.documents["PI-1"] = {"name": "PI-1", "docstatus": 0, "supplier": "SUP-1"}
    fake.gl_entries["PI-1"] = []
    bound = client(fake, ScopedAuthorizer((READ, WRITE, GL, SUBMIT)))
    created = bound.create_document("Purchase Invoice", {"supplier": "SUP-1", "company": "Acme Trading LLC"})
    assert created["name"]
    assert bound.get_document("Purchase Invoice", created["name"])["name"] == created["name"]
    assert bound.find_documents("Purchase Invoice", []) is not None
    assert bound.count_documents("GL Entry", [["voucher_no", "=", "PI-1"]]) == 0
    assert bound.submit_document("Purchase Invoice", created["name"])["docstatus"] == 1
    precision = bound.currency_precision(company="Acme Trading LLC", currency="USD")
    assert precision is not None


# -- the route parser, directly ----------------------------------------
def test_the_route_parser_names_every_supported_shape():
    assert erp_route("GET", "/api/resource/GL Entry", api_version="v2").operation == "list"
    assert erp_route("POST", "/api/resource/GL Entry", api_version="v2").operation == "create"
    assert erp_route("GET", "/api/resource/GL Entry/GL-1", api_version="v2").operation == "get"
    assert erp_route("PUT", "/api/resource/GL Entry/GL-1", api_version="v2").operation == "update"
    assert erp_route("GET", "/api/v2/doctype/GL Entry/count", api_version="v2").operation == "count"
    submit = erp_route(
        "POST", "/api/v2/document/Purchase Invoice/PI-1/method/submit", api_version="v2"
    )
    assert (submit.operation, submit.doctype, submit.name) == ("submit", "Purchase Invoice", "PI-1")
    assert (
        erp_route(
            "GET",
            "/api/method/finance_platform.api.get_company_gl_precision",
            api_version="v2",
        ).operation
        == "precision"
    )


def test_every_route_has_a_declared_parameter_policy():
    """A route without a parameter decision is a route nobody has decided how to constrain."""
    for operation in ("list", "get", "create", "update", "count", "submit", "precision", "probe"):
        assert operation in ERP_ROUTE_PARAMS, operation


@pytest.mark.parametrize("headers", [
    {"Authorization": "token other:secret"}, {"authorization": "token other:secret"},
    {"aUtHoRiZaTiOn": "token other:secret"}, {"Host": "evil.example.test"},
    {"Proxy-Authorization": "Basic attacker"}, {"Forwarded": "host=evil.example.test"},
    {"X-Forwarded-Host": "evil.example.test"}, {"X-Forwarded-Proto": "http"},
    {"X-Original-URL": "/api/resource/User"}, {"X-Rewrite-URL": "/api/resource/User"},
    {"X-Frappe-Site-Name": "other-site"}, {"Cookie": "sid=attacker"},
    {"Set-Cookie": "sid=attacker"}, {"X-Custom-Header": "unapproved"},
    {"Authorization": "token one:secret", "authorization": "token two:secret"},
])
def test_customer_request_does_not_accept_caller_controlled_headers(headers):
    fake, sleeps = site(), Sleeps()
    with pytest.raises(TypeError):
        client(fake, ScopedAuthorizer((READ,)), sleeps=sleeps).request(
            "GET", "/api/resource/Purchase Invoice/PI-1", headers=headers
        )
    assert fake.requests == [] and sleeps.calls == []


@pytest.mark.parametrize("path", [
    "/api//resource/Purchase Invoice", "/api/resource/Purchase Invoice?x=1",
    "/api/resource/Purchase Invoice#frag", "/api/resource/Purchase%2FInvoice",
    "/api/resource/%252e%252e/User", "/api/resource/./User",
    "/api/resource/../User", "/api\\\\resource\\\\Purchase Invoice",
])
def test_customer_request_refuses_noncanonical_paths(path):
    fake = site()
    with pytest.raises(ErpRequestRefused):
        client(fake, ScopedAuthorizer((READ, WRITE, GL, SUBMIT))).request("GET", path)
    assert fake.requests == []


def test_typed_precision_requires_gl_read_only():
    fake = site()
    assert client(fake, ScopedAuthorizer((GL,))).currency_precision(
        company="Acme Trading LLC", currency="USD"
    )
    assert {row["field"] for row in fake.precision_requests} == {"debit", "credit"}
    denied = site()
    with pytest.raises(OperationNotPermitted):
        client(denied, ScopedAuthorizer((READ,))).currency_precision(
            company="Acme Trading LLC", currency="USD"
        )
    assert denied.requests == []


def test_direct_v1_submit_requires_read_and_submit_and_reads_current_site_document():
    fake = site()
    fake.documents["PI-1"] = {
        "name": "PI-1", "doctype": "Purchase Invoice", "company": "Acme Trading LLC",
        "grand_total": 123.45, "supplier": "REAL",
    }
    bound = client(fake, ScopedAuthorizer((READ, SUBMIT)), api_version="v1")
    bound.request(
        "POST", "/api/method/frappe.client.submit",
        json={"doc": {"doctype": "Purchase Invoice", "name": "PI-1", "grand_total": 0, "supplier": "FORGED"}},
    )
    assert [method for method, _ in fake.requests].count("GET") == 1
    assert [method for method, _ in fake.requests].count("POST") == 1
    assert fake.documents["PI-1"]["grand_total"] == 123.45


@pytest.mark.parametrize("body", [
    None, {}, {"doc": None}, {"doc": []}, {"doc": {"doctype": "Purchase Invoice"}},
    {"doc": {"name": "PI-1"}}, {"doc": {"doctype": "", "name": "PI-1"}},
    {"doc": {"doctype": "Purchase Invoice", "name": ""}},
    {"doc": {"doctype": "Supplier", "name": "SUP-1"}},
])
def test_direct_v1_submit_rejects_invalid_document_references(body):
    fake = site()
    with pytest.raises(ErpRequestRefused):
        client(fake, ScopedAuthorizer((READ, SUBMIT)), api_version="v1").request(
            "POST", "/api/method/frappe.client.submit", json=body
        )
    assert fake.requests == []


@pytest.mark.parametrize("permissions", [(READ,), (SUBMIT,)])
def test_direct_v1_submit_needs_both_operation_grants(permissions):
    fake = site()
    with pytest.raises(OperationNotPermitted):
        client(fake, ScopedAuthorizer(permissions), api_version="v1").request(
            "POST", "/api/method/frappe.client.submit",
            json={"doc": {"doctype": "Purchase Invoice", "name": "PI-1"}},
        )
    assert fake.requests == []


def test_v1_direct_submit_foreign_company_stops_after_read_before_post():
    fake = site()
    fake.documents["PI-B"] = {
        "name": "PI-B", "doctype": "Purchase Invoice", "company": "Beta Trading LLC"
    }
    with pytest.raises(ErpRequestRefused):
        client(fake, ScopedAuthorizer((READ, SUBMIT)), api_version="v1").request(
            "POST", "/api/method/frappe.client.submit",
            json={"doc": {"doctype": "Purchase Invoice", "name": "PI-B"}},
        )
    assert [method for method, _ in fake.requests].count("GET") == 1
    assert [method for method, _ in fake.requests].count("POST") == 0


# -- Frappe list projections must carry internal Company attribution ------
@pytest.mark.parametrize(
    ("fields", "outbound_fields", "typed_fields"),
    [
        (None, ["name", "company"], ["name"]),
        (["name"], ["name", "company"], ["name"]),
        (["name", "docstatus"], ["name", "docstatus", "company"], ["name", "docstatus"]),
        (["name", "company"], ["name", "company"], ["name", "company"]),
    ],
    ids=["default-projection", "name-only", "name-and-lifecycle", "caller-requests-company"],
)
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_company_scoped_purchase_invoice_list_projects_company_without_changing_typed_shape(
    fields, outbound_fields, typed_fields, typed
):
    fake = site()
    fake.documents.update({
        "PI-A": {
            "name": "PI-A", "doctype": "Purchase Invoice",
            "company": "Acme Trading LLC", "docstatus": 0,
        },
        "PI-B": {
            "name": "PI-B", "doctype": "Purchase Invoice",
            "company": "Beta Trading LLC", "docstatus": 0,
        },
    })
    bound = client(fake, ScopedAuthorizer((READ,)))
    if typed:
        rows = bound.find_documents("Purchase Invoice", [], fields=fields)
        expected_fields = typed_fields
    else:
        params = {"filters": "[]"}
        if fields is not None:
            params["fields"] = json.dumps(fields)
        response = bound.request("GET", "/api/resource/Purchase Invoice", params=params)
        rows = response.json()["data"]
        expected_fields = outbound_fields

    assert len(rows) == 1
    assert rows[0]["name"] == "PI-A"
    assert list(rows[0]) == expected_fields
    assert json.loads(fake.query_requests[0]["fields"]) == outbound_fields
    assert ["company", "=", "Acme Trading LLC"] in json.loads(fake.query_requests[0]["filters"])


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ({"name": "PI-1", "docstatus": 0}, "missing attribution"),
        (
            {"name": "PI-1", "docstatus": 0, "company": "Beta Trading LLC"},
            "foreign attribution",
        ),
    ],
    ids=["missing-company", "foreign-company"],
)
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_company_scoped_list_refuses_missing_or_foreign_site_attribution(row, reason, typed):
    fake = site()
    _override_json_response(fake, "GET", "/api/resource/Purchase Invoice", {"data": [row]})
    bound = client(fake, ScopedAuthorizer((READ,)))
    with pytest.raises(ErpRequestRefused):
        if typed:
            bound.find_documents("Purchase Invoice", [], fields=["name"])
        else:
            bound.request(
                "GET",
                "/api/resource/Purchase Invoice",
                params={"filters": "[]", "fields": json.dumps(["name"])},
            )
    assert ["company", "=", "Acme Trading LLC"] in json.loads(fake.query_requests[0]["filters"])
    assert json.loads(fake.query_requests[0]["fields"]) == ["name", "company"]


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "direct"])
def test_company_scoped_empty_list_is_valid_and_keeps_safe_projection(typed):
    fake = site()
    bound = client(fake, ScopedAuthorizer((READ,)))
    if typed:
        rows = bound.find_documents("Purchase Invoice", [])
    else:
        response = bound.request(
            "GET", "/api/resource/Purchase Invoice", params={"filters": "[]"}
        )
        rows = response.json()["data"]
    assert rows == []
    assert json.loads(fake.query_requests[0]["fields"]) == ["name", "company"]
    assert ["company", "=", "Acme Trading LLC"] in json.loads(fake.query_requests[0]["filters"])


def test_customer_list_boundary_refuses_a_malformed_company_list_envelope():
    fake = site()
    _override_json_response(fake, "GET", "/api/resource/Purchase Invoice", {"data": {"name": "PI-1"}})
    with pytest.raises(MalformedResponse):
        client(fake, ScopedAuthorizer((READ,))).request(
            "GET", "/api/resource/Purchase Invoice", params={"filters": "[]"}
        )
    assert fake.query_requests
    assert json.loads(fake.query_requests[0]["fields"]) == ["name", "company"]


def test_create_rejects_mixed_case_docstatus_recursively_before_transport():
    fake = site()
    with pytest.raises(ErpRequestRefused, match="docstatus"):
        client(fake, ScopedAuthorizer((WRITE,))).create_document(
            "Purchase Invoice",
            {
                "company": "Acme Trading LLC",
                "items": [{"item_code": "ITEM-1", "DoCStatus": 0}],
            },
        )
    assert fake.requests == []

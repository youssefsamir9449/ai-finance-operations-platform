"""The customer ERPNext client decides authorization where the request is built.

Its typed methods authorize before they build a request, which is the right place for a typed call and
not enough on its own: the client inherits `request()`, and a caller holding it could send a route the
typed methods would never have allowed - a submit without the submit operation, a GL count with a plain
document read, an arbitrary RPC path. These tests hold the boundary itself, and hold the typed
workflows to still working through it.
"""

from __future__ import annotations

from typing import Any

import pytest

from finance_platform.integrations.erpnext.client import (
    ERP_ROUTE_PARAMS,
    ErpNextClient,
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
    return ErpNextClient(
        SITE,
        api_key="key",
        api_secret="secret",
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
    submitting = ScopedAuthorizer((SUBMIT,))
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
    created = bound.create_document("Purchase Invoice", {"supplier": "SUP-1"})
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

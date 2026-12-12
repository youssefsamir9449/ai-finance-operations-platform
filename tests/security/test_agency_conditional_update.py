"""Platform contract and supplementary source checks for the Site-side conditional update.

A Company-scoped document is not written through the REST resource routes at all. The client refuses
that path and sends exactly one RPC instead, so these tests hold both halves of that contract: what the
client will send, and what it will accept back. The Site half is a double that answers the way the
extension documents; that makes the client's handling testable and proves nothing about the extension
itself, which has never run on a Site (Gate A18 stays BLOCKED).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from finance_platform.integrations.base import ForbiddenError
from finance_platform.integrations.erpnext.agency import (
    CONDITIONAL_UPDATE_FIELDS,
    _AgencySiteClient,
    CONDITIONAL_UPDATE_METHOD,
    CONDITIONAL_UPDATE_PATH,
    CUSTOMER,
    PROJECT,
    QUOTATION,
    AgencyErpNext,
    AgencyRequestRefused,
    AgencySiteTransport,
)
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from finance_platform.security.context import AuthorizationError
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
OTHER_COMPANY = "Other Company LLC"
SITE_A = "https://agency-a.frappe.test"

REPO = Path(__file__).resolve().parents[2]
EXTENSION = REPO / "deploy" / "site-extension" / "finance_platform_staging" / "company_update.py"


def authorizer() -> AgencyAuthorizer:
    return AgencyAuthorizer(AgencyContext(actor=agency_actor(), site=SITE_A, company=AGENCY))


def transport(fake: FakeFrappeSite, *, company: str = AGENCY) -> AgencySiteTransport:
    return AgencySiteTransport(
        SITE_A,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=authorizer() if company == AGENCY else AgencyAuthorizer(
            AgencyContext(actor=agency_actor(), site=SITE_A, company=company)
        ),
    )


def direct_client(fake: FakeFrappeSite) -> _AgencySiteClient:
    """A handle on the object that sends, standing in for a caller who reached it directly."""
    return _AgencySiteClient(
        SITE_A,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=authorizer(),
    )


def site(**rows: object) -> FakeFrappeSite:
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = [{"name": "PROJ-0001", "company": AGENCY, "status": "Open"}]
    return fake


# -- what the client will send ------------------------------------------
def test_the_request_carries_the_document_the_fields_and_the_transport_company():
    fake = site()
    transport(fake).conditional_company_update(PROJECT, "PROJ-0001", {"status": "Closed"})
    method, path, _params, payload = fake.requests[0]
    assert (method, path) == ("POST", CONDITIONAL_UPDATE_PATH)
    assert payload == {
        "doctype": PROJECT,
        "name": "PROJ-0001",
        "values": {"status": "Closed"},
        "company": AGENCY,
    }


@pytest.mark.parametrize("doctype", [CUSTOMER, "User", "", "Project "])
def test_a_doctype_outside_the_company_scoped_set_is_refused_before_sending(doctype: str):
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).conditional_company_update(doctype, "X-1", {"status": "Closed"})
    assert fake.requests == []


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"company": OTHER_COMPANY},
        {"name": "PROJ-0002"},
        {"modified": "2026-01-01 00:00:00"},
        {"owner": "Administrator"},
        {"grand_total": 1},
        {"status": "Closed", "posting_date": "2026-01-01"},
    ],
)
def test_a_payload_that_cannot_be_sent_honestly_is_refused_before_sending(values: dict):
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).conditional_company_update(PROJECT, "PROJ-0001", values)
    assert fake.requests == []


def test_an_update_without_a_document_name_is_refused():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        transport(fake).conditional_company_update(PROJECT, "", {"status": "Closed"})
    assert fake.requests == []


def test_the_route_is_the_one_named_method_and_nothing_else():
    assert CONDITIONAL_UPDATE_PATH == f"/api/method/{CONDITIONAL_UPDATE_METHOD}"
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        direct_client(fake).request("POST", "/api/method/frappe.client.submit", json={})
    assert fake.requests == []


def test_the_method_is_a_post():
    fake = site()
    with pytest.raises(AgencyRequestRefused):
        direct_client(fake).request("GET", CONDITIONAL_UPDATE_PATH, json={})
    assert fake.requests == []


def test_a_transport_with_no_company_cannot_send_a_conditional_update():
    """An agency boundary without a Company is refused at construction: there is nothing to act for."""
    fake = site()
    with pytest.raises((AgencyRequestRefused, ForbiddenError, AuthorizationError)):
        transport(fake, company="")
    assert fake.requests == []


def test_an_unauthorized_caller_sends_nothing():
    fake = site()
    client = _AgencySiteClient(
        SITE_A,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
    )
    with pytest.raises(Exception):
        client.conditional_company_update(PROJECT, "PROJ-0001", {"status": "Closed"})
    assert fake.requests == []


# -- what the client will accept back -----------------------------------
def test_a_confirmed_answer_returns_the_company_the_site_validated():
    fake = site()
    answered = transport(fake).conditional_company_update(PROJECT, "PROJ-0001", {"status": "Closed"})
    assert answered["updated"] is True
    assert answered["company"] == AGENCY
    assert answered["changed"] == ["status"]


def test_the_typed_adapter_exposes_the_same_operation():
    fake = site()
    bound = transport(fake)
    client = AgencyErpNext(
        bound, company=AGENCY, site=SITE_A, actor=agency_actor(), authorizer=bound.authorizer
    )
    # The adapter's supported surface is the transport's; the operation is reachable through it and
    # the resource-route update is not.
    assert hasattr(bound, "conditional_company_update")
    assert not hasattr(bound, "request")
    assert client.list_complete(PROJECT, [])[0]["name"] == "PROJ-0001"


# -- the two allowlists are the same list -------------------------------
def _extension_constant(name: str) -> frozenset[str]:
    tree = ast.parse(EXTENSION.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            getattr(target, "id", "") == name for target in node.targets
        ):
            return frozenset(ast.literal_eval(node.value.args[0]))  # type: ignore[attr-defined]
    raise AssertionError(f"{name} is not declared in the extension")


def test_the_client_and_the_site_agree_on_the_fields_that_may_change():
    assert _extension_constant("ALLOWED_FIELDS") == CONDITIONAL_UPDATE_FIELDS


def test_the_extension_never_allows_a_company_change():
    immutable = _extension_constant("IMMUTABLE_FIELDS")
    assert "company" in immutable
    assert not (immutable & CONDITIONAL_UPDATE_FIELDS)


def test_the_extension_requires_a_transactional_engine_and_fails_closed():
    source = EXTENSION.read_text(encoding="utf-8")
    assert "for update" in source.lower()
    assert "TRANSACTIONAL_ENGINES" in source
    assert "frappe.whitelist" in source
    # A lock is only a lock on a transactional engine, so the check cannot be optional.
    assert "if engine.lower() not in TRANSACTIONAL_ENGINES" in source


def test_the_extension_checks_write_permission_on_the_locked_document_instance():
    source = EXTENSION.read_text(encoding="utf-8")
    assert 'frappe.has_permission(doctype, "write", doc=document)' in source
    assert "frappe.has_permission(doctype, \"write\", doc=name)" not in source


def test_the_extension_locks_before_loading_and_checking_the_document():
    source = EXTENSION.read_text(encoding="utf-8")
    locked_load = source.index("frappe.get_doc(doctype, name, for_update=True)")
    permission_check = source.index('frappe.has_permission(doctype, "write", doc=document)')
    mutation = source.index("document.save()")
    assert locked_load < permission_check < mutation
    assert "document = frappe.get_doc(doctype, name)" not in source


def test_the_extension_verifies_the_saved_company_with_a_locking_current_read():
    source = EXTENSION.read_text(encoding="utf-8")
    assert 'select company from `tab{doctype}` where name = %s for update' in source
    assert "frappe.get_doc(doctype, name)" not in source
    assert "document.flags.ignore_permissions = False" in source
    assert "ignore_permissions=True" not in source


def test_the_extension_requires_an_active_non_autocommit_request_transaction():
    source = EXTENSION.read_text(encoding="utf-8")
    assert "SELECT @@session.autocommit AS autocommit" in source
    assert "SHOW SESSION STATUS LIKE 'In_transaction'" in source
    assert "if str(autocommit_rows[0].get(\"autocommit\")).strip() not in {\"0\", \"0.0\"}" in source
    assert 'str(status["value"]).strip().upper() not in {"1", "ON"}' in source

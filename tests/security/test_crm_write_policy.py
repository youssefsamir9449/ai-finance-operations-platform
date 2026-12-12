"""The CRM write policy is default-deny, per DocType and per operation.

An allowlist that only applies when it exists is not an allowlist: `WRITABLE_FIELDS.get(doctype)`
returning `None` used to mean "no restriction", so every CRM DocType without an entry - the
organizations, the contacts, both status tables - could be created and updated through an inherited
generic write. The policy is now a table of what the platform may write, and anything absent from it is
refused: a DocType nobody has decided about, an operation with no typed support, and a field outside the
allowlist all fail closed, before anything reaches the Site.
"""

from __future__ import annotations

from typing import Any

import pytest

from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.integrations.frappe_crm.client import (
    CRM_CONTACT,
    CRM_DEAL,
    CRM_DEAL_STATUS,
    CRM_LEAD,
    CRM_LEAD_STATUS,
    CRM_OPERATION_KEY_FIELD,
    CRM_ORGANIZATION,
    CRM_REQUIRED_DOCTYPES,
    CRM_SETTINGS,
    ERP_NEXT_CUSTOMER_FIELD,
    CrmRequestRefused,
    FrappeCrmClient,
)
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

SITE = "https://agency.frappe.test"
AGENCY = "Agency Studio LLC"
STATUS = "New"

#: The DocTypes the platform reads but never writes: no typed create, no typed update.
READ_ONLY = (CRM_CONTACT, CRM_LEAD_STATUS, CRM_DEAL_STATUS, CRM_SETTINGS)
#: The DocTypes with a typed create and no typed update.
CREATE_ONLY = (CRM_ORGANIZATION,)


def site() -> FakeFrappeSite:
    fake = FakeFrappeSite()
    for doctype in CRM_REQUIRED_DOCTYPES:
        fake.rows.setdefault(doctype, [])
    return fake


def crm(fake: FakeFrappeSite) -> FrappeCrmClient:
    return FrappeCrmClient(
        SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        site=SITE,
        company=AGENCY,
        actor=agency_actor(),
        idempotency=InMemoryIdempotencyStore(),
        client=fake.client(),
        sleep=lambda _s: None,
    )


# -- default-deny --------------------------------------------------------
@pytest.mark.parametrize("doctype", READ_ONLY)
@pytest.mark.parametrize("operation", ["create", "update"])
def test_a_read_only_crm_doctype_cannot_be_written(doctype: str, operation: str):
    fake = site()
    bound = crm(fake)
    with pytest.raises(CrmRequestRefused):
        if operation == "create":
            bound.create_document(doctype, {"first_name": "Nobody"})
        else:
            bound.update_document(doctype, "X-0001", {"first_name": "Nobody"})
    assert fake.requests == []


@pytest.mark.parametrize("doctype", CREATE_ONLY)
def test_a_crm_doctype_without_a_typed_update_cannot_be_updated(doctype: str):
    fake = site()
    fake.rows[doctype] = [{"name": "X-0001", "organization_name": "Acme"}]
    with pytest.raises(CrmRequestRefused):
        crm(fake).update_document(doctype, "X-0001", {"organization_name": "Other"})
    assert fake.requests == []


def test_a_deal_can_be_updated_with_its_customer_link_and_nothing_else():
    """The one Deal update the platform performs, and the refusal of every other field."""
    fake = site()
    fake.rows[CRM_DEAL] = [{"name": "DEAL-1", "organization": "Acme", "status": "New"}]
    bound = crm(fake)
    for field in ("status", "organization", "expected_deal_value", "deal_owner"):
        with pytest.raises(CrmRequestRefused):
            bound.update_document(CRM_DEAL, "DEAL-1", {field: "anything"})
    assert fake.requests == []
    updated = bound.update_document(CRM_DEAL, "DEAL-1", {ERP_NEXT_CUSTOMER_FIELD: "CUST-0001"})
    assert updated[ERP_NEXT_CUSTOMER_FIELD] == "CUST-0001"


def test_a_doctype_with_no_declared_policy_is_refused_rather_than_unrestricted(monkeypatch):
    """A future CRM DocType must be refused until somebody decides what it may write."""
    from finance_platform.integrations.frappe_crm import client as crm_module

    fake = site()
    future = "CRM Task"
    fake.rows[future] = []
    monkeypatch.setattr(
        crm_module.FrappeCrmClient, "ALLOWED_DOCTYPES", (*CRM_REQUIRED_DOCTYPES, future)
    )
    bound = crm(fake)
    with pytest.raises(CrmRequestRefused):
        bound.create_document(future, {"subject": "Call the buyer"})
    with pytest.raises(CrmRequestRefused):
        bound.update_document(future, "TASK-1", {"subject": "Call the buyer"})
    assert fake.requests == []


def test_an_empty_policy_is_a_refusal_not_a_free_pass():
    """The policy table is read as a list of permissions, so no entry means no write."""
    policy = FrappeCrmClient.WRITE_POLICY
    assert set(policy) <= set(CRM_REQUIRED_DOCTYPES)
    assert CRM_CONTACT not in policy
    assert CRM_LEAD_STATUS not in policy
    assert CRM_DEAL_STATUS not in policy
    assert set(policy[CRM_ORGANIZATION]) == {"create"}
    assert set(policy[CRM_LEAD]) == {"create", "update"}
    # A Deal has one updatable field and no more: the link to its ERPNext Customer, which is what
    # stops the CRM's own Sales Order and Quotation paths from creating a second Customer.
    assert set(policy[CRM_DEAL]) == {"create", "update"}
    assert policy[CRM_DEAL]["update"] == frozenset({ERP_NEXT_CUSTOMER_FIELD})


# -- field restrictions --------------------------------------------------
@pytest.mark.parametrize("operation", ["create", "update"])
def test_a_lead_cannot_be_written_with_a_field_the_crm_owns(operation: str):
    fake = site()
    fake.rows[CRM_LEAD] = [{"name": "LEAD-1", "email": "buyer@acme.test", "first_name": "Buyer"}]
    bound = crm(fake)
    with pytest.raises(CrmRequestRefused):
        if operation == "create":
            bound.create_document(CRM_LEAD, {"first_name": "New", "status": STATUS, "converted": 1})
        else:
            bound.update_document(CRM_LEAD, "LEAD-1", {"converted": 1})
    assert fake.requests == []


def test_an_organization_cannot_be_created_with_a_field_outside_its_policy():
    fake = site()
    with pytest.raises(CrmRequestRefused):
        crm(fake).create_document(
            CRM_ORGANIZATION, {"organization_name": "Acme", "territory": "Egypt"}
        )
    assert fake.requests == []


def test_a_deal_cannot_be_created_with_a_field_outside_its_policy():
    fake = site()
    with pytest.raises(CrmRequestRefused):
        crm(fake).create_document(
            CRM_DEAL, {"organization": "Acme", "status": STATUS, "probability": 90}
        )
    assert fake.requests == []


def test_the_idempotency_key_is_accepted_on_a_create_and_refused_on_an_update():
    fake = site()
    fake.rows[CRM_LEAD] = [{"name": "LEAD-1", "email": "buyer@acme.test", "first_name": "Buyer"}]
    bound = crm(fake)
    created = bound.create_document(
        CRM_LEAD,
        {"first_name": "New", "status": STATUS, CRM_OPERATION_KEY_FIELD: "crm:lead:x"},
    )
    assert created["name"]
    with pytest.raises(CrmRequestRefused):
        bound.update_document(CRM_LEAD, "LEAD-1", {CRM_OPERATION_KEY_FIELD: "crm:lead:x"})


def test_the_idempotency_key_does_not_open_a_read_only_doctype():
    fake = site()
    with pytest.raises(CrmRequestRefused):
        crm(fake).create_document(
            CRM_CONTACT, {"first_name": "Nobody", CRM_OPERATION_KEY_FIELD: "crm:contact:x"}
        )
    assert fake.requests == []


@pytest.mark.parametrize("payload", [None, ["first_name"], "first_name"])
def test_a_typed_write_without_an_object_payload_never_reaches_the_site(payload: Any):
    """`create_document` builds the body before the boundary sees it, so the refusal is its own."""
    fake = site()
    with pytest.raises((CrmRequestRefused, TypeError, ValueError)):
        crm(fake).create_document(CRM_LEAD, payload)
    assert fake.requests == []


@pytest.mark.parametrize("payload", [None, ["first_name"], "first_name"])
def test_a_direct_write_without_an_object_payload_is_refused_at_the_boundary(payload: Any):
    fake = site()
    with pytest.raises(CrmRequestRefused):
        crm(fake).request("POST", f"/api/resource/{CRM_LEAD}", json=payload)
    with pytest.raises(CrmRequestRefused):
        crm(fake).request("PUT", f"/api/resource/{CRM_LEAD}/LEAD-1", json=payload)
    assert fake.requests == []


# -- the typed operations still work ------------------------------------
def test_the_supported_creates_still_work():
    fake = site()
    bound = crm(fake)
    organization = bound.ensure_organization("Acme Trading LLC")
    assert organization.name
    lead = bound.ensure_lead(email="buyer@acme.test", first_name="Buyer", status=STATUS)
    assert lead.name
    assert fake.created(CRM_ORGANIZATION)
    assert fake.created(CRM_LEAD)


def test_the_supported_lead_update_still_works_and_a_replay_is_safe():
    fake = site()
    bound = crm(fake)
    first = bound.ensure_lead(email="buyer@acme.test", first_name="Buyer", status=STATUS)
    again = bound.ensure_lead(email="buyer@acme.test", first_name="Buyer", status=STATUS)
    assert (first.name, again.created) == (again.name, False)
    updated = bound.update_lead(again.name, {"status": "Qualified"})
    assert updated.status == "Qualified"


def test_reads_are_unaffected_by_the_write_policy():
    fake = site()
    fake.rows[CRM_CONTACT] = [{"name": "CONTACT-1", "first_name": "Someone"}]
    bound = crm(fake)
    assert bound.get_document(CRM_CONTACT, "CONTACT-1")["name"] == "CONTACT-1"
    assert bound.find_documents(CRM_LEAD_STATUS, []) == []


def test_the_typed_and_direct_paths_get_the_same_answer():
    fake = site()
    bound = crm(fake)
    with pytest.raises(CrmRequestRefused):
        bound.update_document(CRM_CONTACT, "CONTACT-1", {"first_name": "Nobody"})
    with pytest.raises(CrmRequestRefused):
        bound.request("PUT", f"/api/resource/{CRM_CONTACT}/CONTACT-1", json={"first_name": "N"})
    with pytest.raises(CrmRequestRefused):
        bound.request("POST", f"/api/resource/{CRM_CONTACT}", json={"first_name": "N"})
    assert fake.requests == []


# -- an empty allowlist is a refusal, not an empty permission ------------
def test_no_declared_policy_is_empty():
    """The table is a list of permissions: an empty entry would permit nothing, which is a mistake
    rather than a grant, and the table itself says so."""
    from finance_platform.integrations.frappe_crm.client import CRM_WRITE_POLICY

    for doctype, operations in CRM_WRITE_POLICY.items():
        for operation, fields in operations.items():
            assert fields, (doctype, operation)


def test_an_empty_create_allowlist_is_refused_even_with_a_create_only_field(monkeypatch):
    """`frozenset()` is not `None`: an empty base policy used to pass an empty payload, and the
    create-only allowance made it look non-empty for a payload carrying only that field."""
    from finance_platform.integrations.frappe_crm.client import CRM_WRITE_POLICY

    fake = site()
    monkeypatch.setattr(
        FrappeCrmClient, "WRITE_POLICY", {**CRM_WRITE_POLICY, CRM_DEAL: {"create": frozenset()}}
    )
    bound = crm(fake)
    assert FrappeCrmClient.CREATE_ONLY_FIELDS[CRM_DEAL], "the allowance must still be declared"
    with pytest.raises(CrmRequestRefused):
        bound.create_document(CRM_DEAL, {CRM_OPERATION_KEY_FIELD: "crm:deal:x"})
    with pytest.raises(CrmRequestRefused):
        bound.create_document(CRM_DEAL, {})
    with pytest.raises(CrmRequestRefused):
        bound.request("POST", f"/api/resource/{CRM_DEAL}", json={CRM_OPERATION_KEY_FIELD: "k"})
    assert fake.requests == []


def test_an_empty_update_allowlist_is_refused_even_with_an_empty_payload(monkeypatch):
    from finance_platform.integrations.frappe_crm.client import CRM_WRITE_POLICY

    fake = site()
    fake.rows[CRM_LEAD] = [{"name": "LEAD-1", "email": "buyer@acme.test", "first_name": "Buyer"}]
    monkeypatch.setattr(
        FrappeCrmClient, "WRITE_POLICY", {**CRM_WRITE_POLICY, CRM_LEAD: {"update": frozenset()}}
    )
    bound = crm(fake)
    with pytest.raises(CrmRequestRefused):
        bound.update_document(CRM_LEAD, "LEAD-1", {})
    with pytest.raises(CrmRequestRefused):
        bound.request("PUT", f"/api/resource/{CRM_LEAD}/LEAD-1", json={})
    assert fake.requests == []


def test_a_declared_policy_with_the_operation_missing_is_still_refused(monkeypatch):
    from finance_platform.integrations.frappe_crm.client import CRM_WRITE_POLICY

    fake = site()
    monkeypatch.setattr(
        FrappeCrmClient,
        "WRITE_POLICY",
        {**CRM_WRITE_POLICY, CRM_LEAD: {"create": frozenset({"first_name"})}},
    )
    with pytest.raises(CrmRequestRefused):
        crm(fake).request("PUT", f"/api/resource/{CRM_LEAD}/LEAD-1", json={"first_name": "X"})
    assert fake.requests == []
